"""Demo bez hardwaru: spustí všechny falešná zařízení z tools/ a k nim LAN Commander; po konci je zase ukončí.

    python tools/demo.py [další volby lc]

Funguje na Windows i Linuxu (na Windows to dělá run.bat --demo, na Linuxu lc.sh --demo).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
MOCKS = ["mock_shelly", "mock_tasmota", "mock_mikrotik", "mock_http_devices", "mock_snmp"]

HOSTS = (
    [f"127.0.0.1:{p}" for p in (8101, 8102, 8103, 8104, 8105, 8106, 8301, 8302, 8303, 8304)]
    + ["http://127.0.0.1:8201", "api://127.0.0.1:8731", "api://127.0.0.1:8732", "http://127.0.0.1:8202"]
    + [f"127.0.0.1:{p}" for p in (8401, 8402, 8411, 8412, 8421, 8441, 8442)]
    + ["http://127.0.0.1:8431"]
    + [f"snmp:127.0.0.1:{p}" for p in (1161, 1162)] + ["printer:127.0.0.1:1163"]
)

LATEST = {"LC_TASMOTA_LATEST": "14.3.0", "LC_WLED_LATEST": "0.15.0", "LC_ESPHOME_LATEST": "2024.12.0",
          "LC_OPENWRT_LATEST": "24.10.0"}


def main() -> int:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    procs = [subprocess.Popen([sys.executable, str(TOOLS / f"{m}.py")], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=flags) for m in MOCKS]
    try:
        time.sleep(1)
        cfg = Path(tempfile.gettempdir()) / "lc-demo.json"
        cfg.unlink(missing_ok=True)
        args = [sys.executable, "-m", "lancommander", "--no-mdns", "--no-mndp", "--config", str(cfg)]
        for h in HOSTS:
            args += ["--host", h]
        return subprocess.call(args + sys.argv[1:], env={**os.environ, **LATEST})
    except KeyboardInterrupt:
        return 130
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    sys.exit(main())
