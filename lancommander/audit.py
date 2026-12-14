"""Základní bezpečnostní a provozní analýza zařízení v seznamu.

Kontroly jsou neinvazivní: čtou stav, který už známe, zkoušejí otevřené porty a u typů, kde to nehrozí
zamčením účtu, přihlášení s prázdným heslem (MikroTik admin, OpenWrt root, Tasmota, ESPHome) nebo výchozí
SNMP community. Hesla nehádáme a nic neměníme.
"""

from __future__ import annotations

import asyncio
import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

from .discovery import _port_open as port_open
from .discovery import WINDOWS, dhcp_discover, identify, local_arp, local_ips, norm_mac, scan_networks
from .drivers.base import Device, split_host

if TYPE_CHECKING:
    from .app import DeviceManager

CRIT, WARN, INFO = 3, 2, 1
LEVELS = {CRIT: ("KRITICKÉ", "bold #ff5555"), WARN: ("varování", "bold #ffff55"), INFO: ("info", "#55ffff")}

# Nešifrované / zbytečné služby: port -> (závažnost, popis, doporučení)
RISKY_PORTS = {
    23: (CRIT, "otevřený Telnet (port 23) - heslo jde sítí čitelně",
         "vypnout Telnet, správu jen přes SSH / HTTPS"),
    21: (WARN, "otevřené FTP (port 21) - nešifrované přihlášení",
         "vypnout FTP, pokud se nepoužívá (MikroTik: /ip service disable ftp)"),
}
TCP_CHECK = (21, 23)
AUDIT_PORTS = (21, 22, 23, 80, 443, 445, 554, 1883, 3389, 5000, 8000, 8080, 8291, 8443, 9100)
SINGLE_MAC_KINDS = {"shelly", "tasmota", "wled", "esphome", "hikvision"}  # jedna síťová karta = jedna MAC
MAX_SCAN = 4096
WEAK_RSSI = -75  # dBm


@dataclass
class Finding:
    level: int
    host: str  # klíč zařízení v seznamu ("" = celá síť)
    device: str  # zobrazený název
    problem: str
    advice: str = ""


async def _port_open(addr: str, port: int, timeout: float = 1.0) -> bool:
    return await port_open(addr, port, timeout)


def generic(dev: Device, label: str) -> list[tuple[int, str, str]]:
    """Kontroly společné všem typům (z údajů, které už známe)."""
    out: list[tuple[int, str, str]] = []
    if dev.online is False:
        out.append((WARN, f"neodpovídá ({dev.error or 'offline'})",
                    "zkontrolovat napájení / síť, nebo odebrat ze seznamu (F8)"))
        return out
    if dev.needs_auth:
        out.append((INFO, "nelze plně prověřit - chybí přihlašovací údaje", "zadat heslo klávesou p"))
    if dev.fw_available:
        out.append((WARN, f"zastaralý firmware: {dev.fw_version or '?'} → {dev.fw_available}",
                    "aktualizovat (F5) - nové verze opravují i bezpečnostní chyby"))
    rssi = getattr(dev, "rssi", None)
    if isinstance(rssi, (int, float)) and rssi < WEAK_RSSI:
        out.append((INFO, f"slabý WiFi signál ({rssi} dBm)",
                    "přiblížit AP / zařízení; slabý signál = výpadky a pomalé odezvy"))
    if dev.temperature is not None and dev.temperature >= 80:
        out.append((WARN, f"vysoká teplota zařízení ({dev.temperature:.0f} °C)", "zlepšit chlazení / snížit zátěž"))
    return out


def _ip(addr: str) -> Optional[ipaddress.IPv4Address]:
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return None
    return None if ip.is_loopback else ip


def static_ip(dev: Device) -> bool:
    return getattr(dev, "ipv4mode", "") == "static" or getattr(dev, "ip_mode", "") == "static"


