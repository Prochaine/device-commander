"""Tasmota (ESP8266 / ESP32): HTTP API GET /cm?cmnd=…, heslo webového rozhraní jako user/password v URL."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import KIND_LABEL, LBL, fmt_energy, fmt_uptime, onoff, power_text, prefix_of
from .base import AuthRequired, Credentials, Device, DeviceError, Driver, MenuItem, cached_latest, github_latest, vtuple
from .shelly import Component, cover_toggle_action


class TasmotaError(DeviceError):
    pass


# Tasmota sama novou verzi nezná (stáhne, co je na OtaUrl) - zjišťujeme ji z GitHubu.
REPO, LATEST_ENV = "arendst/Tasmota", "LC_TASMOTA_LATEST"


@dataclass
class TasmotaDevice(Device):
    kind: ClassVar[str] = "tasmota"
    name: str = ""  # DeviceName
    friendly: list[str] = field(default_factory=list)  # FriendlyName1..n (jména výstupů)
    topic: str = ""
    hostname: str = ""
    hardware: str = ""
    version: str = ""  # "14.3.0(release-tasmota)"
    new_fw: str = ""
    uptime: Optional[int] = None
    rssi: Optional[int] = None  # dBm
    ssid: str = ""
    ip: str = ""
    net_iface: str = ""  # "wifi" | "eth"
    ipv4mode: str = ""  # "dhcp" | "static"
    net_cfg: dict = field(default_factory=dict)  # ip, netmask, gw, nameserver
    components: list[Component] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.name or (self.friendly[0] if self.friendly else "") or self.hostname or self.host

    @property
    def model_name(self) -> str:
        return self.hardware

    @property
    def fw_version(self) -> str:
        return short_version(self.version)

    @property
    def fw_available(self) -> str:
        return self.new_fw

    @property
    def switches(self) -> list[Component]:
        return [c for c in self.components if c.switchable]

    @property
    def covers(self) -> list[Component]:
        return [c for c in self.components if c.is_cover]

    @property
    def total_power(self) -> Optional[float]:
        vals = [c.power for c in self.components if c.power is not None]
        return sum(vals) if vals else None


def short_version(v: str) -> str:
    """'14.3.0(release-tasmota)' -> '14.3.0'."""
    return v.split("(", 1)[0].strip()


def _ip(v: Any) -> str:
    """'0.0.0.0 (192.168.1.50)' -> '0.0.0.0'."""
    return str(v or "").split(" ", 1)[0]


def _num(v: Any) -> Optional[float]:
    if isinstance(v, list):
        vals = [x for x in v if isinstance(x, (int, float))]
        return float(sum(vals)) if vals else None
    return float(v) if isinstance(v, (int, float)) else None


def parse_status(dev: TasmotaDevice, data: dict, ipcfg: dict) -> None:
    """Zpracuje odpověď na 'Status 0' (a 'IPAddress')."""
    dev.raw = {**data, "IPAddress": ipcfg} if ipcfg else data
    st = data.get("Status") or {}
    fwr = data.get("StatusFWR") or {}
    net = data.get("StatusNET") or {}
    sts = data.get("StatusSTS") or {}
    sns = data.get("StatusSNS") or {}

    dev.name = str(st.get("DeviceName") or "").strip()
    fr = st.get("FriendlyName") or []
    dev.friendly = [str(x) for x in (fr if isinstance(fr, list) else [fr])]
    dev.topic = str(st.get("Topic") or "")
    dev.hostname = str(net.get("Hostname") or "")
    dev.mac = str(net.get("Mac") or dev.mac)
    if dev.mac:
        dev.id = "tasmota-" + dev.mac.replace(":", "").lower()
    elif dev.hostname:
        dev.id = dev.hostname
    dev.hardware = str(fwr.get("Hardware") or "")
    dev.version = str(fwr.get("Version") or dev.version)
    dev.uptime = sts.get("UptimeSec")

    wifi = sts.get("Wifi") or {}
    eth = net.get("Ethernet") or {}
    if isinstance(eth, dict) and _ip(eth.get("IPAddress")) not in ("", "0.0.0.0"):
        dev.net_iface, dev.ip, dev.ssid, dev.rssi = "eth", _ip(eth.get("IPAddress")), "", None
    else:
        dev.net_iface = "wifi"
        dev.ip = _ip(net.get("IPAddress"))
        dev.ssid = str(wifi.get("SSId") or "")
        dev.rssi = wifi.get("Signal")
    if ipcfg:
        static = _ip(ipcfg.get("IPAddress1")) not in ("", "0.0.0.0")
        dev.ipv4mode = "static" if static else "dhcp"
        dev.net_cfg = {"ip": _ip(ipcfg.get("IPAddress1")) if static else "", "gw": _ip(ipcfg.get("IPAddress2")),
                       "netmask": _ip(ipcfg.get("IPAddress3")), "nameserver": _ip(ipcfg.get("IPAddress4"))}

    comps: list[Component] = []
    shutters = sorted((k, v) for k, v in sns.items() if re.fullmatch(r"Shutter\d+", k) and isinstance(v, dict))
    powers = sorted(((k, v) for k, v in sts.items() if re.fullmatch(r"POWER\d*", k)),
                    key=lambda kv: int(kv[0][5:] or 1))
    dimmer = sts.get("Dimmer")
    if not shutters:  # v režimu rolet ovládají relé rolety - přímo je nepřepínáme
        for k, v in powers:
            n = int(k[5:] or 1)
            kind = "light" if dimmer is not None and len(powers) == 1 else "switch"
            c = Component(kind, n, k, name=dev.friendly[n - 1] if n <= len(dev.friendly) else "")
            c.on = str(v).upper() == "ON"
            if kind == "light":
                c.state = f"{dimmer} %"
            comps.append(c)
    for k, v in shutters:
        n = int(k[7:])
        c = Component("cover", n, k)
        d = v.get("Direction", 0)
        c.state = {1: "opening", -1: "closing"}.get(d, "stop") + f" {v.get('Position', '?')} %"
        comps.append(c)

    temps: list[float] = []
    energy = sns.get("ENERGY")
    if isinstance(energy, dict):
        c = Component("em", 0, "ENERGY", power=_num(energy.get("Power")))
        total = _num(energy.get("Total"))
        c.energy = total * 1000 if total is not None else None  # kWh -> Wh
        if _num(energy.get("Voltage")) is not None:
            c.state = f"{_num(energy.get('Voltage')):.0f} V"
        comps.append(c)
    unit = sns.get("TempUnit", "C")
    for k, v in sns.items():
        if not isinstance(v, dict) or k == "ENERGY" or k.startswith("Shutter"):
            continue
        if isinstance(v.get("Temperature"), (int, float)):
            comps.append(Component("temperature", len(temps), f"{k}/Temperature", name=k,
                                   state=f"{v['Temperature']:.1f} °{unit}"))
            temps.append(float(v["Temperature"]))
        if isinstance(v.get("Humidity"), (int, float)):
            comps.append(Component("humidity", 0, f"{k}/Humidity", name=k, state=f"{v['Humidity']:.0f} %"))
        if isinstance(v.get("Pressure"), (int, float)):
            comps.append(Component("pressure", 0, f"{k}/Pressure", name=k,
                                   state=f"{v['Pressure']:.0f} {sns.get('PressureUnit', 'hPa')}"))
        if isinstance(v.get("Illuminance"), (int, float)):
            comps.append(Component("lux", 0, f"{k}/Illuminance", name=k, state=f"{v['Illuminance']} lx"))
    dev.components = comps
    dev.temperature = max(temps) if temps else None


class TasmotaDriver(Driver):
    kind = "tasmota"
    label = "Tasmota"
    device_cls = TasmotaDevice
    detail_title = "Výstupy a senzory"
    columns = [("Typ", "kind"), ("#", "idx"), ("Stav", "state"), ("W", "power"), ("Název", "name"),
               ("kWh", "energy")]
    refresh_interval = 5.0
    update_timeout = 600
    update_note = ("Zařízení stáhne firmware z OtaUrl (výchozí ota.tasmota.com) a restartuje se,\n"
                   "1-3 minuty nebude reagovat. Nevypínejte ho.")
    cmd_help = "Power1 TOGGLE, Status 8, Backlog Power1 ON; Delay 50; Power1 OFF"
    help = """\
