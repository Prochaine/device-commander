"""ESPHome: ovládání přes komponentu web_server (REST + stream událostí /events).

Zařízení musí mít v YAML `web_server:` (verze 2 nebo 3); případné `auth:` = uživatel a heslo (klávesa p).
Nativní API (port 6053) se nepoužívá - vyžaduje šifrovací klíč z YAML a další knihovny.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import KIND_LABEL, LBL, onoff, power_text
from .base import AuthRequired, Credentials, Device, DeviceError, Driver, MenuItem, cached_latest, github_latest, vtuple
from .shelly import Component, cover_toggle_action

REPO, LATEST_ENV = "esphome/esphome", "LC_ESPHOME_LATEST"

# doména ESPHome -> druh položky v detailu
DOMAIN_KIND = {"switch": "switch", "light": "light", "fan": "fan", "cover": "cover", "sensor": "sensor",
               "binary_sensor": "binary", "text_sensor": "text", "button": "button", "number": "number",
               "select": "select", "lock": "lock", "climate": "climate"}
TOGGLE = {"switch", "light", "fan"}  # domény s turn_on / turn_off / toggle


class EsphomeError(DeviceError):
    pass


@dataclass
class EsphomeDevice(Device):
    kind: ClassVar[str] = "esphome"
    name: str = ""
    comment: str = ""
    version: str = ""  # z text_sensor platform: version (když ho YAML má)
    new_fw: str = ""
    components: list[Component] = field(default_factory=list)
    raw: dict = field(default_factory=dict)  # id -> poslední data události

    @property
    def title(self) -> str:
        return self.name or self.host

    @property
    def model_name(self) -> str:
        return "ESPHome"

    @property
    def fw_version(self) -> str:
        return self.version

    @property
    def fw_available(self) -> str:
        return self.new_fw

    def comps(self, domains: set[str]) -> list[Component]:
        return [c for c in self.components if c.path.split("/")[0] in domains]


def _object(eid: str) -> tuple[str, str]:
    """'binary_sensor-door' -> ('binary_sensor', 'door')."""
    dom, _, obj = eid.partition("-")
    return dom, obj


def parse(dev: EsphomeDevice, ping: dict, states: dict[str, dict]) -> None:
    if ping:
        dev.name = str(ping.get("title") or dev.name)
        dev.comment = str(ping.get("comment") or "")
    dev.raw = {"ping": ping, **states}
    comps: list[Component] = []
    temps: list[float] = []
    version = ""
    for eid, d in states.items():
        dom, obj = _object(eid)
        kind = DOMAIN_KIND.get(dom, dom)
        c = Component(kind, 0, eid, name=str(d.get("name") or obj.replace("_", " ")), path=f"{dom}/{obj}")
        st = d.get("state")
        if dom in TOGGLE or dom == "binary_sensor":
            c.on = st == "ON" if isinstance(st, str) else bool(d.get("value"))
            if dom == "light" and d.get("brightness") is not None and c.on:
                c.state = f"{round(d['brightness'] * 100 / 255)} %"
        elif dom == "cover":
            pos = d.get("position", d.get("value"))
            op = str(d.get("current_operation") or "IDLE").lower()
            c.state = {"opening": "opening", "closing": "closing"}.get(op, str(st or "").lower() or "stop")
            if isinstance(pos, (int, float)):
                c.state += f" {round(pos * 100)} %"
        elif dom != "button":
            c.state = str(st if st is not None else d.get("value", ""))
        if dom == "sensor" and isinstance(d.get("value"), (int, float)):
            unit = str(st or "").rsplit(" ", 1)[-1] if isinstance(st, str) and " " in st else ""
            if unit == "W":
                c.power = float(d["value"])
                c.kind = "pm"
            elif unit in ("°C", "°F"):
                temps.append(float(d["value"]))
                c.kind = "temperature"
            elif unit == "%" and "humid" in eid:
                c.kind = "humidity"
        if dom == "text_sensor" and "version" in eid and c.state:
            version = c.state.split(" ")[0]
        comps.append(c)
    order = ["switch", "light", "fan", "cover", "lock", "climate", "pm", "temperature", "humidity", "sensor",
             "binary", "number", "select", "text", "button"]
    comps.sort(key=lambda c: (order.index(c.kind) if c.kind in order else 99, c.name.lower()))
    for i, c in enumerate(comps):
        c.idx = i
    dev.components = comps
    dev.temperature = max(temps) if temps else None
    dev.version = version


class EsphomeDriver(Driver):
    kind = "esphome"
    label = "ESPHome"
    device_cls = EsphomeDevice
    detail_title = "Entity"
    columns = [("Typ", "kind"), ("Název", "name"), ("Stav", "state"), ("W", "power")]
    refresh_interval = 5.0
    can_update = False
    can_rename = False
    cmd_help = "POST /switch/relay/toggle, GET /sensor/temperature"
    help = """\
