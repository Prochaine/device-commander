"""WLED (LED pásky na ESP8266 / ESP32): JSON API /json/info, /json/state, /json/cfg. Bez přihlašování."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import KIND_LABEL, LBL, fmt_uptime, onoff
from .base import Device, DeviceError, Driver, MenuItem, cached_latest, github_latest, vtuple
from .shelly import Component

REPO, LATEST_ENV = "wled/WLED", "LC_WLED_LATEST"


class WledError(DeviceError):
    pass


@dataclass
class WledDevice(Device):
    kind: ClassVar[str] = "wled"
    name: str = ""
    version: str = ""
    arch: str = ""
    product: str = ""
    leds: int = 0
    current_ma: Optional[int] = None  # odhad odběru (mA)
    max_ma: Optional[int] = None
    on: Optional[bool] = None
    bri: Optional[int] = None  # 0-255
    preset: int = -1
    uptime: Optional[int] = None
    rssi: Optional[int] = None
    ip: str = ""
    new_fw: str = ""
    components: list[Component] = field(default_factory=list)
    raw_info: dict = field(default_factory=dict)
    raw_state: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.name or self.id or self.host

    @property
    def model_name(self) -> str:
        return f"WLED {self.arch}".strip() if self.arch else "WLED"

    @property
    def fw_version(self) -> str:
        return self.version

    @property
    def fw_available(self) -> str:
        return self.new_fw


def parse(dev: WledDevice, info: dict, state: dict) -> None:
    dev.raw_info, dev.raw_state = info, state
    dev.name = str(info.get("name") or "")
    dev.version = str(info.get("ver") or "")
    dev.arch = str(info.get("arch") or "")
    dev.product = str(info.get("product") or "")
    mac = str(info.get("mac") or "")
    if mac:
        dev.mac = ":".join(mac[i:i + 2] for i in range(0, len(mac), 2)).upper()
        dev.id = "wled-" + mac.lower()
    leds = info.get("leds") or {}
    dev.leds = int(leds.get("count") or 0)
    dev.current_ma = leds.get("pwr")
    dev.max_ma = leds.get("maxpwr")
    dev.uptime = info.get("uptime")
    dev.rssi = (info.get("wifi") or {}).get("rssi")
    dev.ip = str(info.get("ip") or "")
    dev.on = state.get("on")
    dev.bri = state.get("bri")
    dev.preset = state.get("ps", -1)
    comps = []
    for seg in state.get("seg") or []:
        if not isinstance(seg, dict) or seg.get("stop", 1) == 0:
            continue
        i = int(seg.get("id", len(comps)))
        c = Component("segment", i, f"seg/{i}", name=str(seg.get("n") or ""))
        c.on = seg.get("on")
        bri = seg.get("bri")
        c.state = f"{round((bri or 0) * 100 / 255)} %" if bri is not None else ""
        c.state += f"  LED {seg.get('start', 0)}–{seg.get('stop', 0) - 1}"
        comps.append(c)
    dev.components = comps


class WledDriver(Driver):
    kind = "wled"
    label = "WLED"
    device_cls = WledDevice
    detail_title = "Segmenty"
    columns = [("Typ", "kind"), ("#", "idx"), ("Stav", "state"), ("Název", "name")]
    refresh_interval = 5.0
    cmd_help = '{"on":"t"}, {"bri":128}, {"ps":1} (= POST /json/state), /json/info'
    update_note = ""
    help = """\
