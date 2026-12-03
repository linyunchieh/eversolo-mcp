"""Eversolo MCP server: read and control an Eversolo streamer on the LAN.

Unofficial; not affiliated with Eversolo / Zidoo. Talks to the device's own
HTTP API on port 9529 (no auth). Endpoints were found in the official
Eversolo Control app and in the Home Assistant integration hchris1/Eversolo,
then verified on a DMP-A6 (firmware v1.6.15).

Safety:
- Volume jumps are capped (EVERSOLO_MAX_VOLUME_STEP) unless force=True, so a
  headphone chain can't be blasted by one call.
- Power off / reboot need confirm=True.
- eversolo_get only allows read endpoints (last path segment starts with
  "get"), so it can't be used to change anything.
- DSP/EQ edits go plan -> apply (snapshot first) -> rollback; audible boosts
  above EVERSOLO_MAX_DSP_BOOST_DB need force. DRC, FIR import, delete*,
  uninstall*, clearData* are not exposed.
- Every write is appended to audit.log in the state directory.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import socket
from datetime import datetime
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

HOST = os.environ.get("EVERSOLO_HOST", "").strip()
PORT = int(os.environ.get("EVERSOLO_PORT", "9529"))
MAC = os.environ.get("EVERSOLO_MAC", "").strip()
BROADCAST = os.environ.get("EVERSOLO_BROADCAST", "255.255.255.255")
MAX_VOLUME_STEP = int(os.environ.get("EVERSOLO_MAX_VOLUME_STEP", "5"))
MAX_DSP_BOOST = float(os.environ.get("EVERSOLO_MAX_DSP_BOOST_DB", "3.0"))
STATE_DIR = Path(os.environ.get("EVERSOLO_STATE_DIR") or Path(__file__).resolve().parent)
BASE = f"http://{HOST}:{PORT}"
AUDIT_LOG = STATE_DIR / "audit.log"
SNAP_DIR = STATE_DIR / "dsp_snapshots"
DEVICE_CACHE = STATE_DIR / ".device_cache.json"

logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = MCPServer("eversolo")


class EversoloError(ToolError):
    """Anticipated failure; the message is shown to the model."""


def _get(path: str, params: dict | None = None, parse: bool = True, timeout: float = 6.0):
    if not HOST:
        raise EversoloError("EVERSOLO_HOST is not set. Set it to the device's IP address "
                            "in the MCP server's environment.")
    try:
        r = httpx.get(BASE + path, params=params, timeout=timeout)
        r.raise_for_status()
    except httpx.TimeoutException as e:
        raise EversoloError(f"Timed out: {path} (device may be off or in standby)") from e
    except httpx.HTTPError as e:
        raise EversoloError(f"Connection failed: {path}: {e}") from e
    if not parse:
        return r.text
    try:
        return r.json()
    except ValueError:
        return r.text


def _audit(action: str, detail: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": datetime.now().isoformat(timespec="seconds"),
                       "tool": action, **detail}, ensure_ascii=False)
    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def _find_number(obj, *names):
    """Depth-first search for the first numeric value under one of the key names."""
    lowered = {n.lower() for n in names}
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k.lower() in lowered and isinstance(v, (int, float)) and not isinstance(v, bool):
                    return v
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def _io_lists() -> dict:
    data = _get("/ZidooMusicControl/v2/getInputAndOutputList")
    if not isinstance(data, dict):
        raise EversoloError(f"getInputAndOutputList returned non-JSON: {str(data)[:200]}")
    return data


def _summarize_state(state) -> dict:
    if not isinstance(state, dict):
        return {"raw": state}
    # The live track (also for Roon/RAAT) is in everSoloPlayInfo.everSoloPlayAudioInfo;
    # playingMusic can hold a stale item from the built-in player.
    info = state.get("everSoloPlayInfo") or {}
    audio = info.get("everSoloPlayAudioInfo") or {}
    outp = info.get("everSoloPlayOutputInfo") or {}
    vd = state.get("volumeData") or {}
    playing = {
        "title": audio.get("songName"),
        "artist": audio.get("artistName"),
        "album": audio.get("albumName"),
        "codec": audio.get("audioDecodec"),
        "sample_rate": audio.get("audioSampleRate"),
        "bits": audio.get("audioBitsPerSample"),
        "channels": audio.get("audioChannels"),
    }
    if not playing.get("title"):
        # Built-in player items (e.g. podcasts) leave songName empty.
        pm = state.get("playingMusic") or {}
        if pm.get("title"):
            playing["title"] = pm.get("title")
            playing["title_source"] = "playingMusic"
    ps = info.get("playStatus")
    return {
        "play_status": {0: "stopped", 1: "playing", 2: "paused"}.get(ps, ps),
        "state": state.get("state"),
        "position_s": round((info.get("currentPosition") or state.get("position") or 0) / 1000),
        "duration_s": round((info.get("duration") or state.get("duration") or 0) / 1000),
        "playing": {k: v for k, v in playing.items() if v not in (None, "")},
        "output_format": {"codec": outp.get("outPutDecodec"),
                          "sample_rate": outp.get("outPutSampleRate")},
        "volume": {"value": vd.get("currenttVolume"), "min": vd.get("minVolume"),
                   "max": vd.get("maxVolume"), "display": vd.get("display"),
                   "is_mute": vd.get("isMute"), "enabled": vd.get("isVolumeEnable"),
                   "locked": vd.get("isLock")},
        "dsp_active": state.get("dspActive"),
        "eq_active": state.get("eqActive"),
    }


def _trim(v, limit: int = 1500):
    if v is None:
        return None
    s = json.dumps(v, ensure_ascii=False)
    return v if len(s) <= limit else s[:limit] + "…"


def _current_volume(state) -> float | None:
    # volumeData.currenttVolume (sic), 0..200, 0.5 dB per step (200 = 0 dB).
    # Reads 0 while muted.
    if isinstance(state, dict):
        v = (state.get("volumeData") or {}).get("currenttVolume")
        if isinstance(v, (int, float)):
            return v
    return _find_number(state, "currenttVolume", "currentVolume")


def _volume_display(state) -> str | None:
    if isinstance(state, dict):
        return (state.get("volumeData") or {}).get("display")
    return None


def _remember_mac(model: dict) -> None:
    mac = model.get("net_mac") if isinstance(model, dict) else None
    if mac and not MAC:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            DEVICE_CACHE.write_text(json.dumps({"host": HOST, "net_mac": mac}))
        except OSError:
            pass


def _wake_mac() -> str | None:
    if MAC:
        return MAC
    try:
        data = json.loads(DEVICE_CACHE.read_text())
        if data.get("host") == HOST:
            return data.get("net_mac")
    except (OSError, ValueError):
        pass
    return None


# -- read ---------------------------------------------------------------------
@mcp.tool()
def eversolo_status() -> dict:
    """Current state: playing track, sample rate, volume, mute, selected
    input/output, model and firmware. Reports online=false when the device is
    off or in standby."""
    out: dict = {"host": HOST}
    try:
        model = _get("/ZidooControlCenter/getModel", timeout=4)
    except EversoloError as e:
        msg = str(e)
        if not HOST:
            hint = "Configure EVERSOLO_HOST (the device's IP) for this MCP server."
        elif "Operation not permitted" in msg:
            hint = "A local sandbox/permission blocked the LAN connection; the device may still be on."
        else:
            hint = ("The device may be off or in standby: eversolo_power(action='wake') "
                    "sends Wake-on-LAN; check again after ~35 s.")
        return {"host": HOST, "online": False, "error": msg, "hint": hint}
    out["online"] = True
    _remember_mac(model)
    try:
        po = _get("/ZidooMusicControl/v2/getPowerOption", timeout=4)
        scr = next((i for i in po.get("data", []) if i.get("tag") == "screen"), None)
        if scr:
            # The menu offers "turn screen off" while the screen is on.
            name = scr.get("name", "").lower()
            out["screen_on"] = any(w in name for w in ("關閉", "关闭", "off", "aus"))
    except (EversoloError, AttributeError):
        pass
    if isinstance(model, dict):
        out["model"] = {k: model.get(k) for k in
                        ("model", "deviceName", "firmware", "net_mac", "ip") if k in model}
    try:
        out["playback"] = _summarize_state(_get("/ZidooMusicControl/v2/getState"))
    except EversoloError as e:
        out["playback_error"] = str(e)
    try:
        io = _io_lists()
        out["input"] = {"selected_index": io.get("inputIndex"),
                        "options": [{"tag": s.get("tag"), "name": s.get("name")}
                                    for s in io.get("inputData") or []]}
        out["output"] = {"selected_index": io.get("outputIndex"),
                         "options": [{"tag": s.get("tag"), "name": s.get("name"),
                                      "enable": s.get("enable")}
                                     for s in io.get("outputData") or []]}
    except EversoloError as e:
        out["io_error"] = str(e)
    return out


@mcp.tool()
def eversolo_get(path: str) -> dict:
    """Read-only query of any GET endpoint, e.g. /ZidooMusicControl/v2/getState,
    /SystemSettings/getSystemSettings, /SystemSettings/displaySettings/getVUModeList.
    Only paths whose last segment starts with "get" are allowed; a query string
    may be appended to path."""
    p = path if path.startswith("/") else "/" + path
    last = p.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    if not last.lower().startswith("get") or "getScreenShot" in last:
        raise EversoloError("Only get* read endpoints are allowed (except getScreenShot). "
                            "Use the matching tool to change settings.")
    return {"path": p, "result": _trim(_get(p), 20000)}


# -- playback -----------------------------------------------------------------
_TRANSPORT = {
    "play_pause": "/ZidooMusicControl/v2/playOrPause",
    "next": "/ZidooMusicControl/v2/playNext",
    "previous": "/ZidooMusicControl/v2/playLast",
}


@mcp.tool()
def eversolo_transport(action: str) -> dict:
    """Playback control: action = play_pause | next | previous.
    When Roon is playing to this device, controlling it from Roon is more reliable."""
    if action not in _TRANSPORT:
        raise EversoloError(f"action must be one of {list(_TRANSPORT)}")
    _get(_TRANSPORT[action], parse=False)
    _audit("transport", {"action": action})
    return {"ok": True, "action": action}


@mcp.tool()
def eversolo_seek(seconds: float) -> dict:
    """Seek to a position (seconds) in the current track."""
    ms = int(seconds * 1000)
    _get("/ZidooMusicControl/v2/seekTo", {"time": ms}, parse=False)
    _audit("seek", {"ms": ms})
    return {"ok": True, "seek_ms": ms}


@mcp.tool()
def eversolo_volume(action: str, value: float | None = None, force: bool = False) -> dict:
    """Volume: action = set | up | down | mute | unmute (up/down = 1 dB = 2 steps).
    Scale 0–200, 0.5 dB per step (200 = 0 dB, 160 = -20 dB).
    set needs value; raising by more than EVERSOLO_MAX_VOLUME_STEP (default 5 steps)
    in one call is refused unless force=True — headphones may be connected, so ask
    the user first. While muted the device reports volume 0, so unmute before set.
    With a fixed-volume output (e.g. Roon set to fixed) the device may ignore it."""
    before = before_db = None
    try:
        st = _get("/ZidooMusicControl/v2/getState")
        before, before_db = _current_volume(st), _volume_display(st)
    except EversoloError:
        pass
    if action == "mute":
        _get("/ZidooMusicControl/v2/setMuteVolume", {"isMute": 1}, parse=False)
    elif action == "unmute":
        _get("/ZidooMusicControl/v2/setMuteVolume", {"isMute": 0}, parse=False)
    elif action == "up":
        _get("/ZidooControlCenter/RemoteControl/sendkey", {"key": "Key.VolumeUp"}, parse=False)
    elif action == "down":
        _get("/ZidooControlCenter/RemoteControl/sendkey", {"key": "Key.VolumeDown"}, parse=False)
    elif action == "set":
        if value is None:
            raise EversoloError("set needs value")
        target = int(round(value))
        if not force:
            if before is None:
                raise EversoloError("Can't read the current volume to check the jump; "
                                    "use force=True after confirming with the user.")
            if target - before > MAX_VOLUME_STEP:
                raise EversoloError(
                    f"Current {before}, target {target}: raising {target - before} steps exceeds "
                    f"the limit of {MAX_VOLUME_STEP}. Raise in smaller steps, or use force=True "
                    "after the user agrees.")
        _get("/ZidooMusicControl/v2/setDevicesVolume", {"volume": target}, parse=False)
    else:
        raise EversoloError("action must be set | up | down | mute | unmute")
    after = after_db = None
    try:
        st = _get("/ZidooMusicControl/v2/getState")
        after, after_db = _current_volume(st), _volume_display(st)
    except EversoloError:
        pass
    _audit("volume", {"action": action, "value": value, "before": before, "after": after})
    return {"ok": True, "action": action, "before": before, "before_db": before_db,
            "after": after, "after_db": after_db,
            "scale": "0–200, 0.5 dB per step, 200 = 0 dB"}


# -- input / output -----------------------------------------------------------
def _pick(options: list, key: str, only_enabled: bool):
    """Return (index, entry) matching by tag or name (case-insensitive substring).
    Outputs are indexed among enabled entries only, as the device expects."""
    # Newer firmware reports enable as a bool; older firmware used 1.
    pool = [o for o in options if not only_enabled or o.get("enable") in (True, 1)]
    k = key.lower().replace("/", "")
    for i, o in enumerate(pool):
        if (o.get("tag") or "").lower().replace("/", "") == k:
            return i, o
    hits = [(i, o) for i, o in enumerate(pool) if k in (o.get("name") or "").lower()]
    if len(hits) == 1:
        return hits[0]
    names = [f"{o.get('tag')}={o.get('name')}" for o in pool]
    raise EversoloError(f"No unique match for '{key}'. Options: {names}")


@mcp.tool()
def eversolo_set_input(source: str) -> dict:
    """Switch input. source = a tag or name from eversolo_status (partial match ok)."""
    io = _io_lists()
    idx, o = _pick(io.get("inputData") or [], source, only_enabled=False)
    tag = (o.get("tag") or "").replace("/", "")
    _get("/ZidooMusicControl/v2/setInputList", {"tag": tag, "index": idx}, parse=False)
    _audit("set_input", {"tag": tag, "index": idx, "name": o.get("name")})
    return {"ok": True, "input": o.get("name"), "tag": tag}


@mcp.tool()
def eversolo_set_output(output: str) -> dict:
    """Switch output (XLR / RCA / HDMI / USB DAC …). output = tag or name (partial match ok).
    Changing output can change the level reaching headphones or speakers; confirm
    with the user first."""
    io = _io_lists()
    idx, o = _pick(io.get("outputData") or [], output, only_enabled=True)
    tag = (o.get("tag") or "").replace("/", "")
    _get("/ZidooMusicControl/v2/setOutInputList", {"tag": tag, "index": idx}, parse=False)
    _audit("set_output", {"tag": tag, "index": idx, "name": o.get("name")})
    return {"ok": True, "output": o.get("name"), "tag": tag}


# -- display ------------------------------------------------------------------
@mcp.tool()
def eversolo_display(action: str, value: int | None = None) -> dict:
    """Screen and knob light:
    screen_on | screen_off | screen_toggle
    screen_brightness (value 0–115) | knob_brightness (value 0–255)
    next_screen (cycle VU / spectrum views) | vu_mode (value = style index) |
    spectrum_mode (value = index)
    Style lists: eversolo_get /SystemSettings/displaySettings/getVUModeList and
    getSpPlayModeList."""
    D = "/SystemSettings/displaySettings"
    simple = {
        "screen_on": ("/ZidooControlCenter/RemoteControl/sendkey", {"key": "Key.Screen.ON"}),
        "screen_off": ("/ZidooControlCenter/RemoteControl/sendkey", {"key": "Key.Screen.OFF"}),
        "screen_toggle": ("/ZidooMusicControl/v2/setPowerOption", {"tag": "screen"}),
        "next_screen": ("/ZidooMusicControl/v2/changVUDisplay", {"openType": 0}),
    }
    ranged = {
        "screen_brightness": (f"{D}/setScreenBrightness", 0, 115),
        "knob_brightness": (f"{D}/setKnobBrightness", 0, 255),
        "vu_mode": (f"{D}/setVUMode", 0, 99),
        "spectrum_mode": (f"{D}/setSpPlayModeList", 0, 99),
    }
    if action in simple:
        path, params = simple[action]
        _get(path, params, parse=False)
    elif action in ranged:
        path, lo, hi = ranged[action]
        if value is None or not lo <= value <= hi:
            raise EversoloError(f"{action} needs value in {lo}–{hi}")
        _get(path, {"index": value}, parse=False)
    else:
        raise EversoloError(f"action must be one of {list(simple) + list(ranged)}")
    _audit("display", {"action": action, "value": value})
    return {"ok": True, "action": action, "value": value}


# -- power --------------------------------------------------------------------
def _wol(mac: str) -> None:
    hexmac = mac.replace(":", "").replace("-", "")
    packet = bytes.fromhex("FF" * 6 + hexmac * 16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for port in (9, 7):
            s.sendto(packet, (BROADCAST, port))


@mcp.tool()
def eversolo_power(action: str, confirm: bool = False) -> dict:
    """Power: wake (Wake-on-LAN, ready in ~35 s) | off | reboot.
    off / reboot interrupt playback (including Roon): they need confirm=True and
    should only be used when the user explicitly asks.
    wake needs the Ethernet MAC: EVERSOLO_MAC, or learned automatically the first
    time eversolo_status sees the device online."""
    if action == "wake":
        mac = _wake_mac()
        if not mac:
            raise EversoloError("MAC address unknown: set EVERSOLO_MAC, or run eversolo_status "
                                "once while the device is on so it can be learned.")
        _wol(mac)
        _audit("power", {"action": "wake"})
        return {"ok": True, "action": "wake",
                "note": "Wake-on-LAN sent; check with eversolo_status in ~35 s."}
    if action not in ("off", "reboot"):
        raise EversoloError("action must be wake | off | reboot")
    if not confirm:
        raise EversoloError(f"{action} interrupts playback; needs confirm=True (ask the user first).")
    tag = "poweroff" if action == "off" else "reboot"
    _get("/ZidooMusicControl/v2/setPowerOption", {"tag": tag}, parse=False)
    _audit("power", {"action": action})
    return {"ok": True, "action": action}


# -- DSP / EQ -----------------------------------------------------------------
# Formats verified on a DMP-A6, fw v1.6.15:
#   saveDSPConfig?dspConfig=<url-encoded JSON of one getDSPConfigList item>
#   setDSPSource?id=<binding id>&sourceType=<tag>&enable=0|1&eqId=<config id>&isDSP=0|1
#   setDSPPresetEQ?id=<config id>&isPeq=0&type=<preset id>&isRight=0|1
#     -> writes the preset curve into eqGeqGainBeans(Right) AND saves at once.
# Two independent binding sets point at configs: isDSP=1 per input
# (XMOS/BT/USB/...), isDSP=0 ("EQ") per output (XLRRCAOUT/HDMIOUT/...).
V2 = "/ZidooMusicControl/v2"
_PLANS: dict[str, dict] = {}
_PLAN_SEQ = itertools.count(1)

_FILTER_TYPES = {1: "THR", 2: "LPF", 3: "HPF", 4: "BPF", 5: "NOTCH", 6: "PEAK",
                 7: "LSHELF", 8: "HSHELF", 9: "APF", 10: "1STLPF", 11: "1STHPF",
                 12: "1STSHL", 13: "1STSHH", 14: "1STAPF"}
_GAIN_TYPES = {6, 7, 8, 12, 13}  # types whose gain actually boosts/cuts
# Editable fields (generic setter). Lists are addressed as name[i].field.
_EDITABLE = {
    "enableEQ", "enableEQRight", "enableGeq", "enableGeqRight",
    "enableLoudness", "enableLoudnessRight", "loudness", "loudnessRight",
    "enableHpf", "enableHpfRight", "enableLpf", "enableLpfRight",
    "highFrequency", "highFrequencyRight", "lowFrequency", "lowFrequencyRight",
    "enableLHPF", "enableLHPFRight", "balance", "leftDelay", "rightDelay",
    "audioTunningEQList", "audioTunningEQListRight",
    "eqGeqGainBeans", "eqGeqGainBeansRight",
}
_BAND_FIELDS = {"fc", "gain", "q", "type", "bypass"}


def _ok(resp, what: str):
    st = resp.get("status") if isinstance(resp, dict) else None
    if str(st) != "200":
        raise EversoloError(f"{what} failed: {_trim(resp, 400)}")
    return resp


def _configs() -> list[dict]:
    d = _ok(_get(f"{V2}/getDSPConfigList", {"offset": 0, "count": 50}), "getDSPConfigList")
    return d.get("dspConfig") or []


def _config(cid: int) -> dict:
    for c in _configs():
        if c.get("id") == cid:
            return c
    raise EversoloError(f"DSP config id={cid} not found")


def _bindings() -> dict:
    out = {}
    for kind, isdsp in (("dsp", 1), ("eq", 0)):
        d = _ok(_get(f"{V2}/getDSPSourceInList", {"isDSP": isdsp}), "getDSPSourceInList")
        out[kind] = d.get("eqSourceList") or []
    return out


def _live_configs(b: dict) -> set[int]:
    return {s["eqId"] for k in ("dsp", "eq") for s in b[k] if s.get("enable")}


def _max_boost(cfg: dict) -> tuple[float, list[str]]:
    """Largest positive gain that would actually be heard, with where it is."""
    hits: list[tuple[float, str]] = []
    for side, sfx in (("L", ""), ("R", "Right")):
        if cfg.get(f"enableEQ{sfx}"):
            for i, b in enumerate(cfg.get(f"audioTunningEQList{sfx}") or []):
                if not b.get("bypass") and b.get("type") in _GAIN_TYPES and b.get("gain", 0) > 0:
                    hits.append((b["gain"], f"PEQ{side}[{i}] {b.get('fc')}Hz +{b['gain']}dB"))
        if cfg.get(f"enableGeq{sfx}"):
            for b in cfg.get(f"eqGeqGainBeans{sfx}") or []:
                if b.get("gain", 0) > 0:
                    hits.append((b["gain"], f"GEQ{side} {b.get('freq')}Hz +{b['gain']}dB"))
        if cfg.get(f"enableLoudness{sfx}") and cfg.get(f"loudness{sfx}", 0) > 0:
            hits.append((0.0, f"loudness{side} Lv.{cfg.get(f'loudness{sfx}')} (boosts bass)"))
    top = max((g for g, _ in hits), default=0.0)
    return top, [w for _, w in hits]


def _summarize_cfg(c: dict) -> dict:
    def peq(lst):
        return [{"band": i, "type": _FILTER_TYPES.get(b.get("type"), b.get("type")),
                 "fc": b.get("fc"), "gain": b.get("gain"), "q": b.get("q"),
                 **({"bypass": True} if b.get("bypass") else {})}
                for i, b in enumerate(lst or [])]

    def geq(lst):
        return {str(b.get("freq")): b.get("gain") for b in lst or []}

    s = {"id": c.get("id"), "name": c.get("name"),
         "peq_on": [c.get("enableEQ"), c.get("enableEQRight")],
         "geq_on": [c.get("enableGeq"), c.get("enableGeqRight")],
         "loudness": [c.get("loudness") if c.get("enableLoudness") else "off",
                      c.get("loudnessRight") if c.get("enableLoudnessRight") else "off"],
         "eq_preset": [c.get("eqPresetType"), c.get("eqPresetTypeRight")],
         "hpf": [c.get("highFrequency") if c.get("enableHpf") else "off",
                 c.get("highFrequencyRight") if c.get("enableHpfRight") else "off"],
         "lpf": [c.get("lowFrequency") if c.get("enableLpf") else "off",
                 c.get("lowFrequencyRight") if c.get("enableLpfRight") else "off"],
         "balance": c.get("balance"), "delay": [c.get("leftDelay"), c.get("rightDelay")],
         "fir_on": c.get("enableFir"),
         "compressor_on": [c.get("enableCompress"), c.get("enableCompressRight")],
         "peq_L": peq(c.get("audioTunningEQList")),
         "geq_L": geq(c.get("eqGeqGainBeans"))}
    if c.get("audioTunningEQListRight") != c.get("audioTunningEQList"):
        s["peq_R"] = peq(c.get("audioTunningEQListRight"))
    if c.get("eqGeqGainBeansRight") != c.get("eqGeqGainBeans"):
        s["geq_R"] = geq(c.get("eqGeqGainBeansRight"))
    s["max_boost_db"], s["boosts"] = _max_boost(c)
    return s


def _snapshot(reason: str) -> str:
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    data = {"ts": datetime.now().isoformat(timespec="seconds"), "reason": reason,
            "configs": _configs(), "bindings": _bindings()}
    sid = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    (SNAP_DIR / f"{sid}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
    return sid


def _save_cfg(cfg: dict) -> None:
    payload = json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))
    _ok(_get(f"{V2}/saveDSPConfig", {"dspConfig": payload}, timeout=10), "saveDSPConfig")


def _set_binding(kind: str, s: dict, enable: bool, eq_id: int) -> None:
    _ok(_get(f"{V2}/setDSPSource", {"id": s["id"], "sourceType": s["sourceType"],
                                    "enable": int(enable), "eqId": eq_id,
                                    "isDSP": 1 if kind == "dsp" else 0}), "setDSPSource")


def _diff(a, b, p="") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in sorted(set(a) | set(b)) for d in _diff(a.get(k), b.get(k), f"{p}.{k}")]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in _diff(x, y, f"{p}[{i}]")]
    return [] if a == b else [f"{p.lstrip('.')}: {a!r} → {b!r}"]


def _apply_change(cfg: dict, key: str, value) -> None:
    """key: 'enableEQ' | 'audioTunningEQList[5].gain' | 'eqGeqGainBeans[3].gain'.
    A 'both:' prefix writes the same value to the Right twin as well."""
    both = key.startswith("both:")
    keys = [key[5:]] if both else [key]
    if both:
        base, _, rest = keys[0].partition("[")
        keys.append(base + "Right" + ("[" + rest if rest else ""))
    for k in keys:
        base, _, rest = k.partition("[")
        if base not in _EDITABLE:
            raise EversoloError(f"{base} is not editable; editable: {sorted(_EDITABLE)}")
        if not rest:
            if isinstance(cfg.get(base), list):
                raise EversoloError(f"{base} is a list; address it as {base}[index].field")
            cfg[base] = value
            continue
        idx_s, _, field = rest.partition("].")
        lst = cfg.get(base) or []
        try:
            item = lst[int(idx_s)]
        except (ValueError, IndexError) as e:
            raise EversoloError(f"{k}: index out of range ({len(lst)} bands)") from e
        if field not in item or (base.startswith("audio") and field not in _BAND_FIELDS):
            raise EversoloError(f"{k}: field {field} does not exist or is not editable")
        item[field] = value


def _validate(cfg: dict) -> list[str]:
    errs = []
    for sfx in ("", "Right"):
        for i, b in enumerate(cfg.get(f"audioTunningEQList{sfx}") or []):
            if not -15 <= b.get("gain", 0) <= 15:
                errs.append(f"PEQ{sfx}[{i}] gain outside ±15")
            if not 20 <= b.get("fc", 20) <= 20000:
                errs.append(f"PEQ{sfx}[{i}] fc outside 20–20000")
            if not 0.1 <= b.get("q", 1) <= 100:
                errs.append(f"PEQ{sfx}[{i}] q outside 0.1–100")
            if b.get("type") not in _FILTER_TYPES:
                errs.append(f"PEQ{sfx}[{i}] invalid type")
        for b in cfg.get(f"eqGeqGainBeans{sfx}") or []:
            if not -20 <= b.get("gain", 0) <= 20:
                errs.append(f"GEQ{sfx} {b.get('freq')}Hz outside ±20")
        if not 0 <= cfg.get(f"loudness{sfx}", 0) <= 4:
            errs.append(f"loudness{sfx} must be 0–4")
    if not -6 <= cfg.get("balance", 0) <= 6:
        errs.append("balance must be -6–6")
    return errs


@mcp.tool()
def eversolo_dsp_status(config_id: int | None = None) -> dict:
    """DSP / EQ overview (read-only):
    - bindings.dsp: per INPUT, whether DSP is on and which config it uses;
      bindings.eq: per OUTPUT, whether EQ is on.
    - configs: summary of each config (10-band PEQ, 15-band GEQ, loudness Lv0–4,
      HPF/LPF, delay, balance) and max_boost_db (largest audible positive gain).
    - presets: preset EQ curves (for eversolo_dsp_preset).
    Pass config_id to return only that config."""
    b = _bindings()
    cfgs = _configs() if config_id is None else [_config(config_id)]
    live = _live_configs(b)
    presets = _get(f"{V2}/getDSPPresetList", {"isEQ": 1})
    return {
        "bindings": {k: [{"id": s["id"], "name": s["name"], "tag": s["sourceType"],
                          "on": s["enable"], "config": s["eqId"]} for s in v]
                     for k, v in b.items()},
        "live_configs": sorted(live),
        "configs": [_summarize_cfg(c) for c in cfgs],
        "presets": {p["id"]: p["name"] for p in (presets.get("list") or [])}
        if isinstance(presets, dict) else None,
        "filter_types": _FILTER_TYPES,
        "limits": {"peq_gain": "±15 dB", "geq_gain": "±20 dB", "q": "0.1–100",
                   "fc": "20–20000 Hz", "boost_cap_db": MAX_DSP_BOOST},
    }


@mcp.tool()
def eversolo_dsp_plan(config_id: int, changes: dict, note: str = "") -> dict:
    """Plan a change to a DSP config (nothing is written). Returns the diff and a
    plan_id for eversolo_dsp_apply. Examples of changes:
      {"both:audioTunningEQList[5].gain": -2}   PEQ band 6 (1 kHz), both channels, -2 dB
      {"both:audioTunningEQList[0].type": 7, "both:audioTunningEQList[0].fc": 105}  low shelf
      {"both:enableEQ": true}                    turn PEQ on
      {"both:eqGeqGainBeans[2].gain": -1.5}      GEQ 63 Hz
      {"both:enableLoudness": true, "both:loudness": 1}
    Keys without "both:" change only the left channel (or non-channel fields such
    as balance, leftDelay). PEQ band fields: fc, gain, q, type (see filter_types
    in eversolo_dsp_status), bypass.
    If any audible positive gain exceeds EVERSOLO_MAX_DSP_BOOST_DB (default +3 dB)
    the plan is marked needs_force and apply needs force=True — ask the user first."""
    before = _config(config_id)
    after = json.loads(json.dumps(before))
    for k, v in changes.items():
        _apply_change(after, k, v)
    errs = _validate(after)
    if errs:
        raise EversoloError("Outside device range: " + "; ".join(errs))
    diff = _diff(before, after)
    if not diff:
        raise EversoloError("No changes")
    boost, where = _max_boost(after)
    live = config_id in _live_configs(_bindings())
    pid = f"p{next(_PLAN_SEQ)}-{datetime.now().strftime('%H%M%S')}"
    _PLANS[pid] = {"config_id": config_id, "before": before, "after": after, "note": note}
    return {"plan_id": pid, "config": f"{config_id} {before.get('name')}", "diff": diff,
            "live": live, "max_boost_db": boost, "boosts": where,
            "needs_force": boost > MAX_DSP_BOOST,
            "hint": ("This config is in use: the change is audible immediately after apply."
                     if live else
                     "This config is not enabled anywhere: no audible change until "
                     "eversolo_dsp_switch turns it on.")}


@mcp.tool()
def eversolo_dsp_apply(plan_id: str, force: bool = False) -> dict:
    """Apply a plan from eversolo_dsp_plan. Snapshots all DSP settings and switches
    first, then writes and reads back to verify. Refuses if the config changed
    since planning (plan again). Call only after the user has seen the diff and agreed."""
    plan = _PLANS.get(plan_id)
    if not plan:
        raise EversoloError(f"Plan {plan_id} not found (plans are lost when the server restarts)")
    cid = plan["config_id"]
    if _config(cid) != plan["before"]:
        raise EversoloError("The config changed after planning; run eversolo_dsp_plan again")
    boost, where = _max_boost(plan["after"])
    if boost > MAX_DSP_BOOST and not force:
        raise EversoloError(f"Positive gain +{boost} dB exceeds the +{MAX_DSP_BOOST} dB cap: "
                            f"{where}. Use force=True only after the user agrees "
                            "(and has turned the volume down).")
    sid = _snapshot(f"apply {plan_id}")
    _save_cfg(plan["after"])
    left = _diff(plan["after"], _config(cid))
    _PLANS.pop(plan_id, None)
    _audit("dsp_apply", {"plan": plan_id, "config": cid, "snapshot": sid,
                         "diff": _diff(plan["before"], plan["after"]), "force": force})
    return {"ok": not left, "snapshot": sid, "mismatch_after_readback": left,
            "rollback": f"eversolo_dsp_rollback(snapshot='{sid}')"}


@mcp.tool()
def eversolo_dsp_switch(kind: str, target: str, enable: bool, config_id: int | None = None,
                        force: bool = False) -> dict:
    """Turn DSP or EQ on/off:
    kind="dsp": per INPUT (target e.g. XMOS = built-in player / Roon, BT, USB, SPDIF, RCA, EARC).
    kind="eq": per OUTPUT (target e.g. XLRRCAOUT, HDMIOUT, SPDIFOUT, USBOUT).
    target may also be a name or "all". config_id rebinds to another config
    (default: keep the current one). Enabling a config whose audible positive gain
    exceeds the cap needs force=True. Snapshots first."""
    if kind not in ("dsp", "eq"):
        raise EversoloError('kind must be "dsp" or "eq"')
    pool = _bindings()[kind]
    t = target.lower()
    hits = pool if t == "all" else [s for s in pool if s["sourceType"].lower() == t] or \
        [s for s in pool if t in s["name"].lower()]
    if not hits:
        raise EversoloError(f"{target} not found; options: "
                            f"{[(s['sourceType'], s['name']) for s in pool]}")
    if enable:
        for s in hits:
            cfg = _config(config_id or s["eqId"])
            boost, where = _max_boost(cfg)
            if boost > MAX_DSP_BOOST and not force:
                raise EversoloError(f"Config {cfg['id']} has +{boost} dB positive gain: {where}; "
                                    "use force=True after the user agrees.")
    sid = _snapshot(f"switch {kind} {target} {enable}")
    for s in hits:
        _set_binding(kind, s, enable, config_id or s["eqId"])
    after = {s["id"]: s for s in _bindings()[kind]}
    res = [{"name": s["name"], "on": after[s["id"]]["enable"], "config": after[s["id"]]["eqId"]}
           for s in hits]
    _audit("dsp_switch", {"kind": kind, "target": target, "enable": enable,
                          "config_id": config_id, "snapshot": sid})
    return {"ok": all(r["on"] == enable for r in res), "result": res, "snapshot": sid}


@mcp.tool()
def eversolo_dsp_preset(config_id: int, preset: str, channel: str = "both",
                        confirm: bool = False) -> dict:
    """Load a preset EQ curve (Flat, Rock, Bass Booster … see presets in
    eversolo_dsp_status) into a config's GEQ. The device saves it immediately, with
    no preview; some presets boost up to +6 dB (e.g. Bass Booster, 25 Hz +6), so
    confirm=True is required when the config is in use with GEQ on.
    channel: both | L | R. Snapshots first; undo with eversolo_dsp_rollback."""
    plist = _get(f"{V2}/getDSPPresetList", {"isEQ": 1}).get("list") or []
    p = next((x for x in plist if str(x["id"]) == preset or x["name"].lower() == preset.lower()),
             None)
    if not p:
        raise EversoloError(f"Preset {preset} not found; options: {[x['name'] for x in plist]}")
    cfg = _config(config_id)
    sides = {"both": (0, 1), "l": (0,), "r": (1,)}.get(channel.lower())
    if sides is None:
        raise EversoloError("channel must be both | L | R")
    geq_live = config_id in _live_configs(_bindings()) and \
        any(cfg.get("enableGeq" + ("Right" if s else "")) for s in sides)
    if geq_live and not confirm:
        raise EversoloError("This config is in use with GEQ on, so the preset is audible at once "
                            "(possibly +6 dB). Ask the user and lower the volume, then confirm=True.")
    sid = _snapshot(f"preset {p['name']} -> config {config_id}")
    for s in sides:
        _ok(_get(f"{V2}/setDSPPresetEQ", {"id": config_id, "isPeq": 0, "type": p["id"],
                                          "isRight": s}), "setDSPPresetEQ")
    now = _config(config_id)
    _audit("dsp_preset", {"config": config_id, "preset": p["name"], "channel": channel,
                          "snapshot": sid})
    return {"ok": True, "preset": p["name"], "snapshot": sid, "diff": _diff(cfg, now),
            "max_boost_db_if_geq_on": max((x["gain"] for x in now["eqGeqGainBeans"]), default=0),
            "geq_enabled": [now.get("enableGeq"), now.get("enableGeqRight")]}


def _snapshot_files() -> list[Path]:
    if not SNAP_DIR.exists():
        return []
    return sorted(f for f in SNAP_DIR.glob("*.json") if f.stem[:8].isdigit())


@mcp.tool()
def eversolo_dsp_rollback(snapshot: str = "latest") -> dict:
    """Restore DSP configs and all DSP/EQ switches to a snapshot (default: the most
    recent one, i.e. the state before the last change). List them with
    eversolo_dsp_snapshots. The current state is snapshotted first."""
    files = _snapshot_files()
    if not files:
        raise EversoloError("No snapshots")
    f = files[-1] if snapshot == "latest" else SNAP_DIR / f"{snapshot}.json"
    if not f.exists():
        raise EversoloError(f"Snapshot {snapshot} not found")
    data = json.loads(f.read_text())
    cur_ids = {c["id"] for c in _configs()}
    missing = [c["id"] for c in data["configs"] if c["id"] not in cur_ids]
    pre = _snapshot(f"before rollback to {f.stem}")
    restored = []
    for c in data["configs"]:
        if c["id"] in cur_ids:
            _save_cfg(c)
            restored.append(c["id"])
    cur_b = _bindings()
    for kind in ("dsp", "eq"):
        now = {s["id"]: s for s in cur_b[kind]}
        for s in data["bindings"][kind]:
            n = now.get(s["id"])
            if n and (n["enable"] != s["enable"] or n["eqId"] != s["eqId"]):
                _set_binding(kind, s, s["enable"], s["eqId"])
    after_cfg = {c["id"]: c for c in _configs()}
    mism = [d for c in data["configs"] if c["id"] in after_cfg
            for d in _diff(c, after_cfg[c["id"]])]
    after_b = _bindings()
    mism += [f"{k} {s['name']}" for k in ("dsp", "eq") for s in data["bindings"][k]
             for n in after_b[k] if n["id"] == s["id"]
             and (n["enable"], n["eqId"]) != (s["enable"], s["eqId"])]
    _audit("dsp_rollback", {"to": f.stem, "pre_snapshot": pre, "mismatch": mism})
    return {"ok": not mism, "restored_to": f.stem, "reason_of_snapshot": data.get("reason"),
            "configs_restored": restored, "configs_missing_now": missing,
            "mismatch": mism, "undo_this": f"eversolo_dsp_rollback(snapshot='{pre}')"}


@mcp.tool()
def eversolo_dsp_snapshots(limit: int = 15) -> dict:
    """List DSP snapshots, newest first, with the reason each was taken."""
    out = []
    for f in reversed(_snapshot_files()):
        if len(out) >= limit:
            break
        try:
            out.append({"snapshot": f.stem, "reason": json.loads(f.read_text()).get("reason")})
        except ValueError:
            pass
    return {"snapshots": out}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
