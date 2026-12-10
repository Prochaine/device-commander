"""Hikvision (IP kamery, NVR, DVR) přes ISAPI (HTTP, digest přihlášení, XML).

Pozor: Hikvision po několika chybných přihlášeních zamkne účet / IP na desítky minut. Ovladač proto
stejné odmítnuté údaje znovu neposílá (ani při automatické obnově) a cizí hesla zkusí nejvýš dvakrát.
"""

from __future__ import annotations

import asyncio
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import LBL, fmt_uptime
from .base import AuthRequired, Credentials, Device, DeviceError, Driver, MenuItem, split_host


class HikError(DeviceError):
    pass


# ====================================================================== XML
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xfind(el: Optional[ET.Element], path: str) -> Optional[ET.Element]:
    for part in path.split("/"):
        if el is None:
            return None
        el = next((c for c in el if _local(c.tag) == part), None)
    return el


def xtext(el: Optional[ET.Element], path: str, default: str = "") -> str:
    e = xfind(el, path)
    return (e.text or "").strip() if e is not None and e.text else default


def xall(el: Optional[ET.Element], name: str) -> list[ET.Element]:
    return [] if el is None else [c for c in el.iter() if _local(c.tag) == name]


def xset(el: ET.Element, path: str, value: str) -> None:
    """Nastaví text prvku podle cesty; chybějící prvky vytvoří (ve stejném jmenném prostoru)."""
    ns = el.tag[:el.tag.index("}") + 1] if el.tag.startswith("{") else ""
    for part in path.split("/"):
        nxt = next((c for c in el if _local(c.tag) == part), None)
        if nxt is None:
            nxt = ET.SubElement(el, ns + part)
        el = nxt
    el.text = value


def xdel(el: ET.Element, name: str) -> None:
    for c in list(el):
        if _local(c.tag) == name:
            el.remove(c)


def xml_bytes(el: ET.Element) -> bytes:
    if el.tag.startswith("{"):
        ET.register_namespace("", el.tag[1:el.tag.index("}")])
    return ET.tostring(el, encoding="utf-8", xml_declaration=True)


def xml_dict(el: ET.Element) -> Any:
    """XML -> slovník (pro surová data a příkazovou řádku)."""
    kids = list(el)
    if not kids:
        return (el.text or "").strip()
    out: dict[str, Any] = {}
    for c in kids:
        k, v = _local(c.tag), xml_dict(c)
        if k in out:
            if not isinstance(out[k], list):
                out[k] = [out[k]]
            out[k].append(v)
        else:
            out[k] = v
    return out


def _f(v: str) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ====================================================================== model
@dataclass
class HikChannel:
    key: str
    id: str
    name: str
    type: str
    online: Optional[bool]
    info: str
    path: str  # ISAPI cesta kanálu (pro přejmenování)
    raw: dict = field(default_factory=dict)


@dataclass
class HikDisk:
    key: str
    id: str
    name: str
    status: str
    capacity: Optional[float]  # MB
    free: Optional[float]  # MB
    raw: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status.lower() in ("ok", "idle", "sleeping", "sleep", "normal")


@dataclass
class HikvisionDevice(Device):
    kind: ClassVar[str] = "hikvision"
    name: str = ""
    model: str = ""
    serial: str = ""
    dev_type: str = ""
    firmware: str = ""
    build: str = ""
    cpu: Optional[float] = None
    mem_used: Optional[float] = None  # MB
    mem_free: Optional[float] = None
    uptime: Optional[int] = None
    channels: list[HikChannel] = field(default_factory=list)
    disks: list[HikDisk] = field(default_factory=list)
    nvr: bool = False
    ip_mode: str = ""  # dhcp | static
    net: dict = field(default_factory=dict)
    time_mode: str = ""
    drift: Optional[float] = None  # s, čas zařízení - čas tohoto počítače
    new_fw: str = ""
    update_msg: str = ""
    upgrade_percent: Optional[int] = None
    raw: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.name or self.host

    @property
    def model_name(self) -> str:
        return self.model

    @property
    def fw_version(self) -> str:
        return self.firmware + (f" {self.build}" if self.build else "")

    @property
    def fw_available(self) -> str:
        return self.new_fw


