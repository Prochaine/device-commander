"""Hledání zařízení: scan podsítě (porty 80, 443, 8443, 8291, 8728), mDNS (Shelly, WLED, ESPHome) a MNDP (MikroTik)."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import unquote

from .drivers.mikrotik import MikrotikDevice

SKIP_IFACES = ("lo", "docker", "br-", "veth", "virbr", "vmnet", "tun", "tap", "wg", "zt", "tailscale")
WINDOWS = sys.platform == "win32"
# Windows: názvy (InterfaceAlias) virtuálních a VPN rozhraní, jejichž sítě se neprohledávají
SKIP_WIN_IFACES = ("loopback", "vethernet", "vmware", "virtualbox", "hyper-v", "wsl", "docker", "tailscale",
                   "zerotier", "wireguard", "openvpn", "tap-", "npcap")


def _run(cmd: list[str], timeout: float = 5) -> str:
    """Spustí příkaz a vrátí jeho výstup ("" při chybě); na Windows bez blikajícího okna konzole."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _powershell(script: str) -> str:
    """Windows: výstup skriptu PowerShellu (text s diakritikou má skript posílat přes EscapeDataString)."""
    return _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], timeout=10)


_WIN_ADDRS: tuple[float, list[tuple[str, str, int]]] = (0.0, [])


def _win_addresses() -> list[tuple[str, str, int]]:
    """Windows: IPv4 adresy rozhraní [(název rozhraní, IP, prefix)]; výsledek platí 30 s (PowerShell je pomalý)."""
    global _WIN_ADDRS
    if time.monotonic() - _WIN_ADDRS[0] < 30:
        return _WIN_ADDRS[1]
    out = _powershell("Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object "
                      "{ \"$([uri]::EscapeDataString($_.InterfaceAlias))`t$($_.IPAddress)`t$($_.PrefixLength)\" }")
    addrs = []
    for line in out.splitlines():
        parts = line.strip().split("\t")
        if len(parts) == 3 and parts[2].isdigit():
            addrs.append((unquote(parts[0]), parts[1], int(parts[2])))
    _WIN_ADDRS = (time.monotonic(), addrs)
    return addrs


def _interfaces() -> list[tuple[str, str]]:
    """IPv4 adresy rozhraní s globálním rozsahem: [(název rozhraní, "ip/prefix")]."""
    if WINDOWS:
        return [(alias, f"{ip}/{prefix}") for alias, ip, prefix in _win_addresses()
                if not ip.startswith(("127.", "169.254."))
                and not any(s in alias.lower() for s in SKIP_WIN_IFACES)]
    out = _run(["ip", "-4", "-o", "addr", "show", "scope", "global"])
    res = []
    for line in out.splitlines():
        m = re.search(r"^\d+:\s+(\S+)\s+inet\s+(\S+)", line)
        if m and not m.group(1).startswith(SKIP_IFACES):
            res.append((m.group(1), m.group(2)))
    return res


def local_ips() -> set[str]:
    """Vlastní IPv4 adresy tohoto počítače."""
    if WINDOWS:
        return {ip for _, ip, _ in _win_addresses()}
    out = _run(["ip", "-4", "-o", "addr", "show"])
    return set(re.findall(r"inet\s+([\d.]+)/", out))


def local_networks(max_hosts: int = 1024) -> list[ipaddress.IPv4Network]:
    """Vrátí IPv4 sítě lokálních rozhraní (příliš velké sítě zúží na /24 kolem vlastní IP)."""
    nets: list[ipaddress.IPv4Network] = []
    for _, addr in _interfaces():
        try:
            iface = ipaddress.ip_interface(addr)
        except ValueError:
            continue
        net = iface.network
        if net.num_addresses < 4:  # /31, /32 (VPN, point-to-point) - není co hledat
            continue
        if net.num_addresses > max_hosts:
            net = ipaddress.ip_network(f"{iface.ip}/24", strict=False)
        if net not in nets:
            nets.append(net)  # type: ignore[arg-type]
    if not nets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))  # nic se neodesílá, jen zjistí výchozí rozhraní
                ip = s.getsockname()[0]
            nets.append(ipaddress.ip_network(f"{ip}/24", strict=False))  # type: ignore[arg-type]
        except OSError:
            pass
    return nets


