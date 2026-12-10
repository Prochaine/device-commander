"""OpenWrt: ubus JSON-RPC přes HTTP (/ubus - uhttpd-mod-ubus + rpcd, součást LuCI). Přihlášení root/heslo."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import LBL, fmt_bytes, fmt_uptime, link_state, prefix_of, rate_text, rates
from .base import AuthRequired, Client, Credentials, Device, DeviceError, Driver, MenuItem, band_of, split_host, vtuple
from .mikrotik import Interface

NULL_SESSION = "0" * 32
VERSIONS_URL = "https://downloads.openwrt.org/.versions.json"
LATEST_ENV = "LC_OPENWRT_LATEST"
_latest: tuple[float, str] = (0.0, "")
ROLLBACK = 60  # s - bez potvrzení se změna sítě sama vrátí


class OpenwrtError(DeviceError):
    pass


@dataclass
class OpenwrtDevice(Device):
    kind: ClassVar[str] = "openwrt"
    hostname: str = ""
    model: str = ""
    board: str = ""
    target: str = ""
    version: str = ""  # "23.05.3"
    release: str = ""  # "OpenWrt 23.05.3 r23809-234f1a2efa"
    new_fw: str = ""
    uptime: Optional[int] = None
    load: Optional[float] = None
    mem_total: Optional[int] = None
    mem_avail: Optional[int] = None
    disk_total: Optional[int] = None
    disk_free: Optional[int] = None
    session: str = ""
    interfaces: list[Interface] = field(default_factory=list)
    counters: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.hostname or self.host

    @property
    def model_name(self) -> str:
        return self.model or self.board

    @property
    def fw_version(self) -> str:
        return self.version

    @property
    def fw_available(self) -> str:
        return self.new_fw


def parse(dev: OpenwrtDevice, board: dict, info: dict, ifaces: dict, devices: dict) -> None:
    dev.raw = {"board": board, "info": info, "interfaces": ifaces, "devices": devices}
    dev.hostname = str(board.get("hostname") or "")
    dev.model = str(board.get("model") or "")
    dev.board = str(board.get("board_name") or "")
    rel = board.get("release") or {}
    dev.version = str(rel.get("version") or "")
    dev.release = str(rel.get("description") or "")
    dev.target = str(rel.get("target") or "")
    dev.uptime = info.get("uptime")
    load = info.get("load") or []
    dev.load = load[0] / 65536 if load else None
    mem = info.get("memory") or {}
    dev.mem_total = mem.get("total")
    dev.mem_avail = mem.get("available", mem.get("free"))
    root = info.get("root") or {}
    dev.disk_total = root["total"] * 1024 if root.get("total") else None
    dev.disk_free = root["free"] * 1024 if root.get("free") is not None else None
    now = time.time()
    out: list[Interface] = []
    for i in ifaces.get("interface") or []:
        name = str(i.get("interface") or "")
        l3 = str(i.get("l3_device") or i.get("device") or "")
        st = devices.get(l3) or {}
        stats = st.get("statistics") or {}
        it = Interface(id=name, name=name, type=str(i.get("proto") or ""), raw=i)
        it.disabled = not i.get("up") and not i.get("pending") and not i.get("autostart", True)
        it.running = bool(i.get("up"))
        it.comment = l3
        it.mac = str(st.get("macaddr") or "")
        it.addresses = [f"{a.get('address')}/{a.get('mask')}" for a in i.get("ipv4-address") or []]
        it.dynamic_addr = it.type == "dhcp"
        it.rx_rate, it.tx_rate = rates(dev.counters, name, stats.get("rx_bytes"), stats.get("tx_bytes"), now)
        if not dev.mac and it.mac and name == "lan":
            dev.mac = it.mac.upper()
        out.append(it)
    dev.interfaces = out
    dev.id = "openwrt-" + (dev.mac.replace(":", "").lower() if dev.mac else dev.hostname)


class OpenwrtDriver(Driver):
    kind = "openwrt"
    label = "OpenWrt"
    device_cls = OpenwrtDevice
    detail_title = "Rozhraní"
    columns = [("Rozhraní", "name"), ("Protokol", "type"), ("Stav", "state"), ("RX", "rx"), ("TX", "tx"),
               ("IPv4", "addr"), ("Zařízení", "comment")]
    refresh_interval = 10.0
    can_update = False
    cmd_help = 'system board, network.interface.lan status, uci get {"config":"network"}'
    help = """\
