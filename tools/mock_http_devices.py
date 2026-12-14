#!/usr/bin/env python3
"""Falešná HTTP zařízení pro vývoj bez hardwaru: WLED, ESPHome (web_server), OpenWrt (ubus), UniFi.

Spuštění:  python tools/mock_http_devices.py

  127.0.0.1:8401   WLED "Pásek kuchyň" (ESP32, 2 segmenty, starší FW 0.14.4)
  127.0.0.1:8402   WLED "Vánoční stromek" (ESP8266)
  127.0.0.1:8411   ESPHome "Athom zásuvka" (relé, měření výkonu, tlačítko restart, verze)
  127.0.0.1:8412   ESPHome "Garážová vrata" s web_server auth  admin / tajne (cover, senzory)
  127.0.0.1:8421   OpenWrt "brana" (root / tajne)
  http://127.0.0.1:8431   UniFi Network na UniFi OS (admin / tajne), AP, switch a brána s porty
  127.0.0.1:8441   Hikvision kamera (admin / tajne; starší FW s online aktualizací, hodiny ujeté o 7 min)
  127.0.0.1:8442   Hikvision NVR (admin / tajne; 4 IP kamery, 1 offline; 2 disky, jeden se SMART chybou)
  udp 37020        SADP odpovědi za obě Hikvision zařízení
"""

from __future__ import annotations

import base64
import json
import random
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

START = time.time()
PASSWORD = "tajne"


def uptime() -> int:
    return int(time.time() - START) + 5000


# ============================================================== WLED
class Wled:
    def __init__(self, name: str, mac: str, arch: str, leds: int, segs: int, ver: str) -> None:
        self.name, self.mac, self.arch, self.leds, self.ver = name, mac, arch, leds, ver
        self.on, self.bri = True, 128
        step = leds // segs
        self.segs = [{"id": i, "start": i * step, "stop": (i + 1) * step, "len": step, "on": True, "bri": 255,
                      "col": [[255, 160, 0], [0, 0, 0], [0, 0, 0]], "fx": 0, "n": ""} for i in range(segs)]

    def info(self) -> dict:
        pwr = int(self.leds * 6 * self.bri / 255) if self.on else 0
        return {"ver": self.ver, "vid": 2405180, "leds": {"count": self.leds, "pwr": pwr, "fps": 42,
                                                          "maxpwr": 850, "maxseg": 32},
                "name": self.name, "udpport": 21324, "live": False, "arch": self.arch, "brand": "WLED",
                "product": "FOSS", "mac": self.mac, "ip": "127.0.0.1", "uptime": uptime(),
                "wifi": {"bssid": "AA:BB:CC:00:11:22", "rssi": -58, "signal": 84, "channel": 6}}

    def state(self) -> dict:
        return {"on": self.on, "bri": self.bri, "transition": 7, "ps": -1, "pl": -1, "seg": self.segs}

    def handle(self, h: "Handler", path: str, body: dict | None) -> None:
        if path == "/json/si":
            return h.send(200, {"state": self.state(), "info": self.info()})
        if path == "/json/info":
            return h.send(200, self.info())
        if path == "/json/state" and body is None:
            return h.send(200, self.state())
        if path == "/json/state":
            for k, v in body.items():
                if k == "on":
                    self.on = (not self.on) if v == "t" else bool(v)
                elif k == "bri":
                    self.bri = int(v)
                elif k == "seg":
                    for s in v:
                        seg = next((x for x in self.segs if x["id"] == s.get("id", 0)), None)
                        if seg:
                            for sk, sv in s.items():
                                if sk == "on":
                                    seg["on"] = (not seg["on"]) if sv == "t" else bool(sv)
                                elif sk != "id":
                                    seg[sk] = sv
            return h.send(200, {"success": True})
        if path == "/json/cfg" and body is not None:
            self.name = (body.get("id") or {}).get("name", self.name)
            return h.send(200, {"success": True})
        h.send(404, {"error": "not found"})


