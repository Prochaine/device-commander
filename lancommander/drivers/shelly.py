"""Shelly: Gen1 (REST API) a Gen2/Gen3/Gen4 (RPC API), hesla Gen1 basic / Gen2+ digest."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import KIND_LABEL, LBL, fmt_dur, fmt_energy, fmt_uptime, onoff, power_text, prefix_of
from .base import AuthRequired, Credentials, Device, DeviceError, Driver, MenuItem


class ShellyError(DeviceError):
    pass


GEN1_MODELS = {
    "SHSW-1": "Shelly 1",
    "SHSW-PM": "Shelly 1PM",
    "SHSW-L": "Shelly 1L",
    "SHSW-21": "Shelly 2",
    "SHSW-25": "Shelly 2.5",
    "SHPLG-1": "Plug",
    "SHPLG-S": "Plug S",
    "SHPLG2-1": "Plug",
    "SHPLG-U1": "Plug US",
    "SHDM-1": "Dimmer",
    "SHDM-2": "Dimmer 2",
    "SHRGBW2": "RGBW2",
    "SHBLB-1": "Bulb",
    "SHVIN-1": "Vintage",
    "SHBDUO-1": "Duo",
    "SHEM": "EM",
    "SHEM-3": "3EM",
    "SHHT-1": "H&T",
    "SHWT-1": "Flood",
    "SHDW-1": "Door/Window",
    "SHDW-2": "Door/Window 2",
    "SHIX3-1": "i3",
    "SHBTN-1": "Button1",
    "SHBTN-2": "Button1",
    "SHUNI-1": "UNI",
    "SHGS-1": "Gas",
    "SHSM-01": "Smoke",
    "SHMOS-01": "Motion",
    "SHMOS-02": "Motion 2",
    "SHTRV-01": "TRV",
}

# Typy komponent, které lze zapínat/vypínat.
SWITCHABLE = {"switch", "light", "rgb", "rgbw", "cct"}
GEN2_SWITCH_NS = {"switch": "Switch", "light": "Light", "rgb": "RGB", "rgbw": "RGBW", "cct": "CCT"}



@dataclass
class Component:
    kind: str  # switch, light, cover, input, pm, em, temperature, humidity, battery, ...
    idx: int
    key: str  # klíč v raw statusu (Gen2 "switch:0", Gen1 "relays/0")
    name: str = ""
    on: Optional[bool] = None
    state: str = ""
    power: Optional[float] = None  # W
    energy: Optional[float] = None  # Wh
    path: str = ""  # Gen1 základ URL pro ovládání (/relay, /light, /white, /color, /roller)
    auto_off: Optional[float] = None  # s - výstup se po zapnutí sám vypne
    auto_on: Optional[float] = None  # s - výstup se po vypnutí sám zapne
    timer_end: float = 0.0  # lokální čas (time.time()), kdy doběhne právě běžící časovač

    @property
    def switchable(self) -> bool:
        return self.kind in SWITCHABLE

    @property
    def is_cover(self) -> bool:
        return self.kind == "cover"

    @property
    def label(self) -> str:
        return self.name or f"{KIND_LABEL.get(self.kind, self.kind)} {self.idx}"


@dataclass
class ShellyDevice(Device):
    kind: ClassVar[str] = "shelly"
    gen: int = 0  # 0 = zatím neznámé
    model: str = ""
    app: str = ""
    name: str = ""
    fw: str = ""
    auth_en: bool = False
    new_fw: str = ""
    rssi: Optional[int] = None
    ip: str = ""
    uptime: Optional[int] = None
    profile: str = ""
    net_iface: str = ""  # "wifi" | "eth" - rozhraní, přes které je zařízení připojené
    ipv4mode: str = ""  # "dhcp" | "static"
    net_cfg: dict = field(default_factory=dict)  # ip, netmask, gw, nameserver (jen u statické)
    ssid: str = ""
    components: list[Component] = field(default_factory=list)
    raw_info: dict = field(default_factory=dict)
    raw_status: dict = field(default_factory=dict)
    raw_config: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.name or self.id or self.host

    @property
    def model_name(self) -> str:
        name = GEN1_MODELS.get(self.model, self.model) if self.gen == 1 else (self.app or self.model)
        return name + (f" G{self.gen}" if self.gen else "")

    @property
    def fw_version(self) -> str:
        return short_fw(self.fw)

    @property
    def fw_available(self) -> str:
        return short_fw(self.new_fw)

    @property
    def switches(self) -> list[Component]:
        return [c for c in self.components if c.switchable]

    @property
    def covers(self) -> list[Component]:
        return [c for c in self.components if c.is_cover]

    @property
    def total_power(self) -> Optional[float]:
        vals = [
            c.power
            for c in self.components
            if c.power is not None and c.kind in ("switch", "light", "rgb", "rgbw", "cct", "cover", "pm", "em", "meter")
        ]
        return sum(vals) if vals else None


def short_fw(fw: str) -> str:
    """Gen1 '20230913-112003/v1.14.0-gcb84623' -> 'v1.14.0'."""
    if "/" in fw:
        fw = fw.split("/", 1)[1]
        fw = fw.split("-g", 1)[0]
    return fw


def cover_toggle_action(state: str) -> str:
    """Co udělat s roletou při 'přepnutí': jede -> stop, jinak opačný směr."""
    parts = state.split()
    st = parts[0] if parts else ""
    if st in ("opening", "closing"):
        return "stop"
    if len(parts) > 1 and parts[1].isdigit():
        return "close" if int(parts[1]) >= 50 else "open"
    return "close" if st == "open" else "open"


def timer_text(c: Component) -> str:
    """Informace o časovači výstupu do závorky, např. ' (auto-vyp 10 s)' nebo ' (vyp za 7 s)'."""
    parts = []
    remaining = c.timer_end - time.time() if c.timer_end else 0
    if remaining > 0:
        parts.append(f"{'vyp' if c.on else 'zap'} za {fmt_dur(remaining)}")
    else:
        if c.auto_off:
            parts.append(f"auto-vyp {fmt_dur(c.auto_off)}")
        if c.auto_on:
            parts.append(f"auto-zap {fmt_dur(c.auto_on)}")
    return f" ({', '.join(parts)})" if parts else ""


def _get(d: Any, *path: Any, default: Any = None) -> Any:
    for p in path:
        if isinstance(d, dict):
            d = d.get(p)
        elif isinstance(d, list) and isinstance(p, int) and 0 <= p < len(d):
            d = d[p]
        else:
            return default
        if d is None:
            return default
    return d


# ====================================================================== zpracování stavu
def apply_info(dev: ShellyDevice, info: dict) -> None:
    """Zpracuje odpověď z GET /shelly."""
    dev.raw_info = info
    gen = info.get("gen")
    if gen:
        dev.gen = int(gen)
        dev.id = info.get("id", dev.id)
        dev.model = info.get("model", "")
        dev.app = info.get("app", "")
        dev.mac = info.get("mac", "")
        dev.fw = info.get("ver") or info.get("fw_id", "")
        dev.auth_en = bool(info.get("auth_en"))
        if info.get("name"):
            dev.name = info["name"]
        dev.profile = info.get("profile", "") or ""
    else:
        dev.gen = 1
        dev.model = info.get("type", "")
        dev.mac = info.get("mac", "")
        dev.fw = info.get("fw", "")
        dev.auth_en = bool(info.get("auth"))
        if not dev.id and dev.mac:
            dev.id = f"{dev.model}-{dev.mac[-6:]}".lower()


def parse_gen2(dev: ShellyDevice, status: dict, config: dict) -> None:
    dev.raw_status, dev.raw_config = status, config
    comps: list[Component] = []
    temps: list[float] = []
    for key, st in status.items():
        kind, _, sidx = key.partition(":")
        if not sidx.isdigit() or not isinstance(st, dict):
            continue
        i = int(sidx)
        name = (_get(config, key, "name", default="") or "").strip()
        c = Component(kind=kind, idx=i, key=key, name=name)
        if kind in SWITCHABLE:
            cfg = config.get(key) or {}
            if cfg.get("auto_off"):
                c.auto_off = cfg.get("auto_off_delay")
            if cfg.get("auto_on"):
                c.auto_on = cfg.get("auto_on_delay")
            if st.get("timer_started_at") is not None and st.get("timer_duration"):
                dev_now = _get(status, "sys", "unixtime") or time.time()
                remaining = st["timer_started_at"] + st["timer_duration"] - dev_now
                if remaining > 0:
                    c.timer_end = time.time() + remaining
            c.on = st.get("output")
            c.power = st.get("apower")
            c.energy = _get(st, "aenergy", "total")
            if "brightness" in st and kind != "switch":
                c.state = f"{st['brightness']:.0f} %"
            if _get(st, "temperature", "tC") is not None:
                temps.append(st["temperature"]["tC"])
        elif kind == "cover":
            c.state = str(st.get("state", ""))
            pos = st.get("current_pos")
            if pos is not None:
                c.state += f" {pos} %"
            c.power = st.get("apower")
            c.energy = _get(st, "aenergy", "total")
            if _get(st, "temperature", "tC") is not None:
                temps.append(st["temperature"]["tC"])
        elif kind == "input":
            if isinstance(st.get("state"), bool):
                c.on = st["state"]
            elif st.get("percent") is not None:
                c.state = f"{st['percent']} %"
            elif st.get("xpercent") is not None:
                c.state = f"{st['xpercent']}"
        elif kind == "pm1":
            c.kind = "pm"
            c.power = st.get("apower")
            c.energy = _get(st, "aenergy", "total")
            if st.get("voltage") is not None:
                c.state = f"{st['voltage']:.0f} V"
        elif kind == "em":
            c.power = st.get("total_act_power")
            c.state = " · ".join(
                f"L{n} {st[p + '_act_power']:.0f}"
                for n, p in enumerate(("a", "b", "c"), 1)
                if st.get(p + "_act_power") is not None
            )
            c.energy = _get(status, f"emdata:{i}", "total_act")
        elif kind == "em1":
            c.kind = "em"
            c.power = st.get("act_power")
            c.energy = _get(status, f"em1data:{i}", "total_act_energy")
            if st.get("voltage") is not None:
                c.state = f"{st['voltage']:.0f} V"
        elif kind == "temperature":
            t = st.get("tC")
            c.state = f"{t:.1f} °C" if t is not None else "?"
        elif kind == "humidity":
            rh = st.get("rh")
            c.state = f"{rh:.0f} %" if rh is not None else "?"
        elif kind == "devicepower":
            c.kind = "battery"
            p = _get(st, "battery", "percent")
            c.state = f"{p} %" if p is not None else ("napájení" if _get(st, "external", "present") else "")
        elif kind == "script":
            c.on = st.get("running")
            if st.get("errors"):
                c.state = ", ".join(map(str, st["errors"]))
        elif kind in ("emdata", "em1data", "pm1data", "infino", "bthome", "bthomedevice", "bthomesensor"):
            continue
        else:
            # Neznámá komponenta - zobrazíme alespoň základní hodnotu.
            for k in ("value", "state", "output", "percent", "lux", "tC"):
                if k in st:
                    c.state = str(st[k])
                    break
        comps.append(c)
    order = ["switch", "light", "rgb", "rgbw", "cct", "cover", "pm", "em", "input", "temperature", "humidity",
             "battery", "script"]
    comps.sort(key=lambda c: (order.index(c.kind) if c.kind in order else 99, c.idx))
    dev.components = comps

    sys_st = status.get("sys", {}) or {}
    dev.uptime = sys_st.get("uptime")
    dev.new_fw = _get(sys_st, "available_updates", "stable", "version", default="") or ""
    dev.rssi = _get(status, "wifi", "rssi")
    dev.ip = _get(status, "wifi", "sta_ip", default="") or _get(status, "eth", "ip", default="") or ""
    if _get(status, "eth", "ip"):
        dev.net_iface, ncfg, dev.ssid = "eth", config.get("eth") or {}, ""
        dev.ip = status["eth"]["ip"]
    else:
        dev.net_iface, ncfg = "wifi", _get(config, "wifi", "sta", default={}) or {}
        dev.ssid = _get(status, "wifi", "ssid", default="") or ""
    dev.ipv4mode = ncfg.get("ipv4mode", "") or ""
    dev.net_cfg = {k: ncfg.get(k) for k in ("ip", "netmask", "gw", "nameserver")}
    dev.temperature = max(temps) if temps else None
    dev.name = (_get(config, "sys", "device", "name", default="") or "").strip()
    # verze FW se mění po aktualizaci - čteme ji při každém obnovení (fw_id = "datum/verze-gHASH")
    fw_id = _get(config, "sys", "device", "fw_id", default="") or ""
    if "/" in fw_id:
        dev.fw = fw_id.split("/", 1)[1].split("-g", 1)[0]
    dev.profile = _get(config, "sys", "device", "profile", default="") or dev.profile


def _gen1_timers(c: Component, st: dict, cfg: dict) -> None:
    if cfg.get("auto_off"):
        c.auto_off = float(cfg["auto_off"])
    if cfg.get("auto_on"):
        c.auto_on = float(cfg["auto_on"])
    if st.get("has_timer") and st.get("timer_remaining"):
        c.timer_end = time.time() + st["timer_remaining"]


def parse_gen1(dev: ShellyDevice, status: dict, settings: dict) -> None:
    dev.raw_status, dev.raw_config = status, settings
    dev.name = (settings.get("name") or "").strip()
    hostname = _get(settings, "device", "hostname")
    if hostname:
        dev.id = hostname
    mode = settings.get("mode")
    comps: list[Component] = []

    relays = status.get("relays") or []
    meters = status.get("meters") or []
    meters_per_relay = len(meters) == len(relays) and mode != "roller"
    if mode != "roller":
        for i, r in enumerate(relays):
            c = Component("switch", i, f"relays/{i}", path="/relay")
            c.name = _get(settings, "relays", i, "name", default="") or ""
            c.on = r.get("ison")
            _gen1_timers(c, r, _get(settings, "relays", i, default={}))
            if r.get("overpower"):
                c.state = "PŘETÍŽENÍ"
            if meters_per_relay:
                c.power = _get(meters, i, "power")
                tot = _get(meters, i, "total")
                c.energy = tot / 60.0 if tot is not None else None  # Gen1 meters: watt-minuty
            comps.append(c)
    for i, r in enumerate(status.get("rollers") or []):
        c = Component("cover", i, f"rollers/{i}", path="/roller")
        c.name = _get(settings, "rollers", i, "name", default="") or ""
        c.state = str(r.get("state", ""))
        if r.get("positioning") and r.get("current_pos", -1) >= 0:
            c.state += f" {r['current_pos']} %"
        c.power = r.get("power")
        comps.append(c)
    light_path = {"color": "/color", "white": "/white"}.get(mode or "", "/light")
    for i, l in enumerate(status.get("lights") or []):
        c = Component("light", i, f"lights/{i}", path=light_path)
        c.name = _get(settings, "lights", i, "name", default="") or ""
        c.on = l.get("ison")
        _gen1_timers(c, l, _get(settings, "lights", i, default={}))
        if "brightness" in l:
            c.state = f"{l['brightness']} %"
        elif "gain" in l:
            c.state = f"{l['gain']} %"
        if "power" in l:
            c.power = l["power"]
        comps.append(c)
    if not meters_per_relay:
        for i, m in enumerate(meters):
            if mode == "roller":
                continue  # výkon je u roletové komponenty
            c = Component("pm", i, f"meters/{i}", power=m.get("power"))
            tot = m.get("total")
            c.energy = tot / 60.0 if tot is not None else None
            if c.power is None and c.energy is None:
                continue
            comps.append(c)
    for i, m in enumerate(status.get("emeters") or []):
        c = Component("em", i, f"emeters/{i}", power=m.get("power"), energy=m.get("total"))
        if m.get("voltage") is not None:
            c.state = f"{m['voltage']:.0f} V"
        comps.append(c)
    for i, inp in enumerate(status.get("inputs") or []):
        c = Component("input", i, f"inputs/{i}", on=bool(inp.get("input")))
        if inp.get("event"):
            c.state = inp["event"]
        comps.append(c)
    tmp = status.get("tmp")
    if isinstance(tmp, dict) and dev.model in ("SHHT-1", "SHWT-1", "SHTRV-01", "SHMOS-01", "SHMOS-02", "SHDW-2"):
        c = Component("temperature", 0, "tmp")
        c.state = f"{tmp.get('value', tmp.get('tC'))} °{tmp.get('units', 'C')}"
        comps.append(c)
    hum = status.get("hum")
    if isinstance(hum, dict):
        comps.append(Component("humidity", 0, "hum", state=f"{hum.get('value')} %"))
    bat = status.get("bat")
    if isinstance(bat, dict):
        comps.append(Component("battery", 0, "bat", state=f"{bat.get('value')} %"))
    for i, (_, t) in enumerate(sorted((status.get("ext_temperature") or {}).items())):
        comps.append(Component("temperature", i, f"ext_temperature/{i}", state=f"{t.get('tC')} °C"))
    dev.components = comps

    dev.uptime = status.get("uptime")
    dev.rssi = _get(status, "wifi_sta", "rssi")
    dev.ip = _get(status, "wifi_sta", "ip", default="") or ""
    ws = settings.get("wifi_sta") or {}
    dev.net_iface = "wifi"
    dev.ssid = ws.get("ssid", "") or ""
    dev.ipv4mode = ws.get("ipv4_method", "") or ""
    dev.net_cfg = {"ip": ws.get("ip"), "netmask": ws.get("mask"), "gw": ws.get("gw"), "nameserver": ws.get("dns")}
    t = status.get("temperature")
    if t is None and dev.model not in ("SHHT-1",):
        t = _get(status, "tmp", "tC")
    dev.temperature = t
    upd = status.get("update") or {}
    if upd.get("old_version"):
        dev.fw = upd["old_version"]  # aktuálně běžící verze
    dev.new_fw = upd.get("new_version", "") if upd.get("has_update") else ""


# ====================================================================== ovladač
class ShellyDriver(Driver):
    kind = "shelly"
    label = "Shelly"
    device_cls = ShellyDevice
    detail_title = "Komponenty"
    columns = [("Typ", "kind"), ("#", "idx"), ("Stav", "state"), ("W", "power"), ("Název", "name"),
               ("kWh", "energy")]
    refresh_interval = 5.0
    update_timeout = 600
    update_note = ("Aktualizace trvá 1-3 minuty. Zařízení se během ní restartuje\n"
                   "a krátce nebude reagovat - nevypínejte ho.")
    cmd_help = 'Gen2+: Switch.Set {"id":0,"on":true}, Shelly.GetDeviceInfo;  Gen1: /relay/0?turn=on, /settings'
    help = """\