def analyze_network(devs: list[Device], infos: list[tuple[Device, dict]], local: list[tuple[str, str]],
                    offers: Optional[list[dict[str, str]]]) -> list[Finding]:
    """Konflikty adres, statické IP v rozsahu DHCP, více DHCP serverů. Čistá funkce (testovatelná)."""
    out: list[Finding] = []
    by_addr = {d.address: d for d in devs}

    # --- ARP: IP -> {MAC: [kdo to vidí]}
    arp: dict[str, dict[str, list[str]]] = {}
    for ip, mac in local:
        if _ip(ip) and norm_mac(mac):
            arp.setdefault(ip, {}).setdefault(norm_mac(mac), []).append("tento počítač")
    for dev, info in infos:
        for ip, mac in info.get("arp", []):
            if _ip(ip) and norm_mac(mac):
                arp.setdefault(ip, {}).setdefault(norm_mac(mac), []).append(dev.title)
    for ip, macs in sorted(arp.items(), key=lambda x: ipaddress.IPv4Address(x[0])):
        if len(macs) > 1:
            d = by_addr.get(ip)
            out.append(Finding(WARN, d.host if d else "", d.title if d else ip,
                               f"konflikt IP {ip}: " + ", ".join(f"{m} (podle {', '.join(dict.fromkeys(src))})"
                                                                 for m, src in macs.items()),
                               "dvě zařízení se stejnou IP - jedno přenastavit (nebo jde o vyměněné zařízení "
                               "a starou položku ARP)"))

    # --- zařízení ze seznamu: odpovídá na jeho IP jiná MAC?
    for d in devs:
        mac, ip = norm_mac(d.mac), d.address
        if d.kind not in SINGLE_MAC_KINDS or not mac or not _ip(ip) or ip not in arp:
            continue
        seen = arp[ip]
        if len(seen) == 1 and mac not in seen:
            other, src = next(iter(seen.items()))
            out.append(Finding(WARN, d.host, d.title,
                               f"na adrese {ip} odpovídá MAC {other} (podle {', '.join(dict.fromkeys(src))}), "
                               f"zařízení má {mac}", "možný konflikt IP - ověřit, kdo adresu používá"))

    # --- DHCP: rozsahy a pevná přidělení
    pools: list[tuple[ipaddress.IPv4Network, ipaddress.IPv4Address, ipaddress.IPv4Address, str]] = []
    leases: list[tuple[str, str, bool, str]] = []
    for dev, info in infos:
        for net, ranges, iface in info.get("dhcp", []):
            try:
                n = ipaddress.IPv4Network(net, strict=False)
            except ValueError:
                continue
            for a, b in ranges:
                try:
                    pools.append((n, ipaddress.IPv4Address(a), ipaddress.IPv4Address(b),
                                  f"{dev.title}" + (f" ({iface})" if iface else "")))
                except ValueError:
                    pass
        for ip, mac, fixed in info.get("leases", []):
            leases.append((ip, norm_mac(mac), fixed, dev.title))

    for d in devs:
        ip = _ip(d.address)
        if not ip or not static_ip(d):
            continue
        inside = [src for n, a, b, src in pools if a <= ip <= b]
        mac = norm_mac(d.mac)
        reserved = any(lip == d.address and (not mac or lmac == mac) and fixed for lip, lmac, fixed, _ in leases)
        if inside and not reserved:
            out.append(Finding(WARN, d.host, d.title,
                               f"statická IP {ip} je uvnitř rozsahu DHCP ({', '.join(dict.fromkeys(inside))}) - "
                               "DHCP ji může přidělit jinému zařízení",
                               "použít adresu mimo rozsah DHCP, nebo pro zařízení vytvořit pevné přidělení"))
        for lip, lmac, fixed, src in leases:
            if lip == d.address and mac and lmac and lmac != mac and not fixed:
                out.append(Finding(CRIT, d.host, d.title,
                                   f"DHCP ({src}) přidělil adresu {ip} zařízení {lmac}, ale {d.title} ({mac}) ji "
                                   "má nastavenou staticky - konflikt IP", "změnit statickou IP mimo rozsah DHCP"))

    # --- více DHCP serverů pro stejnou síť (typicky AP s ponechaným výchozím nastavením)
    servers: dict[str, set[str]] = {}
    nets: list[tuple[ipaddress.IPv4Network, str, str]] = []
    for dev, info in infos:
        for net, _, iface in info.get("dhcp", []):
            try:
                nets.append((ipaddress.IPv4Network(net, strict=False), dev.title, iface))
            except ValueError:
                pass
    for n, title, iface in nets:
        key = str(n)
        for m, t2, i2 in nets:
            if t2 != title and n.overlaps(m):
                servers.setdefault(key, set()).update({f"{title} ({iface})", f"{t2} ({i2})"})
    reported: set[frozenset] = set()
    for net, who in servers.items():
        if frozenset(who) in reported:
            continue
        reported.add(frozenset(who))
        out.append(Finding(CRIT, "", "síť " + net, f"více DHCP serverů pro stejnou síť: {', '.join(sorted(who))}",
                           "ponechat DHCP jen na hlavním routeru (AP / switch: DHCP server vypnout); pokud jde "
                           "o oddělené segmenty (VLAN), je to v pořádku"))
    if offers is None and WINDOWS:
        out.append(Finding(INFO, "", "síť", "aktivní hledání DHCP serverů neproběhlo (port 68 drží DHCP klient Windows)",
                           "cizí DHCP servery se porovnávají jen podle konfigurace MikroTiků / OpenWrt"))
    elif offers is None:
        out.append(Finding(INFO, "", "síť", "aktivní hledání DHCP serverů neproběhlo (port 68 vyžaduje práva root)",
                           "pro kontrolu cizích DHCP serverů spustit jednou s právy root (sudo)"))
    elif len(offers) > 1:
        names = []
        for o in offers:
            srv = o.get("server") or o.get("src", "?")
            d = by_addr.get(srv)
            names.append(f"{srv}" + (f" ({d.title})" if d else " (neznámý)") + f" nabízí {o.get('yiaddr')}")
        out.append(Finding(CRIT, "", "síť", f"v síti odpovídá {len(offers)} DHCP serverů: {'; '.join(names)}",
                           "nechtěný DHCP server (druhý router, AP v režimu routeru) vypnout - klienti jinak "
                           "dostávají náhodně špatnou adresu / bránu"))
    return out