# ============================================================== ESPHome
class Esphome:
    def __init__(self, title: str, auth: bool, entities: dict[str, dict]) -> None:
        self.title, self.auth, self.ent = title, auth, entities

    def states(self) -> list[dict]:
        out = []
        for eid, e in self.ent.items():
            d = {"id": eid, "name": e["name"]}
            dom = eid.split("-")[0]
            if dom in ("switch", "light", "binary_sensor"):
                d.update(value=e["on"], state="ON" if e["on"] else "OFF")
                if dom == "light" and e["on"]:
                    d["brightness"] = 200
            elif dom == "sensor":
                v = e["value"]() if callable(e["value"]) else e["value"]
                d.update(value=v, state=f"{v:.1f} {e['unit']}")
            elif dom == "text_sensor":
                d.update(value=e["value"], state=e["value"])
            elif dom == "cover":
                d.update(value=e["pos"], position=e["pos"], current_operation=e["op"],
                         state="OPEN" if e["pos"] > 0 else "CLOSED")
            out.append(d)
        return out

    def events(self, h: "Handler") -> None:
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Cache-Control", "no-cache")
        h.end_headers()
        try:
            h.wfile.write(b"retry: 30000\nid: 1\nevent: ping\ndata: " + json.dumps(
                {"title": self.title, "comment": "", "ota": True, "log": True, "lang": "en"}).encode() + b"\n\n")
            for s in self.states():
                h.wfile.write(b"event: state\ndata: " + json.dumps(s).encode() + b"\n\n")
            h.wfile.flush()
            for _ in range(30):  # skutečné zařízení posílá dál změny a ping
                time.sleep(1)
                h.wfile.write(b"event: ping\ndata: {}\n\n")
                h.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def action(self, h: "Handler", dom: str, obj: str, op: str) -> None:
        e = self.ent.get(f"{dom}-{obj}")
        if not e:
            return h.send(404, None)
        if dom in ("switch", "light"):
            e["on"] = {"turn_on": True, "turn_off": False}.get(op, not e["on"])
        elif dom == "cover":
            if op == "open":
                e["pos"], e["op"] = 1.0, "IDLE"
            elif op == "close":
                e["pos"], e["op"] = 0.0, "IDLE"
        elif dom == "button" and op == "press":
            pass
        h.send(200, None)

    def handle(self, h: "Handler", path: str, body: dict | None) -> None:
        if self.auth and h.headers.get("Authorization") != "Basic " + base64.b64encode(
                f"admin:{PASSWORD}".encode()).decode():
            h.send_response(401)
            h.send_header("WWW-Authenticate", 'Digest realm="asyncesp", nonce="x", qop="auth"')
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if path == "/events":
            return self.events(h)
        parts = path.strip("/").split("/")
        if h.command == "POST" and len(parts) == 3:
            return self.action(h, *parts)
        if h.command == "GET" and len(parts) == 2:
            s = next((x for x in self.states() if x["id"] == f"{parts[0]}-{parts[1]}"), None)
            return h.send(200 if s else 404, s)
        h.send(404, None)