[b #ffff55]Shelly[/] (Gen1 REST, Gen2+ RPC)
  [b]Mezerník[/]       přepnout (v seznamu: všechny výstupy zařízení, v detailu: vybraná komponenta)
  [b]+[/] / [b]-[/]          zapnout / vypnout
  [b]o[/] / [b]c[/] / [b]s[/]      roleta otevřít / zavřít / stop
  [b]F2[/]             v detailu: přejmenovat výstup
  [b]:[/]              Gen2+: [i]Switch.Set {"id":0,"on":true}[/], [i]Shelly.GetDeviceInfo[/]
                 Gen1:  [i]/relay/0?turn=on[/], [i]/settings[/]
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
    def _auth(self, dev: ShellyDevice, cred: Optional[Credentials] = None) -> Optional[httpx.Auth]:
        cred = cred or self.credentials(dev)
        if not cred.password:
            return None
        if dev.gen >= 2:
            return httpx.DigestAuth("admin", cred.password)
        return httpx.BasicAuth(cred.user or "admin", cred.password)

    @staticmethod
    def _decode(r: httpx.Response) -> Any:
        if r.status_code == 401:
            raise AuthRequired("vyžaduje heslo")
        if r.status_code >= 400:
            raise ShellyError(f"HTTP {r.status_code}: {r.text.strip()[:200]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    def _url(self, dev: ShellyDevice, path: str) -> str:
        return f"http://{dev.host.removeprefix('http://')}{path}"

    async def get(self, dev: ShellyDevice, path: str, params: Optional[dict] = None,
                  cred: Optional[Credentials] = None) -> Any:
        r = await self._http.get(self._url(dev, path), params=params, auth=self._auth(dev, cred))
        return self._decode(r)

    async def rpc(self, dev: ShellyDevice, method: str, params: Optional[dict] = None,
                  cred: Optional[Credentials] = None) -> Any:
        body: dict[str, Any] = {"id": 1, "src": "lc", "method": method}
        if params:
            body["params"] = params
        r = await self._http.post(self._url(dev, "/rpc"), json=body, auth=self._auth(dev, cred))
        if r.status_code >= 400 and r.status_code != 401:
            # Gen2 vrací u chyb HTTP 4xx/5xx, ale s JSON tělem {"error": {...}}
            try:
                data = r.json()
            except ValueError:
                data = None
            if not isinstance(data, dict) or "error" not in data:
                data = self._decode(r)
        else:
            data = self._decode(r)
        if not isinstance(data, dict):
            raise ShellyError(f"neočekávaná odpověď: {str(data)[:200]}")
        if "error" in data:
            err = data["error"]
            if err.get("code") == 401:
                raise AuthRequired("vyžaduje heslo")
            raise ShellyError(f"{err.get('code')}: {err.get('message')}")
        return data.get("result")

    # ------------------------------------------------------------------ zjišťování stavu
    async def probe(self, host: str, timeout: Optional[float] = None) -> ShellyDevice:
        host = host.removeprefix("http://").rstrip("/")
        r = await self._http.get(f"http://{host}/shelly", timeout=timeout or self._timeout)
        if r.status_code != 200:
            raise ShellyError(f"HTTP {r.status_code}")
        try:
            info = r.json()
        except ValueError:
            raise ShellyError("není Shelly") from None
        if not isinstance(info, dict) or not ("type" in info or "gen" in info):
            raise ShellyError("není Shelly")
        dev = ShellyDevice(host=host)
        apply_info(dev, info)
        return dev

    async def refresh(self, dev: ShellyDevice) -> None:
        try:
            if dev.gen == 0 or not dev.raw_info:
                probed = await self.probe(dev.host)
                apply_info(dev, probed.raw_info)
            if dev.gen >= 2:
                status, config = await asyncio.gather(
                    self.rpc(dev, "Shelly.GetStatus"), self.rpc(dev, "Shelly.GetConfig")
                )
                parse_gen2(dev, status, config)
            else:
                status, settings = await asyncio.gather(self.get(dev, "/status"), self.get(dev, "/settings"))
                parse_gen1(dev, status, settings)
            dev.online = True
            dev.needs_auth = False
            dev.error = ""
            dev.last_seen = time.time()
        except AuthRequired:
            dev.online = True
            dev.needs_auth = True
            dev.error = "vyžaduje heslo"
        except (httpx.HTTPError, ValueError, ShellyError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__

    async def check_login(self, dev: ShellyDevice, cred: Credentials) -> Optional[bool]:
        if not dev.gen:
            return None
        if not cred.password:
            return False  # zařízení heslo vyžaduje
        try:
            if dev.gen >= 2:
                await self.rpc(dev, "Shelly.GetConfig", cred=cred)
            else:
                await self.get(dev, "/settings", cred=cred)
            return True
        except AuthRequired:
            return False
        except (httpx.HTTPError, ValueError, ShellyError):
            return None

    async def prepare(self, dev: ShellyDevice) -> None:
        if dev.gen == 0:
            await self.refresh(dev)

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: ShellyDevice) -> Text:
        sw = dev.switches
        if sw:
            n = sum(1 for c in sw if c.on)
            if len(sw) == 1:
                state = onoff(sw[0].on)
                state.append(timer_text(sw[0]), style="#55ffff")
                return state
            return Text(f"{n}/{len(sw)} zap", style="bold #55ff55" if n else "#808080")
        if dev.covers:
            return Text(dev.covers[0].state)
        return Text("online", style="#55ffff")

    def power(self, dev: ShellyDevice) -> Optional[float]:
        return dev.total_power

    def load(self, dev: ShellyDevice) -> Text:
        return power_text(dev.total_power, " W")

    def info(self, dev: ShellyDevice) -> Text:
        t = Text()
        t.append("Model:   ", LBL)
        t.append(f"{dev.model_name or '?'}  ({dev.model or '?'})\n")
        t.append("ID:      ", LBL)
        t.append(f"{dev.id or '?'}\n")
        t.append("MAC:     ", LBL)
        t.append(f"{dev.mac or '?'}\n")
        t.append("Adresa:  ", LBL)
        t.append(f"http://{dev.host}\n")
        t.append("FW:      ", LBL)
        t.append(short_fw(dev.fw) or "?")
        if dev.auth_en:
            t.append("  [heslo]", style="#ffff55")
        if dev.profile:
            t.append(f"  profil: {dev.profile}")
        t.append("\n")
        if dev.updating_since:
            t.append("Nový FW: ", LBL)
            t.append(f"probíhá aktualizace ({int(time.time() - dev.updating_since)} s)…\n", style="bold #ffff55")
        elif dev.new_fw:
            t.append("Nový FW: ", LBL)
            t.append(f"{short_fw(dev.new_fw)}  (F5 = aktualizovat)\n", style="bold #ffff55")
        if dev.online:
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
            elif dev.ipv4mode:
                t.append(" · DHCP", style="#55ff55")
            if dev.ipv4mode == "static" and dev.net_cfg.get("gw"):
                t.append("\n         ")
                t.append(f"brána {dev.net_cfg['gw']} · {prefix_of(dev.net_cfg.get('netmask') or '')}",
                         style="#808080")
        return t

    def rows(self, dev: ShellyDevice) -> list[tuple[str, tuple]]:
        rows = []
        for c in dev.components:
            state = onoff(c.on) if c.on is not None else Text("")
            if c.state:
                if state.plain:
                    state.append(" ")
                state.append(c.state)
            if c.switchable:
                state.append(timer_text(c), style="#55ffff")
            rows.append((c.key, (
                Text(KIND_LABEL.get(c.kind, c.kind)),
                Text(str(c.idx)),
                state,
                power_text(c.power),
                Text(c.name),
                Text(fmt_energy(c.energy), justify="right"),
            )))
        return rows

    def item(self, dev: ShellyDevice, key: str) -> Optional[Component]:
        return next((c for c in dev.components if c.key == key), None)

    def raw_data(self, dev: ShellyDevice, comp: Optional[Component]) -> tuple[str, Any]:
        if comp is None:
            return f"{dev.title} ({dev.host})", {"info": dev.raw_info, "status": dev.raw_status,
                                                 "config": dev.raw_config}
        if dev.gen >= 2:
            data = {"status": dev.raw_status.get(comp.key), "config": dev.raw_config.get(comp.key)}
        else:
            sect, _, i = comp.key.partition("/")
            st = dev.raw_status.get(sect)
            data = st[int(i)] if isinstance(st, list) and i.isdigit() and int(i) < len(st) else st
        return f"{dev.title} - {comp.key}", data

    def menu_control(self, dev: ShellyDevice, comp: Optional[Component], tgt: str) -> list[MenuItem]:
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

    def tick(self, devs: list[ShellyDevice]) -> tuple[bool, list[Device]]:
        """Odpočet běžících časovačů; po doběhnutí se zařízení hned obnoví."""
        now = time.time()
        running = False
        expired: list[Device] = []
        for d in devs:
            for c in d.components:
                if c.timer_end:
                    running = True
                    if c.timer_end <= now:
                        c.timer_end = 0.0
                        if d not in expired:
                            expired.append(d)
        return running, expired

    def timer_pending(self, dev: ShellyDevice) -> bool:
        return any(c.timer_end for c in dev.components) or any(c.on and c.auto_off for c in dev.components)

    # ------------------------------------------------------------------ akce
    async def _switch(self, dev: ShellyDevice, comp: Component, on: Optional[bool]) -> None:
        if dev.gen >= 2:
            ns = GEN2_SWITCH_NS[comp.kind]
            if on is None:
                await self.rpc(dev, f"{ns}.Toggle", {"id": comp.idx})
            else:
                await self.rpc(dev, f"{ns}.Set", {"id": comp.idx, "on": on})
        else:
            turn = "toggle" if on is None else ("on" if on else "off")
            await self.get(dev, f"{comp.path or '/relay'}/{comp.idx}", {"turn": turn})

    async def switch_item(self, dev: ShellyDevice, comp: Component, on: Optional[bool]) -> None:
        if comp.switchable:
            label = "Přepnout" if on is None else ("Zapnout" if on else "Vypnout")
            await self.app.run_on([dev], f"{label} {comp.label}", lambda d: self._switch(d, comp, on))
        elif comp.is_cover:
            action = cover_toggle_action(comp.state) if on is None else ("open" if on else "close")
            await self.app.run_on([dev], f"Roleta: {action}", lambda d: self.cover(d, comp, action))
        else:
            self.app.bell()

    async def switch_devices(self, devs: list[ShellyDevice], on: Optional[bool]) -> None:
        devs = [d for d in devs if d.switches or d.gen == 0]
        if not devs:
            self.app.set_status("Vybrané zařízení nemá spínatelné výstupy.")
            return

        async def do(d: ShellyDevice) -> None:
            target = on if on is not None else not any(c.on for c in d.switches)
            await asyncio.gather(*(self._switch(d, c, target) for c in d.switches))

        label = "Přepnout" if on is None else ("Zapnout" if on else "Vypnout")
        await self.app.run_on(devs, label, do)

    def covers(self, dev: ShellyDevice) -> list[Component]:
        return dev.covers

    async def cover(self, dev: ShellyDevice, comp: Component, action: str) -> None:
        """action: open | close | stop"""
        if dev.gen >= 2:
            await self.rpc(dev, f"Cover.{action.capitalize()}", {"id": comp.idx})
        else:
            await self.get(dev, f"/roller/{comp.idx}", {"go": action})

    async def reboot(self, dev: ShellyDevice) -> None:
        if dev.gen >= 2:
            await self.rpc(dev, "Shelly.Reboot")
        else:
            await self.get(dev, "/reboot")

    async def install_update(self, dev: ShellyDevice) -> None:
        if dev.gen >= 2:
            await self.rpc(dev, "Shelly.Update", {"stage": "stable"})
        else:
            await self.get(dev, "/ota", {"update": "true"})

    async def check_updates(self, dev: ShellyDevice) -> None:
        if dev.gen >= 2:
            await self.rpc(dev, "Shelly.CheckForUpdate")
        else:
            await self.get(dev, "/ota/check")
        await asyncio.sleep(3)  # zařízení se ptá serveru Shelly - výsledek bude ve stavu za chvíli

    def rename_prompt(self, dev: ShellyDevice) -> tuple[str, str, str]:
        return "Přejmenovat zařízení", f"{dev.id or dev.host}:", dev.name

    async def rename_device(self, dev: ShellyDevice, name: str) -> None:
        if dev.gen >= 2:
            await self.rpc(dev, "Sys.SetConfig", {"config": {"device": {"name": name}}})
        else:
            await self.get(dev, "/settings", {"name": name})

    def rename_item_prompt(self, dev: ShellyDevice, comp: Component) -> Optional[tuple[str, str, str]]:
        return "Přejmenovat komponentu", f"{KIND_LABEL.get(comp.kind, comp.kind)} {comp.idx}:", comp.name

    async def rename_item(self, dev: ShellyDevice, comp: Component, name: str) -> None:
        if dev.gen >= 2:
            ns = GEN2_SWITCH_NS.get(comp.kind) or comp.kind.capitalize()
            await self.rpc(dev, f"{ns}.SetConfig", {"id": comp.idx, "config": {"name": name}})
        else:
            base = {"switch": "relay", "cover": "roller", "light": "light"}.get(comp.kind)
            if not base:
                raise ShellyError("tuto komponentu nelze u Gen1 přejmenovat")
            await self.get(dev, f"/settings/{base}/{comp.idx}", {"name": name})

    async def set_ipv4(self, dev: ShellyDevice, mode: str, ip: str = "", netmask: str = "", gw: str = "",
                       dns: str = "") -> bool:
        """Nastaví IPv4 na aktivním rozhraní (mode = dhcp | static). Vrací True, pokud je nutný restart."""
        static = mode == "static"
        if dev.gen >= 2:
            cfg: dict[str, Any] = {"ipv4mode": mode}
            if static:
                cfg.update(ip=ip, netmask=netmask, gw=gw or None, nameserver=dns or None)
            if dev.net_iface == "eth":
                res = await self.rpc(dev, "Eth.SetConfig", {"config": cfg})
            else:
                res = await self.rpc(dev, "WiFi.SetConfig", {"config": {"sta": cfg}})
            return bool(isinstance(res, dict) and res.get("restart_required"))
        params = {"ipv4_method": mode}
        if static:
            params.update(ip=ip, netmask=netmask, gw=gw)
            if dns:
                params["dns"] = dns
        await self.get(dev, "/settings/sta", params)
        return False

    async def network(self, dev: ShellyDevice, item: Any) -> None:
        if not dev.ok or not dev.net_iface:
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
        mode = res["mode"]
        if mode == "dhcp":
            if dev.ipv4mode == "dhcp":
                self.app.set_status("Beze změny - zařízení už používá DHCP.")
                return
            msg = (f"Přepnout {dev.title} na DHCP?\n\nZařízení může dostat jinou IP adresu. "
                   "Pokud ze seznamu zmizí, najde ho hledání (F3).")
        else:
            msg = (f"Nastavit {dev.title} statickou IP?\n\n"
                   f"  IP:    {res['ip']}\n  maska: {res['netmask']}\n"
                   f"  brána: {res['gw'] or '-'}\n  DNS:   {res['dns'] or '-'}\n\n"
                   "Chybné nastavení může zařízení odpojit ze sítě\n(pak pomůže jen reset nebo AP režim).")
            if res["ip"] != cur_ip:
                msg += f"\n\nAdresa se změní z {cur_ip} na {res['ip']}."
        if not await self.app.confirm("Nastavení sítě", msg):
            return

        restart = False
        try:
            restart = await self.set_ipv4(dev, mode, res.get("ip", ""), res.get("netmask", ""), res.get("gw", ""),
                                          res.get("dns", ""))
        except httpx.HTTPError:
            pass  # spojení se při změně adresy často přeruší - ověříme níže
        except Exception as e:  # noqa: BLE001
            self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
            return
        if mode == "static":
            self.app.rehost(dev, res["ip"])
        await self.app.wait_back(dev, delay=3)
        if restart and await self.app.confirm("Restart", f"Změna vyžaduje restart. Restartovat {dev.title}?"):
            await self.app.run_on([dev], "Restart", self.reboot, delay=0)


    # ------------------------------------------------------------------ analýza
    def audit(self, dev: ShellyDevice) -> list[tuple[int, str, str]]:
        if dev.raw_info and not dev.auth_en:
            return [(3, "bez hesla - kdokoli v síti může zařízení ovládat i přenastavit",
                     "zapnout ochranu heslem: web Shelly → Settings → Authentication (nebo aplikace)")]
        return []

    async def raw(self, dev: ShellyDevice, command: str) -> Any:
        """Gen1/Gen2: '/cesta?x=y' -> HTTP GET; Gen2: 'Metoda.Jmeno {json}' -> RPC."""
        await self.prepare(dev)
        command = command.strip()
        if command.startswith("/") or command.startswith("http"):
            path = command.split(dev.host, 1)[-1] if command.startswith("http") else command
            return await self.get(dev, path)
        if dev.gen < 2:
            raise ShellyError("Gen1 zařízení: zadejte cestu, např. /status nebo /relay/0?turn=on")
        method, _, rest = command.partition(" ")
        try:
            params = json.loads(rest) if rest.strip() else None
        except json.JSONDecodeError as e:
            raise ShellyError(f"neplatný JSON parametrů: {e}") from None
        return await self.rpc(dev, method, params)
