"""LAN Commander (lc) - hlavní TUI aplikace. Typově specifické věci řeší ovladače v lancommander/drivers."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from typing import Any, Awaitable, Callable, Iterable, Optional

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Label, Static

from . import __version__
from .config import Config
from .discovery import (PRINTER_PORTS, _port_open, default_gateway, local_networks, mdns_discover, mndp_discover,
                        sadp_device, sadp_discover, scan_networks)
from .drivers import DRIVERS, HTTP_KINDS, AuthRequired, Credentials, Device, Driver
from .drivers.base import split_host
from .fmt import LBL, fmt_power
from .widgets import ClickTable, ConfirmDialog, CredentialsDialog, FKeyBar, InputDialog, MenuDialog, NetworkDialog, TextViewer

APP_NAME = "LAN Commander"

HELP = """\
[b #ffff55]LAN Commander (lc)[/] - správa zařízení v lokální síti:
Shelly, Tasmota, WLED, ESPHome, MikroTik, OpenWrt, UniFi, Hikvision a obecně čehokoli přes SNMP

[b #ffff55]Funkční klávesy[/] (na lištu dole lze klikat i myší)
  [b]F1[/], [b]?[/]          nápověda
  [b]F2[/]             přejmenovat zařízení (v detailu: výstup / komentář rozhraní)
  [b]F3[/], [b]Ctrl+F[/]     hledat zařízení v síti - zeptá se na podsítě (přes VPN zadejte vzdálenou síť)
  [b]n[/]              nastavení sítě: DHCP / statická IP
  [b]F5[/], [b]u[/]          aktualizace firmwaru (dostupné verze se zjistí samy po přihlášení k zařízení);
                 MikroTik s aktuálním RouterOS: upgrade RouterBOOT a restart
  [b]F6[/], [b]Ctrl+R[/]     obnovit stav
  [b]F7[/]             přidat zařízení podle IP (typ se rozpozná sám), nebo celou síť 192.168.1.0/24
                 (stejný dialog se otevře i po spuštění - s předvyplněnou sítí, kterou lze přepsat)
  [b]F8[/], [b]Delete[/]     odebrat ze seznamu
  [b]F9[/]             menu se všemi akcemi (šipky + Enter)
  [b]F10[/], [b]q[/], [b]Ctrl+C[/]  konec

[b #ffff55]Panely[/]
  [b]Tab[/]            přepíná mezi seznamem zařízení a detailem
  [b]Esc[/]            návrat z detailu / příkazové řádky do seznamu
  [b]l[/]              rozložení: detail dole / vpravo
  [b]F4[/], [b]t[/]          filtr typů zařízení (lze vybrat víc: mezerník = zaškrtnout, Enter = použít)
  [b]k[/]              připojení klienti (UniFi, MikroTik, OpenWrt): signál, rychlost, IP; v detailu jen
                 vybraného AP / rozhraní (na AP i Enter / klik); d = odpojit Wi-Fi klienta, o = řazení
  [b]P[/]              porty switche / brány UniFi (v detailu, i Enter / klik): linka, rychlost, provoz,
                 přeneseno, PoE, chyby a co je na portu připojené; o = řazení, d = skrýt porty bez linky
  [b]i[/]              náhled kamery v textu (i Enter / klik na kanál kamery v detailu); v okně c = režim
                 (bloky → ASCII → barevné ASCII), mezerník = pauza,
                 +/- = rychlost obnovy, ←/→ = další kamera NVR, s = uložit snímek
  [b]Enter[/]          v seznamu: přejde do detailu; v detailu: přepne výstup / rozhraní
  [b]Insert[/], [b]Ctrl+T[/] označí zařízení (akce se pak provedou na všech označených)
  [b]*[/]              invertuje označení,  [b]Ctrl+U[/] zruší označení

[b #ffff55]Ovládání[/]
  [b]Mezerník[/]       přepnout,  [b]+[/] / [b]-[/] zapnout / vypnout
  [b]o[/] / [b]c[/] / [b]s[/]      roleta otevřít / zavřít / stop
  [b]r[/]              restart zařízení
  [b]p[/]              přihlašovací údaje (uživatel + heslo); fungující údaje se samy zkusí i na
                 ostatních zařízeních stejného typu, která přihlášení odmítají
  [b]v[/]              surová data zařízení / položky (JSON)
  [b]:[/]              příkazová řádka pro vybrané zařízení (podle typu, viz níže)
  [b]a[/]              analýza sítě: zařízení bez hesla, zastaralý firmware, nešifrované služby,
                 výchozí SNMP community, firewall/UPnP/skripty MikroTiku, neznámá zařízení,
                 konflikty IP, více DHCP serverů, vadné disky, offline kamery…; s = uložit zprávu

"""


def split_hosts_nets(items: Iterable[str]) -> tuple[list[str], list[str]]:
    """Rozdělí zadání na adresy zařízení a sítě (zápis ip/maska, např. 192.168.1.0/24)."""
    hosts, nets = [], []
    for it in items:
        it = it.strip()
        if not it:
            continue
        if "/" in it and "://" not in it:
            try:
                nets.append(str(ipaddress.ip_network(it, strict=False)))
                continue
            except ValueError:
                pass
        hosts.append(it)
    return hosts, nets


class DeviceManager(App):
    TITLE = APP_NAME
    CSS_PATH = "app.tcss"
    ENABLE_COMMAND_PALETTE = False

    BINDINGS = [
        Binding("f1,question_mark", "help", "Pomoc"),
        Binding("f2", "rename", "Přejmenovat"),
        Binding("f3,ctrl+f", "scan", "Hledat"),
        Binding("f4,t", "filter_kind", "Filtr"),
        Binding("n", "network", show=False),
        Binding("f5,u", "update_fw", "Aktualizace"),
        Binding("f6,ctrl+r", "refresh", "Obnovit"),
        Binding("f7", "add", "Přidat"),
        Binding("f8,delete", "remove", "Odebrat"),
        Binding("f9", "menu", "Menu"),
        Binding("f10,q", "quit", "Konec"),
        Binding("ctrl+c,ctrl+q", "quit", show=False, priority=True),
        Binding("i", "camera", show=False),
        Binding("k", "clients", show=False),
        Binding("P", "ports", show=False),
        Binding("space", "toggle", show=False),
        Binding("tab", "switch_panel", show=False, priority=True),
        Binding("insert,ctrl+t", "mark", show=False),
        Binding("asterisk", "invert_marks", show=False),
        Binding("ctrl+u", "unmark", show=False),
        Binding("plus", "set_on(True)", show=False),
        Binding("minus", "set_on(False)", show=False),
        Binding("o", "cover('open')", show=False),
        Binding("c", "cover('close')", show=False),
        Binding("s", "cover('stop')", show=False),
        Binding("r", "reboot", show=False),
        Binding("p", "password", show=False),
        Binding("v", "view", show=False),
        Binding("colon", "command", show=False),
        Binding("l", "toggle_layout", show=False),
        Binding("a", "audit", show=False),
        Binding("escape", "escape", show=False),
    ]

    def __init__(
        self,
        config: Config,
        extra_hosts: Iterable[str] = (),
        subnets: Iterable[str] = (),
        use_mdns: bool = True,
        use_mndp: bool = True,
        scan_on_start: bool = False,
        load_last: bool = False,
        kind_filter: "str | Iterable[str]" = "",
    ) -> None:
        super().__init__()
        self.config = config
        self.extra_hosts = list(extra_hosts)
        self.cli_subnets = list(subnets)
        self.use_mdns = use_mdns
        self.use_mndp = use_mndp
        self.scan_on_start = scan_on_start
        self.load_last = load_last
        if isinstance(kind_filter, str):
            kind_filter = kind_filter.replace(";", ",").split(",")
        self.kind_filter: set[str] = {k.strip().lower() for k in kind_filter if k.strip()}  # prázdné = všechny
        self._upd_checked: set[tuple[str, str]] = set()  # u kterých zařízení už proběhla kontrola aktualizací
        self._upd_sem = asyncio.Semaphore(8)
        self.cam_mode = "blocks"  # režim náhledu kamery (c v náhledu; pamatuje se do konce běhu)
        self.devices: dict[str, Device] = {}
        self.marked: set[str] = set()
        self.drivers: dict[str, Driver] = {cls.kind: cls(self) for cls in DRIVERS}
        self.unknown = Driver(self)  # zařízení, jehož typ ještě neznáme
        self._refreshing = False
        self._scanning = False
        self._shown_device: Optional[str] = None
        self._detail_kind: Optional[str] = None
        self._cred_tried: dict[str, set[tuple[str, str]]] = {}  # host -> už vyzkoušené (uživatel, heslo)

    # ================================================================== layout
    def compose(self) -> ComposeResult:
        yield Static(id="menubar")
        with Horizontal(id="panels", classes="bottom" if self.config.layout == "bottom" else ""):
            with Vertical(id="left", classes="panel"):
                yield DataTable(id="devices", cursor_type="row")
            with Vertical(id="right", classes="panel"):
                yield Static(id="info")
                yield ClickTable(id="comps", cursor_type="row")
        yield Static(id="status")
        with Horizontal(id="cmdline"):
            yield Label("> ", id="prompt")
            yield Input(id="cmd", placeholder="':' = příkaz pro vybrané zařízení")
        yield FKeyBar(id="fkeys")

    def on_mount(self) -> None:
        dt = self.query_one("#devices", DataTable)
        dt.add_column(" ", key="mark", width=1)
        dt.add_column("Typ", key="kind")
        dt.add_column("Název", key="name")
        dt.add_column("Stav", key="state", width=18)
        dt.add_column("Zátěž", key="load")
        dt.add_column("Model", key="model")
        dt.add_column("Verze", key="version")
        dt.add_column("Adresa", key="host")
        self.query_one("#left").border_title = " Zařízení "
        self.query_one("#right").border_title = " Detail "

        if bad := self.kind_filter - set(self.drivers):
            self.notify(f"Neznámý typ: {', '.join(sorted(bad))} - ignoruji.", severity="warning")
            self.kind_filter -= bad
        if self.load_last:  # jinak se začíná s prázdným seznamem (hesla zůstávají uložená)
            for host, kind in self.config.devices.items():
                self.devices[host] = self._new_device(kind, host)
        added = False
        hosts, nets = split_hosts_nets(self.extra_hosts)
        if nets:  # --host 192.168.1.0/24 = prohledat síť
            self.cli_subnets += [n for n in nets if n not in self.cli_subnets]
            self.scan_on_start = True
        self.extra_hosts = hosts
        for h in self.extra_hosts:
            kind, host = self.split_kind(h)
            if host not in self.devices:
                self.devices[host] = self._new_device(kind, host)
                added = True
        if added:
            self._remember_hosts()
        if self.config.migrated:
            self.notify("Převzata zařízení a hesla z:\n" + "\n".join(self.config.migrated),
                        title="Konfigurace", timeout=10)

        dt.focus()
        self.refresh_views()
        self.set_interval(1.0, self.update_menubar)
        self.set_interval(1.0, self._tick_timers)
        self.set_interval(1.0, self.auto_refresh)
        if self.devices:
            self.refresh_all()
        if self.scan_on_start or self.cli_subnets:  # --scan / --subnet / --host síť: hledat hned
            self.action_scan(ask=False)
        elif not self.devices:  # jinak se zeptat, co prohledat (předvyplněná síť jde přepsat na jinou)
            self.action_add(startup=True)

    async def on_unmount(self) -> None:
        for drv in self.drivers.values():
            await drv.aclose()

    # ================================================================== typy zařízení
    def drv(self, dev: Device) -> Driver:
        return self.drivers.get(dev.kind, self.unknown)

    def _new_device(self, kind: str, host: str) -> Device:
        drv = self.drivers.get(kind)
        return drv.new(host) if drv else Device(host=host)

    def split_kind(self, host: str) -> tuple[str, str]:
        """'tasmota:192.168.1.5' -> ('tasmota', '192.168.1.5'); bez typu -> ('', host)."""
        head, sep, rest = host.strip().partition(":")
        if sep and head.lower() in self.drivers and rest:
            return head.lower(), rest.removeprefix("//")
        return "", host.strip()

    def by_driver(self, devs: list[Device]) -> list[tuple[Driver, list[Device]]]:
        groups: dict[str, list[Device]] = {}
        for d in devs:
            if d.kind:
                groups.setdefault(d.kind, []).append(d)
        return [(self.drivers[k], v) for k, v in groups.items()]

    async def detect(self, host: str, timeout: Optional[float] = None) -> Optional[Device]:
        """Rozpozná typ zařízení na adrese (všechny typy souběžně, vyhrává pořadí v DRIVERS).

        Odmítnuté přihlášení = typ rozpoznán (údaje se zadají klávesou p).
        """
        kind, host = self.split_kind(host)
        scheme = split_host(host)[0]
        if kind:
            kinds = [kind]
        elif scheme in ("api", "api-ssl", "apis", "rest"):
            kinds = ["mikrotik"]
        elif scheme == "https":
            kinds = ["hikvision", "openwrt", "unifi", "mikrotik"]
        else:
            kinds = list(self.drivers)
        res = await asyncio.gather(*(self.drivers[k].probe(host, timeout) for k in kinds), return_exceptions=True)
        return next((r for r in res if isinstance(r, Device)), None)

    # ================================================================== pomocné
    def set_status(self, msg: str) -> None:
        bar = self.query("#status")
        if bar:  # při ukončování už obrazovka neexistuje - úlohy na pozadí nesmějí spadnout
            bar.first(Static).update(msg)

    async def action_quit(self) -> None:
        """Konec: nejdřív zastavit úlohy na pozadí (hledání, obnova), pak zavřít aplikaci."""
        self.workers.cancel_all()
        self.exit()

    def sorted_devices(self) -> list[Device]:
        """Zařízení v seznamu (podle filtru typu)."""
        devs = self.devices.values()
        if self.kind_filter:
            devs = [d for d in devs if d.kind in self.kind_filter]
        return sorted(devs, key=lambda d: (d.title.lower(), d.host))

    def update_left_title(self) -> None:
        left = self.query_one("#left")
        if self.kind_filter:
            n = sum(1 for d in self.devices.values() if d.kind in self.kind_filter)
            left.border_title = f" Zařízení: jen {self.filter_label()} ({n} z {len(self.devices)}) - F4 = filtr "
        else:
            left.border_title = " Zařízení "

    def filter_label(self) -> str:
        if not self.kind_filter:
            return "všechny typy"
        return ", ".join(drv.label for k, drv in self.drivers.items() if k in self.kind_filter)

    def action_filter_kind(self) -> None:
        from .widgets import KindFilterDialog

        counts = {k: sum(1 for d in self.devices.values() if d.kind == k) for k in self.drivers}
        kinds = [(k, drv.label, counts[k]) for k, drv in self.drivers.items()]

        def chosen(sel: Optional[set[str]]) -> None:
            if sel is not None:
                self.set_filter(sel)

        self.push_screen(KindFilterDialog(kinds, self.kind_filter, len(self.devices)), chosen)

    def action_camera(self, key: Optional[str] = None) -> None:
        dev = self.current_device()
        if not dev:
            return
        drv = self.drv(dev)
        cams = drv.cameras(dev)
        if not cams:
            self.set_status(f"{dev.title}: nemá kameru (náhled umí Hikvision)." if dev.ok or not dev.kind
                            else f"{dev.title}: nejdřív se přihlaste (p).")
            return
        start = 0
        if key is None and self.in_detail():
            key = getattr(self.current_item(), "key", None)
        keys = [k for k, _ in cams]
        if key in keys:
            start = keys.index(key)
        else:  # první kamera, která není offline
            start = next((i for i, (_, n) in enumerate(cams) if not n.endswith("(offline)")), 0)
        from .widgets import CameraScreen

        self.push_screen(CameraScreen(f"Kamera - {dev.title}", cams, start, lambda k: drv.snapshot(dev, k),
                                      self.cam_mode))

    def set_filter(self, kinds: Iterable[str]) -> None:
        self.kind_filter = {k for k in kinds if k in self.drivers}
        if self.kind_filter == set(self.drivers):
            self.kind_filter = set()  # všechny zaškrtnuté = bez filtru (i pro typy přidané později)
        visible = {d.host for d in self.sorted_devices()}
        self.marked &= visible  # označení skrytých zařízení zrušíme, ať se na ně akce nepoužijí
        self.refresh_views()
        self.query_one("#devices", DataTable).focus()
        self.set_status(f"Filtr: {self.filter_label()} ({len(visible)} zařízení). F4 = změnit filtr.")

    def current_device(self) -> Optional[Device]:
        dt = self.query_one("#devices", DataTable)
        if dt.row_count == 0:
            return None
        try:
            key = dt.coordinate_to_cell_key(dt.cursor_coordinate).row_key.value
        except Exception:  # noqa: BLE001
            return None
        return self.devices.get(key or "")

    def current_item(self) -> Any:
        dev = self.current_device()
        ct = self.query_one("#comps", DataTable)
        if not dev or ct.row_count == 0:
            return None
        try:
            key = ct.coordinate_to_cell_key(ct.cursor_coordinate).row_key.value
        except Exception:  # noqa: BLE001
            return None
        return self.drv(dev).item(dev, key or "")

    def in_detail(self) -> bool:
        return self.focused is self.query_one("#comps", DataTable)

    def target_devices(self) -> list[Device]:
        if self.marked:
            return [d for d in self.sorted_devices() if d.host in self.marked]
        dev = self.current_device()
        return [dev] if dev else []

    def _remember_hosts(self) -> None:
        self.config.devices = {h: d.kind for h, d in self.devices.items()}
        self.config.save()

    def _replace(self, old: Device, new: Device) -> None:
        """Zařízení se přesunulo na jinou adresu nebo se zjistil jeho typ."""
        self.drv(old).forget(old)
        self.devices.pop(old.host, None)
        if old.host in self.marked:
            self.marked.discard(old.host)
            self.marked.add(new.host)
        self.devices[new.host] = new
        self._remember_hosts()

    def _move_cursor_to(self, host: str) -> None:
        keys = [d.host for d in self.sorted_devices()]
        if host in keys:
            self.query_one("#devices", DataTable).move_cursor(row=keys.index(host))

    # ---------------------------------------------------- pomocné pro ovladače (volat z workeru)
    async def confirm(self, title: str, message: str) -> bool:
        return bool(await self.push_screen_wait(ConfirmDialog(title, message)))

    async def choose(self, title: str, items: list) -> Optional[str]:
        """Výběr z nabídky (položky jako v menu F9); vrací akci vybrané položky nebo None."""
        return await self.push_screen_wait(MenuDialog(title, items))

    async def network_dialog(self, title: str, iface: str, mode: str, values: dict[str, str]) -> Optional[dict]:
        return await self.push_screen_wait(NetworkDialog(title, iface, mode, values))

    def net_defaults(self, vals: dict[str, str]) -> dict[str, str]:
        """Doplní do předvyplnění dialogu sítě masku, bránu a DNS odvozené z lokální sítě."""
        vals = {k: vals.get(k) or "" for k in ("ip", "netmask", "gw", "dns")}
        if vals["ip"] and (not vals["netmask"] or not vals["gw"]):
            try:
                addr = ipaddress.IPv4Address(vals["ip"])
                net = next((n for n in local_networks() if addr in n), None)
            except ValueError:
                net = None
            vals["netmask"] = vals["netmask"] or (str(net.netmask) if net else "255.255.255.0")
            gw = default_gateway()
            try:
                gw_ok = bool(gw) and net is not None and ipaddress.IPv4Address(gw) in net
            except ValueError:
                gw_ok = False
            vals["gw"] = vals["gw"] or (gw if gw_ok else "")
        vals["dns"] = vals["dns"] or vals["gw"]
        return vals

    def rehost(self, dev: Device, new_ip: str) -> None:
        """Zařízení dostalo novou IP - přesune ho v seznamu (jen když je zadané IP adresou, ne jménem)."""
        scheme, ip, port = split_host(dev.host)
        if ip == new_ip:
            return
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            return  # host je jméno - necháme ho být
        self.drv(dev).forget(dev)
        old = dev.host
        self.devices.pop(old, None)
        dev.host = (f"{scheme}://" if scheme else "") + new_ip + (f":{port}" if port else "")
        if old in self.marked:
            self.marked.discard(old)
            self.marked.add(dev.host)
        self.devices[dev.host] = dev
        self._remember_hosts()

    async def wait_back(self, dev: Device, delay: float) -> None:
        """Po změně sítě počká a ověří, že zařízení odpovídá."""
        self.set_status("Síť nastavena, čekám na zařízení…")
        await asyncio.sleep(delay)
        await self.refresh_dev(dev)
        self.refresh_views()
        self._move_cursor_to(dev.host)
        if dev.online:
            self.set_status(f"Síť nastavena: {dev.title} je dostupné na {dev.host}.")
        else:
            self.set_status(f"Zařízení zatím neodpovídá na {dev.host} - zkuste za chvíli F6, případně F3 = hledat.")

    async def run_on(
        self, devs: list[Device], what: str, fn: Callable[[Device], Awaitable[Any]], delay: float = 0.4
    ) -> None:
        """Provede akci na zařízeních souběžně, ohlásí chyby a pak zařízení obnoví."""
        errors: list[str] = []

        async def one(d: Device) -> None:
            try:
                await self.drv(d).prepare(d)
                await fn(d)
            except AuthRequired:
                d.needs_auth = True
                errors.append(f"{d.title}: vyžaduje přihlášení (klávesa p)")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{d.title}: {e}")

        self.set_status(f"{what}…")
        await asyncio.gather(*(one(d) for d in devs))
        if errors:
            self.notify("\n".join(errors), title=what, severity="error", timeout=8)
            self.set_status(f"{what}: {len(errors)} chyb")
        else:
            self.set_status(f"{what}: OK" + (f" ({len(devs)} zařízení)" if len(devs) > 1 else ""))
        if delay:
            await asyncio.sleep(delay)
        await asyncio.gather(*(self.refresh_dev(d) for d in devs))
        self.refresh_views()

    # ================================================================== vykreslení
    def update_menubar(self) -> None:
        if not self.screen_stack or not self.query("#menubar"):
            return  # aplikace se ukončuje
        self.update_left_title()
        devs = list(self.devices.values())
        online = sum(1 for d in devs if d.ok)
        powers = [p for d in devs if d.ok and (p := self.drv(d).power(d)) is not None]
        upd = sum(1 for d in devs if d.fw_available)
        parts = [
            Text(f" {APP_NAME} ", style="bold"),
            Text(f"│ zařízení: {online}/{len(devs)} online "),
        ]
        counts = [f"{drv.label} {n}" for drv in self.drivers.values()
                  if (n := sum(1 for d in devs if d.kind == drv.kind))]
        if counts:
            parts.append(Text(f"({', '.join(counts)}) ", style="#000080"))
        if powers:
            parts.append(Text(f"│ příkon: {fmt_power(sum(powers))} W "))
        if upd:
            parts.append(Text(f"│ aktualizace FW: {upd} ", style="bold #800000"))
        if self.marked:
            parts.append(Text(f"│ označeno: {len(self.marked)} ", style="bold #000080"))
        left = Text.assemble(*parts)
        right = Text(time.strftime("%H:%M:%S "))
        bar = self.query_one("#menubar", Static)
        pad = max(1, bar.size.width - left.cell_len - right.cell_len)
        bar.update(Text.assemble(left, " " * pad, right))

    def _device_row(self, d: Device) -> tuple:
        drv = self.drv(d)
        marked = d.host in self.marked
        if d.updating_since:
            state = Text("aktualizace…", style="bold #ffff55")
        elif d.online is None:
            state = Text("…", style="#808080")
        elif d.needs_auth:
            state = Text("PŘIHLÁŠENÍ", style="bold #ff5555")
        elif not d.online:
            state = Text("offline", style="#ff5555")
        else:
            state = drv.state(d)
            if d.fw_available:
                state.append(" ↑", style="bold #ffff55")
        return (
            Text("*" if marked else " ", style="bold #ffff55"),
            Text(drv.label, style="#808080"),
            Text(d.title, style="bold #ffff55" if marked else ""),
            state,
            drv.load(d) if d.ok else Text(""),
            Text(d.model_name),
            Text(d.fw_version),
            Text(d.host),
        )

    def refresh_views(self) -> None:
        if not self.query("#devices"):
            return  # aplikace se ukončuje
        dt = self.query_one("#devices", DataTable)
        devs = self.sorted_devices()
        keys = [d.host for d in devs]
        existing = [rk.value for rk in dt.rows]
        if keys == existing:
            cols = ("mark", "kind", "name", "state", "load", "model", "version", "host")
            for d in devs:
                for col, val in zip(cols, self._device_row(d)):
                    dt.update_cell(d.host, col, val, update_width=True)
        else:
            cur = self.current_device()
            cur_key = cur.host if cur else None
            dt.clear()
            for d in devs:
                dt.add_row(*self._device_row(d), key=d.host)
            if cur_key in keys:
                dt.move_cursor(row=keys.index(cur_key), animate=False)
        self.refresh_detail()
        self.update_menubar()

    def refresh_detail(self) -> None:
        dev = self.current_device()
        info = self.query_one("#info", Static)
        ct = self.query_one("#comps", DataTable)
        right = self.query_one("#right")
        if not dev:
            right.border_title = " Detail "
            msg = (f"Žádné zařízení typu {self.filter_label()}. F4 = změnit filtr."
                   if self.kind_filter and self.devices else "Žádné zařízení. F3 = hledat v síti, F7 = přidat ručně.")
            info.update(Text(msg, style="#c0c0c0"))
            ct.clear()
            self._shown_device = None
            return
        drv = self.drv(dev)
        right.border_title = f" {drv.label}: {dev.title} " if dev.kind else f" {dev.title} "

        if self._detail_kind != dev.kind:
            ct.clear(columns=True)
            for label, key in drv.columns:
                ct.add_column(label, key=key)
            self._detail_kind = dev.kind
            self._shown_device = None

        t = drv.info(dev)
        if dev.error:
            t.append("\nChyba:   ", LBL)
            t.append(dev.error + ("  (p = přihlášení)" if dev.needs_auth else ""), style="bold #ff5555")
        info.update(t)

        rows = drv.rows(dev)
        cols = [k for _, k in drv.columns]
        keys = [k for k, _ in rows]
        existing = [rk.value for rk in ct.rows]
        if keys == existing and self._shown_device == dev.host:
            for k, vals in rows:
                for col, val in zip(cols, vals):
                    ct.update_cell(k, col, val, update_width=True)
        else:
            cur = ct.cursor_row if self._shown_device == dev.host else 0
            ct.clear()
            for k, vals in rows:
                ct.add_row(*vals, key=k)
            if rows:
                ct.move_cursor(row=min(cur, len(rows) - 1), animate=False)
        self._shown_device = dev.host

    @on(DataTable.RowHighlighted, "#devices")
    def _device_highlighted(self) -> None:
        self.refresh_detail()

    @on(DataTable.RowSelected, "#devices")
    def _device_selected(self) -> None:
        self.query_one("#comps", DataTable).focus()

    @on(DataTable.RowSelected, "#comps")
    def _comp_selected(self) -> None:
        if not self._open_item_camera():  # Enter na kanálu kamery = náhled, na AP = klienti, jinak přepnout
            self.action_toggle()

    @on(ClickTable.RowClicked, "#comps")
    def _comp_clicked(self) -> None:
        self.call_after_refresh(self._open_item_camera)  # kurzor už je na kliknutém řádku

    def _item_camera(self) -> Optional[str]:
        """Klíč kamery, pokud je v detailu vybraný kanál kamery."""
        dev = self.current_device()
        item = self.current_item()
        key = getattr(item, "key", None)
        if dev and key and key in [k for k, _ in self.drv(dev).cameras(dev)]:
            return key
        return None

    def _open_item_camera(self) -> bool:
        """Enter / klik na položku detailu: náhled kamery, porty switche, nebo klienti AP. False = nic se neotevřelo."""
        from .widgets import CameraScreen, ClientsScreen, PortsScreen

        if isinstance(self.screen, (CameraScreen, ClientsScreen, PortsScreen)):
            return True  # už otevřený (klik + Enter ze stejného kliknutí)
        key = self._item_camera()
        if key is not None:
            self.action_camera(key)
            return True
        dev, item = self.current_device(), self.current_item()
        if dev and dev.ok and item is not None and self.drv(dev).ports_on_enter(dev, item):
            self.action_ports()
            return True
        if dev and dev.ok and item is not None and self.drv(dev).clients_on_enter(dev, item):
            self.action_clients()
            return True
        return False

    def action_clients(self) -> None:
        """Připojení klienti AP / routeru (v detailu jen vybrané položky)."""
        from .widgets import ClientsScreen

        dev = self.current_device()
        if not dev:
            return
        drv = self.drv(dev)
        item = self.current_item() if self.in_detail() else None
        scope = drv.clients_scope(dev, item)
        if scope is None and item is not None:  # položka klienty nemá (např. brána) - ukážeme všechny
            item, scope = None, drv.clients_scope(dev, None)
        if scope is None:
            self.set_status(f"{dev.title}: seznam klientů umí UniFi, MikroTik a OpenWrt.")
            return
        if not dev.ok:
            self.set_status(f"{dev.title}: nejdřív se přihlaste (p).")
            return
        self.push_screen(ClientsScreen(f"Klienti - {dev.title}: {scope}", lambda: drv.clients(dev, item),
                                       lambda c: drv.kick_client(dev, c)))

    def action_ports(self) -> None:
        """Porty vybraného switche / brány (v detailu)."""
        from .widgets import PortsScreen

        dev = self.current_device()
        if not dev:
            return
        drv = self.drv(dev)
        item = self.current_item() if self.in_detail() else None
        scope = drv.ports_scope(dev, item)
        if scope is None:
            self.set_status(f"{dev.title}: porty umí UniFi - vyberte v detailu switch nebo bránu (Tab).")
            return
        if not dev.ok:
            self.set_status(f"{dev.title}: nejdřív se přihlaste (p).")
            return
        self.push_screen(PortsScreen(f"Porty - {dev.title}: {scope}", lambda: drv.ports(dev, item)))

    # ================================================================== obnova stavu
    def _interval(self, d: Device) -> float:
        if not d.kind:
            return 30.0  # nerozpoznané zařízení zkoušíme jen občas
        return max(1.0, self.config.refresh_interval or self.drv(d).refresh_interval)

    def auto_refresh(self) -> None:
        if self._refreshing or self._scanning or not self.devices:
            return
        now = time.time()
        due = [d for d in self.devices.values() if now - d.polled >= self._interval(d)]
        if due:
            self.refresh_all(due)

    async def refresh_dev(self, dev: Device) -> None:
        dev.polled = time.time()
        if dev.kind:
            await self.drv(dev).refresh(dev)
            self._auto_check_updates(dev)
            return
        found = await self.detect(dev.host)
        if found is None:
            dev.online = False
            dev.error = "neodpovídá jako žádný podporovaný typ zařízení"
            return
        self._replace(dev, found)
        found.polled = time.time()
        await self.drv(found).refresh(found)
        self._auto_check_updates(found)

    def _auto_check_updates(self, dev: Device) -> None:
        """Po prvním úspěšném přihlášení k zařízení zjistit dostupné aktualizace (na pozadí, jednou za běh)."""
        key = (dev.kind, dev.id or dev.host)
        if not dev.ok or key in self._upd_checked or dev.fw_available or dev.updating_since:
            return
        self._upd_checked.add(key)

        async def check() -> None:
            async with self._upd_sem:
                try:
                    await self.drv(dev).check_updates(dev)
                    await self.drv(dev).refresh(dev)  # nová verze se u některých typů projeví až ve stavu
                except Exception:  # noqa: BLE001 - kontrola je jen informativní (F5 ji zopakuje s hlášením)
                    return
            if dev.fw_available and dev.host in self.devices:
                self.refresh_views()

        self.run_worker(check(), group="update-check")

    @work(group="refresh")
    async def refresh_all(self, devs: Optional[list[Device]] = None) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        try:
            await asyncio.gather(*(self.refresh_dev(d) for d in (devs or list(self.devices.values()))))
            self._merge_duplicates()
            await self._try_known_credentials()
            self._check_updates()
            self.refresh_views()
        finally:
            self._refreshing = False

    def _tick_timers(self) -> None:
        """Odpočet časovačů výstupů; po doběhnutí hned načte nový stav zařízení."""
        redraw = False
        for kind, drv in self.drivers.items():
            running, expired = drv.tick([d for d in self.devices.values() if d.kind == kind])
            for d in expired:
                self._refresh_after_timer(d)
            redraw = redraw or (running and not expired)
        if redraw:
            self.refresh_views()

    @work(group="refresh-one")
    async def _refresh_after_timer(self, dev: Device) -> None:
        """Zařízení může s přepnutím po doběhnutí časovače chvíli otálet - zkusíme to dvakrát."""
        for delay in (1.0, 2.0):
            await asyncio.sleep(delay)
            await self.refresh_dev(dev)
            self.refresh_views()
            if not self.drv(dev).timer_pending(dev):
                break

    def _check_updates(self) -> None:
        """Hlídá zařízení, na kterých běží aktualizace firmwaru."""
        for d in self.devices.values():
            if not d.updating_since:
                continue
            drv = self.drv(d)
            elapsed = time.time() - d.updating_since
            if d.ok and d.fw_version and d.fw_version != d.updating_from and elapsed > 5:
                msg = f"{d.title}: {d.updating_from} → {d.fw_version}"
                if d.fw_available:
                    msg += f"\nJe k dispozici další aktualizace {d.fw_available} (aktualizuje se po krocích)."
                if getattr(d, "fw_upgradable", False):
                    msg += f"\nRouterBOOT {d.fw_current} → {d.fw_upgrade}: F5 = upgrade RouterBOOT a restart."
                self.notify(msg, title=f"Aktualizace {drv.fw_label} dokončena", timeout=15)
                d.updating_since, d.updating_from = 0.0, ""
            elif elapsed > drv.update_timeout:
                self.notify(f"{d.title}: verze se ani po {drv.update_timeout // 60} min nezměnila "
                            f"(stále {d.fw_version}).", title="Aktualizace", severity="error", timeout=15)
                d.updating_since, d.updating_from = 0.0, ""

    def _merge_duplicates(self) -> None:
        """Stejné zařízení pod dvěma adresami (např. změna IP) - necháme to dostupné."""
        by_id: dict[tuple[str, str], list[Device]] = {}
        for d in self.devices.values():
            if d.id and d.kind:
                by_id.setdefault((d.kind, d.id), []).append(d)
        changed = False
        for same in by_id.values():
            if len(same) < 2:
                continue
            same.sort(key=lambda d: (not d.ok, -d.last_seen))
            for extra in same[1:]:
                self.devices.pop(extra.host, None)
                self.drv(extra).forget(extra)
                self.marked.discard(extra.host)
                changed = True
        if changed:
            self._remember_hosts()

    def _working_credentials(self, kind: str) -> list[Credentials]:
        """Přihlašovací údaje, které fungují na některém zařízení daného typu, a výchozí údaje typu."""
        out: list[Credentials] = []
        devs = [d for d in self.devices.values() if d.kind == kind and d.ok]
        for c in [self.config.credentials_for(d) for d in devs] + [self.config.default_credentials(kind)]:
            if all((c.user, c.password) != (o.user, o.password) for o in out):
                out.append(c)
        return out

    async def _try_known_credentials(self) -> None:
        """Zařízením s odmítnutým přihlášením zkusí údaje fungující jinde - každou kombinaci jen jednou,
        aby je nezaplavily neúspěšné pokusy (a nespustila se ochrana proti brute-force)."""
        targets = [d for d in self.devices.values() if d.needs_auth and d.kind]
        if not targets:
            return
        found: list[str] = []

        async def one(d: Device) -> None:
            drv = self.drv(d)
            tried = self._cred_tried.setdefault(d.host, set())
            cur = self.config.credentials_for(d)
            tried.add((cur.user, cur.password))
            for c in self._working_credentials(d.kind):
                key = (c.user, c.password)
                if key in tried:
                    continue
                ok = await drv.check_login(d, c)
                if ok is None:
                    return  # nedostupné / nepodporované - zkusíme příště
                tried.add(key)
                if ok:
                    self.config.set_credentials(d, c.user, c.password)
                    drv.forget(d)
                    await drv.refresh(d)
                    found.append(f"{d.title} (uživatel {c.user})")
                    return

        await asyncio.gather(*(one(d) for d in targets))
        if found:
            self.config.save()
            self.notify("\n".join(found), title="Použity přihlašovací údaje z jiného zařízení", timeout=8)
            self.refresh_views()

    # ================================================================== akce - ovládání
    @work(group="action")
    async def action_toggle(self) -> None:
        await self._switch(None)

    @work(group="action")
    async def action_set_on(self, on: bool) -> None:
        await self._switch(on)

    async def _switch(self, on: Optional[bool]) -> None:
        if self.in_detail():
            dev, item = self.current_device(), self.current_item()
            if dev and item is not None:
                await self.drv(dev).switch_item(dev, item, on)
            return
        targets = self.target_devices()
        if targets and all(d.needs_auth for d in targets):
            self.set_status("Zařízení vyžaduje přihlášení - zadejte údaje klávesou p.")
            return
        for drv, devs in self.by_driver(targets):
            await drv.switch_devices(devs, on)

    @work(group="action")
    async def action_cover(self, action: str) -> None:
        if self.in_detail():
            dev, item = self.current_device(), self.current_item()
            if dev and item is not None and item in self.drv(dev).covers(dev):
                await self.run_on([dev], f"Roleta: {action}", lambda d: self.drv(d).cover(d, item, action))
            return
        devs = [d for d in self.target_devices() if self.drv(d).covers(d)]
        if not devs:
            self.set_status("Vybrané zařízení nemá roletu.")
            return

        async def do(d: Device) -> None:
            drv = self.drv(d)
            await asyncio.gather(*(drv.cover(d, c, action) for c in drv.covers(d)))

        await self.run_on(devs, f"Roleta: {action}", do)

    @work(group="action")
    async def action_audit(self) -> None:
        devs = [d for d in self.devices.values() if d.kind]
        nets: list[ipaddress.IPv4Network] = []
        for txt in self._default_scan_nets():
            try:
                nets.append(ipaddress.IPv4Network(txt, strict=False))
            except ValueError:
                pass
        from .audit import MAX_SCAN

        size = sum(n.num_addresses for n in nets)
        net_txt = ", ".join(map(str, nets))
        scan_note = (f"Prohledá sítě {net_txt} a vypíše zařízení, která v seznamu nejsou."
                     if nets and size <= MAX_SCAN else
                     f"Sítě {net_txt or '-'} jsou příliš velké ({size} adres) - neznámá zařízení se hledat nebudou.")
        if not await self.confirm(
                "Analýza sítě",
                f"Prověřit {len(devs)} zařízení ze seznamu a síť?\n\n"
                "Zjistí zařízení bez hesla, zastaralý firmware, otevřený Telnet/FTP, nešifrované\n"
                "služby, výchozí SNMP community, firewall a UPnP u MikroTiku, podezřelé skripty,\n"
                "konflikty IP, statické IP v rozsahu DHCP, více DHCP serverů, vadné disky apod.\n"
                f"{scan_note}\n\n"
                "Nic se nemění. Zkusí se ale přihlášení s prázdným heslem (MikroTik admin,\n"
                "OpenWrt root) - v logu zařízení se může objevit neúspěšné přihlášení.\n"
                "Hikvision a UniFi se kvůli zamykání účtů takto nezkoušejí."):
            return
        from .audit import run_audit
        from .widgets import AuditScreen

        self.set_status("Analýza: obnovuji stav zařízení…")
        await asyncio.gather(*(self.refresh_dev(d) for d in devs))
        self.refresh_views()
        findings = await run_audit(self, devs, self.set_status, nets if nets and size <= MAX_SCAN else None)
        crit = sum(1 for f in findings if f.level == 3)
        self.set_status(f"Analýza hotová: {len(findings)} nálezů" + (f", z toho {crit} kritických" if crit else "")
                        + " (a = znovu).")
        host = await self.push_screen_wait(AuditScreen(findings, len(devs)))
        if host and host in self.devices:
            self._move_cursor_to(host)

    @work(group="action")
    async def action_reboot(self) -> None:
        if self.in_detail():
            dev, item = self.current_device(), self.current_item()
            if dev and item is not None and self.drv(dev).item_reboot:
                name = getattr(item, "name", "")
                if await self.confirm("Restart", f"Restartovat {name} ({dev.title})?"):
                    await self.run_on([dev], f"Restart {name}", lambda d: self.drv(d).reboot_item(d, item), delay=1)
                return
        devs = self.target_devices()
        if not devs:
            return
        names = ", ".join(d.title for d in devs[:5]) + ("…" if len(devs) > 5 else "")
        if await self.confirm("Restart", f"Restartovat {len(devs)} zařízení?\n\n{names}"):
            await self.run_on(devs, "Restart", lambda d: self.drv(d).reboot(d), delay=0)

    @work(group="action")
    async def action_update_fw(self) -> None:
        targets = self.target_devices()
        running = [d for d in targets if d.updating_since]
        if running:
            self.set_status(f"Aktualizace už probíhá: {', '.join(d.title for d in running)} - vyčkejte.")
            return
        devs = [d for d in targets if d.fw_available and d.ok]
        boot = [d for d in targets if d.ok and not d.fw_available and self.drv(d).boot_update_pending(d)]
        if not devs and boot:  # firmware aktuální, ale zavaděč (RouterBOOT) je starší -> aktualizovat ho
            for drv, group in self.by_driver(boot):
                await drv.update_boot(group)
            return
        if not devs:
            targets = [d for d in targets if d.ok]
            if not targets:
                self.set_status("Zařízení je offline nebo nesedí přihlášení.")
                return
            self.set_status("Nová verze není známá - zjišťuji…")
            await self.run_on(targets, "Kontrola aktualizací", lambda d: self.drv(d).check_updates(d), delay=0)
            news = [d for d in targets if d.fw_available]
            if news:
                self.set_status("Dostupné aktualizace: " + ", ".join(f"{d.title} → {d.fw_available}" for d in news)
                                + "  (F5 = aktualizovat)")
            else:
                self.set_status("Kontrola aktualizací: " + "; ".join(
                    f"{d.title}: {self.drv(d).update_status(d)}" for d in targets))
            return
        manual = [d for d in devs if not self.drv(d).can_update]
        if manual:
            self.notify("\n".join(self.drv(d).update_hint(d) for d in manual), title="Aktualizace ručně",
                        timeout=15)
            devs = [d for d in devs if self.drv(d).can_update]
            if not devs:
                return
        lines = "\n".join(f"  {self.drv(d).update_line(d)}" for d in devs[:10])
        if len(devs) > 10:
            lines += f"\n  … a dalších {len(devs) - 10}"
        notes = "\n\n".join(dict.fromkeys(self.drv(d).update_note for d in devs if self.drv(d).update_note))
        if not await self.confirm("Aktualizace firmwaru", f"Aktualizovat firmware?\n\n{lines}\n\n{notes}"):
            return

        async def start(d: Device) -> None:
            await self.drv(d).install_update(d)
            if self.drv(d).track_update:
                d.updating_from, d.updating_since = d.fw_version, time.time()

        await self.run_on(devs, "Aktualizace spuštěna", start, delay=0)

    @work(group="action")
    async def action_driver(self, name: str) -> None:
        """Akce specifická pro typ zařízení (z menu F9), např. upgrade RouterBOOT."""
        for drv, devs in self.by_driver(self.target_devices()):
            fn = getattr(drv, f"act_{name}", None)
            if fn:
                await fn(devs)

    # ================================================================== akce - správa
    @work(group="action")
    async def action_rename(self) -> None:
        dev = self.current_device()
        if not dev or not dev.kind:
            return
        drv = self.drv(dev)
        if not drv.can_rename:
            self.set_status(drv.rename_hint())
            return
        if self.in_detail():
            item = self.current_item()
            if item is None:
                return
            prompt = drv.rename_item_prompt(dev, item)
            if prompt is None:
                self.set_status("Tuto položku nelze přejmenovat.")
                return
            name = await self.push_screen_wait(InputDialog(*prompt))
            if name is not None:
                await self.run_on([dev], "Přejmenování", lambda d: drv.rename_item(d, item, name.strip()))
            return
        prompt = drv.rename_prompt(dev)
        if prompt is None:
            self.set_status(drv.rename_hint())
            return
        name = await self.push_screen_wait(InputDialog(*prompt))
        if name is not None:
            await self.run_on([dev], "Přejmenování", lambda d: drv.rename_device(d, name.strip()))

    @work(group="action")
    async def action_password(self) -> None:
        devs = self.target_devices()
        if not devs:
            return
        cur = self.config.credentials_for(devs[0])
        who = devs[0].title if len(devs) == 1 else f"{len(devs)} označených zařízení"
        msg = f"Přihlašovací údaje pro {who}\n(prázdný uživatel = výchozí údaje):"
        if any(d.kind == "shelly" for d in devs):
            msg += "\nShelly Gen2+ používá vždy uživatele admin."
        if any(d.kind in ("snmp", "printer") for d in devs):
            msg += "\nSNMP: heslo = community (uživatel se nepoužívá)."
        if any(d.kind == "hikvision" for d in devs):
            msg += "\nHikvision: po několika chybných heslech zamkne přihlášení na ~30 min."
        if any(d.kind == "openwrt" for d in devs):
            msg += "\nOpenWrt: uživatel root."
        res = await self.push_screen_wait(CredentialsDialog("Přihlášení", msg, cur.user))
        if res is None:
            return
        user, pw = res
        for d in devs:
            self.config.set_credentials(d, user, pw)
            self.drv(d).forget(d)
            self._cred_tried.pop(d.host, None)
        self.config.save()
        await self.run_on(devs, "Přihlašovací údaje uloženy", lambda d: asyncio.sleep(0), delay=0)
        await self._try_known_credentials()

    @work(group="action")
    async def action_network(self) -> None:
        dev = self.current_device()
        if not dev:
            return
        if not dev.kind:
            self.set_status("Typ zařízení zatím není známý.")
            return
        await self.drv(dev).network(dev, self.current_item() if self.in_detail() else None)

    @work(group="action")
    async def action_add(self, startup: bool = False) -> None:
        if startup:
            dialog = InputDialog(
                "Přidat zařízení / prohledat síť",
                "Síť k prohledání (předvyplněná je naposledy použitá, jinak lokální) - lze ji přepsat\n"
                "na jinou (např. přes VPN), nebo zadat IP adresu zařízení; více položek oddělte čárkou.\n"
                "Esc = nic nehledat (později F3 = hledat, F7 = přidat):",
                value=", ".join(self._default_scan_nets()), placeholder="192.168.1.0/24  nebo  192.168.1.50")
        else:
            dialog = InputDialog("Přidat zařízení",
                                 "IP adresa, hostname nebo celá síť (192.168.1.0/24 = prohledá ji);\n"
                                 "více položek oddělte čárkou. MikroTik i api:// / https://, port :8080:",
                                 placeholder="192.168.1.50  nebo  192.168.1.0/24")
        txt = await self.push_screen_wait(dialog)
        if not txt or not txt.strip():
            if startup:
                self.set_status("Nic se nehledá. F3 = hledat v síti, F7 = přidat zařízení nebo síť.")
            return
        hosts, nets = split_hosts_nets(txt.replace(";", ",").replace(" ", ",").split(","))
        if startup and nets:  # zapamatovat pro příští spuštění (lokální síť se neukládá - zjistí se sama)
            local = [str(n) for n in local_networks()]
            self.config.subnets = [] if sorted(nets) == sorted(local) else nets
            self.config.save()
        for host in hosts:
            await self._add_host(host)
        if nets:
            self.action_scan(ask=False, only=nets)

    async def _add_host(self, host: str) -> None:
        host = host.strip().rstrip("/")
        if self.split_kind(host)[1] in self.devices:
            self.set_status(f"{host} už v seznamu je.")
            return
        self.set_status(f"Zkouším {host}…")
        dev = await self.detect(host)
        if dev is None:
            items: list = [(f"Přidat jako {drv.label}", "", drv.kind, True) for drv in self.drivers.values()]
            items += [None, ("Nepřidávat", "Esc", "cancel", True)]
            kind = await self.push_screen_wait(MenuDialog(f"{host} neodpovídá - přesto přidat?", items))
            if kind not in self.drivers:
                self.set_status("")
                return
            dev = self.drivers[kind].new(self.split_kind(host)[1])
        if dev.host in self.devices:
            self.set_status(f"{dev.host} už v seznamu je.")
            return
        self.devices[dev.host] = dev
        self._remember_hosts()
        await self.refresh_dev(dev)
        self.refresh_views()
        self._move_cursor_to(dev.host)
        self.set_status(f"Přidáno: {self.drv(dev).label} {dev.title}"
                        + ("  - zadejte přihlašovací údaje (p)" if dev.needs_auth else ""))

    @work(group="action")
    async def action_remove(self) -> None:
        devs = self.target_devices()
        if not devs:
            return
        names = ", ".join(d.title for d in devs[:5]) + ("…" if len(devs) > 5 else "")
        if await self.confirm("Odebrat", f"Odebrat {len(devs)} zařízení ze seznamu?\n\n{names}"):
            for d in devs:
                self.devices.pop(d.host, None)
                self.marked.discard(d.host)
                self.drv(d).forget(d)
            self._remember_hosts()
            self.refresh_views()

    def action_view(self) -> None:
        dev = self.current_device()
        if not dev:
            return
        title, data = self.drv(dev).raw_data(dev, self.current_item() if self.in_detail() else None)
        self.push_screen(TextViewer(title, json.dumps(data, indent=2, ensure_ascii=False, default=str)))

    def action_help(self) -> None:
        text = HELP + "\n".join(drv.help for drv in self.drivers.values()) + (
            "\nKdyž terminál zachytává F-klávesy (F1, F10), použijte náhradní klávesy (?, q).")
        self.push_screen(TextViewer(f"Nápověda - {APP_NAME} {__version__}", text, language=None))

    def action_refresh(self) -> None:
        self.set_status("Obnovuji…")
        self.refresh_all()

    # ================================================================== hledání
    def _default_scan_nets(self) -> list[str]:
        return self.cli_subnets + self.config.subnets or [str(n) for n in local_networks()]

    @work(group="scan", exclusive=True)
    async def action_scan(self, ask: bool = True, only: Optional[list[str]] = None) -> None:
        """Hledání zařízení. only = prohledat jen tyto sítě (F7 se zápisem ip/24): bez dotazu, bez uložení
        do nastavení a jen zařízení s adresou uvnitř nich (ne sousedy z mDNS / MNDP / SADP odjinud)."""
        if self._scanning:
            self.set_status("Hledání už běží.")
            return
        local = [str(n) for n in local_networks()]
        texts = only or self._default_scan_nets()
        if ask and not only:
            txt = await self.push_screen_wait(InputDialog(
                "Hledat zařízení",
                "Podsítě oddělené čárkou (přes VPN zadejte vzdálenou síť, např. 10.8.0.0/24;\n"
                "prázdné = sítě tohoto počítače):",
                ", ".join(texts)))
            if txt is None:
                return
            texts = [t for t in txt.replace(";", ",").replace(" ", ",").split(",") if t.strip()] or local
        nets: list[ipaddress.IPv4Network] = []
        for t in texts:
            try:
                nets.append(ipaddress.ip_network(t.strip(), strict=False))  # type: ignore[arg-type]
            except ValueError:
                self.notify(f"Neplatná podsíť: {t}", severity="error")
                return
        total = sum(n.num_addresses for n in nets)
        if (ask or only) and total > 4096 and not await self.confirm(
                "Hledat zařízení", f"Prohledat {total} adres? Bude to trvat déle (několik minut)."):
            return
        if ask and not only and not self.cli_subnets:
            chosen = [str(n) for n in nets]
            self.config.subnets = [] if sorted(chosen) == sorted(local) else chosen  # zapamatovat pro příště
            self.config.save()
        self._scanning = True
        try:
            # mDNS a MNDP jsou broadcast/multicast - přes VPN ani routery neprojdou, má smysl jen v lokální síti
            is_local = any(n.overlaps(ipaddress.ip_network(lnet)) for n in nets for lnet in local)
            use_mdns, use_mndp = self.use_mdns and is_local, self.use_mndp and is_local
            net_txt = ", ".join(map(str, nets)) or "-"
            what = f"scan {net_txt}" + (" + mDNS + SADP" if use_mdns else "") + (" + MNDP" if use_mndp else "")
            self.set_status(f"Hledám: {what}…")

            def progress(done: int, total: int) -> None:
                self.set_status(f"Hledám: {what}  [{done}/{total}]")

            mdns_task = asyncio.create_task(mdns_discover(3.0)) if use_mdns else None
            mndp_task = asyncio.create_task(mndp_discover(4.0)) if use_mndp else None
            sadp_task = asyncio.create_task(sadp_discover(3.0)) if use_mdns else None
            ports = await scan_networks(nets, progress) if nets else {}
            mdns_hosts: dict[str, str] = {}
            neighbors = []
            if mdns_task:
                try:
                    mdns_hosts = await mdns_task
                except Exception:  # noqa: BLE001
                    pass
            if mndp_task:
                try:
                    neighbors = await mndp_task
                except Exception as e:  # noqa: BLE001
                    self.notify(f"MNDP: {e}", severity="warning")

            sadp = []
            if sadp_task:
                try:
                    sadp = await sadp_task
                except Exception:  # noqa: BLE001
                    pass

            known = {d.address for d in self.devices.values()}
            found: dict[str, Device] = {}
            for n in neighbors:
                if n.ip not in known:
                    found[n.ip] = n.to_device()  # MNDP zná identitu, verzi a model i bez přihlášení
            for m in sadp:
                if m["IPv4Address"] not in known:
                    hd = sadp_device(m)  # Hikvision SADP: model, S/N, verze i bez přihlášení
                    found[hd.host] = hd
            hints = dict(mdns_hosts)  # adresa -> typ podle mDNS služby
            http = {h for h, p in ports.items() if 80 in p} | set(hints)
            http = {h for h in http if split_host(h)[1] not in known and h not in found}
            sem = asyncio.Semaphore(64)

            async def probe(h: str, kinds: list[str], timeout: float = 3.0) -> None:
                async with sem:
                    for k in kinds:
                        try:
                            found[h] = await self.drivers[k].probe(h, timeout=timeout)
                            return
                        except Exception:  # noqa: BLE001
                            pass

            self.set_status(f"Hledám: ověřuji {len(http)} adres s HTTP…")
            await asyncio.gather(*(probe(h, ([hints[h]] if h in hints else []) +
                                         [k for k in HTTP_KINDS if k != hints.get(h)]) for h in http))
            # Winbox / API port: MikroTik nejdřív ověřit dotazem (port 8291 mají otevřený i jiná zařízení,
            # např. tiskárny HP); neověřené se přidají až po SNMP, pokud se z nich nevyklube něco jiného
            mt = self.drivers["mikrotik"]
            winbox = [h for h, p in ports.items() if h not in found and h not in known and p & {8291, 8728}]
            if winbox:
                self.set_status(f"Hledám: ověřuji {len(winbox)} adres s portem MikroTiku…")
                await asyncio.gather(*(probe(h, ["mikrotik"]) for h in winbox))
            https = [h for h, p in ports.items() if h not in found and h not in known and p & {443, 8443}]
            if https:
                self.set_status(f"Hledám: ověřuji {len(https)} adres s HTTPS (UniFi)…")
                await asyncio.gather(*(probe(h, ["unifi"]) for h in https))
            # SNMP (UDP 161) zkusíme na všech zbylých adresách - port scan ho nevidí
            rest = [str(a) for n in nets for a in n.hosts()]
            rest = [a for a in rest if a not in found and a not in known][:4096]
            if rest:
                self.set_status(f"Hledám: SNMP na {len(rest)} adresách…")
                await asyncio.gather(*(probe(a, ["snmp"], timeout=1.0) for a in rest))
            # tiskárny: jen mezi tím, co odpovědělo na SNMP
            snmp_found = [h for h, d in found.items() if d.kind == "snmp"]
            if snmp_found:
                self.set_status(f"Hledám: tiskárny mezi {len(snmp_found)} zařízeními SNMP…")
                await asyncio.gather(*(probe(h, ["printer"]) for h in snmp_found))
            # MikroTik jen s Winboxem (API a web vypnuté) - ověřit nejde, přidá se podle portu
            # (ne tam, kde běží tiskový server - IPP / RAW 9100)
            async def winbox_only(h: str) -> None:
                if not any(await asyncio.gather(*(_port_open(h, p, 1.0) for p in PRINTER_PORTS))):
                    found[h] = mt.new(h)

            await asyncio.gather(*(winbox_only(h) for h in winbox if h not in found))

            if only:  # jen zařízení v zadaných sítích
                def inside(h: str) -> bool:
                    try:
                        a = ipaddress.ip_address(split_host(h)[1])
                    except ValueError:
                        return False
                    return any(a in n for n in nets)

                found = {h: d for h, d in found.items() if inside(d.host)}
            ids = {(d.kind, d.id): d for d in self.devices.values() if d.id}
            new = 0
            for d in found.values():
                if d.host in self.devices:
                    continue
                old = ids.get((d.kind, d.id)) if d.id else None
                if old is not None:
                    self._replace(old, d)  # zařízení změnilo IP adresu
                else:
                    self.devices[d.host] = d
                    new += 1
            self._remember_hosts()
            kinds = ", ".join(f"{drv.label} {n}" for drv in self.drivers.values()
                              if (n := sum(1 for d in found.values() if d.kind == drv.kind)))
            self.set_status(f"Hledání dokončeno: nalezeno {len(found)} nových adres ({kinds or '-'}), "
                            f"nových zařízení {new}.")
            self.refresh_views()
            await asyncio.gather(*(self.refresh_dev(d) for d in list(self.devices.values())))
            self._merge_duplicates()
            await self._try_known_credentials()
            self.refresh_views()
        finally:
            self._scanning = False

    # ================================================================== navigace
    def action_menu(self) -> None:
        dev = self.current_device()
        has = dev is not None
        ok = has and dev.ok
        drv = self.drv(dev) if dev else self.unknown
        item = self.current_item() if self.in_detail() else None
        n = len(self.marked)
        tgt = f" ({n} označených)" if n else ""
        targets = self.target_devices()
        items: list = []
        if ok:
            items += drv.menu_control(dev, item, tgt)
            items.append(None)
        renamable = item is None or drv.rename_item_prompt(dev, item) is not None
        items += [
            ("Nastavení sítě (IP, DHCP)…", "n", "network", ok),
            ("Přihlašovací údaje…" + tgt, "p", "password", has),
            ("Přejmenovat " + ("položku" if item is not None else "zařízení") + "…", "F2", "rename",
             ok and renamable),
            ("Restart" + tgt, "r", "reboot", has),
            ("Aktualizace firmwaru" + tgt + (f" → {dev.fw_available}" if ok and dev.fw_available and not n else ""),
             "F5", "update_fw", has),
        ]
        for d, devs in self.by_driver(targets):
            items += d.menu_extra(devs, tgt)
        items += [
            ("Náhled kamery (ASCII art)", "i", "camera", bool(dev and self.drv(dev).cameras(dev))),
            ("Připojení klienti…", "k", "clients", bool(dev and dev.ok and self.drv(dev).clients_scope(dev, None))),
            ("Porty a provoz…", "P", "ports", bool(dev and dev.ok and item is not None
                                                  and self.drv(dev).ports_scope(dev, item))),
            ("Surová data (JSON)", "v", "view", has),
            None,
            ("Hledat zařízení v síti", "F3", "scan", True),
            ("Analýza sítě (zabezpečení, problémy)…", "a", "audit", True),
            ("Přidat zařízení / síť (ip/24)…", "F7", "add", True),
            ("Odebrat ze seznamu" + tgt, "F8", "remove", has),
            ("Filtr typu zařízení…" + (f" (teď: {self.filter_label()})" if self.kind_filter else ""),
             "F4", "filter_kind", True),
            ("Rozložení: detail " + ("vpravo" if self.config.layout == "bottom" else "dole"), "l", "toggle_layout",
             True),
            ("Nápověda", "F1", "help", True),
        ]

        def chosen(action: Optional[str]) -> None:
            if action:
                self.call_after_refresh(self.run_action, action)

        self.push_screen(MenuDialog(f"Menu - {dev.title}" if dev else "Menu", items), chosen)

    def action_toggle_layout(self) -> None:
        panels = self.query_one("#panels")
        panels.toggle_class("bottom")
        self.config.layout = "bottom" if panels.has_class("bottom") else "side"
        self.config.save()
        self.set_status("Rozložení: detail " + ("dole" if self.config.layout == "bottom" else "vpravo") + " (l = přepnout)")

    def check_action(self, action: str, parameters: tuple) -> Optional[bool]:
        # Když je otevřený dialog, globální klávesy aplikace nesmí působit pod ním.
        # Přesun fokusu (šipky / Tab v dialozích) ale povolený být musí.
        if isinstance(self.screen, ModalScreen) and action not in ("switch_panel", "focus_next", "focus_previous"):
            return False
        return True

    def action_switch_panel(self) -> None:
        if isinstance(self.screen, ModalScreen):
            self.screen.focus_next()
            return
        dt = self.query_one("#devices", DataTable)
        ct = self.query_one("#comps", DataTable)
        if self.focused is dt:
            ct.focus()
        else:
            dt.focus()

    def action_mark(self) -> None:
        dt = self.query_one("#devices", DataTable)
        if self.focused is not dt:
            return
        dev = self.current_device()
        if not dev:
            return
        self.marked.symmetric_difference_update({dev.host})
        self.refresh_views()
        if dt.cursor_row < dt.row_count - 1:
            dt.move_cursor(row=dt.cursor_row + 1)

    def action_invert_marks(self) -> None:
        self.marked = {d.host for d in self.sorted_devices()} - self.marked  # jen viditelná (filtr)
        self.refresh_views()

    def action_unmark(self) -> None:
        self.marked.clear()
        self.refresh_views()

    def action_command(self) -> None:
        dev = self.current_device()
        cmd = self.query_one("#cmd", Input)
        self.query_one("#prompt", Label).update(f"[{dev.title}] > " if dev else "> ")
        hint = self.drv(dev).cmd_help if dev else ""
        cmd.placeholder = f"např. {hint}" if hint else "příkaz pro vybrané zařízení"
        cmd.focus()

    def action_escape(self) -> None:
        """Esc vrací z detailu nebo příkazové řádky do seznamu zařízení."""
        if self.focused is not self.query_one("#devices", DataTable):
            self.query_one("#devices", DataTable).focus()

    @on(Input.Submitted, "#cmd")
    async def _command_submitted(self, event: Input.Submitted) -> None:
        cmd = event.value.strip()
        event.input.value = ""
        if not cmd:
            return
        dev = self.current_device()
        if not dev:
            self.set_status("Není vybrané zařízení.")
            return
        self.run_command(dev, cmd)

    @work(group="cmd")
    async def run_command(self, dev: Device, cmd: str) -> None:
        try:
            res = await self.drv(dev).raw(dev, cmd)
        except Exception as e:  # noqa: BLE001
            self.notify(str(e), title=cmd, severity="error", timeout=8)
            return
        text = res if isinstance(res, str) else json.dumps(res, indent=2, ensure_ascii=False, default=str)
        self.push_screen(TextViewer(f"{dev.title}: {cmd}", text))
        await self.refresh_dev(dev)
        self.refresh_views()
