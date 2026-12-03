# eversolo-mcp

An unofficial [Model Context Protocol](https://modelcontextprotocol.io) server that lets an AI agent
read and control an **Eversolo network streamer** over your LAN: status, playback, volume,
inputs/outputs, display, power (Wake-on-LAN) and **DSP / EQ**, with guard rails for headphone setups.

It talks to the device's own HTTP API on port 9529, the same API the official Eversolo Control app
uses. No cloud, no account, no API key.

> Not affiliated with or endorsed by Eversolo / Zidoo. Use at your own risk.

**Tested on:** DMP-A6 (Gen 2), firmware v1.6.15. Other Eversolo models running the same Zidoo-based
software (DMP-A8, DMP-A10, A6 Master …) will probably work, but haven't been verified.

## Tools

| Tool | What it does |
|---|---|
| `eversolo_status` | Now playing, sample rate, volume (dB), mute, input/output, screen, model and firmware |
| `eversolo_get` | Read-only query of any `get*` endpoint |
| `eversolo_transport` | play/pause, next, previous |
| `eversolo_seek` | Seek within the current track |
| `eversolo_volume` | set / up / down / mute / unmute (0–200, 0.5 dB per step) |
| `eversolo_set_input` / `eversolo_set_output` | Switch input (internal, BT, USB, optical, coax, ARC) or output (XLR, RCA, HDMI …) |
| `eversolo_display` | Screen on/off, brightness, knob light, VU meter / spectrum styles |
| `eversolo_power` | wake (WOL), off, reboot |
| `eversolo_dsp_status` | DSP/EQ overview: 10-band PEQ, 15-band GEQ, loudness, HPF/LPF, delay, balance, what is enabled |
| `eversolo_dsp_plan` → `eversolo_dsp_apply` | Plan a change, review the diff, then apply (snapshot first, read back to verify) |
| `eversolo_dsp_switch` | Turn DSP on/off per input, or EQ per output |
| `eversolo_dsp_preset` | Load a preset EQ curve (Flat, Rock, Jazz, Bass Booster …) |
| `eversolo_dsp_rollback` / `eversolo_dsp_snapshots` | Restore any earlier DSP state |

### Safety

- **Volume:** one call can raise the volume by at most `EVERSOLO_MAX_VOLUME_STEP` steps (default 5 = 2.5 dB) unless `force=True`.
- **EQ boosts:** any audible positive gain above `EVERSOLO_MAX_DSP_BOOST_DB` (default +3 dB) needs `force=True`.
- **Power off / reboot** need `confirm=True`.
- `eversolo_get` only allows `get*` endpoints, so it can't change anything.
- Every DSP write is snapshotted first and can be rolled back.
- Every action is appended to `audit.log`.
- **Not exposed:** room correction (DRC), FIR file import, deleting configs, uninstalling apps, clearing data.

Tool descriptions tell the agent to ask the user before using `force` / `confirm`.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11+.

```sh
git clone https://github.com/linyunchieh/eversolo-mcp.git
cd eversolo-mcp
uv sync
```

Find your device's IP address (router DHCP list, or the device's network settings). A DHCP reservation
is recommended so the address doesn't change.

### Claude Code

```sh
claude mcp add eversolo -s user -e EVERSOLO_HOST=<device-ip> \
  -- uv --directory /path/to/eversolo-mcp run server.py
```

### Claude Desktop, Cursor and other MCP clients

```json
{
  "mcpServers": {
    "eversolo": {
      "command": "uv",
      "args": ["--directory", "/path/to/eversolo-mcp", "run", "server.py"],
      "env": { "EVERSOLO_HOST": "<device-ip>" }
    }
  }
}
```

### Configuration

| Variable | Default | |
|---|---|---|
| `EVERSOLO_HOST` | *(required)* | Device IP address |
| `EVERSOLO_PORT` | `9529` | |
| `EVERSOLO_MAC` | learned automatically | Ethernet MAC for Wake-on-LAN. Learned the first time `eversolo_status` sees the device online. |
| `EVERSOLO_BROADCAST` | `255.255.255.255` | WOL broadcast address (e.g. `192.168.1.255`) |
| `EVERSOLO_MAX_VOLUME_STEP` | `5` | Max volume increase per call, in 0.5 dB steps |
| `EVERSOLO_MAX_DSP_BOOST_DB` | `3.0` | Max audible EQ boost without `force` |
| `EVERSOLO_STATE_DIR` | the repo folder | Where `audit.log`, `dsp_snapshots/` and the MAC cache are kept (all git-ignored) |

Wake-on-LAN only works over Ethernet, and only if the device's standby mode keeps the network up.

## Example prompts

- "What's playing on the Eversolo?"
- "Turn the Eversolo on and set the volume to -25 dB."
- "Switch the output to XLR."
- "Cut 5.7 kHz by 4 dB with Q 4.4 and turn the EQ on for the XLR output."
- "Undo the last EQ change."

## API notes

Verified on DMP-A6 firmware v1.6.15:

- Volume is `volumeData.currenttVolume` (sic) in `getState`, 0–200. It reads 0 while muted.
- The current track (including Roon/RAAT playback) is in `everSoloPlayInfo.everSoloPlayAudioInfo`.
  `playingMusic` can hold a stale item.
- `sendkey` returns `{"status":200}` even for unknown keys, so don't use it to check success.
- DSP: `saveDSPConfig?dspConfig=<URL-encoded JSON of one config from getDSPConfigList>`.
  There are two independent sets of switches: DSP per input (`isDSP=1`) and EQ per output (`isDSP=0`).
  Each points at a config id.
- `setDSPPresetEQ` writes the preset into the GEQ bands and saves it immediately.
- To check whether the device is on, query `getModel`. Ping isn't reliable, because the NIC still
  answers in WOL standby.

## Credits

Endpoint discovery started from the Home Assistant integration
[hchris1/Eversolo](https://github.com/hchris1/Eversolo).

## License

MIT
