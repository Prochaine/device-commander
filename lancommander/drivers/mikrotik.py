"""MikroTik RouterOS: binární API (8728/8729, RouterOS 6 i 7) a REST API (RouterOS 7.1+)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import shlex
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import LBL, fmt_bytes, rate_text
from .base import AuthRequired, Client, Credentials, Device, DeviceError, Driver, MenuItem, ros_duration, split_host


class MikrotikError(DeviceError):
    pass


@dataclass
class Interface:
    id: str  # .id (např. "*1")
    name: str
    type: str = ""
    running: bool = False
    disabled: bool = False
    comment: str = ""
    mac: str = ""
    mtu: str = ""
    slave: bool = False  # port v bridge / bondingu
    addresses: list[str] = field(default_factory=list)  # IPv4 adresy "ip/prefix"
    dynamic_addr: bool = False  # adresa je z DHCP
    rx_rate: Optional[float] = None  # bit/s
    tx_rate: Optional[float] = None
    raw: dict = field(default_factory=dict)


@dataclass
class MikrotikDevice(Device):
    """host: "ip", "ip:port" nebo "api://ip:port", "api-ssl://ip", "http://ip", "https://ip"."""

    kind: ClassVar[str] = "mikrotik"
    proto: str = ""  # "api" | "api-ssl" | "http" | "https" (prázdné = zatím nezjištěno)
    identity: str = ""
    board: str = ""
    arch: str = ""
    platform: str = ""
    version: str = ""  # "7.15.3"
    channel: str = ""  # "stable"
    serial: str = ""
    fw_current: str = ""  # RouterBOOT
    fw_upgrade: str = ""
    new_version: str = ""  # dostupná verze RouterOS (po kontrole aktualizací)
    update_status: str = ""
    cpu_load: Optional[int] = None
    cpu_count: Optional[int] = None
    mem_free: Optional[int] = None
    mem_total: Optional[int] = None
    hdd_free: Optional[int] = None
    hdd_total: Optional[int] = None
    uptime: str = ""
    voltage: Optional[float] = None
    interfaces: list[Interface] = field(default_factory=list)
    raw: dict = field(default_factory=dict)
    counters: dict = field(default_factory=dict)  # .id -> (rx_byte, tx_byte, čas) pro výpočet rychlosti

    @property
    def title(self) -> str:
        return self.identity or self.id or self.host

    @property
    def model_name(self) -> str:
        return self.board or self.platform

    @property
    def fw_version(self) -> str:
        return self.version

    @property
    def fw_available(self) -> str:
        return self.new_version

    @property
    def fw_upgradable(self) -> bool:
        return bool(self.fw_upgrade and self.fw_current and self.fw_upgrade != self.fw_current)


def parse_host(host: str) -> tuple[str, str, Optional[int]]:
    """'api://1.2.3.4:8728' -> ('api', '1.2.3.4', 8728). Bez schématu se protokol odvodí z portu."""
    scheme, host, port = split_host(host)
    scheme = {"rest": "http", "api+ssl": "api-ssl", "apis": "api-ssl"}.get(scheme, scheme)
    if not scheme and port is not None:
        scheme = {API_PORT: "api", API_SSL_PORT: "api-ssl", 443: "https"}.get(port, "http")
    return scheme, host, port


UPDATE_CHANNELS = ["stable", "long-term", "testing", "development"]


def ros_version(v: str) -> tuple[int, ...]:
    """'7.16.2' -> (7, 16, 2, 2, 0); '7.17rc2' -> (7, 17, 0, 1, 2) - beta < rc < vydání."""
    import re

    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?(?:(beta|rc)(\d+))?", v.strip())
    if not m:
        return ()
    stage = {"beta": 0, "rc": 1}.get(m.group(4) or "", 2)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), stage, int(m.group(5) or 0))


def fmt_ros_uptime(s: str) -> str:
    """RouterOS '1w2d03:04:05' nebo '1w2d3h4m5s' -> '1w2d 3h4m'."""
    import re

    if not s:
        return "?"
    if ":" in s:
        return s.rsplit(":", 1)[0]
    return re.sub(r"(?<=[a-z])\d+s$", "", s)  # bez sekund


def iface_state(i: Interface) -> Text:
    if i.disabled:
        return Text("vypnuto", style="#808080")
    if i.running:
        return Text("běží", style="bold #55ff55")
    return Text("bez linky", style="#ff5555")


def cpu_text(load: Optional[int]) -> Text:
    if load is None:
        return Text("")
    style = "bold #ff5555" if load >= 80 else ("bold #ffff55" if load >= 40 else "")
    return Text(f"CPU {load} %", style=style, justify="right")


API_PORT, API_SSL_PORT = 8728, 8729

# Příkazy, které nejsou "print" - ostatní poslední segment cesty v příkazové řádce bereme jako menu.
COMMANDS = {
    "print", "set", "add", "remove", "enable", "disable", "unset", "reset", "move", "comment", "get", "find",
    "reboot", "shutdown", "install", "check-for-updates", "upgrade", "downgrade", "download", "monitor",
    "monitor-traffic", "ping", "reset-counters", "reset-counters-all", "release", "renew", "flush", "export",
    "save", "load", "make-static", "edit", "scan", "run", "cancel",
}


SUSPICIOUS = [
    (("fetch", "import"), "stahuje a spouští skript z internetu"),
    (("/user add",), "přidává uživatele"),
    (("/user set",), "mění uživatele / hesla"),
    (("socks",), "zapíná SOCKS proxy"),
    (("/ip proxy", "enabled=yes"), "zapíná web proxy"),
    (("/ip dns set", "servers="), "mění DNS servery"),
    (("/ip service set",), "mění přístup ke správě"),
    (("/system script add",), "vytváří další skripty"),
    (("mode=ftp",), "stahuje přes FTP"),
]


def suspicious_script(src: str) -> str:
    """Důvod podezření ("" = nic), podle typických vzorů škodlivých skriptů na napadených MikroTicích."""
    low = src.lower()
    return ", ".join(why for needles, why in SUSPICIOUS if all(n in low for n in needles))


WIFI_TYPES = ("wlan", "wifi", "wifiwave2", "cap")
# registrační tabulky Wi-Fi: RouterOS 6 / 7 (wireless), 7.13+ (wifi), 7.x wifiwave2, CAPsMAN v6
REG_TABLES = ("/interface/wireless/registration-table", "/interface/wifi/registration-table",
              "/interface/wifiwave2/registration-table", "/caps-man/registration-table")


def _dbm(v: Any) -> Optional[int]:
    """"-61@6Mbps", "-61", "-61dBm" -> -61"""
    m = re.match(r"\s*(-?\d+)", str(v or ""))
    return int(m[1]) if m else None


def _mbps(v: Any) -> Optional[float]:
    """"144.4Mbps-20MHz/2S/SGI", "866.6Mbps", "1.2Gbps" -> Mbit/s"""
    m = re.match(r"\s*([\d.]+)\s*([kMG]?)bps", str(v or ""))
    if not m:
        return None
    return float(m[1]) * {"k": 0.001, "": 1e-6, "M": 1, "G": 1000}[m[2]]


def _pair(v: Any) -> tuple[Optional[int], Optional[int]]:
    """"123,456" (tx,rx z pohledu AP) -> (123, 456)"""
    parts = str(v or "").split(",")
    try:
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None, None


def _bool(v: Any) -> bool:
    return str(v).lower() in ("true", "yes")


def _int(v: Any) -> Optional[int]:
    try:
        return int(str(v).split(".")[0])
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _one(rows: list[dict]) -> dict:
    return rows[0] if rows else {}


def _ros(v: Any) -> str:
    """Hodnota parametru pro RouterOS (bool -> yes/no)."""
    if isinstance(v, bool):
        return "yes" if v else "no"
    return str(v)


# ====================================================================== binární API
def _enc_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    if n < 0x4000:
        return (n | 0x8000).to_bytes(2, "big")
    if n < 0x200000:
        return (n | 0xC00000).to_bytes(3, "big")
    if n < 0x10000000:
        return (n | 0xE0000000).to_bytes(4, "big")
    return b"\xf0" + n.to_bytes(4, "big")


async def _read_len(r: asyncio.StreamReader) -> int:
    b = (await r.readexactly(1))[0]
    if b < 0x80:
        return b
    if b < 0xC0:
        return ((b & 0x3F) << 8) | (await r.readexactly(1))[0]
    if b < 0xE0:
        return ((b & 0x1F) << 16) | int.from_bytes(await r.readexactly(2), "big")
    if b < 0xF0:
        return ((b & 0x0F) << 24) | int.from_bytes(await r.readexactly(3), "big")
    return int.from_bytes(await r.readexactly(4), "big")


def encode_sentence(words: list[str]) -> bytes:
    out = bytearray()
    for w in words:
        b = w.encode("utf-8")
        out += _enc_len(len(b)) + b
    return bytes(out + b"\x00")


async def read_sentence(r: asyncio.StreamReader) -> list[str]:
    words = []
    while True:
        n = await _read_len(r)
        if n == 0:
            return words
        words.append((await r.readexactly(n)).decode("utf-8", errors="replace"))


def _attrs(words: list[str]) -> dict:
    d: dict[str, str] = {}
    for w in words:
        if w.startswith("="):
            k, _, v = w[1:].partition("=")
            d[k] = v
    return d


class ApiConnection:
    """Jedno přihlášené spojení na RouterOS API (příkazy se posílají postupně)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self.lock = asyncio.Lock()
        self.closed = False

    @classmethod
    async def open(cls, addr: str, port: int, use_ssl: bool, cred: Credentials, timeout: float) -> "ApiConnection":
        ctx = None
        if use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE  # routery mají většinou self-signed certifikát
        reader, writer = await asyncio.wait_for(asyncio.open_connection(addr, port, ssl=ctx), timeout)
        conn = cls(reader, writer)
        try:
            await conn.login(cred, timeout)
        except BaseException:
            conn.close()
            raise
        return conn

    async def login(self, cred: Credentials, timeout: float) -> None:
        try:
            _, done = await self.talk(["/login", f"=name={cred.user}", f"=password={cred.password}"], timeout)
            if "ret" in done:  # RouterOS < 6.43: challenge-response
                chal = bytes.fromhex(done["ret"])
                resp = hashlib.md5(b"\x00" + cred.password.encode() + chal).hexdigest()
                await self.talk(["/login", f"=name={cred.user}", f"=response=00{resp}"], timeout)
        except MikrotikError as e:
            if isinstance(e, AuthRequired) or "invalid user" in str(e) or "cannot log in" in str(e):
                raise AuthRequired() from None
            raise

    async def talk(self, words: list[str], timeout: float) -> tuple[list[dict], dict]:
        async with self.lock:
            if self.closed:
                raise MikrotikError("spojení je uzavřené")
            try:
                return await asyncio.wait_for(self._talk(words), timeout)
            except (asyncio.TimeoutError, OSError, asyncio.IncompleteReadError) as e:
                self.close()  # stav spojení je nejasný -> příště se připojíme znovu
                if isinstance(e, asyncio.TimeoutError):
                    raise MikrotikError("vypršel časový limit") from None
                raise MikrotikError("spojení přerušeno") from None

    async def _talk(self, words: list[str]) -> tuple[list[dict], dict]:
        self.writer.write(encode_sentence(words))
        await self.writer.drain()
        rows: list[dict] = []
        trap: Optional[str] = None
        while True:
            sent = await read_sentence(self.reader)
            if not sent:
                continue
            kind, attrs = sent[0], _attrs(sent[1:])
            if kind == "!re":
                rows.append(attrs)
            elif kind == "!trap":
                trap = attrs.get("message", "chyba")
            elif kind == "!fatal":
                self.close()
                raise MikrotikError(" ".join(sent[1:]) or "fatal")
            elif kind == "!done":
                if trap is not None:
                    raise MikrotikError(trap)
                return rows, attrs
            # "!empty" (RouterOS 7.18+) a jiné ignorujeme

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.writer.close()
            except Exception:  # noqa: BLE001
                pass


