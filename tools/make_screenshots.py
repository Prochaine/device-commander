"""Snímky obrazovky do README (docs/*.svg) z falešných zařízení (mocků).

Spuštění:  .venv/bin/python tools/make_screenshots.py

Nic nehledá v síti a nepoužívá uloženou konfiguraci ani hesla - jen mocky na 127.0.0.1 a dočasnou
konfiguraci. Adresy 127.0.0.1:port se na snímcích nahradí vymyšlenými IP adresami (stejná délka textu,
aby se nerozhodilo zarovnání).
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "docs"
SIZE = (128, 34)
MOCKS = ["mock_shelly", "mock_tasmota", "mock_mikrotik", "mock_http_devices", "mock_snmp"]
os.environ.update(LC_TASMOTA_LATEST="14.3.0", LC_WLED_LATEST="0.15.0", LC_ESPHOME_LATEST="2024.12.0",
                  LC_OPENWRT_LATEST="24.10.0")

# port mocku -> vymyšlená adresa na snímku
FAKE = {
    8101: "192.168.1.31", 8102: "192.168.1.32", 8103: "192.168.1.33", 8104: "192.168.1.34",
    8105: "192.168.1.35", 8106: "192.168.1.36", 8301: "192.168.1.41", 8302: "192.168.1.42",
    8303: "192.168.1.43", 8304: "192.168.1.44", 8201: "192.168.88.1", 8731: "192.168.10.1",
    8732: "192.168.88.2", 8202: "172.16.0.1", 8401: "192.168.1.51", 8402: "192.168.1.52",
    8411: "192.168.1.61", 8412: "192.168.1.62", 8421: "192.168.1.1", 8431: "192.168.1.2",
    8441: "192.168.1.64", 8442: "192.168.1.65", 1161: "192.168.1.3", 1162: "192.168.1.4", 1163: "192.168.1.70",
}
HOSTS = ([f"127.0.0.1:{p}" for p in (8101, 8102, 8103, 8104, 8105, 8106, 8301, 8302, 8303, 8304)]
         + ["http://127.0.0.1:8201", "api://127.0.0.1:8731", "api://127.0.0.1:8732", "http://127.0.0.1:8202"]
         + [f"127.0.0.1:{p}" for p in (8401, 8402, 8411, 8412, 8421, 8441, 8442)]
         + ["http://127.0.0.1:8431"] + [f"snmp:127.0.0.1:{p}" for p in (1161, 1162, 1163)])
ADDR = re.compile(r"(?:[a-z-]+://)?127\.0\.0\.1:(\d+)")


def anonymize(svg: str) -> str:
    def repl(m: re.Match) -> str:
        fake = FAKE.get(int(m[1]), "192.168.1.250")
        return fake + "&#160;" * max(0, len(m[0]) - len(fake))
    return ADDR.sub(repl, svg)


async def shoot() -> None:
    from textual.widgets import DataTable

    from lancommander.app import DeviceManager
    from lancommander.config import Config
    from lancommander.widgets import CameraScreen, ClientsScreen

    cfg_path = Path(tempfile.mkdtemp()) / "lc-screens.json"
    cfg = Config.load(cfg_path)
    cfg.defaults = {k: {"user": "admin", "password": "tajne"}
                    for k in ("shelly", "tasmota", "wled", "esphome", "openwrt", "unifi", "hikvision")}
    # MikroTik: hAP a CHR jsou v mocku bez hesla, RB4011 a CRS326 s heslem
    cfg.credentials = {h: {"user": "admin", "password": "tajne"} for h in ("api://127.0.0.1:8731", "api://127.0.0.1:8732")}
    cfg.save()
    app = DeviceManager(Config.load(cfg_path), extra_hosts=HOSTS, use_mdns=False, use_mndp=False)
    OUT.mkdir(exist_ok=True)

    async def wait(pilot, cond, n: int = 100) -> None:  # noqa: ANN001
        for _ in range(n):
            await pilot.pause(0.1)
            if cond():
                return

    def save(name: str) -> None:
        svg = anonymize(app.export_screenshot(title="LAN Commander"))
        (OUT / f"{name}.svg").write_text(svg)
        print(f"docs/{name}.svg  ({len(svg) // 1024} KiB)")

    async with app.run_test(size=SIZE) as pilot:
        await wait(pilot, lambda: all(d.kind for d in app.devices.values()), 150)
        await wait(pilot, lambda: all(d.ok for d in app.devices.values()), 150)
        await pilot.pause(12)  # druhá obnova -> rychlosti rozhraní a příkon
        dt = app.query_one("#devices", DataTable)
        bad = [d.host for d in app.devices.values() if not d.ok]
        if bad:
            print("nepřipojená zařízení:", bad)

        async def select(port: int) -> None:
            dev = next(d for d in app.devices.values() if d.host.endswith(f":{port}"))
            dt.move_cursor(row=[d.host for d in app.sorted_devices()].index(dev.host))
            dt.focus()
            await pilot.pause(0.5)

        await select(8101)
        save("prehled")
        await select(8201)
        save("mikrotik")
        await pilot.press("f4")
        await pilot.pause(0.5)
        await pilot.press("space", "down", "down", "space")
        await pilot.pause(0.3)
        save("filtr")
        await pilot.press("escape")
        await select(8431)
        await pilot.press("k")
        await wait(pilot, lambda: isinstance(app.screen, ClientsScreen) and app.screen.updated)
        await pilot.pause(0.5)
        save("klienti")
        await pilot.press("escape")
        await select(8441)
        await pilot.press("i")
        await wait(pilot, lambda: isinstance(app.screen, CameraScreen) and app.screen.last is not None)
        await pilot.pause(1.5)
        save("kamera")
        await pilot.press("escape")


def main() -> None:
    procs = [subprocess.Popen([sys.executable, str(ROOT / "tools" / f"{m}.py")], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) for m in MOCKS]
    try:
        time.sleep(2)
        asyncio.run(shoot())
    finally:
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    main()
