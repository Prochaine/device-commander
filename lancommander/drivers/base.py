"""Společný základ ovladačů: datový model zařízení a rozhraní, které ovladač poskytuje aplikaci.

Ovladač (Driver) zná protokol daného typu zařízení a také to, jak jeho stav zobrazit v panelech
a jak provést akce (přepnutí výstupu, nastavení sítě, aktualizace…). Dialogy otevírá přes aplikaci
(self.app), metody s dialogy se proto volají jen z workerů aplikace.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Optional

from rich.text import Text

if TYPE_CHECKING:
    from ..app import DeviceManager


class DeviceError(Exception):
    """Obecná chyba při komunikaci se zařízením."""


class AuthRequired(DeviceError):
    """Zařízení odmítlo přihlášení (chybí nebo nesedí jméno / heslo)."""

    def __init__(self, msg: str = "špatné jméno nebo heslo") -> None:
        super().__init__(msg)


@dataclass
class Credentials:
    user: str = "admin"
    password: str = ""


_RELEASES: dict[str, tuple[float, str]] = {}


async def github_latest(http: Any, repo: str, env: str = "") -> str:
    """Nejnovější vydaná verze projektu na GitHubu ('v14.3.0' -> '14.3.0'), cache 1 h.

    Proměnná prostředí env ji nahradí (testy, sítě bez přístupu na internet).
    """
    if env and os.environ.get(env):
        return os.environ[env]
    ts, ver = _RELEASES.get(repo, (0.0, ""))
    if ver and time.time() - ts < 3600:
        return ver
    import httpx

    try:
        r = await http.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=10,
                           headers={"Accept": "application/vnd.github+json"})
    except httpx.HTTPError as e:
        raise DeviceError(f"nelze zjistit nejnovější verzi: {e}") from None
    if r.status_code != 200:
        raise DeviceError(f"nelze zjistit nejnovější verzi (GitHub HTTP {r.status_code})")
    ver = str(r.json().get("tag_name") or "").lstrip("vV")
    if not ver:
        raise DeviceError("nelze zjistit nejnovější verzi")
    _RELEASES[repo] = (time.time(), ver)
    return ver


def cached_latest(repo: str, env: str = "") -> str:
    """Verze z github_latest bez dotazu (prázdné, když se ještě nezjišťovala)."""
    if env and os.environ.get(env):
        return os.environ[env]
    return _RELEASES.get(repo, (0.0, ""))[1]


def vtuple(v: str) -> tuple[int, ...]:
    """'14.3.0(release-tasmota)' / 'v0.15.0-b3' -> čísla verze pro porovnání (beta/rc < vydání)."""
    m = re.match(r"(\d+(?:\.\d+)*)(?:[-.]?(?:b|beta|rc|a|alpha)(\d*))?", v.strip().lstrip("vV").split("(")[0])
    if not m:
        return ()
    nums = tuple(int(x) for x in m.group(1).split("."))[:4]
    nums += (0,) * (4 - len(nums))
    pre = m.group(2)
    return nums + ((0, int(pre or 0)) if m.group(0) != m.group(1) else (1, 0))


# (popis, klávesa, akce, povoleno) nebo None jako oddělovač - položka menu F9
MenuItem = Optional[tuple[str, str, str, bool]]


def split_host(host: str) -> tuple[str, str, Optional[int]]:
    """'api://1.2.3.4:8728' -> ('api', '1.2.3.4', 8728); '1.2.3.4' -> ('', '1.2.3.4', None)."""
    scheme = ""
    if "://" in host:
        scheme, host = host.split("://", 1)
        scheme = scheme.lower()
    host = host.rstrip("/")
    port: Optional[int] = None
    if host.count(":") == 1:
        h, p = host.split(":")
        if p.isdigit():
            host, port = h, int(p)
    return scheme, host, port


@dataclass
class Device:
    """Společné vlastnosti všech zařízení; ovladače si přidávají vlastní pole v podtřídách."""

    host: str
    kind: ClassVar[str] = ""  # "shelly" | "mikrotik" | "tasmota" ("" = typ zatím nezjištěn)
    id: str = ""  # stabilní identifikátor (přežije změnu IP) - podle něj se hledají duplicity a hesla
    mac: str = ""
    online: Optional[bool] = None  # None = zatím nezjištěno
    needs_auth: bool = False
    error: str = ""
    temperature: Optional[float] = None
    updating_since: float = 0.0  # čas spuštění aktualizace FW (0 = neprobíhá)
    updating_from: str = ""  # verze FW před aktualizací
    last_seen: float = 0.0  # poslední úspěšné načtení
    polled: float = 0.0  # poslední pokus o načtení (pro automatickou obnovu)

    @property
    def title(self) -> str:
        return self.id or self.host

    @property
    def model_name(self) -> str:
        return ""

    @property
    def fw_version(self) -> str:
        """Běžící verze firmwaru (krátký tvar pro zobrazení)."""
        return ""

    @property
    def fw_available(self) -> str:
        """Dostupná novější verze firmwaru ("" = žádná / neznámá)."""
        return ""

    @property
    def ok(self) -> bool:
        """Zařízení odpovídá a přihlášení prošlo."""
        return bool(self.online) and not self.needs_auth

    @property
    def address(self) -> str:
        """IP adresa / jméno bez schématu a portu."""
        return split_host(self.host)[1]

    @property
    def ip(self) -> str:
        return self.address


@dataclass
class Client:
    """Klient připojený k AP / routeru (okno klientů, klávesa k)."""

    key: str  # jedinečný klíč v seznamu (MAC)
    mac: str
    ip: str = ""
    name: str = ""
    where: str = ""  # AP / rozhraní / port switche
    ssid: str = ""
    band: str = ""  # "2,4 GHz", "5 GHz", "6 GHz"; u kabelu prázdné
    signal: Optional[int] = None  # dBm
    tx_rate: Optional[float] = None  # Mbit/s (směrem ke klientovi)
    rx_rate: Optional[float] = None
    uptime: Optional[int] = None  # s
    tx_bytes: Optional[int] = None
    rx_bytes: Optional[int] = None
    wired: bool = False
    can_kick: bool = True  # lze odpojit (Wi-Fi ano, kabel ne)
    ref: Any = None  # data ovladače pro odpojení
    raw: dict = field(default_factory=dict)


@dataclass
class Port:
    """Port switche / brány (okno portů, klávesa P)."""

    key: str  # jedinečný klíč v seznamu
    name: str  # "1", "Port 1", "eth0"…
    label: str = ""  # vlastní název / síť
    up: bool = False
    enabled: bool = True
    speed: str = ""  # "1 G", "100 M"
    duplex: bool = True
    rx_rate: Optional[float] = None  # bit/s (z pohledu switche: přijato od připojeného zařízení)
    tx_rate: Optional[float] = None
    rx_bytes: Optional[int] = None
    tx_bytes: Optional[int] = None
    poe: Optional[float] = None  # W (None = port PoE nemá)
    errors: int = 0  # chybné pakety (RX + TX)
    dropped: int = 0  # zahozené pakety (RX + TX) - v malém množství běžné
    connected: str = ""  # co je na portu připojené
    uplink: bool = False  # port směrem k nadřazenému zařízení / do internetu
    raw: dict = field(default_factory=dict)


def ros_duration(s: Any) -> Optional[int]:
    """Doba ve formátu RouterOS ("1w2d03:04:05", "2h3m4s", "00:05:10") na sekundy."""
    if s in (None, ""):
        return None
    txt = str(s)
    total = 0
    for num, unit in re.findall(r"(\d+)([wdhms])", txt):
        total += int(num) * {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    m = re.search(r"(\d+):(\d+):(\d+)", txt)
    if m:
        total += int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
    return total if total or re.search(r"\d", txt) else None


def band_of(freq_mhz: Any) -> str:
    try:
        f = float(str(freq_mhz).split()[0])
    except (TypeError, ValueError, IndexError):
        return ""
    if f < 100:  # zadáno v GHz
        f *= 1000
    return "2,4 GHz" if f < 3000 else ("6 GHz" if f >= 5925 else "5 GHz")


class Driver:
    """Základ ovladače. Výchozí implementace = akce není podporovaná."""

    kind: ClassVar[str] = ""
    label: ClassVar[str] = "?"  # zobrazované jméno typu ("Shelly")
    device_cls: ClassVar[type[Device]] = Device
    detail_title: ClassVar[str] = "Detail"
    columns: ClassVar[list[tuple[str, str]]] = []  # sloupce detailu (nadpis, klíč)
    refresh_interval: ClassVar[float] = 5.0  # s - výchozí interval automatické obnovy
    update_timeout: ClassVar[int] = 600  # s - jak dlouho čekat na dokončení aktualizace FW
    update_note: ClassVar[str] = ""  # upozornění v potvrzení aktualizace FW
    fw_label: ClassVar[str] = "firmware"
    help: ClassVar[str] = ""  # část nápovědy (Rich markup)
    can_update: ClassVar[bool] = True  # False = nová verze se jen zjistí, nahrává se jinde (update_hint)
    can_rename: ClassVar[bool] = True  # False = jméno nejde změnit odsud (rename_hint)
    track_update: ClassVar[bool] = True  # hlídat dokončení aktualizace podle změny fw_version
    item_reboot: ClassVar[bool] = False  # v detailu 'r' restartuje vybranou položku (reboot_item)

    def __init__(self, app: "DeviceManager") -> None:
        self.app = app

    # ------------------------------------------------------------------ připojení
    def credentials(self, dev: Device) -> Credentials:
        return self.app.config.credentials_for(dev)

    def new(self, host: str) -> Device:
        return self.device_cls(host=host)

    async def aclose(self) -> None:
        pass

    def forget(self, dev: Device) -> None:
        """Zahodí otevřené spojení (po změně hesla, adresy, odebrání)."""

    async def probe(self, host: str, timeout: Optional[float] = None) -> Device:
        """Ověří, že na adrese je zařízení tohoto typu; jinak vyhodí výjimku."""
        raise DeviceError("nepodporováno")

    async def refresh(self, dev: Device) -> None:
        dev.online = False
        dev.error = "typ zařízení zatím nezjištěn"

    async def check_login(self, dev: Device, cred: Credentials) -> Optional[bool]:
        """True = údaje fungují, False = odmítnuty, None = nelze zjistit / nepodporováno."""
        return None

    async def prepare(self, dev: Device) -> None:
        """Před akcí: ovladač si může doplnit chybějící údaje (např. generaci Shelly)."""

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: Device) -> Text:
        """Stav v seznamu u zařízení, které odpovídá (offline / přihlášení řeší aplikace)."""
        return Text("online", style="#55ff55")

    def load(self, dev: Device) -> Text:
        """Sloupec "Zátěž" v seznamu (příkon, CPU…)."""
        return Text("")

    def power(self, dev: Device) -> Optional[float]:
        """Příkon ve W (sčítá se v horní liště)."""
        return None

    def info(self, dev: Device) -> Text:
        t = Text()
        t.append("Adresa:  ", "#55ffff")
        t.append(dev.host + "\n")
        t.append("Typ zařízení zatím nezjištěn.", "#808080")
        return t

    def rows(self, dev: Device) -> list[tuple[str, tuple]]:
        """Řádky detailu: (klíč, hodnoty sloupců)."""
        return []

    def item(self, dev: Device, key: str) -> Any:
        return None

    def raw_data(self, dev: Device, item: Any) -> tuple[str, Any]:
        return dev.title, {}

    def menu_control(self, dev: Device, item: Any, tgt: str) -> list[MenuItem]:
        """Položky menu F9 pro ovládání (výstupy, rozhraní…)."""
        return []

    def menu_extra(self, devs: list[Device], tgt: str) -> list[MenuItem]:
        """Další položky menu F9 za aktualizací FW (akce 'driver(jmeno)' volá act_jmeno(devs))."""
        return []

    def tick(self, devs: list[Device]) -> tuple[bool, list[Device]]:
        """Volá se každou sekundu: (běží odpočet -> překreslit, zařízení k okamžité obnově)."""
        return False, []

    def timer_pending(self, dev: Device) -> bool:
        return False

    # ------------------------------------------------------------------ akce
    async def switch_item(self, dev: Device, item: Any, on: Optional[bool]) -> None:
        """Přepnout položku detailu (on=None = přepnout)."""
        self.app.bell()

    async def switch_devices(self, devs: list[Device], on: Optional[bool]) -> None:
        """Přepnout celá zařízení ze seznamu."""
        self.app.set_status(f"{self.label}: v seznamu nelze přepínat - Enter přejde do detailu.")

    def covers(self, dev: Device) -> list:
        return []

    async def cover(self, dev: Device, item: Any, action: str) -> None:
        raise DeviceError("nepodporováno")

    async def reboot(self, dev: Device) -> None:
        raise DeviceError("restart není podporovaný")

    async def check_updates(self, dev: Device) -> None:
        raise DeviceError("kontrola aktualizací není podporovaná")

    async def install_update(self, dev: Device) -> None:
        raise DeviceError("aktualizace není podporovaná")

    def update_status(self, dev: Device) -> str:
        """Výsledek kontroly aktualizací, když nová verze není (pro stavový řádek)."""
        return "aktuální"

    def update_line(self, dev: Device) -> str:
        """Řádek do potvrzení aktualizace."""
        return f"{dev.title}: {dev.fw_version} → {dev.fw_available}"

    async def reboot_item(self, dev: Device, item: Any) -> None:
        raise DeviceError("nepodporováno")

    def update_hint(self, dev: Device) -> str:
        return f"{dev.title}: aktualizaci {dev.fw_available} je nutné provést jinde"

    def rename_hint(self) -> str:
        return f"{self.label}: přejmenování odsud není možné."

    def rename_prompt(self, dev: Device) -> Optional[tuple[str, str, str]]:
        return "Přejmenovat zařízení", f"{dev.id or dev.host}:", dev.title

    async def rename_device(self, dev: Device, name: str) -> None:
        raise DeviceError("přejmenování není podporované")

    def rename_item_prompt(self, dev: Device, item: Any) -> Optional[tuple[str, str, str]]:
        return None

    async def rename_item(self, dev: Device, item: Any, name: str) -> None:
        raise DeviceError("přejmenování není podporované")

    async def network(self, dev: Device, item: Any) -> None:
        self.app.set_status(f"{self.label}: nastavení sítě není podporované.")

    # ------------------------------------------------------------------ analýza sítě (klávesa a)
    def audit(self, dev: Device) -> list[tuple[int, str, str]]:
        """Problémy zjistitelné z už načteného stavu: [(závažnost 1-3, problém, doporučení)]."""
        return []

    async def audit_probe(self, dev: Device) -> list[tuple[int, str, str]]:
        """Problémy, které vyžadují dotaz na zařízení (prázdné heslo, zapnuté služby…). Nic nemění."""
        return []

    # ------------------------------------------------------------------ připojení klienti (klávesa k)
    def clients_scope(self, dev: Device, item: Any) -> Optional[str]:
        """Popis, čí klienty okno ukáže (item None = celé zařízení). None = zařízení klienty neumí."""
        return None

    def clients_on_enter(self, dev: Device, item: Any) -> bool:
        """Má Enter / klik na položku v detailu otevřít klienty (např. AP)?"""
        return False

    async def clients(self, dev: Device, item: Any) -> list[Client]:
        return []

    def boot_update_pending(self, dev: Device) -> bool:
        """Čeká aktualizace zavaděče (MikroTik RouterBOOT)? F5 ji nabídne, když firmware aktuální je."""
        return False

    async def update_boot(self, devs: list[Device]) -> None:
        pass

    async def kick_client(self, dev: Device, client: Client) -> None:
        """Odpojit klienta (Wi-Fi deauth - klient se obvykle hned znovu připojí)."""
        raise DeviceError("odpojení není podporované")

    # ------------------------------------------------------------------ porty (klávesa P)
    def ports_scope(self, dev: Device, item: Any) -> Optional[str]:
        """Popis zařízení, jehož porty lze ukázat (None = porty neumí)."""
        return None

    def ports_on_enter(self, dev: Device, item: Any) -> bool:
        """Enter na položce detailu otevře okno portů."""
        return False

    async def ports(self, dev: Device, item: Any) -> list[Port]:
        raise DeviceError("nepodporováno")

    # ------------------------------------------------------------------ náhled kamery (klávesa i)
    def cameras(self, dev: Device) -> list[tuple[str, str]]:
        """Kamery zařízení: [(klíč položky, název)]. Prázdné = zařízení nemá kameru."""
        return []

    async def snapshot(self, dev: Device, key: str) -> bytes:
        """Aktuální snímek kamery jako JPEG/PNG."""
        raise DeviceError("náhled není podporovaný")

    async def network_info(self, dev: Device) -> dict:
        """Pro analýzu celé sítě (routery): {"arp": [(ip, mac)], "dhcp": [(síť, rozsahy [(od, do)], rozhraní)],
        "leases": [(ip, mac, pevné)]}. Nepodporováno = {}."""
        return {}

    async def raw(self, dev: Device, command: str) -> Any:
        raise DeviceError("příkazová řádka není pro tento typ podporovaná")

    cmd_help: ClassVar[str] = ""