# ====================================================================== zpracování stavu
def parse_state(dev: MikrotikDevice, data: dict) -> None:
    dev.raw = data
    res = _one(data.get("resource", []))
    dev.version, _, ch = (res.get("version") or "").partition(" ")
    dev.channel = ch.strip("()") or dev.channel
    dev.board = res.get("board-name", "") or dev.board
    dev.arch = res.get("architecture-name", "")
    dev.platform = res.get("platform", "") or dev.platform
    dev.uptime = res.get("uptime", "")
    dev.cpu_load = _int(res.get("cpu-load"))
    dev.cpu_count = _int(res.get("cpu-count"))
    dev.mem_free, dev.mem_total = _int(res.get("free-memory")), _int(res.get("total-memory"))
    dev.hdd_free, dev.hdd_total = _int(res.get("free-hdd-space")), _int(res.get("total-hdd-space"))
    dev.identity = _one(data.get("identity", [])).get("name", "") or dev.identity

    rb = _one(data.get("routerboard", []))
    if _bool(rb.get("routerboard")):
        dev.serial = rb.get("serial-number", "")
        dev.fw_current = rb.get("current-firmware", "")
        dev.fw_upgrade = rb.get("upgrade-firmware", "")
        if rb.get("model"):
            dev.board = rb["model"] if not dev.board or dev.board == "x86" else dev.board

    # /system/health: RouterOS 7 = seznam {name, value, type}, RouterOS 6 = jeden záznam s hodnotami
    dev.temperature = dev.voltage = None
    temps: list[float] = []
    for h in data.get("health", []):
        items = [(h["name"], h.get("value"))] if "name" in h else list(h.items())
        for name, value in items:
            v = _float(value)
            if v is None:
                continue
            if "temperature" in name:
                temps.append(v)
            elif name == "voltage":
                dev.voltage = v
    dev.temperature = max(temps) if temps else None

    upd = _one(data.get("update", []))
    latest, installed = upd.get("latest-version", ""), upd.get("installed-version", "") or dev.version
    dev.new_version = latest if latest and installed and ros_version(latest) > ros_version(installed) else ""
    dev.update_status = upd.get("status", "")
    if latest and installed and ros_version(latest) < ros_version(installed):
        dev.update_status = f"v kanálu je jen starší {latest} (downgrade: /system package downgrade)"
    if upd.get("channel"):
        dev.channel = upd["channel"]

    if not dev.id:
        lic = _one(data.get("license", []))
        dev.id = lic.get("software-id") or lic.get("system-id") or dev.serial

    addrs: dict[str, list[tuple[str, bool]]] = {}
    for a in data.get("address", []):
        if _bool(a.get("disabled")) or _bool(a.get("invalid")):
            continue
        addrs.setdefault(a.get("interface", ""), []).append((a.get("address", ""), _bool(a.get("dynamic"))))

    now = time.time()
    ifaces: list[Interface] = []
    for r in data.get("interface", []):
        i = Interface(
            id=r.get(".id", r.get("name", "")),
            name=r.get("name", ""),
            type=r.get("type", ""),
            running=_bool(r.get("running")),
            disabled=_bool(r.get("disabled")),
            comment=r.get("comment", ""),
            mac=r.get("mac-address", ""),
            mtu=r.get("actual-mtu") or r.get("mtu", ""),
            slave=_bool(r.get("slave")),
            raw=r,
        )
        own = addrs.get(i.name, [])
        i.addresses = [a for a, _ in own]
        i.dynamic_addr = any(dyn for _, dyn in own)
        rx, tx = _int(r.get("rx-byte")), _int(r.get("tx-byte"))
        prev = dev.counters.get(i.id)
        if rx is not None and tx is not None:
            if prev and now > prev[2] and rx >= prev[0] and tx >= prev[1]:
                i.rx_rate = (rx - prev[0]) * 8 / (now - prev[2])
                i.tx_rate = (tx - prev[1]) * 8 / (now - prev[2])
            dev.counters[i.id] = (rx, tx, now)
        if not dev.mac and i.type == "ether" and i.mac:
            dev.mac = i.mac
        ifaces.append(i)
    dev.interfaces = ifaces