[b #ffff55]WLED[/] (JSON API, bez hesla)
  [b]Mezerník[/], [b]+[/] / [b]-[/]  v seznamu: celý pásek zap/vyp, v detailu: vybraný segment
  [b]F2[/]             jméno zařízení, v detailu jméno segmentu
  [b]F5[/]             nejnovější verzi zjistí z GitHubu; firmware se nahrává ve webovém rozhraní
                 (Config → Security & Updates), protože build závisí na desce
  [b]:[/]              JSON pro /json/state: [i]{"on":"t"}[/], [i]{"bri":128}[/], [i]{"ps":1}[/]; nebo [i]/json/info[/]
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._timeout = 4.0
        self._http = httpx.AsyncClient(timeout=self._timeout, headers={"User-Agent": "lc"},
                                       limits=httpx.Limits(max_connections=64, max_keepalive_connections=16))

    async def aclose(self) -> None:
        await self._http.aclose()

    def _url(self, host: str, path: str) -> str:
        return f"http://{host.removeprefix('http://').rstrip('/')}{path}"

    async def get(self, dev: WledDevice, path: str, timeout: Optional[float] = None) -> Any:
        r = await self._http.get(self._url(dev.host, path), timeout=timeout or self._timeout)
        if r.status_code >= 400:
            raise WledError(f"HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise WledError("neočekávaná odpověď (není WLED?)") from None

    async def post(self, dev: WledDevice, path: str, body: dict) -> Any:
        r = await self._http.post(self._url(dev.host, path), json=body)
        if r.status_code >= 400:
            raise WledError(f"HTTP {r.status_code}: {r.text.strip()[:200]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    async def probe(self, host: str, timeout: Optional[float] = None) -> WledDevice:
        dev = WledDevice(host=host.removeprefix("http://").rstrip("/"))
        try:
            info = await self.get(dev, "/json/info", timeout)
        except httpx.HTTPError as e:
            raise WledError(str(e) or type(e).__name__) from None
        if not isinstance(info, dict) or info.get("brand") != "WLED" and "leds" not in info:
            raise WledError("není WLED")
        parse(dev, info, {})
        return dev

    async def refresh(self, dev: WledDevice) -> None:
        try:
            data = await self.get(dev, "/json/si")  # state + info v jednom dotazu (WLED 0.11+)
            if not isinstance(data, dict) or "info" not in data:
                raise WledError("neočekávaná odpověď (není WLED?)")
            parse(dev, data["info"], data.get("state") or {})
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
            latest = cached_latest(REPO, LATEST_ENV)
            dev.new_fw = latest if latest and vtuple(latest) > vtuple(dev.version) else ""
        except (httpx.HTTPError, ValueError, WledError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: WledDevice) -> Text:
        t = onoff(dev.on)
        if dev.on and dev.bri is not None:
            t.append(f" {round(dev.bri * 100 / 255)} %")
        return t

    def load(self, dev: WledDevice) -> Text:
        if dev.current_ma is None:
            return Text("")
        return Text(f"{dev.current_ma} mA", style="bold #ffffff" if dev.current_ma > 100 else "", justify="right")

    def info(self, dev: WledDevice) -> Text:
        t = Text()
        t.append("Model:   ", LBL)
        t.append(f"{dev.model_name}  ({dev.leds} LED)\n")
        t.append("MAC:     ", LBL)
        t.append(f"{dev.mac or '?'}\n")
        t.append("Adresa:  ", LBL)
        t.append(f"http://{dev.host}\n")
        t.append("FW:      ", LBL)
        t.append(f"{dev.version or '?'}\n")
        if dev.new_fw:
            t.append("Nový FW: ", LBL)
            t.append(f"{dev.new_fw}  (nahrát ve webovém rozhraní)\n", style="bold #ffff55")
        if dev.ok:
            t.append("Stav:    ", LBL)
            t.append(f"běží {fmt_uptime(dev.uptime)}")
            if dev.current_ma is not None:
                t.append(f" · {dev.current_ma} mA" + (f" z {dev.max_ma}" if dev.max_ma else ""))
            if dev.preset >= 0:
                t.append(f" · preset {dev.preset}")
            t.append("\nSíť:     ", LBL)
            t.append("WiFi" + (f" {dev.rssi} dBm" if dev.rssi is not None else ""))
        return t

    def rows(self, dev: WledDevice) -> list[tuple[str, tuple]]:
        return [(c.key, (Text(KIND_LABEL["segment"]), Text(str(c.idx)), onoff(c.on).append(" " + c.state),
                         Text(c.name))) for c in dev.components]

    def item(self, dev: WledDevice, key: str) -> Optional[Component]:
        return next((c for c in dev.components if c.key == key), None)

    def raw_data(self, dev: WledDevice, comp: Optional[Component]) -> tuple[str, Any]:
        if comp is None:
            return f"{dev.title} ({dev.host})", {"info": dev.raw_info, "state": dev.raw_state}
        segs = [s for s in dev.raw_state.get("seg", []) if s.get("id") == comp.idx]
        return f"{dev.title} - segment {comp.idx}", segs[0] if segs else {}

    def menu_control(self, dev: WledDevice, comp: Optional[Component], tgt: str) -> list[MenuItem]:
        return [("Přepnout" + tgt, "Mezerník", "toggle", True), ("Zapnout" + tgt, "+", "set_on(True)", True),
                ("Vypnout" + tgt, "-", "set_on(False)", True)]

    # ------------------------------------------------------------------ akce
    async def switch_item(self, dev: WledDevice, comp: Component, on: Optional[bool]) -> None:
        val: Any = "t" if on is None else on
        await self.app.run_on([dev], f"Segment {comp.idx}", lambda d: self.post(
            d, "/json/state", {"seg": [{"id": comp.idx, "on": val}]}), delay=0.2)

    async def switch_devices(self, devs: list[WledDevice], on: Optional[bool]) -> None:
        val: Any = "t" if on is None else on
        label = "Přepnout" if on is None else ("Zapnout" if on else "Vypnout")
        await self.app.run_on(devs, label, lambda d: self.post(d, "/json/state", {"on": val}), delay=0.2)

    async def reboot(self, dev: WledDevice) -> None:
        try:
            await self.post(dev, "/json/state", {"rb": True})
        except httpx.HTTPError:
            pass  # zařízení se restartuje hned

    async def check_updates(self, dev: WledDevice) -> None:
        latest = await github_latest(self._http, REPO, LATEST_ENV)
        dev.new_fw = latest if vtuple(latest) > vtuple(dev.version) else ""

    def update_status(self, dev: WledDevice) -> str:
        return f"aktuální ({dev.version})"

    can_update = False

    def update_hint(self, dev: WledDevice) -> str:
        return (f"{dev.title}: WLED {dev.new_fw} nahrajte ve webovém rozhraní http://{dev.host}/update "
                f"(build pro {dev.arch or 'vaši desku'})")

    def rename_prompt(self, dev: WledDevice) -> tuple[str, str, str]:
        return "Přejmenovat zařízení", f"Jméno ({dev.host}):", dev.name

    async def rename_device(self, dev: WledDevice, name: str) -> None:
        await self.post(dev, "/json/cfg", {"id": {"name": name or "WLED"}})

    def rename_item_prompt(self, dev: WledDevice, comp: Component) -> Optional[tuple[str, str, str]]:
        return "Přejmenovat segment", f"Segment {comp.idx}:", comp.name

    async def rename_item(self, dev: WledDevice, comp: Component, name: str) -> None:
        await self.post(dev, "/json/state", {"seg": [{"id": comp.idx, "n": name}]})

    async def network(self, dev: WledDevice, item: Any) -> None:
        self.app.set_status(f"WLED: síť se nastavuje ve webovém rozhraní http://{dev.host}/settings/wifi")


    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: WledDevice) -> list[tuple[int, str, str]]:
        out = [(1, "WLED nemá přihlášení - ovládat ho může kdokoli v síti",
                "dát do oddělené IoT sítě / VLAN; nastavení chránit PINem (Config → Security)")]
        try:
            cfg = await self.get(dev, "/json/cfg")
        except (httpx.HTTPError, WledError):
            return out
        ota = (cfg or {}).get("ota") or {}
        if ota and not ota.get("lock"):
            out.append((2, "aktualizace firmwaru není zamčená - kdokoli v síti může nahrát cizí firmware",
                        "Config → Security & Updates: zapnout OTA lock (s heslem)"))
        return out

    async def raw(self, dev: WledDevice, command: str) -> Any:
        command = command.strip()
        if command.startswith("/"):
            return await self.get(dev, command)
        try:
            body = json.loads(command)
        except json.JSONDecodeError as e:
            raise WledError(f"neplatný JSON: {e}") from None
        return await self.post(dev, "/json/state", body)