# ====================================================================== ovladač
HIK_MARKERS = ("hikvision", "doc/page/login", "app-webs", "dvrdvs-webs", "dnvrs-webs", "ip camera", "ds-", "ids-",
               "hik")
DISK_STATUS = {"ok": "v pořádku", "idle": "nečinný", "sleeping": "spí", "unformatted": "NEFORMÁTOVANÝ",
               "error": "CHYBA", "smartfailed": "SMART CHYBA", "mismatch": "nesouhlasí", "offline": "offline",
               "notexist": "chybí", "formating": "formátuje se", "reparing": "opravuje se"}


class HikvisionDriver(Driver):
    kind = "hikvision"
    label = "Hikvision"
    device_cls = HikvisionDevice
    detail_title = "Kanály a disky"
    columns = [("Položka", "name"), ("Typ", "type"), ("Stav", "state"), ("Info", "info")]
    refresh_interval = 15.0
    update_timeout = 900
    update_note = "Kamera / záznamník se během aktualizace restartuje (několik minut bez obrazu i záznamu)."
    cmd_help = "GET /ISAPI/System/status, GET /ISAPI/System/time, PUT /ISAPI/System/reboot"
    help = """\
[b #ffff55]Hikvision[/] (kamery, NVR, DVR přes ISAPI; uživatel admin, digest přihlášení)
  v detailu kanály (u NVR i stav IP kamer) a disky; v informacích odchylka hodin
  [b]F2[/]             jméno zařízení, v detailu jméno kanálu
  [b]i[/], [b]Enter[/]       náhled kamery (v detailu vybraný kanál; i kliknutím myší)
  [b]F5[/]             online aktualizace (jen zařízení, která ji umí a mají přístup k internetu)
  [b]:[/]              [i]GET /ISAPI/System/status[/], [i]PUT /ISAPI/cesta <xml…>[/]
  Po několika chybných heslech Hikvision zamkne přihlášení - odmítnuté údaje se proto znovu nezkouší.
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._timeout = 6.0
        self._http = httpx.AsyncClient(timeout=self._timeout, verify=False, headers={"User-Agent": "lc"},
                                       limits=httpx.Limits(max_connections=32, max_keepalive_connections=8))
        self._auth: dict[tuple, httpx.DigestAuth] = {}
        self._bad: dict[str, tuple[str, str]] = {}  # host -> odmítnuté údaje (neposílat znovu)
        self._tries: dict[str, int] = {}  # host -> počet automatických pokusů o cizí heslo

    async def aclose(self) -> None:
        await self._http.aclose()

    def forget(self, dev: Device) -> None:
        self._bad.pop(dev.host, None)
        self._tries.pop(dev.host, None)
        for k in [k for k in self._auth if k[0] == dev.host]:
            del self._auth[k]

    @staticmethod
    def _base(host: str) -> str:
        scheme, addr, port = split_host(host)
        return f"{scheme or 'http'}://{addr}" + (f":{port}" if port else "")

    async def request(self, dev: Device, method: str, path: str, body: Optional[bytes] = None,
                      cred: Optional[Credentials] = None, timeout: Optional[float] = None) -> Optional[ET.Element]:
        r = await self._send(dev, method, path, body, cred, timeout)
        el = None
        if r.content.strip().startswith(b"<"):
            try:
                el = ET.fromstring(r.content)
            except ET.ParseError:
                el = None
        if el is not None and _local(el.tag) == "ResponseStatus":
            code = xtext(el, "statusCode")
            if code not in ("1", "7", ""):
                sub = xtext(el, "subStatusCode")
                raise HikError(f"{xtext(el, 'statusString') or 'chyba'}" + (f" ({sub})" if sub else ""))
        elif r.status_code >= 400:
            raise HikError(f"HTTP {r.status_code}")
        return el

    async def _send(self, dev: Device, method: str, path: str, body: Optional[bytes] = None,
                    cred: Optional[Credentials] = None, timeout: Optional[float] = None) -> httpx.Response:
        """HTTP dotaz s digest přihlášením a ochranou proti zamčení účtu."""
        cred = cred or self.credentials(dev)
        key = (cred.user or "admin", cred.password)
        if not cred.password:
            raise AuthRequired("vyžaduje heslo (klávesa p)")
        if self._bad.get(dev.host) == key:
            raise AuthRequired("špatné jméno nebo heslo (zadejte znovu klávesou p)")
        auth = self._auth.setdefault((dev.host, *key), httpx.DigestAuth(*key))
        r = await self._http.request(method, self._base(dev.host) + path, content=body, auth=auth,
                                     headers={"Content-Type": "application/xml"} if body else None,
                                     timeout=timeout or self._timeout)
        if r.status_code == 401:
            self._bad[dev.host] = key
            self._auth.pop((dev.host, *key), None)
            locked = "lock" in r.text.lower()
            raise AuthRequired("přihlášení zamčené po chybných pokusech - zkuste později" if locked
                               else "špatné jméno nebo heslo")
        return r

    async def probe(self, host: str, timeout: Optional[float] = None) -> HikvisionDevice:
        dev = HikvisionDevice(host=host.rstrip("/"))
        base = self._base(dev.host)
        try:
            r = await self._http.get(base + "/ISAPI/System/deviceInfo", timeout=timeout or 4.0)
        except httpx.HTTPError as e:
            raise HikError(str(e) or type(e).__name__) from None
        if r.status_code == 200 and b"DeviceInfo" in r.content:
            parse_info(dev, ET.fromstring(r.content))
            dev.online = True
            return dev
        challenge = r.headers.get("www-authenticate", "").lower()
        if r.status_code != 401 or "digest" not in challenge and "basic" not in challenge:
            raise HikError("není Hikvision")
        marks = challenge + " " + r.headers.get("server", "").lower()
        if not any(m in marks for m in HIK_MARKERS):
            try:
                home = await self._http.get(base + "/", timeout=timeout or 4.0, follow_redirects=True)
                marks += " " + home.text[:4000].lower() + " " + home.headers.get("server", "").lower()
            except httpx.HTTPError:
                pass
            if not any(m in marks for m in HIK_MARKERS):
                raise HikError("není Hikvision")
        dev.online, dev.needs_auth, dev.error = True, True, "vyžaduje heslo"
        return dev

    async def _opt(self, dev: Device, path: str) -> Optional[ET.Element]:
        """Volitelný dotaz: chyba / nepodporováno = None (přihlášení ale propadne dál)."""
        try:
            return await self.request(dev, "GET", path)
        except (HikError, httpx.HTTPError):
            return None

    async def refresh(self, dev: HikvisionDevice) -> None:
        try:
            info = await self.request(dev, "GET", "/ISAPI/System/deviceInfo")
            if info is None or _local(info.tag) != "DeviceInfo":
                raise HikError("neočekávaná odpověď (není Hikvision?)")
            parse_info(dev, info)
            status, storage, tm, proxy, proxy_st, streams, ipaddr, upg = await asyncio.gather(
                self._opt(dev, "/ISAPI/System/status"), self._opt(dev, "/ISAPI/ContentMgmt/Storage"),
                self._opt(dev, "/ISAPI/System/time"), self._opt(dev, "/ISAPI/ContentMgmt/InputProxy/channels"),
                self._opt(dev, "/ISAPI/ContentMgmt/InputProxy/channels/status"),
                self._opt(dev, "/ISAPI/Streaming/channels"),
                self._opt(dev, "/ISAPI/System/Network/interfaces/1/ipAddress"),
                self._opt(dev, "/ISAPI/System/onlineUpgrade/status") if dev.updating_since else asyncio.sleep(0))
            parse_status(dev, status)
            parse_storage(dev, storage)
            parse_time(dev, tm)
            parse_channels(dev, proxy, proxy_st, streams)
            parse_ip(dev, ipaddr)
            if isinstance(upg, ET.Element):
                pct = xtext(upg, "percent")
                dev.upgrade_percent = int(pct) if pct.isdigit() else None
            dev.raw = {"deviceInfo": xml_dict(info), "status": xml_dict(status) if status is not None else {},
                       "time": xml_dict(tm) if tm is not None else {}}
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
            self._tries.pop(dev.host, None)
        except AuthRequired as e:
            dev.online, dev.needs_auth, dev.error = True, True, str(e)
        except (httpx.HTTPError, HikError, ET.ParseError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__

    async def check_login(self, dev: HikvisionDevice, cred: Credentials) -> Optional[bool]:
        if not cred.password:
            return False
        if self._bad.get(dev.host) == (cred.user or "admin", cred.password):
            return False
        # automatické zkoušení hesel z jiných zařízení: nejvýš 2 pokusy, ať se účet nezamkne
        if self._tries.get(dev.host, 0) >= 2:
            return None
        self._tries[dev.host] = self._tries.get(dev.host, 0) + 1
        try:
            await self.request(dev, "GET", "/ISAPI/System/deviceInfo", cred=cred)
            self._tries.pop(dev.host, None)
            return True
        except AuthRequired:
            return False
        except (httpx.HTTPError, HikError):
            return None

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: HikvisionDevice) -> Text:
        if dev.upgrade_percent is not None and dev.updating_since:
            return Text(f"aktualizace {dev.upgrade_percent} %", style="bold #ffff55")
        bad = [d for d in dev.disks if not d.ok]
        if bad:
            return Text(f"DISK: {DISK_STATUS.get(bad[0].status.lower(), bad[0].status)}", style="bold #ff5555")
        if dev.nvr:
            on = sum(1 for c in dev.channels if c.online)
            return Text(f"{on}/{len(dev.channels)} kamer", style="#55ff55" if on == len(dev.channels)
                        else "bold #ffff55")
        return Text("online", style="#55ff55")

    def load(self, dev: HikvisionDevice) -> Text:
        if dev.cpu is None:
            return Text("")
        return Text(f"CPU {dev.cpu:.0f} %", style="bold #ff5555" if dev.cpu >= 85 else "", justify="right")

    def info(self, dev: HikvisionDevice) -> Text:
        t = Text()
        t.append("Model:    ", LBL)
        t.append(f"{dev.model or '?'}" + (f" ({dev.dev_type})" if dev.dev_type else "") + "\n")
        if dev.serial:
            t.append("S/N:      ", LBL)
            t.append(dev.serial + "\n")
        t.append("MAC:      ", LBL)
        t.append(f"{dev.mac or '?'}\n")
        t.append("Adresa:   ", LBL)
        t.append(f"{self._base(dev.host)}" + (f"  ({'DHCP' if dev.ip_mode == 'dhcp' else 'statická'})"
                                               if dev.ip_mode else "") + "\n")
        t.append("Firmware: ", LBL)
        t.append(f"{dev.fw_version or '?'}\n")
        if dev.new_fw:
            t.append("Nový FW:  ", LBL)
            t.append(f"{dev.new_fw}  (F5)\n", style="bold #ffff55")
        if dev.ok:
            t.append("Běží:     ", LBL)
            t.append(fmt_uptime(dev.uptime) if dev.uptime is not None else "?")
            if dev.cpu is not None:
                t.append(f" · CPU {dev.cpu:.0f} %")
            if dev.mem_used is not None and dev.mem_free is not None:
                t.append(f" · paměť {dev.mem_used:.0f} / {dev.mem_used + dev.mem_free:.0f} MB")
            t.append("\n")
            if dev.drift is not None:
                t.append("Čas:      ", LBL)
                mode = {"ntp": "NTP", "manual": "ručně", "satellite": "GPS"}.get(dev.time_mode.lower(),
                                                                                 dev.time_mode)
                if abs(dev.drift) < 10:
                    t.append(f"přesný ({mode})")
                else:
                    t.append(f"rozchází se o {fmt_drift(dev.drift)} ({mode})", style="bold #ffff55")
        return t

    def rows(self, dev: HikvisionDevice) -> list[tuple[str, tuple]]:
        rows = []
        for c in dev.channels:
            st = (Text("online", style="bold #55ff55") if c.online else Text("OFFLINE", style="bold #ff5555")
                  ) if c.online is not None else Text("")
            rows.append((c.key, (Text(c.name), Text(c.type), st, Text(c.info))))
        for d in dev.disks:
            st = Text(DISK_STATUS.get(d.status.lower(), d.status), style="" if d.ok else "bold #ff5555")
            info = ""
            if d.capacity:
                used = 100 - (d.free or 0) * 100 / d.capacity
                size = (f"{d.capacity / 1024 / 1024:.1f} TB" if d.capacity >= 1024 * 1024
                        else f"{d.capacity / 1024:.0f} GB")
                info = f"{size}, zaplněno {used:.0f} %"
            rows.append((d.key, (Text(d.name), Text("disk"), st, Text(info))))
        return rows

    def item(self, dev: HikvisionDevice, key: str) -> Any:
        return next((c for c in dev.channels if c.key == key), None) or next(
            (d for d in dev.disks if d.key == key), None)

    def raw_data(self, dev: HikvisionDevice, item: Any) -> tuple[str, Any]:
        if item is None:
            return f"{dev.title} ({dev.host})", dev.raw
        return f"{dev.title} - {item.name}", item.raw

    def menu_control(self, dev: HikvisionDevice, item: Any, tgt: str) -> list[MenuItem]:
        return []

    # ------------------------------------------------------------------ akce
    async def switch_item(self, dev: HikvisionDevice, item: Any, on: Optional[bool]) -> None:
        self.app.set_status("Hikvision: kanály se nepřepínají; F2 = přejmenovat, v = surová data.")

    async def switch_devices(self, devs: list[HikvisionDevice], on: Optional[bool]) -> None:
        self.app.set_status("Hikvision: nelze přepínat - Enter = kanály a disky.")

    async def reboot(self, dev: HikvisionDevice) -> None:
        await self.request(dev, "PUT", "/ISAPI/System/reboot")

    async def check_updates(self, dev: HikvisionDevice) -> None:
        dev.new_fw, dev.update_msg = "", ""
        try:
            el = await self.request(dev, "GET", "/ISAPI/System/onlineUpgrade/version?check=true", timeout=30)
        except HikError as e:
            dev.update_msg = f"online aktualizaci nepodporuje ({e}) - firmware nahrajte ve webovém rozhraní"
            return
        new = xtext(el, "newVersion")
        if new and new.split()[0].lower() not in dev.firmware.lower():
            dev.new_fw = new
        else:
            dev.update_msg = "aktuální (podle serveru Hikvision)"

    def update_status(self, dev: HikvisionDevice) -> str:
        return dev.update_msg or "aktuální"

    async def install_update(self, dev: HikvisionDevice) -> None:
        if not dev.new_fw:
            raise HikError("žádná nová verze")
        await self.request(dev, "PUT", "/ISAPI/System/onlineUpgrade/upgrade", timeout=30)
        dev.new_fw = ""

    def rename_prompt(self, dev: HikvisionDevice) -> tuple[str, str, str]:
        return "Přejmenovat zařízení", f"{dev.model} {dev.serial[-9:]}:", dev.name

    async def _put_name(self, dev: HikvisionDevice, path: str, field_name: str, name: str) -> None:
        el = await self.request(dev, "GET", path)
        if el is None:
            raise HikError("nelze načíst nastavení")
        xset(el, field_name, name)
        await self.request(dev, "PUT", path, xml_bytes(el))

    async def rename_device(self, dev: HikvisionDevice, name: str) -> None:
        await self._put_name(dev, "/ISAPI/System/deviceInfo", "deviceName", name)

    def rename_item_prompt(self, dev: HikvisionDevice, item: Any) -> Optional[tuple[str, str, str]]:
        if not isinstance(item, HikChannel):
            return None
        return "Přejmenovat kanál", f"kanál {item.id}:", item.name

    async def rename_item(self, dev: HikvisionDevice, item: HikChannel, name: str) -> None:
        await self._put_name(dev, item.path, "name", name)

    async def network(self, dev: HikvisionDevice, item: Any) -> None:
        path = "/ISAPI/System/Network/interfaces/1/ipAddress"
        if not dev.ok:
            self.app.set_status("Nastavení sítě nelze načíst (zařízení je offline nebo chybí heslo).")
            return
        el = await self.request(dev, "GET", path)
        if el is None:
            self.app.set_status("Zařízení nastavení sítě přes ISAPI nevrátilo.")
            return
        cur_ip = xtext(el, "ipAddress") or dev.address
        mode = "dhcp" if xtext(el, "addressingType") == "dynamic" else "static"
        defaults = self.app.net_defaults({"ip": cur_ip, "netmask": xtext(el, "subnetMask"),
                                          "gw": xtext(el, "DefaultGateway/ipAddress"),
                                          "dns": xtext(el, "PrimaryDNS/ipAddress")})
        res = await self.app.network_dialog(f"Síť - {dev.title}", "LAN 1", mode, defaults)
        if not res:
            return
        if res["mode"] == "dhcp":
            if mode == "dhcp":
                self.app.set_status("Beze změny - zařízení už používá DHCP.")
                return
            msg = (f"Přepnout {dev.title} na DHCP?\n\nMůže dostat jinou IP adresu; pokud ze seznamu zmizí,\n"
                   "najde ho hledání (F3 - SADP).")
            xset(el, "addressingType", "dynamic")
        else:
            msg = (f"Nastavit {dev.title} statickou IP?\n\n  IP:    {res['ip']}\n  maska: {res['netmask']}\n"
                   f"  brána: {res['gw'] or '-'}\n  DNS:   {res['dns'] or '-'}\n\n"
                   "Chybné nastavení zařízení odpojí (pak pomůže SADP nebo reset).")
            if res["ip"] != cur_ip:
                msg += f"\n\nAdresa se změní z {cur_ip} na {res['ip']}."
            xset(el, "addressingType", "static")
            xset(el, "ipAddress", res["ip"])
            xset(el, "subnetMask", res["netmask"])
            if res["gw"]:
                xset(el, "DefaultGateway/ipAddress", res["gw"])
            if res["dns"]:
                xset(el, "PrimaryDNS/ipAddress", res["dns"])
        if not await self.app.confirm("Nastavení sítě", msg):
            return
        reboot = False
        try:
            resp = await self.request(dev, "PUT", path, xml_bytes(el))
            reboot = xtext(resp, "statusCode") == "7"
            if reboot:
                await self.request(dev, "PUT", "/ISAPI/System/reboot")
        except httpx.HTTPError:
            pass  # adresa se změnila hned - ověříme níže
        except Exception as e:  # noqa: BLE001
            self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
            return
        if res["mode"] == "static":
            self.app.rehost(dev, res["ip"])
        await self.app.wait_back(dev, delay=90 if reboot else 8)


    # ------------------------------------------------------------------ analýza
    def audit(self, dev: HikvisionDevice) -> list[tuple[int, str, str]]:
        out: list[tuple[int, str, str]] = []
        if dev.error.startswith("neaktivované"):
            out.append((3, "zařízení není aktivované (bez hesla) - kdokoli ho může aktivovat a převzít",
                        "aktivovat se silným heslem (SADP nebo webové rozhraní)"))
        for d in dev.disks:
            if not d.ok:
                out.append((3, f"disk {d.name}: {DISK_STATUS.get(d.status.lower(), d.status)} - hrozí ztráta záznamů",
                             "vyměnit / naformátovat disk"))
        for c in dev.channels:
            if c.online is False:
                out.append((2, f"kamera {c.name} ({c.info}) je offline", "zkontrolovat napájení (PoE) a kabel"))
        if dev.drift is not None and abs(dev.drift) >= 60:
            out.append((2, f"hodiny se rozcházejí o {fmt_drift(dev.drift)} - záznamy mají špatný čas",
                        "zapnout NTP: Configuration → System → Time Settings"))
        return out

    # ------------------------------------------------------------------ náhled kamery
    def cameras(self, dev: HikvisionDevice) -> list[tuple[str, str]]:
        return [(c.key, f"{c.name}" + (" (offline)" if c.online is False else "")) for c in dev.channels]

    async def snapshot(self, dev: HikvisionDevice, key: str) -> bytes:
        ch = next((c for c in dev.channels if c.key == key), None)
        if ch is None:
            raise HikError("kanál nenalezen")
        # hlavní proud kanálu N = streaming kanál N01 (u NVR i pro IP kamery)
        r = await self._send(dev, "GET", f"/ISAPI/Streaming/channels/{ch.id}01/picture", timeout=10)
        if r.status_code >= 400 or not r.headers.get("content-type", "").startswith("image"):
            msg = ""
            if r.content.strip().startswith(b"<"):
                try:
                    el = ET.fromstring(r.content)
                    msg = xtext(el, "statusString") or xtext(el, "subStatusCode")
                except ET.ParseError:
                    pass
            raise HikError(f"snímek nelze získat: {msg or f'HTTP {r.status_code}'}"
                           + (" (kamera je offline)" if ch.online is False else ""))
        return r.content

    async def raw(self, dev: HikvisionDevice, command: str) -> Any:
        method, _, rest = command.strip().partition(" ")
        path, _, body = rest.strip().partition(" ")
        if not path.startswith("/"):
            raise HikError("zadejte: GET /ISAPI/System/status  nebo  PUT /ISAPI/cesta <xml…>")
        el = await self.request(dev, method.upper(), path, body.encode() if body.strip() else None, timeout=30)
        return xml_dict(el) if el is not None else "OK"


# ====================================================================== parsování
def fmt_drift(s: float) -> str:
    a = abs(s)
    txt = f"{a:.0f} s" if a < 120 else (f"{a / 60:.0f} min" if a < 7200 else f"{a / 3600:.1f} h")
    return ("+" if s > 0 else "-") + txt


def parse_info(dev: HikvisionDevice, el: ET.Element) -> None:
    dev.name = xtext(el, "deviceName")
    dev.model = xtext(el, "model")
    dev.serial = xtext(el, "serialNumber")
    dev.dev_type = xtext(el, "deviceType")
    dev.firmware = xtext(el, "firmwareVersion")
    dev.build = xtext(el, "firmwareReleasedDate")
    dev.mac = xtext(el, "macAddress").upper()
    dev.id = "hik-" + (dev.serial or dev.mac or dev.address)


def parse_status(dev: HikvisionDevice, el: Optional[ET.Element]) -> None:
    if el is None:
        return
    cpus = [v for v in (_f(e.text or "") for e in xall(el, "cpuUtilization")) if v is not None]
    dev.cpu = sum(cpus) / len(cpus) if cpus else None
    dev.mem_used = _f(xtext(el, "MemoryList/Memory/memoryUsage"))
    dev.mem_free = _f(xtext(el, "MemoryList/Memory/memoryAvailable"))
    up = xtext(el, "deviceUpTime")
    dev.uptime = int(up) if up.isdigit() else None


def parse_storage(dev: HikvisionDevice, el: Optional[ET.Element]) -> None:
    dev.disks = []
    for h in xall(el, "hdd"):
        i = xtext(h, "id")
        dev.disks.append(HikDisk(key=f"hdd.{i}", id=i, name=xtext(h, "hddName") or f"HDD {i}",
                                 status=xtext(h, "status"), capacity=_f(xtext(h, "capacity")),
                                 free=_f(xtext(h, "freeSpace")), raw=xml_dict(h)))


def parse_time(dev: HikvisionDevice, el: Optional[ET.Element]) -> None:
    if el is None:
        return
    dev.time_mode = xtext(el, "timeMode")
    lt = xtext(el, "localTime")
    try:
        t = datetime.fromisoformat(lt.replace("Z", "+00:00"))
        dev.drift = t.timestamp() - time.time()  # bez časové zóny = místní čas
    except ValueError:
        dev.drift = None


def parse_channels(dev: HikvisionDevice, proxy: Optional[ET.Element], proxy_st: Optional[ET.Element],
                   streams: Optional[ET.Element]) -> None:
    chans: list[HikChannel] = []
    online = {xtext(s, "id"): xtext(s, "online").lower() == "true" for s in xall(proxy_st, "InputProxyChannelStatus")}
    for c in xall(proxy, "InputProxyChannel"):
        i = xtext(c, "id")
        src = xfind(c, "sourceInputPortDescriptor")
        ip = xtext(src, "ipAddress")
        port = xtext(src, "managePortNo")
        info = ip + (f":{port}" if port and port not in ("80", "8000") else "")
        if xtext(src, "proxyProtocol"):
            info += f" ({xtext(src, 'proxyProtocol')})"
        chans.append(HikChannel(key=f"ch.{i}", id=i, name=xtext(c, "name") or f"D{i}", type="IP kamera",
                                online=online.get(i), info=info,
                                path=f"/ISAPI/ContentMgmt/InputProxy/channels/{i}", raw=xml_dict(c)))
    dev.nvr = bool(chans) or "nvr" in dev.dev_type.lower() or "dvr" in dev.dev_type.lower()
    if not chans:
        for s in xall(streams, "StreamingChannel"):
            sid = xtext(s, "id")
            if not sid.endswith("01"):  # jen hlavní proud
                continue
            ch = sid[:-2] or "1"
            v = xfind(s, "Video")
            w, h = xtext(v, "videoResolutionWidth"), xtext(v, "videoResolutionHeight")
            fps = _f(xtext(v, "maxFrameRate"))
            info = " ".join(x for x in (f"{w}×{h}" if w and h else "", xtext(v, "videoCodecType"),
                                        f"{fps / 100:.0f} fps" if fps else "") if x)
            chans.append(HikChannel(key=f"ch.{ch}", id=ch, name=xtext(s, "channelName") or f"Kamera {ch}",
                                    type="video", online=None, info=info,
                                    path=f"/ISAPI/System/Video/inputs/channels/{ch}", raw=xml_dict(s)))
    dev.channels = chans


def parse_ip(dev: HikvisionDevice, el: Optional[ET.Element]) -> None:
    if el is None:
        return
    dev.ip_mode = "dhcp" if xtext(el, "addressingType") == "dynamic" else "static"
    dev.net = {"ip": xtext(el, "ipAddress"), "netmask": xtext(el, "subnetMask"),
               "gw": xtext(el, "DefaultGateway/ipAddress"), "dns": xtext(el, "PrimaryDNS/ipAddress")}