def default_gateway() -> str:
    """Výchozí brána tohoto počítače (pro předvyplnění statické IP)."""
    if WINDOWS:
        out = _powershell("Get-NetRoute -AddressFamily IPv4 -DestinationPrefix 0.0.0.0/0 | "
                          "Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty NextHop")
        return out.strip() if re.fullmatch(r"[\d.]+", out.strip()) and out.strip() != "0.0.0.0" else ""
    m = re.search(r"default via (\S+)", _run(["ip", "-4", "route", "show", "default"]))
    return m.group(1) if m else ""


MDNS_SERVICES = {
    "_shelly._tcp.local.": "shelly",
    "_http._tcp.local.": "shelly",  # starší Shelly - jen se jménem shelly*
    "_wled._tcp.local.": "wled",
    "_esphomelib._tcp.local.": "esphome",  # port 6053 (nativní API) - web_server je na portu 80
}


async def mdns_discover(duration: float = 3.0) -> dict[str, str]:
    """Najde zařízení přes mDNS. Vrací {adresa: typ}."""
    try:
        from zeroconf import IPVersion, ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
    except ImportError:
        return {}

    found: list[tuple[str, str]] = []

    def handler(zeroconf, service_type: str, name: str, state_change) -> None:  # noqa: ANN001
        if state_change is ServiceStateChange.Added:
            found.append((service_type, name))

    hosts: dict[str, str] = {}
    try:
        azc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    except OSError:
        return hosts
    try:
        browser = AsyncServiceBrowser(azc.zeroconf, list(MDNS_SERVICES), handlers=[handler])
        await asyncio.sleep(duration)
        infos = []
        seen = set()
        for stype, name in found:
            if stype.startswith("_http.") and not name.lower().startswith("shelly"):
                continue
            if name in seen:
                continue
            seen.add(name)
            infos.append(AsyncServiceInfo(stype, name))
        await asyncio.gather(*(i.async_request(azc.zeroconf, 2000) for i in infos), return_exceptions=True)
        for info in infos:
            kind = MDNS_SERVICES.get(info.type, "")
            for addr in info.parsed_addresses(IPVersion.V4Only):
                port = info.port or 80
                hosts[addr if port in (80, 6053) else f"{addr}:{port}"] = kind
        await browser.async_cancel()
    finally:
        await azc.async_close()
    return hosts


MNDP_PORT = 5678
# typy TLV v MNDP paketu
MNDP_MAC, MNDP_IDENTITY, MNDP_VERSION, MNDP_PLATFORM, MNDP_UPTIME = 1, 5, 7, 8, 10
MNDP_SOFTWARE_ID, MNDP_BOARD, MNDP_IFACE, MNDP_IPV4 = 11, 12, 16, 17


@dataclass
class Neighbor:
    ip: str
    mac: str = ""
    identity: str = ""
    version: str = ""
    platform: str = ""
    board: str = ""
    software_id: str = ""
    interface: str = ""
    uptime: int = 0

    def to_device(self) -> MikrotikDevice:
        dev = MikrotikDevice(host=self.ip, id=self.software_id, identity=self.identity, board=self.board,
                     platform=self.platform, mac=self.mac)
        dev.version = self.version.split(" ")[0]
        return dev


def parse_mndp(data: bytes, src_ip: str) -> Optional[Neighbor]:
    """Rozparsuje MNDP paket: 4 B hlavička, pak TLV (typ 2 B, délka 2 B, hodnota)."""
    if len(data) < 8:
        return None
    n = Neighbor(ip=src_ip)
    pos = 4
    while pos + 4 <= len(data):
        typ, ln = struct.unpack_from(">HH", data, pos)
        pos += 4
        val = data[pos:pos + ln]
        pos += ln
        if len(val) < ln:
            break
        txt = val.decode("utf-8", errors="replace")
        if typ == MNDP_MAC and ln == 6:
            n.mac = ":".join(f"{b:02X}" for b in val)
        elif typ == MNDP_IDENTITY:
            n.identity = txt
        elif typ == MNDP_VERSION:
            n.version = txt
        elif typ == MNDP_PLATFORM:
            n.platform = txt
        elif typ == MNDP_UPTIME and ln == 4:
            n.uptime = struct.unpack("<I", val)[0]
        elif typ == MNDP_SOFTWARE_ID:
            n.software_id = txt
        elif typ == MNDP_BOARD:
            n.board = txt
        elif typ == MNDP_IFACE:
            n.interface = txt
        elif typ == MNDP_IPV4 and ln == 4:
            n.ip = socket.inet_ntoa(val)
    if not (n.mac or n.identity):
        return None
    return n