# ============================================================== OpenWrt
class Openwrt:
    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.hostname = "brana"
        self.ifaces = {"lan": {"proto": "static", "ipaddr": "192.168.1.1", "netmask": "255.255.255.0", "up": True,
                               "dev": "br-lan"},
                       "wan": {"proto": "dhcp", "up": True, "dev": "eth1"},
                       "guest": {"proto": "static", "ipaddr": "192.168.3.1", "netmask": "255.255.255.0",
                                 "up": False, "dev": "br-guest"}}
        self.bytes = {"br-lan": [0, 0], "eth1": [0, 0], "br-guest": [0, 0]}
        self.pending: dict = {}
        self.wifi = {  # iwinfo zařízení -> (ssid, frekvence, bridge, klienti)
            "phy0-ap0": ("brana-2g", 2437, "br-lan", [("D8:3A:DD:00:00:01", -67, 72200, 58500),
                                                     ("D8:3A:DD:00:00:02", -81, 6500, 1000)]),
            "phy1-ap0": ("brana-5g", 5180, "br-lan", [("D8:3A:DD:00:00:03", -49, 1200900, 960700)]),
            "phy1-ap1": ("host", 5180, "br-guest", [("D8:3A:DD:00:00:04", -62, 433300, 390000)]),
        }
        self.kicked: dict[str, float] = {}
        self.hints = {"D8:3A:DD:00:00:01": ("pixel-8", "192.168.1.120"), "D8:3A:DD:00:00:02": ("", "192.168.1.121"),
                      "D8:3A:DD:00:00:03": ("notebook", "192.168.1.122"), "D8:3A:DD:00:00:04": ("host-tel", "192.168.3.50"),
                      "00:11:32:AA:BB:CC": ("synology", "192.168.1.10")}

    def call(self, sid: str, obj: str, method: str, args: dict) -> list:
        if obj == "session" and method == "login":
            if args.get("username") == "root" and args.get("password") == PASSWORD:
                s = secrets.token_hex(16)
                self.sessions.add(s)
                return [0, {"ubus_rpc_session": s, "timeout": 300}]
            return [6]
        if sid not in self.sessions:
            return [6]
        for d, b in self.bytes.items():
            b[0] += random.randint(10**5, 10**6)
            b[1] += random.randint(10**4, 10**5)
        if obj == "system" and method == "board":
            return [0, {"hostname": self.hostname, "model": "GL.iNet GL-MT6000", "board_name": "glinet,gl-mt6000",
                        "release": {"distribution": "OpenWrt", "version": "23.05.3", "target": "mediatek/filogic",
                                    "description": "OpenWrt 23.05.3 r23809-234f1a2efa"}}]
        if obj == "system" and method == "info":
            return [0, {"uptime": uptime(), "load": [12000, 9000, 8000],
                        "memory": {"total": 1000000000, "free": 700000000, "available": 750000000},
                        "root": {"total": 7000, "free": 5000}}]
        if obj == "system" and method == "reboot":
            return [0]
        if obj == "network.interface" and method == "dump":
            out = []
            for n, i in self.ifaces.items():
                e = {"interface": n, "up": i["up"], "pending": False, "autostart": True, "proto": i["proto"],
                     "l3_device": i["dev"], "device": i["dev"], "ipv4-address": []}
                if i["up"]:
                    if i["proto"] == "static":
                        mask = sum(bin(int(x)).count("1") for x in i["netmask"].split("."))
                        e["ipv4-address"] = [{"address": i["ipaddr"], "mask": mask}]
                    else:
                        e["ipv4-address"] = [{"address": "10.0.0.23", "mask": 24}]
                out.append(e)
            return [0, {"interface": out}]
        if obj == "network.device" and method == "status":
            out = {d: {"up": True, "carrier": True, "macaddr": f"94:83:c4:00:00:0{k}",
                       "statistics": {"rx_bytes": b[0], "tx_bytes": b[1]}}
                   for k, (d, b) in enumerate(self.bytes.items())}
            for wd, (_, _, br, _) in self.wifi.items():
                out[br].setdefault("bridge-members", ["lan1", "lan2"] if br == "br-lan" else []).append(wd)
            return [0, out]
        if obj == "iwinfo" and method == "devices":
            return [0, {"devices": list(self.wifi)}]
        if obj == "iwinfo" and method in ("info", "assoclist"):
            w = self.wifi.get(args.get("device", ""))
            if not w:
                return [4]
            if method == "info":
                return [0, {"ssid": w[0], "frequency": w[1], "channel": 6 if w[1] < 3000 else 36, "mode": "Master"}]
            now = time.time()
            return [0, {"results": [{"mac": m, "signal": sig, "noise": -95, "inactive": 120,
                                     "connected_time": 1800 + k * 777,
                                     "rx": {"rate": rx, "bytes": 10**7 * (k + 1)}, "tx": {"rate": tx, "bytes": 10**8}}
                                    for k, (m, sig, tx, rx) in enumerate(w[3]) if self.kicked.get(m, 0) < now]}]
        if obj.startswith("hostapd.") and method == "del_client":
            dev = obj.split(".", 1)[1]
            mac = str(args.get("addr", "")).upper()
            if dev not in self.wifi or not any(m == mac for m, *_ in self.wifi[dev][3]):
                return [4]
            self.kicked[mac] = time.time() + 12
            return [0]
        if obj == "luci-rpc" and method == "getHostHints":
            return [0, {m: {"name": n, "ipaddrs": [ip]} if n else {"ipaddrs": [ip]} for m, (n, ip) in self.hints.items()}]
        if obj == "luci-rpc" and method == "getDHCPLeases":
            return [0, {"dhcp_leases": [{"macaddr": m.lower(), "ipaddr": ip, "hostname": n, "expires": 3000}
                                        for m, (n, ip) in self.hints.items() if n]}]
        if obj.startswith("network.interface.") and method in ("up", "down"):
            self.ifaces[obj.split(".")[-1]]["up"] = method == "up"
            return [0]
        if obj == "uci":
            if method == "get" and args.get("config") == "system":
                return [0, {"values": {"cfg01e48a": {".name": "cfg01e48a", ".type": "system",
                                                     "hostname": self.hostname}}}]
            if method == "get" and args.get("config") == "network":
                i = self.ifaces.get(args.get("section", ""), {})
                return [0, {"values": {k: v for k, v in i.items() if k in ("proto", "ipaddr", "netmask", "gateway",
                                                                           "dns")}}]
            if method == "set":
                if args["config"] == "system":
                    self.hostname = args["values"].get("hostname", self.hostname)
                else:
                    self.pending.setdefault(args["section"], {}).update(args["values"])
                return [0]
            if method == "delete":
                return [0]
            if method in ("commit", "confirm"):
                return [0]
            if method == "apply":
                for sect, vals in self.pending.items():
                    self.ifaces[sect].update(vals)
                self.pending.clear()
                return [0]
        return [3]

    def handle(self, h: "Handler", path: str, body: dict | None) -> None:
        if path != "/ubus" or body is None:
            return h.send(404, None)
        sid, obj, method, args = body["params"]
        h.send(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": self.call(sid, obj, method, args)})


# ============================================================== UniFi
class Unifi:
    def __init__(self) -> None:
        self.tokens: set[str] = set()
        self.devices = [
            {"_id": "d1", "mac": "f4:92:bf:00:00:01", "name": "AP Obývák", "model": "U6LR", "type": "uap",
             "state": 1, "ip": "192.168.1.20", "version": "6.6.77.15402", "upgradable": True,
             "upgrade_to_firmware": "6.7.10.15511", "num_sta": 12, "uptime": 860000,
             "system-stats": {"cpu": "4.1", "mem": "41.0"}},
            {"_id": "d2", "mac": "f4:92:bf:00:00:02", "name": "Switch rack", "model": "USL16LP", "type": "usw",
             "state": 1, "ip": "192.168.1.21", "version": "7.1.26.15869", "upgradable": False, "num_sta": 9,
             "uptime": 1200000, "system-stats": {"cpu": "12", "mem": "50"},
             "uplink": {"type": "wire", "uplink_mac": "f4:92:bf:00:00:03", "uplink_remote_port": 2, "port_idx": 16},
             "port_table": []},
            {"_id": "d3", "mac": "f4:92:bf:00:00:03", "name": "Brána", "model": "UXGLITE", "type": "uxg",
             "state": 1, "ip": "192.168.1.1", "version": "4.0.6.6754", "upgradable": False, "num_sta": 0,
             "uptime": 2400000, "system-stats": {"cpu": "7", "mem": "38"},
             "uplink": {"type": "wire", "port_idx": 1}, "port_table": []},
        ]
        self.devices[0]["uplink"] = {"type": "wire", "uplink_mac": "f4:92:bf:00:00:02", "uplink_remote_port": 1,
                                     "port_idx": 1}
        ap, sw = "f4:92:bf:00:00:01", "f4:92:bf:00:00:02"
        # porty: (index, linka, rychlost Mb/s, PoE W nebo None, průměrný provoz rx/tx B/s)
        self.sw_ports = [(1, True, 1000, 9.8, (90000, 1200000)), (2, False, 0, 0.0, (0, 0)),
                         (3, True, 1000, None, (2500000, 400000)), (4, True, 100, 4.2, (3000, 8000)),
                         (5, False, 0, 0.0, (0, 0)), (6, False, 0, 0.0, (0, 0)),
                         (7, True, 1000, None, (40000, 3100000)), (8, True, 10, 2.1, (200, 500))] + \
                        [(i, False, 0, 0.0, (0, 0)) for i in range(9, 16)] + [(16, True, 1000, None, (3500000, 4000000))]
        wifi = [("iPhone-Jana", "192.168.1.101", -52, "na", 36, 866700, 780000),
                ("Galaxy-Tab", "192.168.1.102", -71, "na", 36, 200000, 150000),
                ("Shelly Plug", "192.168.1.110", -79, "ng", 6, 65000, 24000),
                ("", "192.168.1.115", -64, "ng", 6, 144400, 130000),
                ("MacBook", "192.168.1.103", -58, "6e", 37, 1200900, 1100000)]
        self.clients = [{"mac": f"a0:b1:c2:00:01:{i:02x}", "hostname": n, "ip": ip, "ap_mac": ap, "is_wired": False,
                         "essid": "Domov" if radio != "ng" else "Domov-IoT", "radio": radio, "channel": ch,
                         "signal": sig, "rssi": sig + 95, "tx_rate": tx, "rx_rate": rx, "uptime": 3600 * (i + 1) + 120,
                         "tx_bytes": 10**8 * (i + 1), "rx_bytes": 10**7 * (i + 3), "oui": "Apple" if not n else ""}
                        for i, (n, ip, sig, radio, ch, tx, rx) in enumerate(wifi, 1)]
        self.clients += [{"mac": f"a0:b1:c2:00:02:{i:02x}", "hostname": n, "ip": ip, "sw_mac": sw, "sw_port": port,
                          "is_wired": True, "uptime": 86400 * i, "tx_bytes": 10**9 * i, "rx_bytes": 10**8 * i}
                         for i, (n, ip, port) in enumerate([("NAS", "192.168.1.5", 3), ("TV-obyvak", "192.168.1.30", 7)],
                                                          1)]
        self.kicked: dict[str, float] = {}  # mac -> do kdy je odpojený

    def _ports(self) -> None:
        """Aktualizuje port_table switche a brány (provoz kolísá, čítače rostou s časem)."""
        up = time.time() - START
        def port(idx: int, link: bool, speed: int, poe, rate, **extra) -> dict:  # noqa: ANN001
            rx, tx = (r * random.uniform(0.5, 1.5) for r in rate)
            return {"port_idx": idx, "name": f"Port {idx}", "up": link, "enable": True, "speed": speed if link else 0,
                    "full_duplex": link and idx != 8, "media": "GE", "rx_bytes-r": rx if link else 0.0,
                    "tx_bytes-r": tx if link else 0.0, "rx_bytes": int(rate[0] * (up + 86400)) if link else 0,
                    "tx_bytes": int(rate[1] * (up + 86400)) if link else 0, "port_poe": poe is not None,
                    "poe_enable": poe is not None, "poe_power": f"{poe or 0:.2f}",
                    "rx_errors": 17 if idx == 8 else 0, "tx_errors": 0, "rx_dropped": 42 if idx == 16 else 0,
                    "tx_dropped": 0, "is_uplink": idx == 16, **extra}
        self.devices[1]["port_table"] = [port(*p) for p in self.sw_ports]
        self.devices[2]["port_table"] = [
            port(1, True, 1000, None, (4200000, 900000), network_name="wan", is_uplink=True),
            port(2, True, 1000, None, (4000000, 3500000), network_name="lan"),
            port(3, False, 0, None, (0, 0), network_name="lan")]

    def handle(self, h: "Handler", path: str, body: dict | None) -> None:
        if path == "/proxy/network/status":
            return h.send(200, {"meta": {"rc": "ok", "up": True, "server_version": "8.6.9", "uuid": "abc-123"},
                                "data": []})
        if path == "/api/auth/login":
            if body and body.get("username") == "admin" and body.get("password") == PASSWORD:
                tok = secrets.token_hex(8)
                self.tokens.add(tok)
                return h.send(200, {"username": "admin"}, {"Set-Cookie": f"TOKEN={tok}; Path=/",
                                                          "X-CSRF-Token": "csrf-" + tok})
            return h.send(401, {"error": "invalid"})
        cookie = h.headers.get("Cookie", "")
        tok = cookie.split("TOKEN=", 1)[-1].split(";")[0] if "TOKEN=" in cookie else ""
        if tok not in self.tokens:
            return h.send(401, {"meta": {"rc": "error", "msg": "api.err.LoginRequired"}})
        if h.command != "GET" and h.headers.get("x-csrf-token") != "csrf-" + tok:
            return h.send(403, {"meta": {"rc": "error", "msg": "csrf"}})
        api = path.removeprefix("/proxy/network")
        ok = lambda data: h.send(200, {"meta": {"rc": "ok"}, "data": data})  # noqa: E731
        if api == "/api/self/sites":
            return ok([{"name": "default", "desc": "Domov"}])
        if api == "/api/s/default/stat/device":
            self._ports()
            return ok(self.devices)
        if api == "/api/s/default/cmd/devmgr":
            d = next((x for x in self.devices if x["mac"] == body.get("mac")), None)
            if not d:
                return h.send(400, {"meta": {"rc": "error", "msg": "api.err.UnknownDevice"}})
            if body.get("cmd") == "upgrade" and d["upgradable"]:
                d.update(state=4, version=d["upgrade_to_firmware"], upgradable=False, upgrade_to_firmware="")

                def back() -> None:
                    d["state"] = 1
                threading.Timer(4, back).start()
            return ok([])
        if api == "/api/s/default/stat/sta":
            now = time.time()
            return ok([c for c in self.clients if self.kicked.get(c["mac"], 0) < now])
        if api == "/api/s/default/cmd/stamgr":
            if body.get("cmd") == "kick-sta" and any(c["mac"] == body.get("mac") for c in self.clients):
                self.kicked[body["mac"]] = time.time() + 12  # po chvíli se "připojí" znovu
                return ok([])
            return h.send(400, {"meta": {"rc": "error", "msg": "api.err.UnknownStation"}})
        if api == "/api/s/default/cmd/system":
            return ok([])
        if api.startswith("/api/s/default/rest/device/") and h.command == "PUT":
            d = next((x for x in self.devices if x["_id"] == api.rsplit("/", 1)[1]), None)
            if d:
                d["name"] = body.get("name", d["name"])
            return ok([d])
        h.send(404, {"meta": {"rc": "error", "msg": "api.err.NotFound"}})


# ============================================================== Hikvision
HIK_NS = "http://www.hikvision.com/ver20/XMLSchema"


def hx(tag: str, body: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<{tag} version="2.0" xmlns="{HIK_NS}">{body}</{tag}>'


def fake_snapshot(name: str, seed: int, w: int = 640, h: int = 360) -> bytes:
    """Vygeneruje 'záběr z kamery' (JPEG): obloha, dům, strom, jedoucí auto a časové razítko."""
    from io import BytesIO

    from PIL import Image, ImageDraw

    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    night = seed % 2 == 1
    for y in range(h):  # obloha a tráva
        if y < h * 0.62:
            k = y / (h * 0.62)
            sky = (int(10 + 20 * k), int(20 + 30 * k), int(60 + 40 * k)) if night else \
                  (int(90 + 80 * k), int(150 + 60 * k), int(235 - 20 * k))
            d.line([(0, y), (w, y)], fill=sky)
        else:
            d.line([(0, y), (w, y)], fill=(40, 70, 35) if night else (70, 140, 60))
    d.ellipse([w * 0.8, h * 0.08, w * 0.8 + 50, h * 0.08 + 50], fill=(240, 240, 200) if night else (255, 220, 80))
    # dům
    hx, hy = int(w * 0.18), int(h * 0.30)
    d.rectangle([hx, hy, hx + 200, hy + 150], fill=(200, 170, 140), outline=(60, 40, 30), width=3)
    d.polygon([(hx - 15, hy), (hx + 100, hy - 80), (hx + 215, hy)], fill=(150, 50, 40))
    d.rectangle([hx + 80, hy + 70, hx + 120, hy + 150], fill=(90, 60, 40))
    for wx in (hx + 20, hx + 140):
        d.rectangle([wx, hy + 30, wx + 40, hy + 70], fill=(255, 240, 150) if night else (150, 200, 230),
                    outline=(255, 255, 255), width=2)
    # strom
    tx = int(w * 0.68)
    d.rectangle([tx, int(h * 0.42), tx + 18, int(h * 0.66)], fill=(90, 60, 30))
    d.ellipse([tx - 50, int(h * 0.16), tx + 68, int(h * 0.48)], fill=(30, 110, 40))
    # auto jede zleva doprava podle času
    cx = int((time.time() * 60) % (w + 160)) - 120
    cy = int(h * 0.74)
    d.rectangle([cx, cy, cx + 110, cy + 30], fill=(200, 30, 30))
    d.rectangle([cx + 22, cy - 20, cx + 82, cy], fill=(200, 30, 30))
    d.rectangle([cx + 30, cy - 15, cx + 74, cy - 2], fill=(180, 220, 255))
    for wx in (cx + 20, cx + 80):
        d.ellipse([wx - 12, cy + 20, wx + 12, cy + 44], fill=(20, 20, 20))
    # časové razítko jako na Hikvision
    stamp = time.strftime("%d-%m-%Y %H:%M:%S")
    d.rectangle([8, 8, 8 + 8 * len(stamp) + 10, 30], fill=(0, 0, 0))
    d.text((14, 12), stamp, fill=(255, 255, 255))
    d.rectangle([w - 8 * len(name) - 20, h - 30, w - 8, h - 8], fill=(0, 0, 0))
    d.text((w - 8 * len(name) - 14, h - 26), name, fill=(255, 255, 255))
    out = BytesIO()
    img.save(out, "JPEG", quality=80)
    return out.getvalue()


class Hikvision:
    """IP kamera nebo NVR s ISAPI a digest přihlášením (admin / tajne)."""

    def __init__(self, nvr: bool, name: str, model: str, serial: str, mac: str, fw: str, build: str) -> None:
        self.nvr, self.name, self.model, self.serial, self.mac = nvr, name, model, serial, mac
        self.fw, self.build = fw, build
        self.realm = "IP Camera(" + serial[-5:] + ")" if not nvr else "DS-" + serial[-6:]
        self.nonces: set[str] = set()
        self.fails = 0
        self.ip = {"addressingType": "static", "ipAddress": "192.168.1.64", "subnetMask": "255.255.255.0",
                   "gw": "192.168.1.1", "dns": "8.8.8.8"}
        self.channels = ([{"id": str(i), "name": n, "ip": f"192.168.1.{100 + i}", "online": i != 3}
                          for i, n in enumerate(["Vchod", "Dvůr", "Garáž", "Zahrada"], 1)] if nvr
                         else [{"id": "1", "name": "Camera 01"}])
        self.upgrading = 0.0

    # ---- digest
    def check_auth(self, h: "Handler") -> bool:
        import hashlib

        a = h.headers.get("Authorization", "")
        if not a.startswith("Digest "):
            return False
        p = dict((k.strip(), v.strip().strip('"')) for k, v in
                 (x.split("=", 1) for x in a[7:].split(",") if "=" in x))
        if p.get("nonce") not in self.nonces or p.get("username") != "admin":
            return False
        md5 = lambda x: hashlib.md5(x.encode()).hexdigest()  # noqa: E731
        ha1 = md5(f"admin:{self.realm}:{PASSWORD}")
        ha2 = md5(f"{h.command}:{p.get('uri')}")
        return p.get("response") == md5(f"{ha1}:{p['nonce']}:{p.get('nc')}:{p.get('cnonce')}:{p.get('qop')}:{ha2}")

    def challenge(self, h: "Handler") -> None:
        nonce = secrets.token_hex(16)
        self.nonces.add(nonce)
        raw = hx("userCheck", "<statusValue>401</statusValue><statusString>Unauthorized</statusString>").encode()
        h.send_response(401)
        h.send_header("WWW-Authenticate", f'Digest qop="auth", realm="{self.realm}", nonce="{nonce}", stale="FALSE"')
        h.send_header("Content-Type", "application/xml")
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def xml(self, h: "Handler", body: str, code: int = 200) -> None:
        raw = body.encode()
        h.send_response(code)
        h.send_header("Content-Type", "application/xml")
        h.send_header("Content-Length", str(len(raw)))
        h.end_headers()
        h.wfile.write(raw)

    def ok(self, h: "Handler", code: int = 1) -> None:
        self.xml(h, hx("ResponseStatus", f"<requestURL>{h.path}</requestURL><statusCode>{code}</statusCode>"
                                         f"<statusString>{'OK' if code == 1 else 'Reboot Required'}</statusString>"
                                         "<subStatusCode>ok</subStatusCode>"))

    def info_xml(self) -> str:
        return hx("DeviceInfo", f"<deviceName>{self.name}</deviceName><deviceID>x</deviceID><model>{self.model}</model>"
                                f"<serialNumber>{self.serial}</serialNumber><macAddress>{self.mac}</macAddress>"
                                f"<firmwareVersion>{self.fw}</firmwareVersion><firmwareReleasedDate>{self.build}"
                                f"</firmwareReleasedDate><deviceType>{'NVR' if self.nvr else 'IPCamera'}</deviceType>")

    def tag(self, raw: bytes, name: str) -> str:
        import re

        m = re.search(rf"<(?:\w+:)?{name}>([^<]*)</", raw.decode())
        return m.group(1) if m else ""

    def handle(self, h: "Handler", path: str, body) -> None:  # noqa: ANN001
        if path in ("/", "/doc/page/login.asp"):
            raw = b'<html><script>window.location.href="/doc/page/login.asp?_" + Date.now()</script></html>'
            h.send_response(200)
            h.send_header("Content-Type", "text/html")
            h.send_header("Content-Length", str(len(raw)))
            h.end_headers()
            h.wfile.write(raw)
            return
        if not self.check_auth(h):
            return self.challenge(h)
        raw = h.raw_body
        if self.upgrading and time.time() - self.upgrading > 6:
            self.fw, self.build, self.upgrading = "V5.7.18", "build 241104", 0.0
        if path == "/ISAPI/System/deviceInfo":
            if h.command == "PUT":
                self.name = self.tag(raw, "deviceName") or self.name
                return self.ok(h)
            return self.xml(h, self.info_xml())
        if path == "/ISAPI/System/status":
            return self.xml(h, hx("DeviceStatus", f"<currentDeviceTime>x</currentDeviceTime><deviceUpTime>{uptime()}"
                                  "</deviceUpTime><CPUList><CPU><cpuDescription>x</cpuDescription><cpuUtilization>"
                                  f"{random.randint(5, 30)}</cpuUtilization></CPU></CPUList><MemoryList><Memory>"
                                  "<memoryDescription>x</memoryDescription><memoryUsage>180.5</memoryUsage>"
                                  "<memoryAvailable>330.2</memoryAvailable></Memory></MemoryList>"))
        if path == "/ISAPI/System/time":
            drift = 0 if self.nvr else 437  # kamera se rozchází o 7 min
            t = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + drift))
            off = time.strftime("%z", time.localtime())
            return self.xml(h, hx("Time", f"<timeMode>{'NTP' if self.nvr else 'manual'}</timeMode><localTime>{t}"
                                          f"{off[:3]}:{off[3:]}</localTime><timeZone>CST-1:00:00</timeZone>"))
        if path == "/ISAPI/ContentMgmt/Storage":
            hdd = ("<hdd><id>1</id><hddName>hdd1</hddName><hddPath></hddPath><hddType>SATA</hddType>"
                   "<status>ok</status><capacity>3815447</capacity><freeSpace>412000</freeSpace></hdd>"
                   "<hdd><id>2</id><hddName>hdd2</hddName><status>smartFailed</status><capacity>1907729</capacity>"
                   "<freeSpace>0</freeSpace></hdd>") if self.nvr else (
                   "<hdd><id>1</id><hddName>SD karta</hddName><status>ok</status><capacity>121856</capacity>"
                   "<freeSpace>2048</freeSpace></hdd>")
            return self.xml(h, hx("storage", f"<hddList>{hdd}</hddList>"))
        if path == "/ISAPI/ContentMgmt/InputProxy/channels" and self.nvr:
            items = "".join(f"<InputProxyChannel><id>{c['id']}</id><name>{c['name']}</name>"
                            f"<sourceInputPortDescriptor><proxyProtocol>HIKVISION</proxyProtocol><addressingFormatType>"
                            f"ipaddress</addressingFormatType><ipAddress>{c['ip']}</ipAddress><managePortNo>8000"
                            f"</managePortNo></sourceInputPortDescriptor></InputProxyChannel>" for c in self.channels)
            return self.xml(h, hx("InputProxyChannelList", items))
        if path == "/ISAPI/ContentMgmt/InputProxy/channels/status" and self.nvr:
            items = "".join(f"<InputProxyChannelStatus><id>{c['id']}</id><online>{str(c['online']).lower()}</online>"
                            "</InputProxyChannelStatus>" for c in self.channels)
            return self.xml(h, hx("InputProxyChannelStatusList", items))
        if path.startswith("/ISAPI/ContentMgmt/InputProxy/channels/") and self.nvr:
            c = next((c for c in self.channels if c["id"] == path.rsplit("/", 1)[1]), None)
            if c is None:
                return self.xml(h, hx("ResponseStatus", "<statusCode>4</statusCode><statusString>Invalid Operation"
                                                        "</statusString><subStatusCode>notSupport</subStatusCode>"), 404)
            if h.command == "PUT":
                c["name"] = self.tag(raw, "name") or c["name"]
                return self.ok(h)
            return self.xml(h, hx("InputProxyChannel", f"<id>{c['id']}</id><name>{c['name']}</name>"))
        if path == "/ISAPI/Streaming/channels" and not self.nvr:
            items = "".join(f"<StreamingChannel><id>{c['id']}0{s}</id><channelName>{c['name']}</channelName><Video>"
                            f"<videoCodecType>{'H.265' if s == 1 else 'H.264'}</videoCodecType><videoResolutionWidth>"
                            f"{2688 if s == 1 else 640}</videoResolutionWidth><videoResolutionHeight>"
                            f"{1520 if s == 1 else 360}</videoResolutionHeight><maxFrameRate>2000</maxFrameRate>"
                            "</Video></StreamingChannel>" for c in self.channels for s in (1, 2))
            return self.xml(h, hx("StreamingChannelList", items))
        if path.startswith("/ISAPI/System/Video/inputs/channels/") and not self.nvr:
            c = self.channels[0]
            if h.command == "PUT":
                c["name"] = self.tag(raw, "name") or c["name"]
                return self.ok(h)
            return self.xml(h, hx("VideoInputChannel", f"<id>1</id><inputPort>1</inputPort><name>{c['name']}</name>"))
        if path == "/ISAPI/System/Network/interfaces/1/ipAddress":
            if h.command == "PUT":
                for k in ("addressingType", "ipAddress", "subnetMask"):
                    self.ip[k] = self.tag(raw, k) or self.ip[k]
                return self.ok(h, 7)
            i = self.ip
            return self.xml(h, hx("IPAddress", f"<ipVersion>dual</ipVersion><addressingType>{i['addressingType']}"
                                               f"</addressingType><ipAddress>{i['ipAddress']}</ipAddress><subnetMask>"
                                               f"{i['subnetMask']}</subnetMask><DefaultGateway><ipAddress>{i['gw']}"
                                               f"</ipAddress></DefaultGateway><PrimaryDNS><ipAddress>{i['dns']}"
                                               "</ipAddress></PrimaryDNS>"))
        if path.startswith("/ISAPI/Streaming/channels/") and path.endswith("/picture"):
            ch = path.split("/")[4][:-2]  # 101 -> 1
            c = next((c for c in self.channels if c["id"] == ch), None)
            if c is None or c.get("online") is False:
                return self.xml(h, hx("ResponseStatus", "<statusCode>4</statusCode><statusString>Device Error"
                                                        "</statusString><subStatusCode>deviceOffline"
                                                        "</subStatusCode>"), 503)
            raw_img = fake_snapshot(c["name"], int(ch) + (1 if self.nvr else 0))
            h.send_response(200)
            h.send_header("Content-Type", "image/jpeg")
            h.send_header("Content-Length", str(len(raw_img)))
            h.end_headers()
            h.wfile.write(raw_img)
            return
        if path == "/ISAPI/System/reboot":
            return self.ok(h)
        if path == "/ISAPI/System/onlineUpgrade/version":
            new = "" if self.nvr or self.fw == "V5.7.18" else "V5.7.18 build 241104"
            return self.xml(h, hx("OnlineUpgradeVersion", f"<newVersion>{new}</newVersion>"))
        if path == "/ISAPI/System/onlineUpgrade/upgrade":
            self.upgrading = time.time()
            return self.ok(h)
        if path == "/ISAPI/System/onlineUpgrade/status":
            pct = min(100, int((time.time() - self.upgrading) * 16)) if self.upgrading else 0
            return self.xml(h, hx("OnlineUpgradeStatus", f"<status>{'upgrading' if self.upgrading else 'notUpgrade'}"
                                                         f"</status><percent>{pct}</percent>"))
        self.xml(h, hx("ResponseStatus", "<statusCode>4</statusCode><statusString>Invalid Operation</statusString>"
                                         "<subStatusCode>notSupport</subStatusCode>"), 403)