[b #ffff55]OpenWrt[/] (ubus přes LuCI: /ubus, uživatel root)
  [b]Mezerník[/], [b]+[/] / [b]-[/]  v detailu: rozhraní up / down
  [b]F2[/]             hostname
  [b]k[/]              připojení klienti (Wi-Fi přes iwinfo + známá zařízení z LuCI); v detailu jen klienti
                 vybraného rozhraní (lan, guest…); d = odpojit Wi-Fi klienta (hostapd)
  [b]n[/]              IPv4 rozhraní (DHCP / statická); změna se bez potvrzení za 60 s sama vrátí
  [b]F5[/]             porovná verzi s downloads.openwrt.org; upgrade přes LuCI nebo [i]owut[/] / [i]auc[/]
  [b]:[/]              ubus: [i]system board[/], [i]network.interface.wan status[/], [i]uci get {"config":"network"}[/]
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._timeout = 5.0
        limits = httpx.Limits(max_connections=64, max_keepalive_connections=16)
        self._http = httpx.AsyncClient(timeout=self._timeout, limits=limits, headers={"User-Agent": "lc"})
        self._https = httpx.AsyncClient(timeout=self._timeout, limits=limits, headers={"User-Agent": "lc"},
                                        verify=False)

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._https.aclose()

    def credentials(self, dev: Device) -> Credentials:
        c = super().credentials(dev)
        return Credentials(user="root" if c.user == "admin" else c.user, password=c.password)

    def forget(self, dev: Device) -> None:
        if isinstance(dev, OpenwrtDevice):
            dev.session = ""

    # ------------------------------------------------------------------ nízká úroveň
    async def _rpc(self, host: str, params: list, timeout: Optional[float] = None) -> Any:
        scheme, addr, port = split_host(host)
        http = self._https if scheme == "https" else self._http
        url = f"{scheme or 'http'}://{addr}" + (f":{port}" if port else "") + "/ubus"
        body = {"jsonrpc": "2.0", "id": 1, "method": "call", "params": params}
        r = await http.post(url, json=body, timeout=timeout or self._timeout)
        if r.status_code == 404:
            raise OpenwrtError("HTTP 404: /ubus není (chybí LuCI / uhttpd-mod-ubus?)")
        try:
            data = r.json()
        except ValueError:
            raise OpenwrtError(f"HTTP {r.status_code}: není ubus") from None
        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
            raise OpenwrtError("není ubus")
        if "error" in data:
            err = data["error"] or {}
            if err.get("code") == -32002:  # Access denied = neplatná / prošlá relace
                raise PermissionError()
            raise OpenwrtError(f"{err.get('code')}: {err.get('message')}")
        res = data.get("result") or [None]
        code = res[0]
        if code == 6:
            raise PermissionError()
        if code:
            names = {2: "neplatný příkaz", 3: "neplatný argument", 4: "nenalezeno", 5: "žádná data", 7: "časový limit",
                     8: "nepodporováno"}
            raise OpenwrtError(f"ubus: {names.get(code, code)}")
        return res[1] if len(res) > 1 else {}

    async def login(self, dev: OpenwrtDevice, cred: Optional[Credentials] = None) -> str:
        cred = cred or self.credentials(dev)
        try:
            res = await self._rpc(dev.host, [NULL_SESSION, "session", "login",
                                             {"username": cred.user, "password": cred.password}])
        except PermissionError:
            raise AuthRequired() from None
        sid = str((res or {}).get("ubus_rpc_session") or "")
        if not sid:
            raise AuthRequired()
        return sid

    async def call(self, dev: OpenwrtDevice, obj: str, method: str, args: Optional[dict] = None,
                   timeout: Optional[float] = None) -> Any:
        for attempt in range(2):
            if not dev.session:
                dev.session = await self.login(dev)
            try:
                return await self._rpc(dev.host, [dev.session, obj, method, args or {}], timeout)
            except PermissionError:
                if attempt:
                    raise OpenwrtError(f"přístup odepřen ({obj} {method})") from None
                dev.session = ""  # relace vypršela - přihlásíme se znovu
        return None

    # ------------------------------------------------------------------ stav
    async def probe(self, host: str, timeout: Optional[float] = None) -> OpenwrtDevice:
        dev = OpenwrtDevice(host=host.rstrip("/"))
        try:
            # Nepřihlášený dotaz: OpenWrt odpoví "Access denied" / kódem 6 - tím se pozná.
            await self._rpc(dev.host, [NULL_SESSION, "system", "board", {}], timeout)
        except PermissionError:
            pass
        except httpx.HTTPError as e:
            raise OpenwrtError(str(e) or type(e).__name__) from None
        await self.refresh(dev)
        return dev

    async def refresh(self, dev: OpenwrtDevice) -> None:
        try:
            board, info, ifaces, devices = await asyncio.gather(
                self.call(dev, "system", "board"), self.call(dev, "system", "info"),
                self.call(dev, "network.interface", "dump"), self.call(dev, "network.device", "status"))
            parse(dev, board or {}, info or {}, ifaces or {}, devices or {})
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
            latest = os.environ.get(LATEST_ENV, "") or _latest[1]
            dev.new_fw = latest if latest and dev.version[:1].isdigit() and vtuple(latest) > vtuple(dev.version) else ""
        except AuthRequired:
            dev.online, dev.needs_auth, dev.error = True, True, "špatné jméno nebo heslo"
        except (httpx.HTTPError, ValueError, OpenwrtError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__
            dev.session = ""

    async def check_login(self, dev: OpenwrtDevice, cred: Credentials) -> Optional[bool]:
        try:
            await self.login(dev, Credentials("root" if cred.user == "admin" else cred.user, cred.password))
            return True
        except AuthRequired:
            return False
        except (httpx.HTTPError, OpenwrtError):
            return None

    # ------------------------------------------------------------------ zobrazení
    def mgmt_iface(self, dev: OpenwrtDevice) -> Optional[Interface]:
        for i in dev.interfaces:
            if any(a.split("/")[0] == dev.address for a in i.addresses):
                return i
        return None

    def load(self, dev: OpenwrtDevice) -> Text:
        if dev.load is None:
            return Text("")
        return Text(f"load {dev.load:.2f}", style="bold #ffff55" if dev.load >= 1 else "", justify="right")

    def info(self, dev: OpenwrtDevice) -> Text:
        t = Text()
        t.append("Model:    ", LBL)
        t.append(f"{dev.model or '?'}" + (f" ({dev.target})" if dev.target else "") + "\n")
        t.append("OpenWrt:  ", LBL)
        t.append(f"{dev.release or dev.version or '?'}\n")
        if dev.new_fw:
            t.append("Nová ver.: ", LBL)
            t.append(f"{dev.new_fw}  (upgrade přes LuCI / owut)\n", style="bold #ffff55")
        t.append("MAC:      ", LBL)
        t.append(f"{dev.mac or '?'}\n")
        t.append("Adresa:   ", LBL)
        t.append(dev.host)
        if dev.ok:
            t.append("\nBěží:     ", LBL)
            t.append(fmt_uptime(dev.uptime))
            if dev.load is not None:
                t.append(f" · load {dev.load:.2f}")
            if dev.mem_total:
                t.append("\nPaměť:    ", LBL)
                t.append(f"{fmt_bytes(dev.mem_avail)} volno z {fmt_bytes(dev.mem_total)}")
            if dev.disk_total:
                t.append("\nFlash:    ", LBL)
                t.append(f"{fmt_bytes(dev.disk_free)} volno z {fmt_bytes(dev.disk_total)}")
        return t

    def rows(self, dev: OpenwrtDevice) -> list[tuple[str, tuple]]:
        mgmt = self.mgmt_iface(dev)
        rows = []
        for i in dev.interfaces:
            name = Text(i.name, style="bold" if mgmt is i else "")
            if mgmt is i:
                name.append(" ◂", style="#55ffff")
            state = link_state(False, i.running) if i.running else Text("down", style="#808080")
            rows.append((i.id, (name, Text(i.type), state, rate_text(i.rx_rate), rate_text(i.tx_rate),
                                Text(", ".join(i.addresses)), Text(i.comment, style="#808080"))))
        return rows

    def item(self, dev: OpenwrtDevice, key: str) -> Optional[Interface]:
        return next((i for i in dev.interfaces if i.id == key), None)

    def raw_data(self, dev: OpenwrtDevice, iface: Optional[Interface]) -> tuple[str, Any]:
        if iface is None:
            return f"{dev.title} ({dev.host})", dev.raw
        return f"{dev.title} - {iface.name}", iface.raw

    def menu_control(self, dev: OpenwrtDevice, iface: Optional[Interface], tgt: str) -> list[MenuItem]:
        name = f" {iface.name}" if iface else ""
        return [("Rozhraní up" + name, "+", "set_on(True)", iface is not None and not iface.running),
                ("Rozhraní down" + name, "-", "set_on(False)", iface is not None and iface.running)]

    # ------------------------------------------------------------------ akce
    async def switch_item(self, dev: OpenwrtDevice, iface: Interface, up: Optional[bool]) -> None:
        if up is None:
            up = not iface.running
        if not up:
            msg = f"Shodit rozhraní {iface.name} ({iface.comment}) na {dev.title}?"
            if self.mgmt_iface(dev) is iface:
                msg += "\n\nPOZOR: přes toto rozhraní se k routeru připojujete - bude nedostupný!"
            if not await self.app.confirm("Rozhraní down", msg):
                return
        await self.app.run_on([dev], f"{iface.name} {'up' if up else 'down'}",
                              lambda d: self.call(d, f"network.interface.{iface.name}", "up" if up else "down"),
                              delay=1.5)

    async def switch_devices(self, devs: list[OpenwrtDevice], on: Optional[bool]) -> None:
        self.app.set_status("OpenWrt: rozhraní se ovládají v detailu - Enter nebo Tab.")

    async def reboot(self, dev: OpenwrtDevice) -> None:
        try:
            await self.call(dev, "system", "reboot")
        except httpx.HTTPError:
            pass
        dev.session = ""

    async def check_updates(self, dev: OpenwrtDevice) -> None:
        global _latest
        latest = os.environ.get(LATEST_ENV, "")
        if not latest:
            if _latest[1] and time.time() - _latest[0] < 3600:
                latest = _latest[1]
            else:
                try:
                    r = await self._http.get(VERSIONS_URL, timeout=10)
                    latest = str(r.json().get("stable_version") or "")
                except (httpx.HTTPError, ValueError) as e:
                    raise OpenwrtError(f"nelze zjistit nejnovější verzi: {e}") from None
                _latest = (time.time(), latest)
        if not dev.version[:1].isdigit():
            raise OpenwrtError(f"verze {dev.version} (snapshot) se neporovnává; stabilní je {latest}")
        dev.new_fw = latest if vtuple(latest) > vtuple(dev.version) else ""

    def update_status(self, dev: OpenwrtDevice) -> str:
        return f"aktuální ({dev.version})"

    def update_hint(self, dev: OpenwrtDevice) -> str:
        return (f"{dev.title}: OpenWrt {dev.new_fw} - upgrade v LuCI (Systém → Zálohování / Flash firmware) "
                "nebo příkazem owut / auc (attended sysupgrade)")

    async def _system_section(self, dev: OpenwrtDevice) -> str:
        res = await self.call(dev, "uci", "get", {"config": "system", "type": "system"})
        vals = (res or {}).get("values") or {}
        if not vals:
            raise OpenwrtError("v /etc/config/system chybí sekce system")
        return next(iter(vals))

    def rename_prompt(self, dev: OpenwrtDevice) -> tuple[str, str, str]:
        return "Hostname", "system.hostname:", dev.hostname

    async def rename_device(self, dev: OpenwrtDevice, name: str) -> None:
        if not name:
            raise OpenwrtError("hostname nesmí být prázdný")
        sect = await self._system_section(dev)
        await self.call(dev, "uci", "set", {"config": "system", "section": sect, "values": {"hostname": name}})
        await self.call(dev, "uci", "commit", {"config": "system"})

    async def network(self, dev: OpenwrtDevice, iface: Optional[Interface]) -> None:
        if not dev.ok:
            self.app.set_status("Nastavení sítě nelze načíst (zařízení je offline nebo nesedí přihlášení).")
            return
        iface = iface or self.mgmt_iface(dev)
        if not iface:
            self.app.set_status("Vyberte rozhraní v detailu (Tab) a stiskněte n.")
            return
        try:
            cfg = ((await self.call(dev, "uci", "get", {"config": "network", "section": iface.name})) or {})
            cfg = cfg.get("values") or {}
        except Exception as e:  # noqa: BLE001
            self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
            return
        proto = str(cfg.get("proto") or "")
        if proto not in ("static", "dhcp"):
            self.app.set_status(f"{iface.name} používá protokol {proto or '?'} - měnit lze jen static / dhcp.")
            return
        ipaddr = cfg.get("ipaddr") or ""
        ipaddr = ipaddr[0] if isinstance(ipaddr, list) else str(ipaddr)
        ip, _, pfx = ipaddr.partition("/")
        mask = str(cfg.get("netmask") or "")
        if pfx:
            mask = str(ipaddress.IPv4Network(f"0.0.0.0/{pfx}").netmask)
        dns = cfg.get("dns") or ""
        dns = dns[0] if isinstance(dns, list) and dns else str(dns or "")
        if not ip and iface.addresses:
            ifc = ipaddress.IPv4Interface(iface.addresses[0])
            ip, mask = str(ifc.ip), str(ifc.netmask)
        mgmt = self.mgmt_iface(dev) is iface
        res = await self.app.network_dialog(
            f"IPv4 - {dev.title}", f"{iface.name} ({iface.comment})" + (" - připojení k routeru" if mgmt else ""),
            proto, self.app.net_defaults({"ip": ip, "netmask": mask, "gw": str(cfg.get("gateway") or ""),
                                          "dns": dns}))
        if not res:
            return
        mode = res["mode"]
        if mode == "dhcp" and proto == "dhcp":
            self.app.set_status(f"Beze změny - {iface.name} už používá DHCP.")
            return
        if mode == "dhcp":
            msg = f"Přepnout {iface.name} na DHCP klienta?"
        else:
            msg = (f"Nastavit statickou IPv4 na {iface.name}?\n\n"
                   f"  IP:    {res['ip']}\n  maska: {res['netmask']} ({prefix_of(res['netmask'])})\n"
                   f"  brána: {res['gw'] or '-'}\n  DNS:   {res['dns'] or '-'}")
            if mgmt and res["ip"] != dev.address:
                msg += f"\n\nAdresa routeru se změní z {dev.address} na {res['ip']}."
        msg += (f"\n\nZměna se použije s pojistkou: když ji do {ROLLBACK} s nepotvrdím\n"
                "(router na nové adrese neodpoví), OpenWrt ji sám vrátí.")
        if not await self.app.confirm("Nastavení sítě", msg):
            return
        sess = dev.session
        try:
            if mode == "dhcp":
                await self.call(dev, "uci", "set", {"config": "network", "section": iface.name,
                                                    "values": {"proto": "dhcp"}})
                await self.call(dev, "uci", "delete", {"config": "network", "section": iface.name,
                                                       "options": ["ipaddr", "netmask", "gateway"]})
            else:
                vals: dict[str, Any] = {"proto": "static", "ipaddr": res["ip"], "netmask": res["netmask"]}
                if res["gw"]:
                    vals["gateway"] = res["gw"]
                if res["dns"]:
                    vals["dns"] = [res["dns"]]
                await self.call(dev, "uci", "set", {"config": "network", "section": iface.name, "values": vals})
            sess = dev.session
            await self.call(dev, "uci", "apply", {"rollback": True, "timeout": ROLLBACK})
        except httpx.HTTPError:
            pass  # spojení se při změně adresy přeruší - potvrdíme níže
        except Exception as e:  # noqa: BLE001
            self.app.notify(str(e), title="Nastavení sítě", severity="error", timeout=8)
            return
        if mgmt and mode == "static":
            self.app.rehost(dev, res["ip"])
        self.app.set_status("Síť nastavena, potvrzuji na routeru…")
        confirmed = False
        for _ in range(ROLLBACK // 3 - 2):
            await asyncio.sleep(3)
            try:
                await self._rpc(dev.host, [sess, "uci", "confirm", {}], timeout=3)
                confirmed = True
                break
            except (httpx.HTTPError, OpenwrtError, PermissionError):
                continue
        dev.session = sess
        if not confirmed:
            self.app.notify(f"{dev.title}: router na {dev.host} neodpověděl - změna se do {ROLLBACK} s vrátí.",
                            title="Nastavení sítě", severity="warning", timeout=15)
        await self.app.wait_back(dev, delay=1)


    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: OpenwrtDevice) -> list[tuple[int, str, str]]:
        probe = OpenwrtDevice(host=dev.host)  # zvláštní relace - neruší přihlášení aplikace
        try:
            await self.login(probe, Credentials("root", ""))
        except (AuthRequired, httpx.HTTPError, OpenwrtError, PermissionError):
            return []
        return [(3, "root bez hesla (tovární nastavení) - webové rozhraní i SSH jsou otevřené",
                 "nastavit heslo: LuCI → System → Administration, nebo passwd přes SSH")]

    async def network_info(self, dev: OpenwrtDevice) -> dict:
        if not dev.ok:
            return {}

        async def opt(obj: str, method: str, args: Optional[dict] = None) -> Any:
            try:
                return await self.call(dev, obj, method, args) or {}
            except (OpenwrtError, AuthRequired, PermissionError, httpx.HTTPError):
                return {}

        hints, leases, uci = await asyncio.gather(opt("luci-rpc", "getHostHints"), opt("luci-rpc", "getDHCPLeases"),
                                                  opt("uci", "get", {"config": "dhcp"}))
        arp = [(ip, mac) for mac, h in (hints or {}).items() for ip in (h or {}).get("ipaddrs") or []]
        out_leases = [(str(x.get("ipaddr")), str(x.get("macaddr")), False)
                      for x in (leases or {}).get("dhcp_leases") or [] if x.get("macaddr")]
        dhcp = []
        for sec in ((uci or {}).get("values") or {}).values():
            if sec.get(".type") == "host" and sec.get("ip") and sec.get("mac"):
                for mac in str(sec["mac"]).split():
                    out_leases.append((str(sec["ip"]), mac, True))
            if sec.get(".type") != "dhcp" or str(sec.get("ignore", "0")) == "1" or not sec.get("interface"):
                continue
            iface = next((i for i in dev.interfaces if i.name == sec["interface"]), None)
            if not iface or not iface.addresses:
                continue
            ifc = ipaddress.IPv4Interface(iface.addresses[0])
            start, limit = int(sec.get("start", 100)), int(sec.get("limit", 150))
            base = ifc.network.network_address
            dhcp.append((str(ifc.network), [(str(base + start), str(base + start + limit - 1))], sec["interface"]))
        return {"arp": arp, "dhcp": dhcp, "leases": out_leases}

    # ------------------------------------------------------------------ klienti
    def clients_scope(self, dev: OpenwrtDevice, iface: Optional[Interface]) -> Optional[str]:
        return "všichni klienti" if iface is None else f"rozhraní {iface.name}"

    async def clients(self, dev: OpenwrtDevice, iface: Optional[Interface]) -> list[Client]:
        async def opt(obj: str, method: str, args: Optional[dict] = None) -> Any:
            try:
                return await self.call(dev, obj, method, args) or {}
            except OpenwrtError:
                return {}  # chybí iwinfo / luci-rpc

        devs, hints, leases, netdev = await asyncio.gather(
            opt("iwinfo", "devices"), opt("luci-rpc", "getHostHints"), opt("luci-rpc", "getDHCPLeases"),
            opt("network.device", "status"))
        wdevs = [str(d) for d in (devs or {}).get("devices") or []]
        infos = await asyncio.gather(*(opt("iwinfo", "info", {"device": d}) for d in wdevs))
        assocs = await asyncio.gather(*(opt("iwinfo", "assoclist", {"device": d}) for d in wdevs))
        hints = {str(k).upper(): v or {} for k, v in (hints or {}).items()}
        lease = {str(x.get("macaddr", "")).upper(): x for x in (leases or {}).get("dhcp_leases") or []}
        bridge_of = {str(m): br for br, st in (netdev or {}).items() for m in (st or {}).get("bridge-members") or []}

        def ip_name(mac: str) -> tuple[str, str]:
            h, le = hints.get(mac, {}), lease.get(mac, {})
            ips = h.get("ipaddrs") or ([le["ipaddr"]] if le.get("ipaddr") else [])
            return (str(ips[0]) if ips else ""), str(h.get("name") or le.get("hostname") or "")

        out: dict[str, tuple[Client, set[str]]] = {}
        for wd, info, assoc in zip(wdevs, infos, assocs):
            for x in (assoc or {}).get("results") or []:
                mac = str(x.get("mac") or "").upper()
                if not mac:
                    continue
                ip, name = ip_name(mac)
                rx, tx = x.get("rx") or {}, x.get("tx") or {}
                ct = x.get("connected_time")
                out[mac] = (Client(
                    key=mac, mac=mac, ip=ip, name=name, where=wd, ssid=str((info or {}).get("ssid") or ""),
                    band=band_of((info or {}).get("frequency")), signal=x.get("signal"),
                    tx_rate=tx["rate"] / 1000 if tx.get("rate") else None,
                    rx_rate=rx["rate"] / 1000 if rx.get("rate") else None,
                    uptime=int(ct) if ct is not None else None,
                    tx_bytes=tx.get("bytes"), rx_bytes=rx.get("bytes"), ref=wd, raw=x), {wd, bridge_of.get(wd, "")})
        own = {i.mac.upper() for i in dev.interfaces if i.mac} | {dev.mac.upper()}
        for mac in set(hints) | set(lease):
            if mac in out or mac in own:
                continue
            ip, name = ip_name(mac)
            if not ip:
                continue
            out[mac] = (Client(key=mac, mac=mac, ip=ip, name=name, wired=True, can_kick=False,
                               raw={"hint": hints.get(mac, {}), "lease": lease.get(mac, {})}), set())
        if iface is None:
            return [c for c, _ in out.values()]
        nets = []
        for a in iface.addresses:
            try:
                nets.append(ipaddress.IPv4Interface(a).network)
            except ValueError:
                pass

        def inside(c: Client, where: set[str]) -> bool:
            if iface.comment and iface.comment in where:  # Wi-Fi v bridge rozhraní (br-lan)
                return True
            try:
                return bool(c.ip) and any(ipaddress.IPv4Address(c.ip) in n for n in nets)
            except ValueError:
                return False

        return [c for c, w in out.values() if inside(c, w)]

    async def kick_client(self, dev: OpenwrtDevice, client: Client) -> None:
        if client.wired or not client.ref:
            raise OpenwrtError("klient není připojený přes Wi-Fi - odpojit nejde")
        try:
            await self.call(dev, f"hostapd.{client.ref}", "del_client",
                            {"addr": client.mac.lower(), "reason": 5, "deauth": True, "ban_time": 0})
        except OpenwrtError as e:
            raise OpenwrtError(f"hostapd: {e} (chybí hostapd ubus / práva?)") from None

    async def raw(self, dev: OpenwrtDevice, command: str) -> Any:
        parts = command.strip().split(" ", 2)
        if len(parts) < 2:
            raise OpenwrtError("zadejte: objekt metoda [JSON], např. system board")
        args = {}
        if len(parts) == 3 and parts[2].strip():
            try:
                args = json.loads(parts[2])
            except json.JSONDecodeError as e:
                raise OpenwrtError(f"neplatný JSON: {e}") from None
        return await self.call(dev, parts[0], parts[1], args, timeout=20)