async def mndp_discover(duration: float = 4.0) -> list[Neighbor]:
    """Pošle MNDP dotaz (broadcast UDP 5678) a sbírá odpovědi. Routery se ozývají i samy každou minutu."""
    found: dict[str, Neighbor] = {}

    class Proto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple) -> None:  # noqa: ANN001
            n = parse_mndp(data, addr[0])
            if n:
                found[n.software_id or n.mac or n.ip] = n

    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("", MNDP_PORT))
    except OSError:
        sock.bind(("", 0))  # port obsazený (např. běží Winbox) - odpovědi na náš dotaz přijdou i sem
    sock.setblocking(False)
    transport, _ = await loop.create_datagram_endpoint(Proto, sock=sock)
    try:
        targets = {"255.255.255.255"} | {str(n.broadcast_address) for n in local_networks()}
        end = time.monotonic() + duration
        while True:
            for t in targets:
                try:
                    transport.sendto(b"\x00\x00\x00\x00", (t, MNDP_PORT))
                except OSError:
                    pass
            left = end - time.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(1.5, left))
    finally:
        transport.close()
    return list(found.values())


def raise_fd_limit() -> int:
    """Zvýší limit otevřených souborů (soft) až na povolené maximum; vrátí výsledný limit.

    Běžný limit terminálu je 1024 - při hledání v síti by došly deskriptory a aplikace by zamrzla.
    Na Windows takový limit není (vrací 0).
    """
    try:
        import resource
    except ImportError:  # Windows
        return 0

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = hard if hard != resource.RLIM_INFINITY else 65536
    want = min(want, 65536)
    if soft != resource.RLIM_INFINITY and soft < want:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            soft = want
        except (ValueError, OSError):
            pass
    return soft