async def find_unknown(devs: list[Device], nets: list[ipaddress.IPv4Network], arp: dict[str, str],
                       status: Callable[[str], None]) -> list[Finding]:
    """Zařízení s otevřenými porty, která nejsou v seznamu (a nejsou tento počítač)."""
    known = {d.address for d in devs} | {getattr(d, "ip", "") for d in devs}
    mine = local_ips()
    total = sum(n.num_addresses for n in nets)
    ports = await scan_networks(nets, lambda d, t: status(f"Analýza: hledám neznámá zařízení [{d}/{total}]…"),
                                ports=AUDIT_PORTS)
    unknown = {h: p for h, p in ports.items() if h not in known and h not in mine}
    out: list[Finding] = []
    sem = asyncio.Semaphore(16)

    async def one(host: str, open_: set[int]) -> None:
        async with sem:
            hint = await identify(host, open_)
        lvl = CRIT if 23 in open_ else (WARN if 21 in open_ else INFO)
        mac = arp.get(host, "")
        problem = (f"zařízení není v seznamu, otevřené porty {', '.join(map(str, sorted(open_)))}"
                   + (f"; {hint}" if hint else "") + (f"; MAC {mac}" if mac else ""))
        if 23 in open_:
            problem += " - otevřený Telnet"
        out.append(Finding(lvl, "", host, problem,
                           "zjistit, co to je; pokud jde o podporovaný typ, přidat (F7); nepotřebné služby vypnout"))

    status(f"Analýza: zjišťuji {len(unknown)} neznámých zařízení…")
    await asyncio.gather(*(one(h, p) for h, p in unknown.items()))
    return out


async def run_audit(app: "DeviceManager", devs: list[Device], status: Callable[[str], None],
                    nets: Optional[list[ipaddress.IPv4Network]] = None) -> list[Finding]:
    findings: list[Finding] = []
    sem = asyncio.Semaphore(32)
    done = 0

    async def one(dev: Device) -> None:
        nonlocal done
        drv = app.drv(dev)
        items = generic(dev, drv.label)
        async with sem:
            if dev.online is not False:
                try:
                    items += drv.audit(dev)
                except Exception as e:  # noqa: BLE001 - analýza nesmí spadnout kvůli jednomu zařízení
                    items.append((INFO, f"kontrola selhala: {e}", ""))
                try:
                    items += await asyncio.wait_for(drv.audit_probe(dev), 20)
                except Exception as e:  # noqa: BLE001
                    items.append((INFO, f"kontrola selhala: {e or type(e).__name__}", ""))
                addr = split_host(dev.host)[1]
                opened = await asyncio.gather(*(_port_open(addr, p) for p in TCP_CHECK))
                for port, is_open in zip(TCP_CHECK, opened):
                    if is_open:
                        lvl, msg, adv = RISKY_PORTS[port]
                        items.append((lvl, msg, adv))
        for lvl, msg, adv in items:
            findings.append(Finding(lvl, dev.host, dev.title, msg, adv))
        done += 1
        status(f"Analýza: prověřuji zařízení [{done}/{len(devs)}]…")

    async def info(dev: Device) -> tuple[Device, dict]:
        try:
            return dev, await asyncio.wait_for(app.drv(dev).network_info(dev), 20)
        except Exception:  # noqa: BLE001
            return dev, {}

    offers_task = asyncio.create_task(dhcp_discover(3.0))
    await asyncio.gather(*(one(d) for d in devs))
    status("Analýza: ARP a DHCP z routerů…")
    infos = [x for x in await asyncio.gather(*(info(d) for d in devs if d.ok)) if x[1]]
    try:
        offers = await offers_task
    except Exception:  # noqa: BLE001
        offers = None
    local = local_arp()
    findings += analyze_network(devs, infos, local, offers)

    if nets:
        arp = {ip: norm_mac(mac) for ip, mac in local}
        for _, inf in infos:
            arp.update({ip: norm_mac(mac) for ip, mac in inf.get("arp", [])})
        findings += await find_unknown(devs, nets, arp, status)

    # celá síť: stejné zařízení (MAC) na více adresách
    by_mac: dict[str, list[Device]] = {}
    for d in devs:
        if d.mac:
            by_mac.setdefault(norm_mac(d.mac) or d.mac.upper(), []).append(d)
    for mac, same in by_mac.items():
        if len(same) > 1 and len({d.kind for d in same}) == 1:
            findings.append(Finding(INFO, same[0].host, same[0].title,
                                    f"stejná MAC {mac} na adresách {', '.join(d.host for d in same)}",
                                    "duplicitní záznam - starý odebrat (F8)"))
    findings.sort(key=lambda f: (-f.level, f.device.lower(), f.problem))
    return findings