[b #ffff55]Tasmota[/] (HTTP API /cm)
  [b]Mezerník[/], [b]+[/] / [b]-[/]  přepnout / zapnout / vypnout (v seznamu: všechny výstupy)
  [b]o[/] / [b]c[/] / [b]s[/]      roleta (Shutter) otevřít / zavřít / stop
  [b]F2[/]             jméno zařízení (DeviceName), v detailu jméno výstupu (FriendlyName)
  [b]n[/]              IP adresa (IPAddress1-4), zařízení se po změně restartuje
  [b]F5[/]             nejnovější verzi zjistí z GitHubu, aktualizace = [i]Upgrade 1[/]
  [b]:[/]              příkazy konzole: [i]Power1 TOGGLE[/], [i]Status 8[/], [i]Backlog …[/]
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._timeout = 4.0
        self._http = httpx.AsyncClient(
            timeout=self._timeout,
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
            headers={"User-Agent": "lc"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ nízká úroveň
    async def cmd(self, dev: TasmotaDevice, command: str, cred: Optional[Credentials] = None,
                  timeout: Optional[float] = None, host: Optional[str] = None) -> Any:
        """Pošle příkaz konzole přes HTTP API a vrátí JSON odpověď."""
        cred = cred or self.credentials(dev)
        params = {"cmnd": command}
        if cred.password:
            params.update(user=cred.user or "admin", password=cred.password)
        host = (host or dev.host).removeprefix("http://").rstrip("/")
        r = await self._http.get(f"http://{host}/cm", params=params, timeout=timeout or self._timeout)
        try:
            data = r.json()
        except ValueError:
            raise TasmotaError(f"HTTP {r.status_code}: není Tasmota") from None
        if isinstance(data, dict) and "WARNING" in data and "user" in str(data["WARNING"]).lower():
            raise AuthRequired("vyžaduje heslo")
        if r.status_code >= 400:
            raise TasmotaError(f"HTTP {r.status_code}")
        if isinstance(data, dict) and data.get("Command") == "Unknown":
            raise TasmotaError(f"neznámý příkaz: {command}")
        return data

    # ------------------------------------------------------------------ zjišťování stavu
    async def probe(self, host: str, timeout: Optional[float] = None) -> TasmotaDevice:
        dev = TasmotaDevice(host=host.removeprefix("http://").rstrip("/"))
        try:
            data = await self.cmd(dev, "Status 0", timeout=timeout)
        except AuthRequired:
            dev.online, dev.needs_auth, dev.error = True, True, "vyžaduje heslo"
            return dev
        except (httpx.HTTPError, ValueError) as e:
            raise TasmotaError(str(e) or type(e).__name__) from None
        if not isinstance(data, dict) or "StatusFWR" not in data:
            raise TasmotaError("není Tasmota")
        parse_status(dev, data, {})
        dev.online = True
        dev.last_seen = time.time()
        return dev

    async def refresh(self, dev: TasmotaDevice) -> None:
        try:
            data, ipcfg = await asyncio.gather(self.cmd(dev, "Status 0"), self.cmd(dev, "IPAddress"))
            if not isinstance(data, dict) or "StatusFWR" not in data:
                raise TasmotaError("neočekávaná odpověď (není Tasmota?)")
            parse_status(dev, data, ipcfg if isinstance(ipcfg, dict) else {})
            dev.online = True
            dev.needs_auth = False
            dev.error = ""
            dev.last_seen = time.time()
            latest = cached_latest(REPO, LATEST_ENV)
            dev.new_fw = latest if latest and vtuple(latest) > vtuple(dev.version) else ""
        except AuthRequired:
            dev.online = True
            dev.needs_auth = True
            dev.error = "vyžaduje heslo"
        except (httpx.HTTPError, ValueError, TasmotaError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__

    async def check_login(self, dev: TasmotaDevice, cred: Credentials) -> Optional[bool]:
        if not cred.password:
            return False  # zařízení heslo vyžaduje
        try:
            await self.cmd(dev, "Status", cred=cred)
            return True
        except AuthRequired:
            return False
        except (httpx.HTTPError, ValueError, TasmotaError):
            return None

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: TasmotaDevice) -> Text:
        sw = dev.switches
        if sw:
            n = sum(1 for c in sw if c.on)
            if len(sw) == 1:
                return onoff(sw[0].on)
            return Text(f"{n}/{len(sw)} zap", style="bold #55ff55" if n else "#808080")
        if dev.covers:
            return Text(dev.covers[0].state)
        return Text("online", style="#55ffff")

    def power(self, dev: TasmotaDevice) -> Optional[float]:
        return dev.total_power

    def load(self, dev: TasmotaDevice) -> Text:
        return power_text(dev.total_power, " W")

    def info(self, dev: TasmotaDevice) -> Text:
        t = Text()
        t.append("Čip:     ", LBL)
        t.append(f"{dev.hardware or '?'}\n")
        t.append("Host:    ", LBL)
        t.append(f"{dev.hostname or '?'}" + (f"  (topic {dev.topic})" if dev.topic else "") + "\n")
        t.append("MAC:     ", LBL)
        t.append(f"{dev.mac or '?'}\n")
        t.append("Adresa:  ", LBL)
        t.append(f"http://{dev.host}\n")
        t.append("FW:      ", LBL)
        t.append(dev.version or "?")
        t.append("\n")
        if dev.updating_since:
            t.append("Nový FW: ", LBL)
            t.append(f"probíhá aktualizace ({int(time.time() - dev.updating_since)} s)…\n", style="bold #ffff55")
        elif dev.new_fw:
            t.append("Nový FW: ", LBL)
            t.append(f"{dev.new_fw}  (F5 = aktualizovat)\n", style="bold #ffff55")
        if dev.online and not dev.needs_auth:
            t.append("Stav:    ", LBL)
            t.append(f"běží {fmt_uptime(dev.uptime)}")
            if dev.temperature is not None:
                t.append(f" · {dev.temperature:.1f} °C")
        if dev.net_iface:
            t.append("\nSíť:     ", LBL)
            if dev.net_iface == "eth":
                t.append("Ethernet")
            else:
                t.append("WiFi" + (f" {dev.ssid}" if dev.ssid else ""))
                if dev.rssi is not None:
                    t.append(f" {dev.rssi} dBm")
            if dev.ipv4mode == "static":
                t.append(" · statická", style="bold #ffff55")
                if dev.net_cfg.get("gw"):
                    t.append("\n         ")
                    t.append(f"brána {dev.net_cfg['gw']} · {prefix_of(dev.net_cfg.get('netmask') or '')}",
                             style="#808080")
            elif dev.ipv4mode:
                t.append(" · DHCP", style="#55ff55")
        return t

    def rows(self, dev: TasmotaDevice) -> list[tuple[str, tuple]]:
        rows = []
        for c in dev.components:
            state = onoff(c.on) if c.on is not None else Text("")
            if c.state:
                if state.plain:
                    state.append(" ")
                state.append(c.state)
            label = KIND_LABEL.get(c.kind, c.kind)
            rows.append((c.key, (
                Text(label),
                Text(str(c.idx) if c.switchable or c.is_cover else ""),
                state,
                power_text(c.power),
                Text(c.name),
                Text(fmt_energy(c.energy), justify="right"),
            )))
        return rows

    def item(self, dev: TasmotaDevice, key: str) -> Optional[Component]:
        return next((c for c in dev.components if c.key == key), None)

    def raw_data(self, dev: TasmotaDevice, comp: Optional[Component]) -> tuple[str, Any]:
        if comp is None:
            return f"{dev.title} ({dev.host})", dev.raw
        sts, sns = dev.raw.get("StatusSTS") or {}, dev.raw.get("StatusSNS") or {}
        key = comp.key.split("/", 1)[0]
        return f"{dev.title} - {comp.key}", {key: sts.get(key, sns.get(key))}

    def menu_control(self, dev: TasmotaDevice, comp: Optional[Component], tgt: str) -> list[MenuItem]:
        sw = dev.ok and bool(dev.switches)
        items: list[MenuItem] = [
            ("Přepnout výstupy" + tgt, "Mezerník", "toggle",
             sw or (comp is not None and (comp.switchable or comp.is_cover))),
            ("Zapnout vše" + tgt, "+", "set_on(True)", sw),
            ("Vypnout vše" + tgt, "-", "set_on(False)", sw),
        ]
        if dev.ok and dev.covers:
            items += [("Roleta otevřít", "o", "cover('open')", True), ("Roleta zavřít", "c", "cover('close')", True),
                      ("Roleta stop", "s", "cover('stop')", True)]
        return items

    # ------------------------------------------------------------------ akce
    async def _power(self, dev: TasmotaDevice, comp: Component, on: Optional[bool]) -> None:
        await self.cmd(dev, f"Power{comp.idx} {'TOGGLE' if on is None else ('ON' if on else 'OFF')}")

    async def switch_item(self, dev: TasmotaDevice, comp: Component, on: Optional[bool]) -> None:
        if comp.switchable:
            label = "Přepnout" if on is None else ("Zapnout" if on else "Vypnout")
            await self.app.run_on([dev], f"{label} {comp.label}", lambda d: self._power(d, comp, on))
        elif comp.is_cover:
            action = cover_toggle_action(comp.state) if on is None else ("open" if on else "close")
            await self.app.run_on([dev], f"Roleta: {action}", lambda d: self.cover(d, comp, action))
        else:
            self.app.bell()

    async def switch_devices(self, devs: list[TasmotaDevice], on: Optional[bool]) -> None:
        devs = [d for d in devs if d.switches]
        if not devs:
            self.app.set_status("Vybrané zařízení nemá spínatelné výstupy.")
            return

        async def do(d: TasmotaDevice) -> None:
            target = on if on is not None else not any(c.on for c in d.switches)
            for c in d.switches:  # Tasmota zpracovává příkazy postupně
                await self._power(d, c, target)

        label = "Přepnout" if on is None else ("Zapnout" if on else "Vypnout")
        await self.app.run_on(devs, label, do)

    def covers(self, dev: TasmotaDevice) -> list[Component]:
        return dev.covers

    async def cover(self, dev: TasmotaDevice, comp: Component, action: str) -> None:
        await self.cmd(dev, f"Shutter{action.capitalize()}{comp.idx}")

    async def reboot(self, dev: TasmotaDevice) -> None:
        await self.cmd(dev, "Restart 1")

    async def check_updates(self, dev: TasmotaDevice) -> None:
        latest = await github_latest(self._http, REPO, LATEST_ENV)
        dev.new_fw = latest if vtuple(latest) > vtuple(dev.version) else ""

    def update_status(self, dev: TasmotaDevice) -> str:
        return f"aktuální ({dev.fw_version})" if dev.version else "aktuální"

    async def install_update(self, dev: TasmotaDevice) -> None:
        await self.cmd(dev, "Upgrade 1", timeout=10)

    def rename_prompt(self, dev: TasmotaDevice) -> tuple[str, str, str]:
        return "Přejmenovat zařízení", f"DeviceName ({dev.hostname or dev.host}):", dev.name

    async def rename_device(self, dev: TasmotaDevice, name: str) -> None:
        await self.cmd(dev, f"DeviceName {name or '1'}")  # '1' = výchozí jméno

    def rename_item_prompt(self, dev: TasmotaDevice, comp: Component) -> Optional[tuple[str, str, str]]:
        if not comp.switchable:
            return None
        return "Přejmenovat výstup", f"FriendlyName{comp.idx}:", comp.name

    async def rename_item(self, dev: TasmotaDevice, comp: Component, name: str) -> None:
        await self.cmd(dev, f"FriendlyName{comp.idx} {name or '1'}")

    async def network(self, dev: TasmotaDevice, item: Any) -> None:
        if not dev.ok or not dev.ipv4mode:
            self.app.set_status("Nastavení sítě nelze načíst (zařízení je offline nebo chybí heslo).")
            return
        iface = "Ethernet" if dev.net_iface == "eth" else f"WiFi {dev.ssid}".strip()
        cur_ip = dev.ip or dev.address
        defaults = self.app.net_defaults({
            "ip": dev.net_cfg.get("ip") or cur_ip, "netmask": dev.net_cfg.get("netmask") or "",
            "gw": dev.net_cfg.get("gw") or "", "dns": dev.net_cfg.get("nameserver") or "",
        })
        res = await self.app.network_dialog(f"Síť - {dev.title}", iface, dev.ipv4mode, defaults)
        if not res:
            return
        if res["mode"] == "dhcp":
            if dev.ipv4mode == "dhcp":
                self.app.set_status("Beze změny - zařízení už používá DHCP.")
                return
            msg = (f"Přepnout {dev.title} na DHCP?\n\nZařízení se restartuje a může dostat jinou IP adresu.\n"
                   "Pokud ze seznamu zmizí, najde ho hledání (F3).")
            command = "IPAddress1 0.0.0.0"
        else:
            msg = (f"Nastavit {dev.title} statickou IP?\n\n"
                   f"  IP:    {res['ip']}\n  maska: {res['netmask']}\n"
                   f"  brána: {res['gw'] or '-'}\n  DNS:   {res['dns'] or '-'}\n\n"
                   "Zařízení se restartuje. Chybné nastavení ho může odpojit ze sítě\n"
                   "(pak pomůže jen reset nebo AP režim).")
            if res["ip"] != cur_ip:
                msg += f"\n\nAdresa se změní z {cur_ip} na {res['ip']}."
            parts = [f"IPAddress2 {res['gw'] or '0.0.0.0'}", f"IPAddress3 {res['netmask']}"]
            if res["dns"]:
                parts.append(f"IPAddress4 {res['dns']}")
            command = "Backlog " + "; ".join(parts + [f"IPAddress1 {res['ip']}"])
        if not await self.app.confirm("Nastavení sítě", msg):
            return
        try:
            await self.cmd(dev, command)
        except httpx.HTTPError:
            pass  # zařízení se restartuje - ověříme níže
        except Exception as e:  # noqa: BLE001
            self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
            return
        if res["mode"] == "static":
            self.app.rehost(dev, res["ip"])
        await self.app.wait_back(dev, delay=8)


    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: TasmotaDevice) -> list[tuple[int, str, str]]:
        try:
            await self.cmd(dev, "Status", cred=Credentials("", ""), timeout=4)
        except (AuthRequired, httpx.HTTPError, ValueError, TasmotaError):
            return []
        return [(3, "webové rozhraní a HTTP API bez hesla - kdokoli v síti může přepínat, měnit nastavení i firmware",
                 "příkaz :WebPassword <heslo> (pak ho zadat i tady klávesou p)")]

    async def raw(self, dev: TasmotaDevice, command: str) -> Any:
        return await self.cmd(dev, command.strip(), timeout=20)
