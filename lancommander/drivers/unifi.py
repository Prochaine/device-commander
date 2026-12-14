"""UniFi Network (Ubiquiti): řídicí aplikace na konzoli UniFi OS (UDM, Cloud Key, UniFi OS Server) nebo
klasický controller (port 8443). V seznamu je controller, v detailu jím spravované AP, switche a brány.

Přihlášení lokálním účtem controlleru (účty UI.com s dvoufázovým ověřením API nepustí).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import LBL, fmt_uptime
from .base import AuthRequired, Client, Credentials, Device, DeviceError, Driver, MenuItem, Port, band_of, split_host


class UnifiError(DeviceError):
    pass


TYPES = {"uap": "AP", "usw": "switch", "ugw": "brána", "udm": "konzole", "uxg": "brána", "ubb": "most",
         "uck": "Cloud Key"}
STATES = {0: "odpojeno", 1: "online", 2: "čeká", 4: "aktualizace", 5: "provisioning", 6: "bez heartbeatu",
          7: "adopce", 9: "chyba adopce", 10: "izolováno", 11: "adopce"}


@dataclass
class UnifiItem:
    key: str  # "site/mac"
    site: str
    id: str
    mac: str
    name: str
    model: str
    type: str
    state: int
    ip: str
    version: str
    upgrade_to: str
    clients: Optional[int]
    uptime: Optional[int]
    cpu: Optional[float]
    raw: dict


@dataclass
class UnifiDevice(Device):
    kind: ClassVar[str] = "unifi"
    unifi_os: bool = False
    base: str = ""  # https://host[:port]
    server_version: str = ""
    console: str = ""  # UniFi OS: jméno a model konzole z /api/system
    sites: dict = field(default_factory=dict)  # name -> desc
    items: list[UnifiItem] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return f"UniFi {self.address}" if not self.sites else "UniFi " + ", ".join(self.sites.values())

    @property
    def model_name(self) -> str:
        return "UniFi OS" if self.unifi_os else "UniFi Controller"

    @property
    def fw_version(self) -> str:
        return self.server_version

    @property
    def upgradable(self) -> list[UnifiItem]:
        return [i for i in self.items if i.upgrade_to and i.state == 1]

    @property
    def fw_available(self) -> str:
        n = len(self.upgradable)
        return f"{n} zař." if n else ""

    @property
    def api(self) -> str:
        return self.base + ("/proxy/network" if self.unifi_os else "")


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _mbit(kbps: Any) -> Optional[float]:
    v = _num(kbps)
    return v / 1000 if v else None


def _ch_freq(ch: Any) -> int:
    try:
        n = int(ch)
    except (TypeError, ValueError):
        return 0
    return 2407 + 5 * n if n <= 14 else 5000 + 5 * n


class UnifiDriver(Driver):
    kind = "unifi"
    label = "UniFi"
    device_cls = UnifiDevice
    detail_title = "Spravovaná zařízení"
    columns = [("Název", "name"), ("Typ", "type"), ("Model", "model"), ("Stav", "state"), ("Klienti", "clients"),
               ("Verze", "version"), ("IP", "ip")]
    refresh_interval = 15.0
    track_update = False
    item_reboot = True
    cmd_help = "GET /api/s/default/stat/health, GET /api/self/sites"
    help = """\
