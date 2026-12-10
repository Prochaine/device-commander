#!/usr/bin/env python3
"""Falešné MikroTik routery pro vývoj bez hardwaru (REST i binární API).

Spuštění:  python tools/mock_mikrotik.py
Pak:       python -m lancommander --no-mndp --host http://127.0.0.1:8201 --host api://127.0.0.1:8731 ...

Zařízení:
  http://127.0.0.1:8201   hAP ax2, RouterOS 7.15.3 (REST), admin bez hesla, po kontrole dostupná 7.16.2
  api://127.0.0.1:8731    RB4011, RouterOS 7.12 (API), admin / tajne, starší RouterBOOT
  api://127.0.0.1:8732    CRS326, RouterOS 6.49.10 (API), admin / tajne, health ve formátu v6
  http://127.0.0.1:8202   CHR, RouterOS 7.16 (REST), admin bez hesla, bez /system/routerboard
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import random
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lancommander.drivers.mikrotik import _attrs, encode_sentence, read_sentence  # noqa: E402

START = time.time()


def ros_uptime() -> str:
    s = int(time.time() - START) + 3 * 86400 + 4 * 3600
    w, s = divmod(s, 7 * 86400)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return (f"{w}w" if w else "") + (f"{d}d" if d else "") + f"{h}h{m}m{s}s"


class Router:
    def __init__(self, identity: str, board: str, version: str, password: str = "", latest: str = "",
                 rb: bool = True, fw: tuple[str, str] = ("", ""), health_v6: bool = False, ports: int = 5,
                 ip: str = "192.168.88.1/24") -> None:
        self.password = password
        self.version = version
        self.latest = latest
        self.checked = False
        self.channel = "stable"
        self.down_until = 0.0
        self.rb = rb
        self.fw = list(fw)
        self.health_v6 = health_v6
        self.next_id = 100
        self.identity = identity
        self.board = board
        self.ifaces = []
        for n in range(1, ports + 1):
            self.ifaces.append({".id": f"*{n}", "name": f"ether{n}", "type": "ether", "mtu": "1500",
                                "mac-address": f"48:A9:8A:00:{len(identity):02X}:{n:02X}",
                                "running": "true" if n in (1, 2) else "false", "disabled": "false",
                                "slave": "false" if n == 1 else "true", "rx-byte": 0, "tx-byte": 0,
                                "_rate": (random.randint(2, 80) * 10**6 if n in (1, 2) else 0)})
        self.ifaces.append({".id": "*20", "name": "bridge", "type": "bridge", "mtu": "1500",
                            "mac-address": "48:A9:8A:00:00:FF", "running": "true", "disabled": "false",
                            "rx-byte": 0, "tx-byte": 0, "_rate": 3 * 10**6})
        self.ifaces[0]["comment"] = "WAN"
        self.reg: list[dict] = []
        if board.startswith("hAP"):  # Wi-Fi (RouterOS 7, balíček wifi)
            for n, (band, ssid) in enumerate([("2ghz-ax", "Domov-IoT"), ("5ghz-ax", "Domov")], 1):
                self.ifaces.append({".id": f"*3{n}", "name": f"wifi{n}", "type": "wifi", "mtu": "1500",
                                    "mac-address": f"48:A9:8A:00:30:0{n}", "running": "true", "disabled": "false",
                                    "band": band, "ssid": ssid, "rx-byte": 0, "tx-byte": 0, "_rate": 4 * 10**6})
            self.reg = [
                {".id": "*1", "interface": "wifi2", "ssid": "Domov", "mac-address": "5C:E9:1E:00:00:01",
                 "uptime": "2h13m5s", "signal": "-56", "band": "5ghz-ax", "tx-rate": "1200.9Mbps-80MHz/2S",
                 "rx-rate": "960.7Mbps-80MHz/2S", "bytes": "912345678,45678901"},
                {".id": "*2", "interface": "wifi1", "ssid": "Domov-IoT", "mac-address": "C4:5B:BE:00:00:02",
                 "uptime": "3d4h", "signal": "-77", "band": "2ghz-n", "tx-rate": "65Mbps-20MHz/1S",
                 "rx-rate": "24Mbps", "bytes": "1234567,7654321"},
                {".id": "*3", "interface": "wifi2", "ssid": "Domov", "mac-address": "5C:E9:1E:00:00:03",
                 "uptime": "15m2s", "signal": "-68", "band": "5ghz-ac", "tx-rate": "433.3Mbps-80MHz/1S",
                 "rx-rate": "390Mbps", "bytes": "45678901,1234567"},
            ]
        self.addresses = [
            {".id": "*1", "address": ip, "network": "192.168.88.0", "interface": "bridge",
             "dynamic": "false", "disabled": "false", "invalid": "false"},
            {".id": "*2", "address": "10.0.0.57/24", "network": "10.0.0.0", "interface": "ether1",
             "dynamic": "true", "disabled": "false", "invalid": "false"},
        ]
        self.dhcp = [{".id": "*1", "interface": "ether1", "disabled": "false", "status": "bound",
                      "address": "10.0.0.57/24", "gateway": "10.0.0.1"}]
        self.routes = [{".id": "*1", "dst-address": "0.0.0.0/0", "gateway": "10.0.0.1", "dynamic": "true"}]
        self.dns = {"servers": "", "dynamic-servers": "10.0.0.1", "allow-remote-requests": "true"}
        # tovární stav RouterOS: všechny služby zapnuté a přístupné odkudkoli
        self.services = [{".id": f"*{i}", "name": n, "port": str(port), "disabled": "false", "address": ""}
                         for i, (n, port) in enumerate([("telnet", 23), ("ftp", 21), ("www", 80), ("ssh", 22),
                                                        ("www-ssl", 443), ("api", 8728), ("winbox", 8291),
                                                        ("api-ssl", 8729)], 1)]
        self.proxy = {"enabled": "false", "port": "8080"}
        self.socks = {"enabled": "true" if "Switch" in identity else "false", "port": "1080"}
        self._security_scenario(identity)

    def _security_scenario(self, identity: str) -> None:
        """Scénáře pro analýzu sítě: hlavní router bez firewallu, AP s ponechaným DHCP, router v pořádku."""
        no = "false"
        self.arp, self.dhcp_servers, self.pools, self.dhcp_nets, self.leases = [], [], [], [], []
        self.filter, self.nat, self.v6addr, self.v6filter = [], [], [], []
        self.upnp = {"enabled": no}
        self.users = [{".id": "*1", "name": "admin", "group": "full", "disabled": no}]
        self.scripts, self.scheduler = [], []
        dhcp_default = ([{".id": "*1", "name": "defconf", "interface": "bridge", "address-pool": "default-dhcp",
                          "disabled": no, "invalid": no}],
                        [{".id": "*1", "name": "default-dhcp", "ranges": "192.168.88.10-192.168.88.254"}],
                        [{".id": "*1", "address": "192.168.88.0/24", "gateway": "192.168.88.1"}])
        if identity.startswith("Sklep"):  # hlavní router: NAT, ale firewall bez blokování
            self.dhcp_servers, self.pools, self.dhcp_nets = dhcp_default
            self.nat = [{".id": "*1", "chain": "srcnat", "action": "masquerade", "out-interface": "ether1",
                         "disabled": no},
                        {".id": "*2", "chain": "dstnat", "action": "dst-nat", "protocol": "tcp", "dst-port": "8080",
                         "to-addresses": "192.168.88.20", "to-ports": "80", "disabled": no}]
            self.filter = [{".id": "*1", "chain": "input", "action": "accept", "connection-state": "established",
                            "disabled": no}]
            self.v6addr = [{".id": "*1", "address": "2001:db8:1::1/64", "disabled": no}]
            self.upnp = {"enabled": "true"}
            self.users.append({".id": "*2", "name": "servis", "group": "full", "disabled": no})
            self.scheduler = [{".id": "*1", "name": "upd113", "interval": "1h",
                               "on-event": "/tool fetch url=http://203.0.113.7/u.rsc dst-path=u.rsc; /import u.rsc"}]
            self.scripts = [{".id": "*1", "name": "ddns", "source": "/tool fetch url=https://example.net/ddns"}]
            self.arp = [{".id": "*1", "address": "192.168.88.50", "mac-address": "AA:BB:CC:00:00:50",
                         "interface": "bridge", "complete": "true"},
                        {".id": "*2", "address": "192.168.88.20", "mac-address": "AA:BB:CC:00:00:20",
                         "interface": "bridge", "complete": "true"}]
            self.leases = [{".id": "*1", "address": "192.168.88.50", "mac-address": "AA:BB:CC:00:00:50",
                            "dynamic": "true"},
                           {".id": "*2", "address": "192.168.88.20", "mac-address": "AA:BB:CC:00:00:20",
                            "dynamic": "false"}]
        elif identity.startswith("Switch"):  # AP/switch bez pravidel (v pořádku), ale s výchozím DHCP serverem
            self.dhcp_servers, self.pools, self.dhcp_nets = dhcp_default
            self.arp = [{".id": "*1", "address": "192.168.88.50", "mac-address": "66:55:44:33:22:11",
                         "interface": "bridge", "complete": "true"}]
        elif identity.startswith("Domaci"):  # domácí hAP s Wi-Fi klienty
            self.leases = [{".id": "*1", "address": "192.168.88.11", "mac-address": "5C:E9:1E:00:00:01",
                            "host-name": "iPhone-Petr", "status": "bound", "dynamic": "true", "server": "defconf"},
                           {".id": "*2", "address": "192.168.88.12", "mac-address": "C4:5B:BE:00:00:02",
                            "host-name": "shelly1-5bbe02", "status": "bound", "dynamic": "true", "server": "defconf"},
                           {".id": "*3", "address": "192.168.88.5", "mac-address": "00:11:32:00:00:05",
                            "comment": "NAS", "status": "bound", "dynamic": "false", "server": "defconf"}]
            self.arp = [{".id": "*1", "address": "192.168.88.11", "mac-address": "5C:E9:1E:00:00:01",
                         "interface": "bridge", "complete": "true"},
                        {".id": "*2", "address": "192.168.88.5", "mac-address": "00:11:32:00:00:05",
                         "interface": "bridge", "complete": "true"}]
        elif identity.startswith("CHR"):  # router s výchozím firewallem - bez nálezu
            self.nat = [{".id": "*1", "chain": "srcnat", "action": "masquerade", "disabled": no}]
            self.filter = [{".id": "*1", "chain": "input", "action": "drop", "in-interface-list": "!LAN",
                            "disabled": no},
                           {".id": "*2", "chain": "forward", "action": "drop", "connection-state": "invalid",
                            "disabled": no}]

    def tick(self) -> None:
        for i in self.ifaces:
            if i["running"] == "true" and i["disabled"] == "false":
                r = i["_rate"] * random.uniform(0.5, 1.5) / 8
                i["rx-byte"] += int(r * 2)
                i["tx-byte"] += int(r)

    # ------------------------------------------------------------------ příkazy
    def menus(self) -> dict:
        res = {"uptime": ros_uptime(), "version": f"{self.version} (stable)", "board-name": self.board,
               "architecture-name": "arm64", "platform": "MikroTik", "cpu-load": str(random.randint(1, 60)),
               "cpu-count": "4", "free-memory": str(800 * 2**20), "total-memory": str(1024 * 2**20),
               "free-hdd-space": str(90 * 2**20), "total-hdd-space": str(128 * 2**20)}
        if self.health_v6:
            health = [{"voltage": "24.1", "temperature": "38"}]
        else:
            health = [{".id": "*1", "name": "voltage", "value": "23.9", "type": "V"},
                      {".id": "*2", "name": "cpu-temperature", "value": str(random.randint(45, 52)), "type": "C"}]
        rb = {"routerboard": "true", "model": self.board, "serial-number": f"HE0{len(self.identity)}8ABC",
              "current-firmware": self.fw[0], "upgrade-firmware": self.fw[1]}
        upd = {"channel": self.channel, "installed-version": self.version, "status": "System is already up to date"}
        if self.checked and self.channel in ("testing", "development"):
            upd.update({"latest-version": "7.17rc2", "status": "New version is available"})
        elif self.checked and self.latest:
            upd.update({"latest-version": self.latest, "status": "New version is available"})
        elif self.checked:
            upd["latest-version"] = self.version
        return {
            "/system/resource": [res],
            "/system/identity": [{"name": self.identity}],
            "/system/routerboard": [rb] if self.rb else None,
            "/system/health": health,
            "/system/package/update": [upd],
            "/system/license": [{"software-id": f"ABCD-{len(self.identity):04d}", "level": "4"}],
            "/interface": [{k: str(v) for k, v in i.items() if not k.startswith("_")} for i in self.ifaces],
            "/ip/address": self.addresses,
            "/ip/dhcp-client": self.dhcp,
            "/ip/route": self.routes,
            "/ip/dns": [self.dns],
            "/ip/service": self.services,
            "/ip/proxy": [self.proxy],
            "/ip/socks": [self.socks],
            "/ip/arp": self.arp,
            "/ip/dhcp-server": self.dhcp_servers,
            "/ip/pool": self.pools,
            "/ip/dhcp-server/network": self.dhcp_nets,
            "/ip/dhcp-server/lease": self.leases,
            "/ip/firewall/filter": self.filter,
            "/ip/firewall/nat": self.nat,
            "/ip/upnp": [self.upnp],
            "/user": self.users,
            "/system/script": self.scripts,
            "/system/scheduler": self.scheduler,
            "/ipv6/address": self.v6addr,
            "/ipv6/firewall/filter": self.v6filter,
            **({"/interface/wifi/registration-table": self.reg} if self.reg else {}),
        }

    def table(self, menu: str) -> list | None:
        return {"/interface": self.ifaces, "/ip/address": self.addresses, "/ip/dhcp-client": self.dhcp,
                "/ip/route": self.routes,
                **({"/interface/wifi/registration-table": self.reg} if self.reg else {})}.get(menu)

    def run(self, path: str, params: dict) -> list[dict]:
        """Vrací seznam záznamů, nebo vyhodí ValueError(zpráva)."""
        menu, _, cmd = path.rstrip("/").rpartition("/")
        if cmd == "print":
            rows = self.menus().get(menu)
            if rows is None:
                raise ValueError("no such command prefix")
            return copy.deepcopy(rows)
        if path == "/system/identity/set":
            self.identity = params.get("name", self.identity)
            return []
        if path == "/system/reboot":
            self.down_until = time.time() + 4
            return []
        if path == "/system/package/update/set":
            self.channel = params.get("channel", self.channel)
            self.checked = False
            return []
        if path == "/system/package/update/check-for-updates":
            self.checked = True
            return [{"status": "New version is available" if self.latest else "System is already up to date"}]
        if path == "/system/package/update/install":
            new = "7.17rc2" if self.channel in ("testing", "development") else self.latest
            if not new or new == self.version:
                raise ValueError("no update available")
            self.down_until = time.time() + 8
            self.version, self.latest, self.checked = new, "", False
            self.fw[1] = self.version if self.rb else ""
            return []
        if path == "/system/routerboard/upgrade":
            self.fw[0] = self.fw[1]  # zjednodušení: hned po "restartu"
            return []
        if path == "/ip/dns/set":
            self.dns.update(params)
            return []
        tbl = self.table(menu)
        if tbl is None:
            raise ValueError("no such command")
        if cmd == "add":
            self.next_id += 1
            row = {".id": f"*{self.next_id:X}", "disabled": "false", "dynamic": "false", **params}
            if menu == "/ip/address":
                row.setdefault("invalid", "false")
            tbl.append(row)
            self._derive()
            return [{"ret": row[".id"]}]
        row = next((r for r in tbl if r[".id"] == params.get(".id") or r.get("name") == params.get(".id")), None)
        if row is None:
            raise ValueError("no such item")
        if cmd == "remove":
            tbl.remove(row)
        elif cmd in ("enable", "disable"):
            row["disabled"] = "true" if cmd == "disable" else "false"
        elif cmd == "set":
            row.update({k: v for k, v in params.items() if k != ".id"})
        else:
            raise ValueError("no such command")
        self._derive()
        return []

    def _derive(self) -> None:
        """Dynamická adresa a trasa podle DHCP klientů."""
        active = {d["interface"] for d in self.dhcp if d.get("disabled") == "false"}
        self.addresses[:] = [a for a in self.addresses if a.get("dynamic") != "true" or a["interface"] in active]
        self.routes[:] = [r for r in self.routes if r.get("dynamic") != "true" or active]


ROUTERS = {
    ("http", 8201): Router("Domaci-hAP", "hAP ax^2", "7.15.3", latest="7.16.2", fw=("7.15.3", "7.15.3")),
    ("api", 8731): Router("Sklep-RB4011", "RB4011iGS+", "7.12", password="tajne", fw=("6.48.6", "7.12"),
                          ports=10, ip="192.168.10.1/24"),
    ("api", 8732): Router("Switch-CRS326", "CRS326-24G-2S+", "6.49.10", password="tajne", fw=("6.49.10", "6.49.10"),
                          health_v6=True, ports=8, ip="192.168.88.2/24"),
    ("http", 8202): Router("CHR-cloud", "CHR", "7.16", rb=False, ports=2, ip="172.16.0.1/24"),
}


# ====================================================================== REST
async def handle_http(router: Router, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            line = await reader.readline()
            if not line:
                return
            method, target, _ = line.decode().split(" ", 2)
            headers = {}
            while (h := await reader.readline()) not in (b"\r\n", b"\n", b""):
                k, _, v = h.decode().partition(":")
                headers[k.strip().lower()] = v.strip()
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            status, data = rest(router, method, target, headers, body)
            out = json.dumps(data).encode()
            reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found"}[status]
            extra = 'WWW-Authenticate: Basic realm="mock"\r\n' if status == 401 else ""
            writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n{extra}"
                         f"Content-Length: {len(out)}\r\n\r\n".encode() + out)
            await writer.drain()
    except (ConnectionError, ValueError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


def rest(router: Router, method: str, target: str, headers: dict, body: bytes) -> tuple[int, object]:
    if time.time() < router.down_until:
        raise ConnectionError
    url = urlparse(target)
    if not url.path.startswith("/rest/"):
        return 404, {"error": 404, "message": "Not Found"}
    auth = headers.get("authorization", "")
    try:
        user, _, pw = base64.b64decode(auth.split(" ", 1)[1]).decode().partition(":")
    except Exception:  # noqa: BLE001
        user, pw = "", None
    if user != "admin" or pw != router.password:
        return 401, {"error": 401, "message": "Unauthorized"}
    path = url.path[len("/rest"):]
    try:
        if method == "GET":
            rows = router.run(path.rstrip("/") + "/print", {})
            singleton = path.rstrip("/") in ("/system/resource", "/system/identity", "/system/routerboard",
                                             "/system/package/update", "/system/license", "/ip/dns")
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            rows = [r for r in rows if all(r.get(k) == v for k, v in q.items())]
            return 200, (rows[0] if singleton and rows else rows)
        params = json.loads(body) if body else {}
        rows = router.run(path, params)
        return 200, (rows[0] if len(rows) == 1 else rows)
    except ValueError as e:
        return 400, {"error": 400, "message": "Bad Request", "detail": str(e)}


# ====================================================================== binární API
async def handle_api(router: Router, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    logged = False

    def send(*words: str) -> None:
        writer.write(encode_sentence(list(words)))

    try:
        while True:
            sent = await read_sentence(reader)
            if not sent:
                continue
            if time.time() < router.down_until:
                return
            cmd, params = sent[0], _attrs(sent[1:])
            if cmd == "/login":
                if params.get("name") == "admin" and params.get("password") == router.password:
                    logged = True
                    send("!done")
                else:
                    send("!trap", "=message=invalid user name or password (6)")
                    send("!done")
            elif not logged:
                send("!fatal", "not logged in")
                await writer.drain()
                return
            else:
                try:
                    rows = router.run(cmd, params)
                    ret = rows[0].get("ret") if len(rows) == 1 and "ret" in rows[0] else None
                    if ret is None:
                        for r in rows:
                            send("!re", *(f"={k}={v}" for k, v in r.items()))
                        send("!done")
                    else:
                        send("!done", f"=ret={ret}")
                except ValueError as e:
                    send("!trap", f"=message={e}")
                    send("!done")
            await writer.drain()
            if cmd == "/system/reboot":
                return
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def main() -> None:
    servers = []
    for (proto, port), r in ROUTERS.items():
        handler = handle_http if proto == "http" else handle_api
        servers.append(await asyncio.start_server(lambda rd, wr, r=r, h=handler: h(r, rd, wr), "127.0.0.1", port))
        print(f"{proto}://127.0.0.1:{port}  {r.identity} ({r.board}, RouterOS {r.version})"
              + (f"  heslo: {r.password}" if r.password else ""))
    while True:
        await asyncio.sleep(1)
        for r in ROUTERS.values():
            r.tick()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