[b #ffff55]ESPHome[/] (komponenta [i]web_server[/] v YAML; s [i]auth:[/] zadejte údaje klávesou p)
  [b]Mezerník[/], [b]+[/] / [b]-[/]  přepnout switch / light / fan (v seznamu: všechny), v detailu tlačítko = stisk
  [b]o[/] / [b]c[/] / [b]s[/]      cover otevřít / zavřít / stop
  [b]r[/]              restart - jen když YAML obsahuje [i]button: platform: restart[/]
  [b]F5[/]             verzi zjistí z [i]text_sensor: platform: version[/]; firmware se kompiluje v ESPHome
  [b]:[/]              [i]POST /switch/relay/toggle[/], [i]GET /sensor/teplota[/]
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._timeout = 4.0
        self._http = httpx.AsyncClient(timeout=self._timeout, headers={"User-Agent": "lc"},
                                       limits=httpx.Limits(max_connections=64, max_keepalive_connections=0))

    async def aclose(self) -> None:
        await self._http.aclose()

    def _auth(self, dev: Device, cred: Optional[Credentials] = None) -> Optional[httpx.Auth]:
        cred = cred or self.credentials(dev)
        # web_server přijme Basic i tam, kde sám vyzývá k Digest (ESPAsyncWebServer i ESP-IDF varianta)
        return httpx.BasicAuth(cred.user, cred.password) if cred.password else None

    def _url(self, host: str, path: str) -> str:
        return f"http://{host.removeprefix('http://').rstrip('/')}{path}"

    async def events(self, dev: Device, duration: float = 3.0, cred: Optional[Credentials] = None
                     ) -> tuple[dict, dict[str, dict]]:
        """Přečte úvodní dávku událostí: ping (jméno zařízení) a stavy všech entit."""
        ping: dict = {}
        states: dict[str, dict] = {}
        end = time.monotonic() + duration
        async with self._http.stream("GET", self._url(dev.host, "/events"), auth=self._auth(dev, cred),
                                     headers={"Accept": "text/event-stream"}) as r:
            if r.status_code == 401:
                # jen odpověď s výzvou k přihlášení (ne JSON chyba jiného API, např. UniFi)
                if not r.headers.get("www-authenticate"):
                    raise EsphomeError("HTTP 401 bez výzvy k přihlášení: není ESPHome web_server")
                raise AuthRequired("vyžaduje přihlášení (web_server auth)")
            if r.status_code != 200 or "event-stream" not in r.headers.get("content-type", ""):
                raise EsphomeError(f"HTTP {r.status_code}: není ESPHome web_server")
            event = ""
            lines = r.aiter_lines()
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    break
                # po první dávce stavů stačí krátká pauza - server pak už jen čeká
                wait = min(left, 0.5 if states else left)
                try:
                    line = await asyncio.wait_for(lines.__anext__(), wait)
                except (asyncio.TimeoutError, StopAsyncIteration):
                    break
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event in ("ping", "state"):
                    try:
                        data = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if event == "ping" and isinstance(data, dict):
                        ping = data
                    elif isinstance(data, dict) and data.get("id"):
                        states[str(data["id"])] = data
        return ping, states

    async def request(self, dev: Device, method: str, path: str) -> Any:
        r = await self._http.request(method, self._url(dev.host, path), auth=self._auth(dev))
        if r.status_code == 401:
            raise AuthRequired("vyžaduje přihlášení (web_server auth)")
        if r.status_code >= 400:
            raise EsphomeError(f"HTTP {r.status_code}: {r.text.strip()[:200]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    async def probe(self, host: str, timeout: Optional[float] = None) -> EsphomeDevice:
        dev = EsphomeDevice(host=host.removeprefix("http://").rstrip("/"))
        try:
            ping, states = await self.events(dev, duration=timeout or 3.0)
        except AuthRequired:
            dev.online, dev.needs_auth, dev.error = True, True, "vyžaduje přihlášení"
            return dev
        except httpx.HTTPError as e:
            raise EsphomeError(str(e) or type(e).__name__) from None
        if not ping and not states:
            raise EsphomeError("není ESPHome")
        parse(dev, ping, states)
        dev.online = True
        return dev

    async def refresh(self, dev: EsphomeDevice) -> None:
        try:
            ping, states = await self.events(dev)
            if not ping and not states:
                raise EsphomeError("žádné události (není ESPHome web_server?)")
            parse(dev, ping, states)
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
            latest = cached_latest(REPO, LATEST_ENV)
            dev.new_fw = latest if latest and dev.version and vtuple(latest) > vtuple(dev.version) else ""
        except AuthRequired:
            dev.online, dev.needs_auth, dev.error = True, True, "vyžaduje přihlášení"
        except (httpx.HTTPError, ValueError, EsphomeError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__

    async def check_login(self, dev: EsphomeDevice, cred: Credentials) -> Optional[bool]:
        if not cred.password:
            return False
        try:
            await self.events(dev, duration=1.0, cred=cred)
            return True
        except AuthRequired:
            return False
        except (httpx.HTTPError, EsphomeError):
            return None

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: EsphomeDevice) -> Text:
        sw = dev.comps(TOGGLE)
        if len(sw) == 1:
            return onoff(sw[0].on)
        if sw:
            n = sum(1 for c in sw if c.on)
            return Text(f"{n}/{len(sw)} zap", style="bold #55ff55" if n else "#808080")
        covers = dev.comps({"cover"})
        if covers:
            return Text(covers[0].state)
        return Text("online", style="#55ffff")

    def power(self, dev: EsphomeDevice) -> Optional[float]:
        vals = [c.power for c in dev.components if c.power is not None]
        return sum(vals) if vals else None

    def load(self, dev: EsphomeDevice) -> Text:
        p = self.power(dev)
        return power_text(p, " W") if p is not None else Text("")

    def info(self, dev: EsphomeDevice) -> Text:
        t = Text()
        t.append("Jméno:   ", LBL)
        t.append(f"{dev.name or '?'}\n")
        if dev.comment:
            t.append("Popis:   ", LBL)
            t.append(f"{dev.comment}\n")
        t.append("Adresa:  ", LBL)
        t.append(f"http://{dev.host}\n")
        t.append("ESPHome: ", LBL)
        t.append(dev.version or "? (přidejte text_sensor: platform: version)", "" if dev.version else "#808080")
        t.append("\n")
        if dev.new_fw:
            t.append("Nová:    ", LBL)
            t.append(f"{dev.new_fw}  (zkompilovat a nahrát v ESPHome)\n", style="bold #ffff55")
        if dev.ok:
            t.append("Entity:  ", LBL)
            t.append(f"{len(dev.components)}")
            if dev.temperature is not None:
                t.append(f" · {dev.temperature:.1f} °C")
        return t

    def rows(self, dev: EsphomeDevice) -> list[tuple[str, tuple]]:
        rows = []
        for c in dev.components:
            state = onoff(c.on) if c.on is not None else Text("")
            if c.state:
                if state.plain:
                    state.append(" ")
                state.append(c.state)
            if c.kind == "button":
                state = Text("[stisknout]", style="#808080")
            rows.append((c.key, (Text(KIND_LABEL.get(c.kind, c.kind)), Text(c.name), state, power_text(c.power))))
        return rows

    def item(self, dev: EsphomeDevice, key: str) -> Optional[Component]:
        return next((c for c in dev.components if c.key == key), None)

    def raw_data(self, dev: EsphomeDevice, comp: Optional[Component]) -> tuple[str, Any]:
        if comp is None:
            return f"{dev.title} ({dev.host})", dev.raw
        return f"{dev.title} - {comp.key}", dev.raw.get(comp.key)

    def menu_control(self, dev: EsphomeDevice, comp: Optional[Component], tgt: str) -> list[MenuItem]:
        sw = bool(dev.comps(TOGGLE))
        items: list[MenuItem] = [
            ("Přepnout" + tgt, "Mezerník", "toggle", sw or comp is not None),
            ("Zapnout vše" + tgt, "+", "set_on(True)", sw),
            ("Vypnout vše" + tgt, "-", "set_on(False)", sw),
        ]
        if dev.comps({"cover"}):
            items += [("Roleta otevřít", "o", "cover('open')", True), ("Roleta zavřít", "c", "cover('close')", True),
                      ("Roleta stop", "s", "cover('stop')", True)]
        return items

    # ------------------------------------------------------------------ akce
    async def _set(self, dev: EsphomeDevice, c: Component, on: Optional[bool]) -> None:
        op = "toggle" if on is None else ("turn_on" if on else "turn_off")
        await self.request(dev, "POST", f"/{c.path}/{op}")

    async def switch_item(self, dev: EsphomeDevice, c: Component, on: Optional[bool]) -> None:
        dom = c.path.split("/")[0]
        if dom in TOGGLE:
            await self.app.run_on([dev], f"{c.name}", lambda d: self._set(d, c, on), delay=0.3)
        elif dom == "button":
            if await self.app.confirm("Tlačítko", f"Stisknout {c.name} na {dev.title}?"):
                await self.app.run_on([dev], f"Stisk {c.name}", lambda d: self.request(d, "POST", f"/{c.path}/press"))
        elif dom == "cover":
            action = cover_toggle_action(c.state) if on is None else ("open" if on else "close")
            await self.app.run_on([dev], f"{c.name}: {action}", lambda d: self.cover(d, c, action))
        elif dom == "lock":
            op = "unlock" if on else "lock"
            if on is None:
                op = "lock" if c.state.lower() == "unlocked" else "unlock"
            await self.app.run_on([dev], f"{c.name}: {op}", lambda d: self.request(d, "POST", f"/{c.path}/{op}"))
        else:
            self.app.bell()

    async def switch_devices(self, devs: list[EsphomeDevice], on: Optional[bool]) -> None:
        devs = [d for d in devs if d.comps(TOGGLE)]
        if not devs:
            self.app.set_status("Vybrané zařízení nemá spínatelné entity.")
            return

        async def do(d: EsphomeDevice) -> None:
            sw = d.comps(TOGGLE)
            target = on if on is not None else not any(c.on for c in sw)
            for c in sw:  # ESP zvládá málo souběžných spojení
                await self._set(d, c, target)

        label = "Přepnout" if on is None else ("Zapnout" if on else "Vypnout")
        await self.app.run_on(devs, label, do, delay=0.3)

    def covers(self, dev: EsphomeDevice) -> list[Component]:
        return dev.comps({"cover"})

    async def cover(self, dev: EsphomeDevice, c: Component, action: str) -> None:
        await self.request(dev, "POST", f"/{c.path}/{action}")

    async def reboot(self, dev: EsphomeDevice) -> None:
        btn = next((c for c in dev.comps({"button"}) if "restart" in c.key or "reboot" in c.key), None)
        if not btn:
            raise EsphomeError("chybí tlačítko restartu (YAML: button: - platform: restart)")
        try:
            await self.request(dev, "POST", f"/{btn.path}/press")
        except httpx.HTTPError:
            pass

    async def check_updates(self, dev: EsphomeDevice) -> None:
        latest = await github_latest(self._http, REPO, LATEST_ENV)
        if not dev.version:
            raise EsphomeError(f"nejnovější ESPHome je {latest}; verzi zařízení neznám "
                               "(YAML: text_sensor: - platform: version)")
        dev.new_fw = latest if vtuple(latest) > vtuple(dev.version) else ""

    def update_status(self, dev: EsphomeDevice) -> str:
        return f"aktuální ({dev.version})"

    def update_hint(self, dev: EsphomeDevice) -> str:
        return f"{dev.title}: ESPHome {dev.new_fw} - zkompilujte a nahrajte z ESPHome (esphome run / dashboard)"

    def rename_hint(self) -> str:
        return "ESPHome: jméno je v YAML (esphome: name / friendly_name), entity se přejmenují tamtéž."

    async def network(self, dev: EsphomeDevice, item: Any) -> None:
        self.app.set_status("ESPHome: síť se nastavuje v YAML (wifi: manual_ip) a nahraje se s firmwarem.")


    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: EsphomeDevice) -> list[tuple[int, str, str]]:
        try:
            await self.events(dev, duration=1.0, cred=Credentials("", ""))
        except (AuthRequired, httpx.HTTPError, EsphomeError):
            return []
        return [(2, "webové rozhraní (web_server) bez přihlášení - entity může ovládat kdokoli v síti",
                 "do YAML: web_server: auth: {username: …, password: …}")]

    async def raw(self, dev: EsphomeDevice, command: str) -> Any:
        method, _, path = command.strip().partition(" ")
        if not path:
            method, path = "GET", method
        if not path.startswith("/"):
            raise EsphomeError("zadejte např. POST /switch/relay/toggle nebo GET /sensor/teplota")
        return await self.request(dev, method.upper(), path)