[b #ffff55]UniFi[/] (Network aplikace na UniFi OS nebo controller :8443; lokální účet, bez 2FA)
  v detailu jsou AP, switche a brány controlleru
  [b]k[/]              připojení klienti (v detailu: klienti vybraného AP / switche), d = odpojit; na AP i [b]Enter[/]
  [b]P[/]              v detailu na switchi / bráně: porty - stav, rychlost, provoz, PoE, co je připojené; i [b]Enter[/]
  [b]r[/]              v detailu: restart vybraného zařízení
  [b]F2[/]             v detailu: přejmenovat zařízení
  [b]F5[/]             aktualizovat firmware všech zařízení, která to nabízejí
  [b]F9[/]             v detailu: najít (blikání LED), aktualizace jednoho zařízení
  [b]:[/]              [i]GET /api/s/default/stat/health[/], [i]POST /api/s/default/cmd/devmgr {"cmd":"…"}[/]
"""

    def __init__(self, app) -> None:  # noqa: ANN001
        super().__init__(app)
        self._clients: dict[str, httpx.AsyncClient] = {}  # controller -> klient s cookies relace
        self._csrf: dict[str, str] = {}

    async def aclose(self) -> None:
        for c in self._clients.values():
            await c.aclose()
        self._clients.clear()

    def forget(self, dev: Device) -> None:
        c = self._clients.pop(dev.host, None)
        self._csrf.pop(dev.host, None)
        if c:
            import asyncio

            asyncio.get_running_loop().create_task(c.aclose())

    def _client(self, host: str) -> httpx.AsyncClient:
        if host not in self._clients:
            self._clients[host] = httpx.AsyncClient(verify=False, timeout=8.0, headers={"User-Agent": "lc"})
        return self._clients[host]

    @staticmethod
    def _bases(host: str) -> list[tuple[str, bool]]:
        """Kandidáti (základní URL, je UniFi OS) - explicitní schéma/port, jinak UniFi OS a pak :8443."""
        scheme, addr, port = split_host(host)
        if scheme or port:
            base = f"{scheme or 'https'}://{addr}" + (f":{port}" if port else "")
            return [(base, port != 8443), (base, False)] if port != 8443 else [(base, False)]
        return [(f"https://{addr}", True), (f"https://{addr}:8443", False)]

    async def probe(self, host: str, timeout: Optional[float] = None) -> UnifiDevice:
        http = self._client("_probe")
        for base, os_ in self._bases(host):
            url = base + ("/proxy/network/status" if os_ else "/status")
            try:
                r = await http.get(url, timeout=timeout or 4.0)
                meta = r.json().get("meta") or {}
            except (httpx.HTTPError, ValueError, AttributeError):
                continue
            if meta.get("server_version") or meta.get("up") is not None:
                dev = UnifiDevice(host=host, unifi_os=os_, base=base,
                                  server_version=str(meta.get("server_version") or ""))
                dev.id = "unifi-" + str(meta.get("uuid") or dev.address)
                dev.online = True
                return dev
            if os_:
                # novější UniFi OS (UDR, UDM, UCG… ~2024+) pouští /proxy/network/status jen po přihlášení;
                # konzoli pozná veřejné /api/system (model, jméno, MAC)
                try:
                    r = await http.get(base + "/api/system", timeout=timeout or 4.0)
                    info = r.json()
                except (httpx.HTTPError, ValueError):
                    continue
                if isinstance(info, dict) and isinstance(info.get("hardware"), dict) and info.get("mac"):
                    dev = UnifiDevice(host=host, unifi_os=True, base=base)
                    dev.id = "unifi-" + str(info["mac"]).lower()
                    dev.console = f"{info.get('name') or ''} ({info['hardware'].get('shortname') or '?'})".strip()
                    dev.online = True
                    return dev
        raise UnifiError("není UniFi Network")

    async def _login(self, dev: UnifiDevice, cred: Optional[Credentials] = None) -> None:
        cred = cred or self.credentials(dev)
        http = self._client(dev.host)
        url = dev.base + ("/api/auth/login" if dev.unifi_os else "/api/login")
        r = await http.post(url, json={"username": cred.user, "password": cred.password, "remember": True})
        if r.status_code in (400, 401, 403):
            raise AuthRequired()
        if r.status_code >= 400:
            raise UnifiError(f"přihlášení: HTTP {r.status_code}")
        tok = r.headers.get("x-csrf-token") or r.headers.get("x-updated-csrf-token") or http.cookies.get("csrf_token")
        if tok:
            self._csrf[dev.host] = tok

    async def request(self, dev: UnifiDevice, method: str, path: str, body: Optional[dict] = None) -> Any:
        if not dev.base:
            probed = await self.probe(dev.host)
            dev.base, dev.unifi_os, dev.console = probed.base, probed.unifi_os, probed.console
        http = self._client(dev.host)
        for attempt in range(2):
            if dev.host not in self._csrf and not http.cookies:
                await self._login(dev)
            headers = {"x-csrf-token": self._csrf[dev.host]} if dev.host in self._csrf else {}
            r = await http.request(method, dev.api + path, json=body, headers=headers)
            if r.headers.get("x-updated-csrf-token"):
                self._csrf[dev.host] = r.headers["x-updated-csrf-token"]
            if r.status_code == 401 and not attempt:
                http.cookies.clear()
                self._csrf.pop(dev.host, None)
                continue
            if r.status_code == 401:
                raise AuthRequired()
            try:
                data = r.json()
            except ValueError:
                raise UnifiError(f"HTTP {r.status_code}") from None
            meta = data.get("meta") or {} if isinstance(data, dict) else {}
            if r.status_code >= 400 or meta.get("rc") == "error":
                raise UnifiError(str(meta.get("msg") or f"HTTP {r.status_code}"))
            return data.get("data", data) if isinstance(data, dict) else data
        return None

    async def refresh(self, dev: UnifiDevice) -> None:
        try:
            sites = await self.request(dev, "GET", "/api/self/sites") or []
            dev.sites = {s.get("name", "default"): s.get("desc") or s.get("name", "") for s in sites} or {
                "default": "Default"}
            items: list[UnifiItem] = []
            raw = {}
            for site in dev.sites:
                devs = await self.request(dev, "GET", f"/api/s/{site}/stat/device") or []
                raw[site] = devs
                for d in devs:
                    ss = d.get("system-stats") or {}
                    mac = str(d.get("mac") or "")
                    items.append(UnifiItem(
                        key=f"{site}/{mac}", site=site, id=str(d.get("_id") or ""), mac=mac,
                        name=str(d.get("name") or mac), model=str(d.get("model") or ""),
                        type=TYPES.get(str(d.get("type")), str(d.get("type") or "")),
                        state=int(d.get("state") or 0), ip=str(d.get("ip") or ""),
                        version=str(d.get("version") or ""),
                        upgrade_to=str(d.get("upgrade_to_firmware") or "") if d.get("upgradable") else "",
                        clients=d.get("num_sta"), uptime=d.get("uptime"), cpu=_num(ss.get("cpu")), raw=d))
            if not dev.server_version:  # /status bez přihlášení neodpověděl - verze ze sysinfo
                try:
                    info = await self.request(dev, "GET", f"/api/s/{next(iter(dev.sites))}/stat/sysinfo") or []
                    dev.server_version = str((info[0] if info else {}).get("version") or "")
                except (httpx.HTTPError, ValueError, UnifiError, IndexError, AttributeError):
                    pass
            items.sort(key=lambda i: (i.site, i.type, i.name.lower()))
            dev.items = items
            dev.raw = raw
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
        except AuthRequired:
            dev.online, dev.needs_auth, dev.error = True, True, "špatné jméno nebo heslo"
        except (httpx.HTTPError, ValueError, UnifiError) as e:
            dev.online = False
            dev.error = str(e) or type(e).__name__

    async def check_login(self, dev: UnifiDevice, cred: Credentials) -> Optional[bool]:
        if not dev.base:
            return None
        try:
            await self._login(dev, cred)
            return True
        except AuthRequired:
            return False
        except (httpx.HTTPError, UnifiError):
            return None

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: UnifiDevice) -> Text:
        on = sum(1 for i in dev.items if i.state == 1)
        return Text(f"{on}/{len(dev.items)} online", style="#55ff55" if on == len(dev.items) else "bold #ffff55")

    def load(self, dev: UnifiDevice) -> Text:
        n = sum(i.clients or 0 for i in dev.items if i.type == "AP")
        return Text(f"{n} klientů", justify="right") if dev.items else Text("")

    def info(self, dev: UnifiDevice) -> Text:
        t = Text()
        t.append("Typ:     ", LBL)
        t.append(f"{dev.model_name}" + (f" – {dev.console}" if dev.console else "") + "\n")
        t.append("Network: ", LBL)
        t.append(f"{dev.server_version or '?'}\n")
        t.append("Adresa:  ", LBL)
        t.append(f"{dev.base or dev.host}\n")
        if dev.sites:
            t.append("Weby:    ", LBL)
            t.append(", ".join(dev.sites.values()) + "\n")
        if dev.ok:
            t.append("Zařízení:", LBL)
            t.append(f" {len(dev.items)}, online {sum(1 for i in dev.items if i.state == 1)}")
            if dev.upgradable:
                t.append(f"\nFirmware: {len(dev.upgradable)} k aktualizaci (F5)", style="bold #ffff55")
        return t

    def rows(self, dev: UnifiDevice) -> list[tuple[str, tuple]]:
        rows = []
        for i in dev.items:
            st = Text(STATES.get(i.state, str(i.state)),
                      style="bold #55ff55" if i.state == 1 else ("bold #ffff55" if i.state in (4, 5) else "#ff5555"))
            if i.state == 1 and i.uptime:
                st.append(f" {fmt_uptime(i.uptime)}", style="#808080")
            ver = Text(i.version)
            if i.upgrade_to:
                ver.append(f" → {i.upgrade_to}", style="bold #ffff55")
            rows.append((i.key, (Text(i.name), Text(i.type), Text(i.model), st,
                                 Text("" if i.clients is None else str(i.clients), justify="right"), ver, Text(i.ip))))
        return rows

    def item(self, dev: UnifiDevice, key: str) -> Optional[UnifiItem]:
        return next((i for i in dev.items if i.key == key), None)

    # ------------------------------------------------------------------ klienti
    def clients_scope(self, dev: UnifiDevice, item: Optional[UnifiItem]) -> Optional[str]:
        if item is None:
            return "všichni klienti"
        return item.name if item.type in ("AP", "switch") else None

    def clients_on_enter(self, dev: UnifiDevice, item: Optional[UnifiItem]) -> bool:
        return item is not None and item.type == "AP"  # switch / brána: Enter = porty

    # ------------------------------------------------------------------ porty
    def ports_scope(self, dev: UnifiDevice, item: Optional[UnifiItem]) -> Optional[str]:
        return item.name if item is not None and item.raw.get("port_table") else None

    def ports_on_enter(self, dev: UnifiDevice, item: Optional[UnifiItem]) -> bool:
        return item is not None and item.type != "AP" and bool(item.raw.get("port_table"))

    async def ports(self, dev: UnifiDevice, item: UnifiItem) -> list[Port]:
        devs = await self.request(dev, "GET", f"/api/s/{item.site}/stat/device") or []
        me = next((d for d in devs if str(d.get("mac") or "").lower() == item.mac.lower()), None)
        if me is None:
            raise UnifiError("zařízení už controller nezná")
        mac = item.mac.lower()
        names = {str(d.get("mac") or "").lower(): str(d.get("name") or d.get("model") or d.get("mac")) for d in devs}
        attached: dict[int, list[str]] = {}
        # jiná zařízení UniFi připojená do tohoto (jejich uplink vede sem)
        for d in devs:
            up = d.get("uplink") or {}
            if str(up.get("uplink_mac") or "").lower() == mac and up.get("uplink_remote_port"):
                attached.setdefault(int(up["uplink_remote_port"]), []).append(names[str(d["mac"]).lower()])
        # klienti na kabelu
        try:
            sta = await self.request(dev, "GET", f"/api/s/{item.site}/stat/sta") or []
        except (httpx.HTTPError, UnifiError):
            sta = []
        for c in sta:
            if c.get("is_wired") and str(c.get("sw_mac") or "").lower() == mac and c.get("sw_port"):
                attached.setdefault(int(c["sw_port"]), []).append(
                    str(c.get("name") or c.get("hostname") or c.get("ip") or c.get("mac")))
        up = me.get("uplink") or {}
        up_port, up_to = up.get("port_idx"), names.get(str(up.get("uplink_mac") or "").lower(), "")
        out = []
        for p in me.get("port_table") or []:
            idx = p.get("port_idx")
            uplink = bool(p.get("is_uplink")) or (idx is not None and idx == up_port)
            conn = attached.get(int(idx), []) if idx is not None else []
            if uplink:
                conn = [f"↑ {up_to}" if up_to else ("↑ internet" if p.get("network_name") == "wan" else "↑ uplink"),
                        *conn]
            sp = p.get("speed") if p.get("up") else None
            label = str(p.get("name") or "")
            if label == f"Port {idx}":
                label = ""
            if p.get("network_name"):
                label = (label + " " if label else "") + str(p["network_name"]).upper()
            if "SFP" in str(p.get("media") or ""):
                label = (label + " " if label else "") + str(p["media"])
            poe = _num(p.get("poe_power")) if p.get("port_poe") or p.get("poe_enable") else None
            out.append(Port(
                key=str(idx if idx is not None else p.get("ifname") or p.get("name")),
                name=str(idx if idx is not None else p.get("name") or "?"), label=label,
                up=bool(p.get("up")), enabled=p.get("enable", True) is not False,
                speed=(f"{sp // 1000} G" if sp >= 1000 and sp % 1000 == 0 else
                       (f"{sp / 1000:g} G" if sp >= 1000 else f"{sp} M")) if isinstance(sp, int) and sp else "",
                duplex=p.get("full_duplex", True) is not False,
                rx_rate=(_num(p.get("rx_bytes-r")) or 0) * 8 if p.get("up") else None,
                tx_rate=(_num(p.get("tx_bytes-r")) or 0) * 8 if p.get("up") else None,
                rx_bytes=p.get("rx_bytes"), tx_bytes=p.get("tx_bytes"), poe=poe,
                errors=sum(int(p.get(k) or 0) for k in ("rx_errors", "tx_errors")),
                dropped=sum(int(p.get(k) or 0) for k in ("rx_dropped", "tx_dropped")),
                connected=", ".join(conn), uplink=uplink, raw=p))
        return out

    async def clients(self, dev: UnifiDevice, item: Optional[UnifiItem]) -> list[Client]:
        names = {i.mac.lower(): i.name for i in dev.items}
        out: list[Client] = []
        for site in [item.site] if item else list(dev.sites or {"default": ""}):
            for c in await self.request(dev, "GET", f"/api/s/{site}/stat/sta") or []:
                mac = str(c.get("mac") or "").lower()
                wired = bool(c.get("is_wired"))
                if item is not None:
                    owner = str(c.get("sw_mac" if wired else "ap_mac") or "").lower()
                    if owner != item.mac.lower():
                        continue
                if wired:
                    sw = names.get(str(c.get("sw_mac") or "").lower(), "")
                    where = (sw + (f" port {c['sw_port']}" if c.get("sw_port") else "")).strip()
                else:
                    where = names.get(str(c.get("ap_mac") or "").lower(), str(c.get("ap_mac") or ""))
                sig = c.get("signal")
                if sig is None and c.get("rssi") is not None:
                    sig = int(c["rssi"]) - 95
                radio = str(c.get("radio") or "")
                band = {"ng": "2,4 GHz", "na": "5 GHz", "6e": "6 GHz"}.get(radio, "") or band_of(c.get("channel")
                                                                                                and _ch_freq(c["channel"]))
                out.append(Client(
                    key=mac, mac=mac.upper(), ip=str(c.get("ip") or c.get("last_ip") or ""),
                    name=str(c.get("name") or c.get("hostname") or c.get("oui") or ""),
                    where=where, ssid=str(c.get("essid") or ""), band="" if wired else band,
                    signal=None if wired or sig is None else int(sig),
                    tx_rate=None if wired else _mbit(c.get("tx_rate")), rx_rate=None if wired else _mbit(c.get("rx_rate")),
                    uptime=c.get("uptime"), tx_bytes=c.get("tx_bytes"), rx_bytes=c.get("rx_bytes"),
                    wired=wired, can_kick=not wired, ref=site, raw=c))
        return out

    async def kick_client(self, dev: UnifiDevice, client: Client) -> None:
        if client.wired:
            raise UnifiError("klient na kabelu se odpojit nedá")
        await self.request(dev, "POST", f"/api/s/{client.ref}/cmd/stamgr", {"cmd": "kick-sta", "mac": client.key})

    def raw_data(self, dev: UnifiDevice, item: Optional[UnifiItem]) -> tuple[str, Any]:
        if item is None:
            return f"{dev.title} ({dev.host})", dev.raw
        return f"{dev.title} - {item.name}", item.raw

    def menu_control(self, dev: UnifiDevice, item: Optional[UnifiItem], tgt: str) -> list[MenuItem]:
        name = f" {item.name}" if item else ""
        return [
            ("Restartovat" + name, "r", "reboot", item is not None),
            ("Najít (blikat LED)" + name, "", "driver('locate')", item is not None),
            ("Aktualizovat firmware" + name + (f" → {item.upgrade_to}" if item and item.upgrade_to else ""), "",
             "driver('upgrade_item')", item is not None and bool(item.upgrade_to)),
        ]

    # ------------------------------------------------------------------ akce
    async def _cmd(self, dev: UnifiDevice, item: UnifiItem, cmd: str, **extra: Any) -> None:
        await self.request(dev, "POST", f"/api/s/{item.site}/cmd/devmgr", {"cmd": cmd, "mac": item.mac, **extra})

    async def switch_item(self, dev: UnifiDevice, item: UnifiItem, on: Optional[bool]) -> None:
        self.app.set_status(f"{item.name}: r = restart, F2 = přejmenovat, F9 = další akce.")

    async def switch_devices(self, devs: list[UnifiDevice], on: Optional[bool]) -> None:
        self.app.set_status("UniFi: zařízení controlleru jsou v detailu (Enter).")

    async def reboot(self, dev: UnifiDevice) -> None:
        raise UnifiError("restart controlleru jen v jeho webovém rozhraní; zařízení restartujte v detailu (r)")

    async def reboot_item(self, dev: UnifiDevice, item: UnifiItem) -> None:
        await self._cmd(dev, item, "restart", reboot_type="soft")

    async def act_locate(self, devs: list[UnifiDevice]) -> None:
        dev, item = self.app.current_device(), self.app.current_item()
        if isinstance(dev, UnifiDevice) and isinstance(item, UnifiItem):
            await self.app.run_on([dev], f"Najít {item.name} (LED bliká 30 s)", lambda d: self._cmd(d, item, "set-locate"))

            async def stop() -> None:
                import asyncio

                await asyncio.sleep(30)
                try:
                    await self._cmd(dev, item, "unset-locate")
                except Exception:  # noqa: BLE001
                    pass

            self.app.run_worker(stop(), group="unifi-locate")

    async def act_upgrade_item(self, devs: list[UnifiDevice]) -> None:
        dev, item = self.app.current_device(), self.app.current_item()
        if isinstance(dev, UnifiDevice) and isinstance(item, UnifiItem) and item.upgrade_to:
            if await self.app.confirm("Aktualizace firmwaru", f"Aktualizovat {item.name}: {item.version} → "
                                                              f"{item.upgrade_to}?\n\nZařízení se restartuje."):
                await self.app.run_on([dev], f"Aktualizace {item.name}", lambda d: self._cmd(d, item, "upgrade"))

    async def check_updates(self, dev: UnifiDevice) -> None:
        for site in dev.sites or {"default": ""}:
            try:
                await self.request(dev, "POST", f"/api/s/{site}/cmd/system", {"cmd": "check-firmware-update"})
            except UnifiError:
                pass  # starší verze příkaz nemají - stav upgradable stačí

    def update_status(self, dev: UnifiDevice) -> str:
        return "všechna zařízení aktuální"

    def update_line(self, dev: UnifiDevice) -> str:
        names = ", ".join(f"{i.name} {i.version} → {i.upgrade_to}" for i in dev.upgradable[:4])
        more = f" a další {len(dev.upgradable) - 4}" if len(dev.upgradable) > 4 else ""
        return f"{dev.title}: {names}{more}"

    update_note = "Zařízení UniFi se postupně restartují (AP i switch na pár minut vypadne)."

    async def install_update(self, dev: UnifiDevice) -> None:
        for item in dev.upgradable:
            await self._cmd(dev, item, "upgrade")

    def rename_prompt(self, dev: UnifiDevice) -> Optional[tuple[str, str, str]]:
        return None

    def rename_hint(self) -> str:
        return "UniFi: přejmenovat lze zařízení v detailu (Tab, F2); controller jen ve webovém rozhraní."

    def rename_item_prompt(self, dev: UnifiDevice, item: UnifiItem) -> Optional[tuple[str, str, str]]:
        return "Přejmenovat zařízení UniFi", f"{item.model} {item.mac}:", item.name

    async def rename_item(self, dev: UnifiDevice, item: UnifiItem, name: str) -> None:
        await self.request(dev, "PUT", f"/api/s/{item.site}/rest/device/{item.id}", {"name": name})

    async def network(self, dev: UnifiDevice, item: Any) -> None:
        self.app.set_status("UniFi: síť zařízení se nastavuje v controlleru (webové rozhraní).")


    # ------------------------------------------------------------------ analýza
    def audit(self, dev: UnifiDevice) -> list[tuple[int, str, str]]:
        out = []
        for i in dev.items:
            if i.state != 1:
                out.append((2, f"{i.type} {i.name}: {STATES.get(i.state, i.state)}",
                            "zkontrolovat napájení / kabel, případně znovu adoptovat"))
        return out

    async def raw(self, dev: UnifiDevice, command: str) -> Any:
        import json

        method, _, rest = command.strip().partition(" ")
        path, _, body = rest.strip().partition(" ")
        if not path.startswith("/"):
            raise UnifiError("zadejte: GET /api/s/default/stat/health  nebo  POST /cesta {json}")
        try:
            data = json.loads(body) if body.strip() else None
        except json.JSONDecodeError as e:
            raise UnifiError(f"neplatný JSON: {e}") from None
        return await self.request(dev, method.upper(), path, data)