# ====================================================================== ovladač
def _conn_lost(e: Exception) -> bool:
    s = str(e)
    return "časový limit" in s or "přerušeno" in s or "Disconnected" in s


class MikrotikDriver(Driver):
    kind = "mikrotik"
    label = "MikroTik"
    device_cls = MikrotikDevice
    detail_title = "Rozhraní"
    columns = [("Rozhraní", "name"), ("Typ", "type"), ("Stav", "state"), ("RX", "rx"), ("TX", "tx"),
               ("IPv4", "addr"), ("Komentář", "comment")]
    refresh_interval = 10.0
    update_timeout = 900
    fw_label = "RouterOS"
    update_note = ("Router stáhne balíčky a restartuje se - na několik minut\n"
                   "bude nedostupný. Nevypínejte ho během aktualizace.")
    cmd_help = "/ip address print, /system/resource, /interface set .id=*1 comment=WAN"
    help = """\
[b #ffff55]MikroTik[/] (RouterOS API 8728 / REST 7.1+)
  [b]Mezerník[/], [b]+[/] / [b]-[/]  v detailu: zapnout/vypnout (enable/disable) rozhraní
  [b]F2[/]             v detailu: komentář rozhraní, jinak system identity
  [b]k[/]              připojení klienti (Wi-Fi registrace + DHCP/ARP); v detailu jen na vybraném rozhraní;
                 Enter na Wi-Fi rozhraní je otevře také; d = odpojit Wi-Fi klienta
  [b]n[/]              IPv4 na rozhraní: DHCP klient / statická adresa (+ výchozí brána a DNS)
  [b]F9[/] → Kanál      kanál aktualizací RouterOS: stable / long-term / testing / development
  [b]F9[/] → RouterBOOT  upgrade firmwaru RouterBOOT a restart; když je RouterOS aktuální, stačí i F5
  [b]p[/]              fungující přihlašovací údaje se samy zkusí i na routerech, které přihlášení
                 odmítají (každá kombinace jen jednou)
  [b]:[/]              jako terminál RouterOS: [i]/ip address print[/], [i]/system/resource[/],
                 [i]/interface set .id=*1 comment=WAN[/]
  Adresa s protokolem: [i]api://ip[/], [i]api-ssl://ip[/], [i]http://ip[/], [i]https://ip[/]; bez něj se zkusí API a pak REST.
  Rozhraní, přes které se k routeru připojujete, je označené [b]◂[/]. Změny přes API nejsou v safe mode.
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._timeout = 5.0
        self._api: dict[str, ApiConnection] = {}
        self._api_opening: dict[str, asyncio.Lock] = {}
        limits = httpx.Limits(max_connections=256, max_keepalive_connections=64)
        self._http = httpx.AsyncClient(timeout=self._timeout, limits=limits, headers={"User-Agent": "lc"})
        self._https = httpx.AsyncClient(timeout=self._timeout, limits=limits, headers={"User-Agent": "lc"},
                                        verify=False)

    async def aclose(self) -> None:
        for c in self._api.values():
            c.close()
        self._api.clear()
        await self._http.aclose()
        await self._https.aclose()

    def forget(self, dev: Device) -> None:
        """Zavře spojení (např. po změně hesla nebo adresy)."""
        conn = self._api.pop(dev.host, None)
        if conn:
            conn.close()

    # ------------------------------------------------------------------ nízká úroveň
    async def _api_conn(self, dev: MikrotikDevice) -> ApiConnection:
        conn = self._api.get(dev.host)
        if conn and not conn.closed:
            return conn
        lock = self._api_opening.setdefault(dev.host, asyncio.Lock())
        async with lock:
            conn = self._api.get(dev.host)
            if conn and not conn.closed:
                return conn
            _, addr, port = parse_host(dev.host)
            use_ssl = dev.proto == "api-ssl"
            port = port or (API_SSL_PORT if use_ssl else API_PORT)
            try:
                conn = await ApiConnection.open(addr, port, use_ssl, self.credentials(dev), self._timeout)
            except asyncio.TimeoutError:
                raise MikrotikError("neodpovídá (časový limit)") from None
            except OSError as e:
                raise MikrotikError(e.strerror or str(e) or type(e).__name__) from None
            self._api[dev.host] = conn
            return conn

    def _rest_base(self, dev: MikrotikDevice) -> str:
        _, addr, port = parse_host(dev.host)
        return f"{dev.proto}://{addr}" + (f":{port}" if port else "") + "/rest"

    async def _rest(self, dev: MikrotikDevice, path: str, params: Optional[dict], timeout: Optional[float],
                    cred: Optional[Credentials] = None) -> list[dict]:
        cred = cred or self.credentials(dev)
        http = self._https if dev.proto == "https" else self._http
        menu, _, cmd = path.rstrip("/").rpartition("/")
        auth = httpx.BasicAuth(cred.user, cred.password)
        to = timeout or self._timeout
        try:
            if cmd == "print":
                r = await http.get(self._rest_base(dev) + menu, params=params or None, auth=auth, timeout=to)
            else:
                body = {k: _ros(v) for k, v in (params or {}).items()}
                r = await http.post(self._rest_base(dev) + path, json=body, auth=auth, timeout=to)
        except httpx.TimeoutException:
            raise MikrotikError("vypršel časový limit") from None
        except httpx.HTTPError as e:
            raise MikrotikError(str(e) or type(e).__name__) from None
        if r.status_code == 401:
            raise AuthRequired()
        try:
            data = r.json() if r.content else []
        except ValueError:
            raise MikrotikError(f"HTTP {r.status_code}: není REST API RouterOS") from None
        if r.status_code >= 400:
            if isinstance(data, dict):
                raise MikrotikError(data.get("detail") or data.get("message") or f"HTTP {r.status_code}")
            raise MikrotikError(f"HTTP {r.status_code}")
        if isinstance(data, dict):
            return [data] if data else []
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    async def _detect(self, dev: MikrotikDevice) -> None:
        """Zjistí protokol: z adresy, jinak zkusí API (8728) a pak REST přes HTTP."""
        scheme, _, _ = parse_host(dev.host)
        if scheme:
            dev.proto = scheme
            return
        dev.proto = "api"
        try:
            await self._api_conn(dev)
            return
        except AuthRequired:
            raise
        except MikrotikError as api_err:
            dev.proto = "http"
            try:
                await self._rest(dev, "/system/identity/print", None, None)
            except AuthRequired:
                raise
            except MikrotikError:
                dev.proto = ""
                raise MikrotikError(f"API: {api_err}; REST nedostupné") from None

    async def call(self, dev: MikrotikDevice, path: str, params: Optional[dict] = None,
                   timeout: Optional[float] = None) -> list[dict]:
        """Zavolá příkaz RouterOS, např. call(dev, '/interface/print') nebo '/system/identity/set' {name: x}."""
        if not dev.proto:
            await self._detect(dev)
        if dev.proto in ("api", "api-ssl"):
            conn = await self._api_conn(dev)
            words = [path] + [f"={k}={_ros(v)}" for k, v in (params or {}).items()]
            rows, done = await conn.talk(words, timeout or self._timeout)
            return rows or ([done] if done else [])
        return await self._rest(dev, path, params, timeout)

    # ------------------------------------------------------------------ zjišťování stavu
    async def refresh(self, dev: MikrotikDevice) -> None:
        async def opt(path: str) -> list[dict]:
            try:
                return await self.call(dev, path)
            except AuthRequired:
                raise
            except MikrotikError:
                return []  # nepodstatné menu (CHR nemá routerboard, starší verze health apod.)

        try:
            if not dev.proto:
                await self._detect(dev)
            res = await self.call(dev, "/system/resource/print")
            keys = ["identity", "routerboard", "health", "update", "interface", "address"]
            paths = ["/system/identity/print", "/system/routerboard/print", "/system/health/print",
                     "/system/package/update/print", "/interface/print", "/ip/address/print"]
            if not dev.id:
                keys.append("license")
                paths.append("/system/license/print")
            results = await asyncio.gather(*(opt(p) for p in paths))
            parse_state(dev, {"resource": res, **dict(zip(keys, results))})
            dev.online = True
            dev.needs_auth = False
            dev.error = ""
            dev.last_seen = time.time()
        except AuthRequired:
            dev.online = True
            dev.needs_auth = True
            dev.error = "špatné jméno nebo heslo"
            self.forget(dev)
        except MikrotikError as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__
            self.forget(dev)
            if not parse_host(dev.host)[0]:
                dev.proto = ""  # příště protokol zjistíme znovu

    async def probe(self, host: str, timeout: Optional[float] = None) -> MikrotikDevice:
        """Ověří, že na adrese odpovídá RouterOS (API nebo REST), a načte stav.

        Odmítnuté přihlášení se počítá jako nalezený RouterOS (údaje se zadají klávesou p).
        """
        dev = MikrotikDevice(host=host)
        await self.refresh(dev)
        if not dev.online:
            raise MikrotikError(dev.error)
        return dev

    async def check_login(self, dev: MikrotikDevice, cred: Credentials) -> Optional[bool]:
        if not dev.proto:
            return None
        try:
            if dev.proto in ("api", "api-ssl"):
                _, addr, port = parse_host(dev.host)
                use_ssl = dev.proto == "api-ssl"
                conn = await ApiConnection.open(addr, port or (API_SSL_PORT if use_ssl else API_PORT), use_ssl,
                                                cred, self._timeout)
                conn.close()
            else:
                await self._rest(dev, "/system/identity/print", None, None, cred=cred)
            return True
        except AuthRequired:
            return False
        except (MikrotikError, OSError, asyncio.TimeoutError):
            return None

    # ------------------------------------------------------------------ zobrazení
    @staticmethod
    def mgmt_iface(dev: MikrotikDevice) -> Optional[Interface]:
        """Rozhraní, přes které se k routeru připojujeme (má IP adresu z host)."""
        try:
            ip = ipaddress.IPv4Address(dev.address)
        except ValueError:
            return None
        for i in dev.interfaces:
            for a in i.addresses:
                try:
                    if ipaddress.IPv4Interface(a).ip == ip:
                        return i
                except ValueError:
                    pass
        return None

    def state(self, dev: MikrotikDevice) -> Text:
        return Text("online", style="#55ff55")

    def load(self, dev: MikrotikDevice) -> Text:
        return cpu_text(dev.cpu_load)

    def info(self, dev: MikrotikDevice) -> Text:
        t = Text()
        t.append("Model:    ", LBL)
        t.append(f"{dev.model_name or '?'}" + (f" ({dev.arch})" if dev.arch else "") + "\n")
        t.append("RouterOS: ", LBL)
        t.append(dev.version or "?")
        if dev.channel:
            t.append(f" {dev.channel}", "#808080")
        t.append("\n")
        if dev.updating_since:
            t.append("Nová ver.: ", LBL)
            t.append(f"probíhá aktualizace ({int(time.time() - dev.updating_since)} s)…\n", style="bold #ffff55")
        elif dev.new_version:
            t.append("Nová ver.: ", LBL)
            t.append(f"{dev.new_version}  (F5 = aktualizovat)\n", style="bold #ffff55")
        if dev.fw_current:
            t.append("Boot FW:  ", LBL)
            t.append(f"{dev.fw_current}")
            if dev.fw_upgradable:
                t.append(f" → {dev.fw_upgrade} (F9)", style="bold #ffff55")
            t.append("\n")
        if dev.serial:
            t.append("S/N:      ", LBL)
            t.append(f"{dev.serial}\n")
        t.append("MAC:      ", LBL)
        t.append(f"{dev.mac or '?'}\n")
        t.append("Adresa:   ", LBL)
        t.append(dev.host)
        if dev.proto:
            t.append(f" ({dev.proto.upper()})", "#808080")
        if dev.ok:
            t.append("\nBěží:     ", LBL)
            t.append(fmt_ros_uptime(dev.uptime))
            if dev.cpu_load is not None:
                t.append(f" · CPU {dev.cpu_load} %" + (f" ({dev.cpu_count}×)" if dev.cpu_count else ""))
            t.append("\nPaměť:    ", LBL)
            if dev.mem_total:
                t.append(f"{fmt_bytes(dev.mem_free)} volno z {fmt_bytes(dev.mem_total)}")
            if dev.hdd_total:
                t.append("\nDisk:     ", LBL)
                t.append(f"{fmt_bytes(dev.hdd_free)} volno z {fmt_bytes(dev.hdd_total)}")
            if dev.temperature is not None or dev.voltage is not None:
                t.append("\nHealth:   ", LBL)
                vals = []
                if dev.temperature is not None:
                    vals.append(f"{dev.temperature:.0f} °C")
                if dev.voltage is not None:
                    vals.append(f"{dev.voltage:.1f} V")
                t.append(" · ".join(vals))
        return t

    def rows(self, dev: MikrotikDevice) -> list[tuple[str, tuple]]:
        mgmt = self.mgmt_iface(dev)
        rows = []
        for i in dev.interfaces:
            name = Text(i.name, style="bold" if mgmt is i else "")
            if mgmt is i:
                name.append(" ◂", style="#55ffff")
            addr = Text(", ".join(i.addresses))
            if i.dynamic_addr:
                addr.append(" (DHCP)", style="#808080")
            rows.append((i.id, (
                name,
                Text(i.type, style="#808080" if i.slave else ""),
                iface_state(i),
                rate_text(i.rx_rate),
                rate_text(i.tx_rate),
                addr,
                Text(i.comment),
            )))
        return rows

    def item(self, dev: MikrotikDevice, key: str) -> Optional[Interface]:
        return next((i for i in dev.interfaces if i.id == key), None)

    def raw_data(self, dev: MikrotikDevice, iface: Optional[Interface]) -> tuple[str, Any]:
        if iface is None:
            return f"{dev.title} ({dev.host})", dev.raw
        return f"{dev.title} - {iface.name}", iface.raw

    def menu_control(self, dev: MikrotikDevice, iface: Optional[Interface], tgt: str) -> list[MenuItem]:
        name = f" {iface.name}" if iface else ""
        return [
            ("Zapnout rozhraní" + name, "+", "set_on(True)", dev.ok and iface is not None and iface.disabled),
            ("Vypnout rozhraní" + name, "-", "set_on(False)", dev.ok and iface is not None and not iface.disabled),
        ]

    def menu_extra(self, devs: list[MikrotikDevice], tgt: str) -> list[MenuItem]:
        one = devs[0] if len(devs) == 1 else None
        return [("Kanál aktualizací RouterOS…" + tgt + (f" ({one.channel})" if one and one.channel else ""), "",
                 "driver('update_channel')", any(d.ok for d in devs)),("Upgrade RouterBOOT" + tgt + (f" → {one.fw_upgrade}" if one and one.fw_upgradable else ""),
                 "", "driver('upgrade_routerboard')", any(d.fw_upgradable for d in devs))]

    # ------------------------------------------------------------------ akce
    async def switch_item(self, dev: MikrotikDevice, iface: Interface, enable: Optional[bool]) -> None:
        if enable is None:
            enable = iface.disabled
        if enable == (not iface.disabled):
            self.app.set_status(f"{iface.name} už je {'zapnuté' if enable else 'vypnuté'}.")
            return
        if not enable:
            msg = f"Vypnout (disable) rozhraní {iface.name} na {dev.title}?"
            if self.mgmt_iface(dev) is iface:
                msg += ("\n\nPOZOR: přes toto rozhraní se k routeru připojujete!\n"
                        "Po vypnutí bude router nedostupný (pomůže jen Winbox přes MAC nebo konzole).")
            elif iface.type == "bridge" or iface.slave:
                msg += "\n\nRozhraní je bridge nebo jeho port - vypnutí může odpojit i spojení k routeru."
            if not await self.app.confirm("Vypnout rozhraní", msg):
                return
        label = "Zapnout" if enable else "Vypnout"
        await self.app.run_on([dev], f"{label} {iface.name}", lambda d: self.call(
            d, "/interface/enable" if enable else "/interface/disable", {".id": iface.id}))

    async def switch_devices(self, devs: list[MikrotikDevice], on: Optional[bool]) -> None:
        self.app.set_status("MikroTik: rozhraní se zapínají v detailu - Enter nebo Tab přejde na seznam rozhraní.")

    async def reboot(self, dev: MikrotikDevice) -> None:
        try:
            await self.call(dev, "/system/reboot", timeout=3)
        except MikrotikError as e:
            if not _conn_lost(e):
                raise  # spojení se při restartu přeruší - to je v pořádku
        self.forget(dev)

    async def check_updates(self, dev: MikrotikDevice) -> None:
        await self.call(dev, "/system/package/update/check-for-updates", timeout=30)

    def update_status(self, dev: MikrotikDevice) -> str:
        return dev.update_status or "aktuální"

    async def install_update(self, dev: MikrotikDevice) -> None:
        """Stáhne a nainstaluje novou verzi RouterOS - router se sám restartuje."""
        try:
            await self.call(dev, "/system/package/update/install", timeout=10)
        except MikrotikError as e:
            if "časový limit" not in str(e) and "přerušeno" not in str(e):
                raise  # stahování běží dál i po vypršení limitu
        self.forget(dev)

    async def act_update_channel(self, devs: list[MikrotikDevice]) -> None:
        """Změna kanálu aktualizací (stable / long-term / testing / development) a nová kontrola."""
        devs = [d for d in devs if d.ok]
        if not devs:
            return
        cur = {d.channel for d in devs}
        items: list[MenuItem] = [(("● " if cur == {ch} else "  ") + ch, "", ch, True) for ch in UPDATE_CHANNELS]
        who = devs[0].title if len(devs) == 1 else f"{len(devs)} routerů"
        ch = await self.app.choose(f"Kanál aktualizací - {who}", items)
        if ch not in UPDATE_CHANNELS:
            return

        async def do(d: MikrotikDevice) -> None:
            await self.call(d, "/system/package/update/set", {"channel": ch})
            await self.check_updates(d)

        await self.app.run_on(devs, f"Kanál aktualizací {ch}", do, delay=0)
        self.app.set_status(f"Kanál {ch}: " + "; ".join(
            f"{d.title}: " + (f"dostupná {d.new_version} (F5)" if d.new_version else (d.update_status or "aktuální"))
            for d in devs))

    async def act_upgrade_routerboard(self, devs: list[MikrotikDevice]) -> None:
        devs = [d for d in devs if d.fw_upgradable]
        if not devs:
            self.app.set_status("RouterBOOT je aktuální (nebo nejde o RouterBOARD).")
            return
        lines = "\n".join(f"  {d.title}: {d.fw_current} → {d.fw_upgrade}" for d in devs[:10])
        if not await self.app.confirm(
                "Upgrade RouterBOOT", f"Upgradovat RouterBOOT a restartovat?\n\n{lines}\n\n"
                                      "Nový RouterBOOT se nahraje při restartu, který proběhne hned po upgradu."):
            return

        async def upgrade(d: MikrotikDevice) -> None:
            await self.call(d, "/system/routerboard/upgrade")
            await self.reboot(d)

        await self.app.run_on(devs, "Upgrade RouterBOOT a restart", upgrade, delay=0)

    # F5, když je RouterOS aktuální: upgrade RouterBOOT
    def boot_update_pending(self, dev: MikrotikDevice) -> bool:
        return dev.fw_upgradable

    async def update_boot(self, devs: list[MikrotikDevice]) -> None:
        await self.act_upgrade_routerboard(devs)

    def rename_prompt(self, dev: MikrotikDevice) -> tuple[str, str, str]:
        return "Identita zařízení", "/system identity name:", dev.identity

    async def rename_device(self, dev: MikrotikDevice, name: str) -> None:
        if not name:
            raise MikrotikError("identita nesmí být prázdná")
        await self.call(dev, "/system/identity/set", {"name": name})

    def rename_item_prompt(self, dev: MikrotikDevice, iface: Interface) -> Optional[tuple[str, str, str]]:
        return "Komentář rozhraní", f"{iface.name} ({iface.type}):", iface.comment

    async def rename_item(self, dev: MikrotikDevice, iface: Interface, comment: str) -> None:
        await self.call(dev, "/interface/set", {".id": iface.id, "comment": comment})

    async def net_info(self, dev: MikrotikDevice, iface: str) -> dict:
        """Aktuální nastavení IPv4 rozhraní: režim, adresa, brána, DNS."""
        addrs, dhcp, routes, dns = await asyncio.gather(
            self.call(dev, "/ip/address/print"),
            self.call(dev, "/ip/dhcp-client/print"),
            self.call(dev, "/ip/route/print"),
            self.call(dev, "/ip/dns/print"),
        )
        static = [a for a in addrs if a.get("interface") == iface and not _bool(a.get("dynamic"))]
        has_dhcp = any(d.get("interface") == iface and not _bool(d.get("disabled")) for d in dhcp)
        defaults = [r for r in routes if r.get("dst-address") == "0.0.0.0/0" and not _bool(r.get("disabled"))]
        # statická výchozí trasa, jinak ta z DHCP (aby přechod na statickou IP trasu nezrušil)
        defaults.sort(key=lambda r: _bool(r.get("dynamic")))
        gw = defaults[0].get("gateway", "") if defaults else ""
        ip, netmask = "", ""
        if static:
            try:
                ifc = ipaddress.IPv4Interface(static[0]["address"])
                ip, netmask = str(ifc.ip), str(ifc.netmask)
            except (KeyError, ValueError):
                pass
        servers = (_one(dns).get("servers") or _one(dns).get("dynamic-servers") or "").split(",")[0]
        mode = "dhcp" if has_dhcp else ("static" if static else "")
        return {"mode": mode, "ip": ip, "netmask": netmask, "gw": gw, "dns": servers}

    async def set_ipv4(self, dev: MikrotikDevice, iface: str, mode: str, ip: str = "", netmask: str = "",
                       gw: str = "", dns: str = "") -> None:
        """Nastaví IPv4 rozhraní: mode = dhcp | static.

        Pořadí kroků je zvolené tak, aby se spojení přerušilo až posledním krokem.
        """
        addrs, dhcp = await asyncio.gather(self.call(dev, "/ip/address/print"),
                                           self.call(dev, "/ip/dhcp-client/print"))
        static = [a for a in addrs if a.get("interface") == iface and not _bool(a.get("dynamic"))]
        clients = [d for d in dhcp if d.get("interface") == iface]
        if mode == "dhcp":
            if clients:
                for c in clients:
                    await self.call(dev, "/ip/dhcp-client/enable", {".id": c[".id"]})
            else:
                await self.call(dev, "/ip/dhcp-client/add", {"interface": iface, "disabled": False})
            for a in static:
                await self.call(dev, "/ip/address/remove", {".id": a[".id"]})
            return

        prefix = ipaddress.IPv4Network(f"0.0.0.0/{netmask}").prefixlen
        address = f"{ip}/{prefix}"
        if dns:
            await self.call(dev, "/ip/dns/set", {"servers": dns})
        if gw:
            routes = await self.call(dev, "/ip/route/print")
            default = [r for r in routes if r.get("dst-address") == "0.0.0.0/0" and not _bool(r.get("dynamic"))]
            if default:
                await self.call(dev, "/ip/route/set", {".id": default[0][".id"], "gateway": gw})
            else:
                await self.call(dev, "/ip/route/add", {"dst-address": "0.0.0.0/0", "gateway": gw})
        if static:
            for c in clients:
                await self.call(dev, "/ip/dhcp-client/remove", {".id": c[".id"]})
            await self.call(dev, "/ip/address/set", {".id": static[0][".id"], "address": address})
        else:
            await self.call(dev, "/ip/address/add", {"address": address, "interface": iface})
            for c in clients:
                await self.call(dev, "/ip/dhcp-client/remove", {".id": c[".id"]})

    async def network(self, dev: MikrotikDevice, iface: Optional[Interface]) -> None:
        if not dev.ok:
            self.app.set_status("Nastavení sítě nelze načíst (zařízení je offline nebo nesedí přihlášení).")
            return
        iface = iface or self.mgmt_iface(dev)
        if not iface:
            self.app.set_status("Vyberte rozhraní v detailu (Tab) a stiskněte n.")
            return
        try:
            cur = await self.net_info(dev, iface.name)
        except Exception as e:  # noqa: BLE001
            self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
            return
        mgmt = self.mgmt_iface(dev) is iface
        vals = {k: cur.get(k) or "" for k in ("ip", "netmask", "gw", "dns")}
        if not vals["ip"]:
            try:
                ifc = ipaddress.IPv4Interface(iface.addresses[0])
                vals["ip"], vals["netmask"] = str(ifc.ip), str(ifc.netmask)
            except (IndexError, ValueError):
                vals["ip"] = dev.address if mgmt else ""
        res = await self.app.network_dialog(
            f"IPv4 - {dev.title}", f"{iface.name} ({iface.type})" + (" - připojení k routeru" if mgmt else ""),
            cur["mode"], self.app.net_defaults(vals))
        if not res:
            return
        mode = res["mode"]
        cur_ip = dev.address
        if mode == "dhcp":
            if cur["mode"] == "dhcp":
                self.app.set_status(f"Beze změny - {iface.name} už má DHCP klienta.")
                return
            msg = f"Zapnout DHCP klienta na {iface.name}?\n\nStatické adresy na rozhraní se odstraní."
            if mgmt:
                msg += ("\n\nRouter může dostat jinou IP adresu. Pokud ze seznamu zmizí,\n"
                        "najde ho hledání (F3, MNDP).")
        else:
            msg = (f"Nastavit statickou IPv4 na {iface.name}?\n\n"
                   f"  IP:    {res['ip']}\n  maska: {res['netmask']}\n"
                   f"  brána: {res['gw'] or '-'}  (výchozí trasa 0.0.0.0/0)\n  DNS:   {res['dns'] or '-'}\n\n"
                   "DHCP klient na rozhraní se odstraní. Chybné nastavení může\n"
                   "router odpojit ze sítě (pak pomůže Winbox přes MAC).")
            if mgmt and res["ip"] != cur_ip:
                msg += f"\n\nAdresa routeru se změní z {cur_ip} na {res['ip']}."
        if not await self.app.confirm("Nastavení sítě", msg):
            return

        try:
            await self.set_ipv4(dev, iface.name, mode, res.get("ip", ""), res.get("netmask", ""),
                                res.get("gw", ""), res.get("dns", ""))
        except MikrotikError as e:
            if not mgmt or not _conn_lost(e):
                self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
                return
            # spojení se při změně adresy rozhraní, přes které jsme připojení, přeruší - ověříme níže
        self.forget(dev)
        if mgmt and mode == "static":
            self.app.rehost(dev, res["ip"])
        await self.app.wait_back(dev, delay=2)


    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: MikrotikDevice) -> list[tuple[int, str, str]]:
        out: list[tuple[int, str, str]] = []
        if await self.check_login(dev, Credentials("admin", "")):
            out.append((3, "uživatel admin bez hesla (tovární nastavení starších RouterOS)",
                        "/user set admin password=…  nebo vytvořit vlastního uživatele a admina smazat"))
        if not dev.ok:
            return out
        if dev.fw_upgradable:
            out.append((1, f"RouterBOOT {dev.fw_current} je starší než RouterOS ({dev.fw_upgrade})",
                        "F9 → Upgrade RouterBOOT a restart"))

        async def opt(path: str) -> list[dict]:
            try:
                return await self.call(dev, path)
            except (MikrotikError, AuthRequired):
                return []

        services, dns, proxy, socks = await asyncio.gather(opt("/ip/service/print"), opt("/ip/dns/print"),
                                                           opt("/ip/proxy/print"), opt("/ip/socks/print"))
        insecure = {"telnet": (3, "Telnet"), "ftp": (2, "FTP"), "www": (2, "HTTP správa (www)"),
                    "api": (1, "nešifrované API")}
        open_any: list[str] = []
        for s in services:
            name = str(s.get("name", ""))
            if name in insecure and not _bool(s.get("disabled")):
                lvl, what = insecure[name]
                anywhere = not s.get("address")
                out.append((lvl if anywhere else max(1, lvl - 1),
                            f"zapnutá služba {what} (port {s.get('port', '?')})"
                            + (" přístupná z libovolné adresy" if anywhere else f", jen z {s.get('address')}"),
                            f"/ip service disable {name}  nebo  /ip service set {name} address=<správcovská síť>"))
            elif name in ("winbox", "ssh", "www-ssl", "api-ssl") and not _bool(s.get("disabled")) \
                    and not s.get("address"):
                open_any.append(name)
        if open_any:
            out.append((1, f"správa ({', '.join(open_any)}) přístupná z libovolné adresy",
                        "/ip service set <služba> address=<správcovská síť>, a firewall na WAN"))
        gw_findings, exposed = await self._audit_gateway(dev, opt)
        out += gw_findings
        if exposed and dns and _bool(dns[0].get("allow-remote-requests")):
            out.append((2, "DNS server odpovídá i ostatním (allow-remote-requests) - bez firewallu na WAN "
                           "je to otevřený resolver zneužitelný k DDoS", "ověřit, že firewall blokuje UDP/TCP 53 z WAN"))
        if proxy and _bool(proxy[0].get("enabled")):
            out.append((3, "zapnutý web proxy (/ip proxy) - častý znak napadení routeru",
                        "pokud ho nepoužíváte: /ip proxy set enabled=no, zkontrolovat uživatele a skripty"))
        if socks and _bool(socks[0].get("enabled")):
            out.append((3, "zapnutý SOCKS proxy (/ip socks) - častý znak napadení routeru",
                        "pokud ho nepoužíváte: /ip socks set enabled=no, zkontrolovat uživatele, skripty a plánovač"))
        return out

    async def _audit_gateway(self, dev: MikrotikDevice, opt) -> tuple[list[tuple[int, str, str]], bool]:  # noqa: ANN001
        """Firewall, UPnP, přesměrování portů, uživatelé a podezřelé skripty. Vrací (nálezy, router je
        bez ochrany vstupu z internetu).

        Firewall se kontroluje jen u routeru, který dělá NAT do internetu (masquerade / PPPoE / LTE);
        AP a switche v režimu bridge pravidla mít nemusejí.
        """
        out: list[tuple[int, str, str]] = []
        nat, flt, upnp, users, scripts, sched, ifaces, v6addr, v6flt = await asyncio.gather(
            opt("/ip/firewall/nat/print"), opt("/ip/firewall/filter/print"), opt("/ip/upnp/print"),
            opt("/user/print"), opt("/system/script/print"), opt("/system/scheduler/print"),
            opt("/interface/print"), opt("/ipv6/address/print"), opt("/ipv6/firewall/filter/print"))
        on = [r for r in nat if not _bool(r.get("disabled"))]
        gateway = any(r.get("action") in ("masquerade", "src-nat") for r in on) or any(
            str(i.get("type", "")).startswith(("pppoe-out", "lte", "l2tp-out", "sstp-out", "ovpn-out"))
            for i in ifaces)

        def drops(rules: list[dict], chain: str) -> bool:
            return any(r.get("chain") == chain and r.get("action") in ("drop", "reject", "tarpit")
                       and not _bool(r.get("disabled")) for r in rules)

        if gateway:
            if not drops(flt, "input"):
                out.append((3, "router dělá NAT do internetu, ale firewall nemá žádné blokující pravidlo pro vstup "
                               "(chain=input) - správa, DNS a další služby mohou být dostupné z internetu",
                            "doplnit výchozí pravidla: povolit established/related a LAN, ostatní z WAN zahodit"))
            if not drops(flt, "forward"):
                out.append((2, "firewall nemá blokující pravidlo pro průchozí provoz (chain=forward)",
                            "zahodit invalid a vše z WAN, co není dst-nat (výchozí konfigurace RouterOS)"))
            glob6 = [a for a in v6addr if not str(a.get("address", "")).lower().startswith("fe80")
                     and not _bool(a.get("disabled")) and not _bool(a.get("link-local"))]
            if glob6 and not drops(v6flt, "input"):
                out.append((2, "IPv6 je zapnuté s veřejnou adresou, ale IPv6 firewall nic neblokuje",
                            "doplnit /ipv6 firewall filter (výchozí pravidla) nebo IPv6 vypnout"))
        if upnp and _bool(upnp[0].get("enabled")):
            out.append((2, "zapnuté UPnP - zařízení v síti si samy otevírají porty do internetu",
                        "/ip upnp set enabled=no (pokud ho nepotřebuje např. herní konzole)"))
        fwd = [f"{r.get('protocol', '')} {r.get('dst-port', '*')} → {r.get('to-addresses', '?')}"
               + (f":{r.get('to-ports')}" if r.get("to-ports") else "")
               for r in on if r.get("action") == "dst-nat"]
        if fwd:
            out.append((1, f"porty přesměrované z internetu: {', '.join(fwd[:6])}" + ("…" if len(fwd) > 6 else ""),
                        "ověřit, že jsou všechna přesměrování potřeba (přesměrovaná zařízení musí být aktuální)"))
        active = [u for u in users if not _bool(u.get("disabled"))]
        full = [str(u.get("name")) for u in active if u.get("group") == "full"]
        if len(active) > 1 or full and full != ["admin"]:
            out.append((1, f"uživatelé: {', '.join(str(u.get('name')) for u in active)}"
                           + (f" (plný přístup: {', '.join(full)})" if full else ""),
                        "ověřit, že všechny účty znáte - útočníci si často přidávají vlastní"))
        for kind, rows, key in (("skript", scripts, "source"), ("plánovač", sched, "on-event")):
            for r in rows:
                why = suspicious_script(str(r.get(key, "")))
                if why:
                    out.append((3, f"podezřelý {kind} '{r.get('name')}': {why}",
                                "prohlédnout obsah (/system script, /system scheduler); neznámé smazat a změnit hesla"))
        return out, gateway and not drops(flt, "input")

    async def network_info(self, dev: MikrotikDevice) -> dict:
        if not dev.ok:
            return {}

        async def opt(path: str) -> list[dict]:
            try:
                return await self.call(dev, path)
            except (MikrotikError, AuthRequired):
                return []

        arp, servers, pools, nets, leases = await asyncio.gather(
            opt("/ip/arp/print"), opt("/ip/dhcp-server/print"), opt("/ip/pool/print"),
            opt("/ip/dhcp-server/network/print"), opt("/ip/dhcp-server/lease/print"))
        pool_ranges: dict[str, list[tuple[str, str]]] = {}
        for p in pools:
            rr = []
            for part in str(p.get("ranges", "")).split(","):
                part = part.strip()
                if "-" in part:
                    a, b = part.split("-", 1)
                    rr.append((a.strip(), b.strip()))
                elif "/" in part:
                    try:
                        n = ipaddress.IPv4Network(part, strict=False)
                        rr.append((str(n.network_address + 1), str(n.broadcast_address - 1)))
                    except ValueError:
                        pass
                elif part:
                    rr.append((part, part))
            pool_ranges[str(p.get("name"))] = rr
        dhcp = []
        for s in servers:
            if _bool(s.get("disabled")) or _bool(s.get("invalid")):
                continue
            rr = pool_ranges.get(str(s.get("address-pool")), [])
            net = ""
            for n in nets:
                try:
                    if rr and ipaddress.IPv4Address(rr[0][0]) in ipaddress.IPv4Network(str(n.get("address")),
                                                                                         strict=False):
                        net = str(n.get("address"))
                except ValueError:
                    pass
            if not net and rr:
                net = str(ipaddress.IPv4Network(rr[0][0] + "/24", strict=False))
            dhcp.append((net, rr, str(s.get("interface", ""))))
        return {
            "arp": [(str(a.get("address")), str(a.get("mac-address"))) for a in arp
                    if a.get("mac-address") and _bool(a.get("complete", "true"))],
            "dhcp": dhcp,
            "leases": [(str(x.get("address")), str(x.get("mac-address")), not _bool(x.get("dynamic")))
                       for x in leases if x.get("mac-address")],
        }

    # ------------------------------------------------------------------ klienti
    def clients_scope(self, dev: MikrotikDevice, iface: Optional[Interface]) -> Optional[str]:
        return "všichni klienti" if iface is None else f"rozhraní {iface.name}"

    def clients_on_enter(self, dev: MikrotikDevice, iface: Optional[Interface]) -> bool:
        return iface is not None and iface.type in WIFI_TYPES

    async def clients(self, dev: MikrotikDevice, iface: Optional[Interface]) -> list[Client]:
        async def opt(path: str) -> list[dict]:
            try:
                return await self.call(dev, path)
            except MikrotikError:
                return []  # menu na tomto zařízení / verzi není

        tables = await asyncio.gather(*(opt(m + "/print") for m in REG_TABLES))
        leases, arp = await asyncio.gather(opt("/ip/dhcp-server/lease/print"), opt("/ip/arp/print"))
        by_mac_lease = {str(x.get("mac-address", "")).upper(): x for x in leases if x.get("mac-address")}
        by_mac_arp = {str(x.get("mac-address", "")).upper(): x for x in arp
                      if x.get("mac-address") and _bool(x.get("complete", "true"))}
        ifaces = {i.name: i for i in dev.interfaces}
        out: dict[str, tuple[Client, set[str]]] = {}
        for menu, rows in zip(REG_TABLES, tables):
            for x in rows:
                mac = str(x.get("mac-address") or "").upper()
                if not mac:
                    continue
                lease, a = by_mac_lease.get(mac, {}), by_mac_arp.get(mac, {})
                ifn = str(x.get("interface") or "")
                sig = _dbm(x.get("signal-strength") or x.get("signal") or x.get("rx-signal"))
                tx_b, rx_b = _pair(x.get("bytes"))
                band = str(x.get("band") or (ifaces[ifn].raw.get("band", "") if ifn in ifaces else ""))
                c = Client(
                    key=mac, mac=mac, ip=str(x.get("last-ip") or lease.get("address") or a.get("address") or ""),
                    name=str(lease.get("comment") or lease.get("host-name") or x.get("comment") or ""),
                    where=ifn, ssid=str(x.get("ssid") or (ifaces[ifn].raw.get("ssid", "") if ifn in ifaces else "")),
                    band=("2,4 GHz" if band.startswith("2") else "5 GHz" if band.startswith("5")
                          else "6 GHz" if band.startswith("6") else ""),
                    signal=sig, tx_rate=_mbps(x.get("tx-rate")), rx_rate=_mbps(x.get("rx-rate")),
                    uptime=ros_duration(x.get("uptime")), tx_bytes=tx_b, rx_bytes=rx_b,
                    ref=(menu, x.get(".id")), raw={"registrace": x, "lease": lease, "arp": a})
                out[mac] = (c, {ifn, str(a.get("interface") or "")})
        for mac in set(by_mac_arp) | {m for m, x in by_mac_lease.items() if str(x.get("status")) == "bound"}:
            if mac in out:
                continue
            lease, a = by_mac_lease.get(mac, {}), by_mac_arp.get(mac, {})
            ifn = str(a.get("interface") or lease.get("server") or "")
            c = Client(key=mac, mac=mac, ip=str(a.get("address") or lease.get("address") or ""),
                       name=str(lease.get("comment") or lease.get("host-name") or ""), where=ifn, wired=True,
                       can_kick=False, uptime=None, raw={"lease": lease, "arp": a})
            out[mac] = (c, {ifn})
        if iface is not None:
            return [c for c, where in out.values() if iface.name in where]
        return [c for c, _ in out.values()]

    async def kick_client(self, dev: MikrotikDevice, client: Client) -> None:
        if not client.ref or not client.ref[1]:
            raise MikrotikError("klient není v registrační tabulce Wi-Fi - odpojit nejde")
        menu, rid = client.ref
        await self.call(dev, f"{menu}/remove", {".id": rid})

    async def raw(self, dev: MikrotikDevice, command: str) -> list[dict]:
        """Příkaz ve stylu terminálu: '/ip address print', '/interface/set .id=*1 comment=WAN'."""
        try:
            tokens = shlex.split(command.strip())
        except ValueError as e:
            raise MikrotikError(f"nelze rozebrat příkaz: {e}") from None
        path_parts: list[str] = []
        params: dict[str, str] = {}
        for t in tokens:
            if "=" in t and not t.startswith("/"):
                k, _, v = t.partition("=")
                params[k] = v
            else:
                path_parts += [p for p in t.split("/") if p]
        if not path_parts:
            raise MikrotikError("zadejte cestu, např. /system/resource nebo /ip address print")
        if path_parts[-1] not in COMMANDS:
            path_parts.append("print")
        return await self.call(dev, "/" + "/".join(path_parts), params or None, timeout=20)