def sadp_responder(cams: dict) -> None:  # noqa: ANN001
    """Odpovídá na SADP dotazy (multicast 239.255.255.250:37020) za mock kamery."""
    import re
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", 37020))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton("239.255.255.250") + socket.inet_aton("0.0.0.0"))
    except OSError as e:
        print("  SADP mock nepoběží:", e)
        return
    while True:
        data, addr = sock.recvfrom(4096)
        if b"<Probe>" not in data:
            continue
        uid = re.search(rb"<Uuid>([^<]*)", data)
        for port, cam in cams.items():
            msg = (f'<?xml version="1.0" encoding="UTF-8"?><ProbeMatch><Uuid>{uid.group(1).decode() if uid else ""}'
                   f"</Uuid><Types>inquiry</Types><DeviceType>{'NVR' if cam.nvr else 'IPC'}</DeviceType>"
                   f"<DeviceDescription>{cam.model}</DeviceDescription><DeviceSN>{cam.serial}</DeviceSN>"
                   f"<CommandPort>8000</CommandPort><HttpPort>{port}</HttpPort><MAC>{cam.mac.replace(':', '-')}</MAC>"
                   f"<IPv4Address>127.0.0.1</IPv4Address><IPv4SubnetMask>255.0.0.0</IPv4SubnetMask>"
                   f"<SoftwareVersion>{cam.fw} {cam.build}</SoftwareVersion><Activated>true</Activated></ProbeMatch>")
            sock.sendto(msg.encode(), addr)