def socket_budget() -> int:
    """Kolik spojení smí hledání držet najednou: čtvrtina limitu, 32-512 (zbytek pro aplikaci a ovladače)."""
    try:
        import resource
    except ImportError:  # Windows - limit deskriptorů neexistuje
        return 256

    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    if soft == resource.RLIM_INFINITY:
        return 512
    return max(32, min(512, soft // 4))


_SOCK_SEMS: dict[int, asyncio.Semaphore] = {}


def _sock_sem() -> asyncio.Semaphore:
    """Společný strop spojení pro jednu smyčku událostí."""
    key = id(asyncio.get_running_loop())
    if key not in _SOCK_SEMS:
        _SOCK_SEMS.clear()  # stará smyčka (testy) - zahodit
        _SOCK_SEMS[key] = asyncio.Semaphore(socket_budget())
    return _SOCK_SEMS[key]


async def _port_open(host: str, port: int, timeout: float) -> bool:
    """TCP port otevřený? Počet současně otevřených spojení je omezený (socket_budget)."""
    async with _sock_sem():
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        except (OSError, asyncio.TimeoutError):
            return False
        w.close()
        try:
            await asyncio.wait_for(w.wait_closed(), 1.0)
        except (OSError, asyncio.TimeoutError):
            pass
        return True


SCAN_PORTS = (80, 443, 8443, 8291, 8728)  # HTTP, HTTPS / UniFi, Winbox, RouterOS API
PRINTER_PORTS = (631, 9100)  # IPP, RAW tisk - zařízení s nimi není MikroTik


async def scan_networks(
    networks: list[ipaddress.IPv4Network],
    progress: Optional[Callable[[int, int], None]] = None,
    concurrency: int = 256,
    timeout: float = 1.0,
    ports: tuple[int, ...] = (),
) -> dict[str, set[int]]:
    """Najde adresy s otevřeným HTTP(S) nebo portem Winbox/API (MikroTik).

    Vrací {adresa: otevřené porty}; typ zařízení se pak ověří dotazem.
    """
    hosts = [str(h) for net in networks for h in net.hosts()]
    total = len(hosts)
    done = 0
    # adres najednou tolik, aby otevřených spojení (adresy × porty) nebylo víc než dovoluje limit souborů
    sem = asyncio.Semaphore(max(1, min(concurrency, socket_budget() // len(ports or SCAN_PORTS))))
    result: dict[str, set[int]] = {}

    async def one(host: str) -> None:
        nonlocal done
        async with sem:
            try:
                check = ports or SCAN_PORTS
                res = await asyncio.gather(*(_port_open(host, p, timeout) for p in check))
                open_ = {p for p, ok in zip(check, res) if ok}
                if open_:
                    result[host] = open_
            finally:
                done += 1
                if progress and (done % 16 == 0 or done == total):
                    progress(done, total)

    await asyncio.gather(*(one(h) for h in hosts))
    return result


# ====================================================================== SADP (Hikvision)
SADP_GROUP, SADP_PORT = "239.255.255.250", 37020


def parse_sadp(data: bytes) -> Optional[dict[str, str]]:
    """Odpověď SADP (<ProbeMatch>) -> slovník; vlastní dotazy a nesmysly -> None."""
    import xml.etree.ElementTree as ET

    try:
        el = ET.fromstring(data)
    except ET.ParseError:
        return None
    if el.tag.rsplit("}", 1)[-1] != "ProbeMatch":
        return None
    out = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in el}
    return out if out.get("IPv4Address") else None


def sadp_device(m: dict[str, str]):  # noqa: ANN201 - HikvisionDevice
    from .drivers.hikvision import HikvisionDevice

    port = m.get("HttpPort", "80")
    dev = HikvisionDevice(host=m["IPv4Address"] + (f":{port}" if port not in ("", "80") else ""))
    dev.model, dev.serial = m.get("DeviceDescription", ""), m.get("DeviceSN", "")
    dev.mac = m.get("MAC", "").replace("-", ":").upper()
    dev.firmware = m.get("SoftwareVersion", "").split()[0] if m.get("SoftwareVersion") else ""
    dev.id = "hik-" + (dev.serial or dev.mac or dev.address)
    dev.online, dev.needs_auth = True, True
    dev.error = ("neaktivované - nastavte heslo v aplikaci SADP nebo ve webovém rozhraní"
                 if m.get("Activated", "").lower() == "false" else "vyžaduje heslo")
    return dev


async def sadp_discover(duration: float = 3.0) -> list[dict[str, str]]:
    """Hikvision SADP: dotaz na multicast 239.255.255.250:37020, zařízení odpoví popisem (i bez IP v naší síti)."""
    import uuid

    found: dict[str, dict[str, str]] = {}

    class Proto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple) -> None:  # noqa: ANN001
            m = parse_sadp(data)
            if m:
                found[m.get("DeviceSN") or m.get("MAC") or m["IPv4Address"]] = m

    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", SADP_PORT))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton(SADP_GROUP) + socket.inet_aton("0.0.0.0"))
    except OSError:
        try:
            sock.bind(("", 0))
        except OSError:
            sock.close()
            return []
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.setblocking(False)
    transport, _ = await loop.create_datagram_endpoint(Proto, sock=sock)
    probe = (f'<?xml version="1.0" encoding="utf-8"?><Probe><Uuid>{str(uuid.uuid4()).upper()}</Uuid>'
             "<Types>inquiry</Types></Probe>").encode()
    try:
        end = time.monotonic() + duration
        while True:
            try:
                transport.sendto(probe, (SADP_GROUP, SADP_PORT))
            except OSError:
                pass
            left = end - time.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(1.0, left))
    finally:
        transport.close()
    return list(found.values())



# ====================================================================== pro analýzu sítě
def norm_mac(mac: str) -> str:
    m = re.sub(r"[^0-9a-fA-F]", "", mac or "")
    return ":".join(m[i:i + 2] for i in range(0, 12, 2)).upper() if len(m) == 12 else ""


def local_arp() -> list[tuple[str, str]]:
    """ARP tabulka tohoto počítače (Linux /proc/net/arp, Windows "arp -a"): [(ip, mac)]."""
    out = []
    if WINDOWS:
        for m in re.finditer(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+((?:[0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2})\s",
                             _run(["arp", "-a"]), re.M):
            mac = norm_mac(m.group(2))
            # bez broadcastu a multicastu (statické záznamy Windows)
            if mac and mac not in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF") and not mac.startswith("01:00:5E"):
                out.append((m.group(1), mac))
        return out
    try:
        with open("/proc/net/arp", encoding="ascii") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[2] != "0x0":
                    mac = norm_mac(parts[3])
                    if mac and mac != "00:00:00:00:00:00":
                        out.append((parts[0], mac))
    except OSError:
        pass
    return out


def _dhcp_discover_packet(xid: int, mac: bytes) -> bytes:
    pkt = struct.pack("!BBBBIHH4s4s4s4s16s64s128s", 1, 1, 6, 0, xid, 0, 0x8000, b"\0" * 4, b"\0" * 4,
                      b"\0" * 4, b"\0" * 4, mac + b"\0" * 10, b"\0" * 64, b"\0" * 128)
    opts = b"\x63\x82\x53\x63" + b"\x35\x01\x01" + b"\x37\x03\x01\x03\x06" + b"\x0c\x02lc" + b"\xff"
    return pkt + opts


def _dhcp_offer(data: bytes, xid: int) -> Optional[dict[str, str]]:
    if len(data) < 240 or data[0] != 2 or struct.unpack_from("!I", data, 4)[0] != xid:
        return None
    if data[236:240] != b"\x63\x82\x53\x63":
        return None
    out = {"yiaddr": socket.inet_ntoa(data[16:20])}
    pos = 240
    while pos < len(data) and data[pos] != 255:
        code = data[pos]
        if code == 0:
            pos += 1
            continue
        ln = data[pos + 1]
        val = data[pos + 2:pos + 2 + ln]
        if code == 53 and val:
            out["type"] = str(val[0])
        elif code == 54 and ln == 4:
            out["server"] = socket.inet_ntoa(val)
        elif code == 3 and ln >= 4:
            out["router"] = socket.inet_ntoa(val[:4])
        pos += 2 + ln
    return out if out.get("type") == "2" else None


async def dhcp_discover(duration: float = 3.0) -> Optional[list[dict[str, str]]]:
    """Pošle DHCPDISCOVER (s náhodnou MAC, adresa se nepřidělí) a sbírá nabídky.

    Vrací [{server, yiaddr, router, src}], nebo None, když nelze otevřít port 68 (chce root / CAP_NET_BIND_SERVICE).
    """
    import random

    xid = random.getrandbits(32)
    mac = bytes([0x02] + [random.getrandbits(8) for _ in range(5)])  # lokálně spravovaná MAC
    offers: dict[str, dict[str, str]] = {}

    class Proto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple) -> None:  # noqa: ANN001
            o = _dhcp_offer(data, xid)
            if o:
                o["src"] = addr[0]
                offers[o.get("server") or addr[0]] = o

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if not WINDOWS:  # na Windows by SO_REUSEADDR přebral port 68 systémovému DHCP klientovi
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("", 68))
    except OSError:
        sock.close()
        return None
    sock.setblocking(False)
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(Proto, sock=sock)
    try:
        pkt = _dhcp_discover_packet(xid, mac)
        for _ in range(2):
            try:
                transport.sendto(pkt, ("255.255.255.255", 67))
            except OSError:
                pass
            await asyncio.sleep(duration / 2)
    finally:
        transport.close()
    return list(offers.values())


async def identify(host: str, ports: set[int], timeout: float = 3.0) -> str:
    """Krátký popis neznámého zařízení podle otevřených portů, HTTP titulku / Server hlavičky a SSH banneru."""
    import httpx

    hints: list[str] = []
    for port, scheme in ((80, "http"), (8080, "http"), (443, "https"), (8443, "https"), (5000, "http")):
        if port not in ports:
            continue
        try:
            async with httpx.AsyncClient(verify=False, timeout=timeout, follow_redirects=True) as c:
                r = await c.get(f"{scheme}://{host}:{port}/")
            m = re.search(r"<title[^>]*>([^<]{1,80})", r.text, re.I)
            server = r.headers.get("server", "")
            realm = re.search(r'realm="([^"]{1,60})"', r.headers.get("www-authenticate", ""))
            txt = " / ".join(x.strip() for x in (m.group(1) if m else "", server, realm.group(1) if realm else "")
                             if x and x.strip())
            if txt:
                hints.append(f"web: {txt}")
                break
        except Exception:  # noqa: BLE001 - jen nápověda
            continue
    if 22 in ports:
        try:
            r_, w = await asyncio.wait_for(asyncio.open_connection(host, 22), timeout)
            banner = (await asyncio.wait_for(r_.readline(), timeout)).decode(errors="replace").strip()
            w.close()
            if banner:
                hints.append(banner[:60])
        except (OSError, asyncio.TimeoutError):
            pass
    guess = {554: "RTSP (kamera?)", 9100: "tiskárna (RAW 9100)", 445: "sdílení souborů SMB (PC / NAS)",
             3389: "vzdálená plocha (Windows)", 8000: "Hikvision SDK / jiné", 8291: "MikroTik Winbox",
             1883: "MQTT broker", 5000: "NAS / web"}
    hints += [v for k, v in guess.items() if k in ports]
    return "; ".join(dict.fromkeys(hints))
