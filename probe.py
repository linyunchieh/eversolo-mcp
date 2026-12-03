"""Read-only probe of the Eversolo API. Changes nothing on the device.

Run:  EVERSOLO_HOST=<device-ip> uv run python probe.py
Writes probe.json (git-ignored: it contains your device's MAC and state).
"""
import json
from pathlib import Path

import server

PATHS = [
    "/ZidooControlCenter/getModel",
    "/ZidooMusicControl/v2/getState",
    "/ZidooMusicControl/v2/getInputAndOutputList",
    "/ZidooMusicControl/v2/getPowerOption",
    "/ZidooMusicControl/v2/getDSPConfigList?offset=0&count=50",
    "/ZidooMusicControl/v2/getDSPSourceInList?isDSP=1",
    "/ZidooMusicControl/v2/getDSPSourceInList?isDSP=0",
    "/SystemSettings/displaySettings/getScreenBrightness",
    "/SystemSettings/displaySettings/getKnobBrightness",
    "/SystemSettings/displaySettings/getVUModeList",
    "/SystemSettings/displaySettings/getSpPlayModeList",
    "/SystemSettings/getSystemSettings",
]

out = {}
for p in PATHS:
    try:
        out[p] = server._get(p)
        print("OK  ", p)
    except Exception as e:  # noqa: BLE001
        out[p] = {"error": str(e)}
        print("FAIL", p, e)

out["_summary"] = server.eversolo_status()
dest = Path(__file__).with_name("probe.json")
dest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print("\nWrote", dest)