# ============================================================== HTTP
class Handler(BaseHTTPRequestHandler):
    device = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *a) -> None:
        pass

    def send(self, code: int, data, headers: dict | None = None) -> None:
        raw = json.dumps(data).encode() if data is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _go(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        self.raw_body = raw
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        self.device.handle(self, urlparse(self.path).path, body)

    do_GET = do_POST = do_PUT = _go


DEVICES = {
    8401: Wled("Pásek kuchyň", "a4cf12aabb01", "esp32", 120, 2, "0.14.4"),
    8402: Wled("Vánoční stromek", "84f3ebaabb02", "esp8266", 50, 1, "0.15.0"),
    8411: Esphome("Athom zásuvka", False, {
        "switch-relay": {"name": "Relay", "on": True},
        "sensor-power": {"name": "Power", "value": lambda: random.uniform(30, 60), "unit": "W"},
        "sensor-voltage": {"name": "Voltage", "value": 231.0, "unit": "V"},
        "text_sensor-esphome_version": {"name": "ESPHome Version", "value": "2024.11.1 Nov 20 2024"},
        "button-restart": {"name": "Restart"},
    }),
    8412: Esphome("Garážová vrata", True, {
        "cover-garage_door": {"name": "Garage Door", "pos": 0.0, "op": "IDLE"},
        "binary_sensor-door_closed": {"name": "Door Closed", "on": True},
        "sensor-temperature": {"name": "Temperature", "value": 8.5, "unit": "°C"},
        "light-garage_light": {"name": "Garage Light", "on": False},
    }),
    8421: Openwrt(),
    8431: Unifi(),
    8441: Hikvision(False, "Kamera vchod", "DS-2CD2347G2-LU", "DS-2CD2347G2-LU20230101AAWRJ12345678", "bc:ba:c2:11:22:33",
                    "V5.7.3", "build 220112"),
    8442: Hikvision(True, "NVR sklep", "DS-7608NXI-K2", "DS-7608NXI-K220221212CCRRK87654321", "bc:ba:c2:44:55:66",
                    "V4.74.105", "build 230915"),
}


def main() -> None:
    for port, dev in DEVICES.items():
        handler = type(f"H{port}", (Handler,), {"device": dev})
        srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"  127.0.0.1:{port}  {type(dev).__name__}")
    threading.Thread(target=sadp_responder, args=({p: d for p, d in DEVICES.items() if isinstance(d, Hikvision)},),
                     daemon=True).start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
