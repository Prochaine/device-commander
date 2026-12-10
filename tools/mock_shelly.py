#!/usr/bin/env python3
"""Falešná Shelly zařízení pro vývoj bez hardwaru.

Spuštění:  python tools/mock_shelly.py
Pak:       python -m lancommander --no-mdns --host 127.0.0.1:8101 --host 127.0.0.1:8102 ...

Porty:
  8101  Gen1 Shelly 1PM
  8102  Gen1 Shelly 2.5 (režim roleta)
  8103  Gen2 Plus 2PM (2 relé, dostupná aktualizace FW)
  8104  Gen3 Dimmer (světlo)
  8105  Gen1 Plug S s heslem       (admin / tajne)
  8106  Gen2 Plus 1 s heslem       (admin / tajne, digest SHA-256)
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

START = time.time()
PASSWORD = "tajne"


def uptime() -> int:
    return int(time.time() - START)


# ============================================================== Gen1
class Gen1:
    def __init__(self, type_: str, mac: str, relays: int = 1, mode: str = "relay", auth: bool = False,
                 name: str = "") -> None:
        self.type, self.mac, self.mode, self.auth = type_, mac, mode, auth
        self.name = name
        self.relays = [{"ison": False, "name": None} for _ in range(relays)]
        self.roller = {"state": "stop", "current_pos": 40, "name": None}
        self.has_update = type_ == "SHSW-PM"
        self.sta = {"enabled": True, "ssid": "Domov", "ipv4_method": "dhcp", "ip": None, "gw": None, "mask": None,
                    "dns": None}

    @property
    def hostname(self) -> str:
        return f"shelly{self.type.split('-')[-1].lower()}-{self.mac[-6:]}"

    def info(self) -> dict:
        return {"type": self.type, "mac": self.mac, "auth": self.auth, "fw": "20230913-112003/v1.14.0-gcb84623",
                "longid": 1, "num_outputs": len(self.relays), "num_meters": len(self.relays)}

    def status(self) -> dict:
        st = {
            "wifi_sta": {"connected": True, "ssid": "Domov", "ip": "192.168.1.%d" % (int(self.mac[-2:], 16)),
                         "rssi": random.randint(-75, -45)},
            "uptime": uptime(),
            "temperature": round(40 + random.random() * 5, 1),
            "update": {"status": "pending" if self.has_update else "idle", "has_update": self.has_update,
                       "new_version": "20240101-000000/v1.14.1" if self.has_update else "",
                       "old_version": "20230913-112003/v1.14.0-gcb84623"},
            "inputs": [{"input": 0, "event": "", "event_cnt": 0} for _ in self.relays],
        }
        if self.mode == "roller":
            r = self.roller
            st["rollers"] = [{"state": r["state"], "power": 120.0 if r["state"] != "stop" else 0.0,
                              "is_valid": True, "current_pos": r["current_pos"], "positioning": True,
                              "last_direction": "open"}]
            st["meters"] = [{"power": 0.0, "total": 1000}, {"power": 0.0, "total": 900}]
            st["relays"] = [{"ison": False}, {"ison": False}]
        else:
            st["relays"] = [{"ison": r["ison"], "has_timer": False, "overpower": False} for r in self.relays]
            st["meters"] = [{"power": round(random.uniform(20, 60), 1) if r["ison"] else 0.0, "total": 123456}
                            for r in self.relays]
        return st

    def settings(self) -> dict:
        return {"name": self.name or None, "mode": self.mode,
                "device": {"type": self.type, "mac": self.mac, "hostname": self.hostname},
                "relays": [{"name": r["name"]} for r in self.relays],
                "wifi_sta": self.sta,
                "rollers": [{"name": self.roller["name"]}]}

    def handle(self, h: "Handler", path: str, q: dict) -> None:
        if path != "/shelly" and self.auth and not h.check_basic():
            return h.send(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Basic realm="shelly"'})
        if path == "/shelly":
            return h.send(200, self.info())
        if path == "/status":
            return h.send(200, self.status())
        if path == "/settings":
            if "name" in q:
                self.name = q["name"]
            return h.send(200, self.settings())
        if path == "/settings/sta":
            if "ipv4_method" in q:
                self.sta["ipv4_method"] = q["ipv4_method"]
                static = q["ipv4_method"] == "static"
                for k_q, k_s in (("ip", "ip"), ("gw", "gw"), ("netmask", "mask"), ("dns", "dns")):
                    self.sta[k_s] = q.get(k_q) if static else None
            return h.send(200, self.sta)
        m = re.fullmatch(r"/settings/(relay|roller)/(\d+)", path)
        if m:
            target = self.relays[int(m[2])] if m[1] == "relay" else self.roller
            if "name" in q:
                target["name"] = q["name"]
            return h.send(200, {"name": target["name"]})
        m = re.fullmatch(r"/relay/(\d+)", path)
        if m and int(m[1]) < len(self.relays):
            r = self.relays[int(m[1])]
            turn = q.get("turn")
            r["ison"] = (not r["ison"]) if turn == "toggle" else (turn == "on") if turn else r["ison"]
            return h.send(200, {"ison": r["ison"]})
        m = re.fullmatch(r"/roller/(\d+)", path)
        if m and self.mode == "roller":
            go = q.get("go")
            if go in ("open", "close"):
                self.roller["current_pos"] = 100 if go == "open" else 0
                self.roller["state"] = go
            elif go == "stop":
                self.roller["state"] = "stop"
            return h.send(200, self.status()["rollers"][0])
        if path in ("/reboot", "/ota", "/ota/check"):
            if path == "/ota" and q.get("update"):
                self.has_update = False
            return h.send(200, {"ok": True})
        h.send(404, {"error": "not found"})


# ============================================================== Gen2+
class Gen2:
    def __init__(self, gen: int, model: str, app: str, mac: str, switches: int = 0, lights: int = 0,
                 auth: bool = False, update: bool = False, name: str = "") -> None:
        self.gen, self.model, self.app, self.mac, self.auth = gen, model, app, mac, auth
        self.update = update
        self.ver = "1.3.3"
        self.name = name
        self.switches = [{"output": False, "name": None, "auto_off": None, "timer": None} for _ in range(switches)]
        if app == "Plus2PM":
            self.switches[1]["auto_off"] = 5.0
        self.lights = [{"output": False, "brightness": 60, "name": None} for _ in range(lights)]
        self.nonce = secrets.token_hex(8)
        self.sta = {"ssid": "Domov", "is_open": False, "enable": True, "ipv4mode": "dhcp", "ip": None,
                    "netmask": None, "gw": None, "nameserver": None}

    @property
    def id(self) -> str:
        return f"shelly{self.app.lower()}-{self.mac.lower()}"

    def info(self) -> dict:
        return {"name": self.name or None, "id": self.id, "mac": self.mac, "slot": 0, "model": self.model,
                "gen": self.gen, "fw_id": f"x/{self.ver}", "ver": self.ver, "app": self.app,
                "auth_en": self.auth, "auth_domain": self.id if self.auth else None}

    def status(self) -> dict:
        st: dict = {
            "sys": {"mac": self.mac, "uptime": uptime(), "restart_required": False, "unixtime": int(time.time()),
                    "available_updates": {"stable": {"version": "1.4.4"}} if self.update else {}},
            "wifi": {"sta_ip": "192.168.1.%d" % int(self.mac[-2:], 16), "status": "got ip", "ssid": "Domov",
                     "rssi": random.randint(-75, -45)},
        }
        for i, s in enumerate(self.switches):
            st[f"switch:{i}"] = {"id": i, "source": "init", "output": s["output"],
                                 "apower": round(random.uniform(5, 300), 1) if s["output"] else 0.0,
                                 "voltage": 231.2, "current": 0.0, "aenergy": {"total": 54321.5 * (i + 1)},
                                 "temperature": {"tC": round(45 + random.random() * 3, 1)}}
            if s["timer"] and s["timer"][0] + s["timer"][1] > time.time():
                st[f"switch:{i}"].update(timer_started_at=s["timer"][0], timer_duration=s["timer"][1])
            st[f"input:{i}"] = {"id": i, "state": False}
        for i, l in enumerate(self.lights):
            st[f"light:{i}"] = {"id": i, "source": "init", "output": l["output"], "brightness": l["brightness"],
                                "apower": round(l["brightness"] * 0.4, 1) if l["output"] else 0.0,
                                "aenergy": {"total": 777.0}, "temperature": {"tC": 38.0}}
        return st

    def config(self) -> dict:
        cfg: dict = {"sys": {"device": {"name": self.name or None, "mac": self.mac, "fw_id": "x"}},
                     "wifi": {"sta": dict(self.sta)}}
        cfg["sys"]["device"]["fw_id"] = f"20240625-122245/{self.ver}-gbdfd9b3"
        for i, s in enumerate(self.switches):
            cfg[f"switch:{i}"] = {"id": i, "name": s["name"], "initial_state": "restore_last",
                                  "auto_off": bool(s["auto_off"]), "auto_off_delay": s["auto_off"] or 60.0,
                                  "auto_on": False, "auto_on_delay": 60.0}
        for i, l in enumerate(self.lights):
            cfg[f"light:{i}"] = {"id": i, "name": l["name"]}
        return cfg

    def rpc(self, method: str, p: dict):
        if method in ("Shelly.GetDeviceInfo",):
            return self.info()
        if method == "Shelly.GetStatus":
            return self.status()
        if method == "Shelly.GetConfig":
            return self.config()
        if method in ("Shelly.Reboot", "Shelly.CheckForUpdate"):
            return None
        if method == "Shelly.Update":
            def done() -> None:
                self.ver, self.update = "1.4.4", False
            threading.Timer(4, done).start()
            return None
        if method == "WiFi.SetConfig":
            sta = p.get("config", {}).get("sta", {})
            self.sta.update(sta)
            if sta.get("ipv4mode") == "dhcp":
                self.sta.update(ip=None, netmask=None, gw=None, nameserver=None)
            return {"restart_required": False}
        if method == "Sys.SetConfig":
            self.name = p.get("config", {}).get("device", {}).get("name", self.name)
            return {"restart_required": False}
        ns, _, op = method.partition(".")
        coll = {"Switch": self.switches, "Light": self.lights}.get(ns)
        if coll is not None:
            i = p.get("id", 0)
            if i >= len(coll):
                raise KeyError(f"No such component: {ns.lower()}:{i}")
            c = coll[i]

            def arm() -> None:
                if c.get("auto_off") and c["output"]:
                    c["timer"] = (time.time(), c["auto_off"])
                    def off() -> None:
                        c["output"], c["timer"] = False, None
                    threading.Timer(c["auto_off"], off).start()
            if op == "Toggle":
                was = c["output"]
                c["output"] = not was
                arm()
                return {"was_on": was}
            if op == "Set":
                was = c["output"]
                if "on" in p:
                    c["output"] = bool(p["on"])
                if "brightness" in p:
                    c["brightness"] = int(p["brightness"])
                arm()
                return {"was_on": was}
            if op == "SetConfig":
                c["name"] = p.get("config", {}).get("name", c["name"])
                return {"restart_required": False}
            if op == "GetStatus":
                return self.status()[f"{ns.lower()}:{i}"]
        raise LookupError(f"No handler for {method}")

    def check_digest(self, h: "Handler") -> bool:
        a = h.headers.get("Authorization", "")
        if not a.startswith("Digest "):
            return False
        f = dict(re.findall(r'(\w+)="?([^",]+)"?', a[7:]))
        sha = lambda s: hashlib.sha256(s.encode()).hexdigest()  # noqa: E731
        ha1 = sha(f"admin:{self.id}:{PASSWORD}")
        ha2 = sha(f"{h.command}:{f.get('uri')}")
        expected = sha(f"{ha1}:{f.get('nonce')}:{f.get('nc')}:{f.get('cnonce')}:{f.get('qop')}:{ha2}")
        return f.get("nonce") == self.nonce and f.get("response") == expected

    def handle(self, h: "Handler", path: str, q: dict) -> None:
        if path == "/shelly":
            return h.send(200, self.info())
        if self.auth and not self.check_digest(h):
            hdr = f'Digest qop="auth", realm="{self.id}", nonce="{self.nonce}", algorithm=SHA-256'
            return h.send(401, None, {"WWW-Authenticate": hdr})
        req_id = 1
        if path == "/rpc" and h.command == "POST":
            body = json.loads(h.body or b"{}")
            method, params, req_id = body.get("method", ""), body.get("params") or {}, body.get("id", 1)
        elif path.startswith("/rpc/"):
            method = path[5:]
            params = {k: json.loads(v) if v[:1] in "{[0123456789tf" else v for k, v in q.items()}
        else:
            return h.send(404, {"error": "not found"})
        try:
            result = self.rpc(method, params)
        except KeyError as e:
            return h.send(200, {"id": req_id, "src": self.id, "error": {"code": -105, "message": str(e)}})
        except LookupError as e:
            return h.send(404, {"id": req_id, "src": self.id, "error": {"code": 404, "message": str(e)}})
        if path == "/rpc":
            return h.send(200, {"id": req_id, "src": self.id, "result": result})
        h.send(200, result)


# ============================================================== HTTP
class Handler(BaseHTTPRequestHandler):
    device = None  # nastaví se v podtřídě
    body = b""

    def log_message(self, *a) -> None:  # ticho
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

    def check_basic(self) -> bool:
        import base64
        a = self.headers.get("Authorization", "")
        return a == "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()

    def _dispatch(self) -> None:
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.device.handle(self, u.path, q)

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        self.body = self.rfile.read(n) if n else b""
        self._dispatch()


DEVICES = {
    8101: Gen1("SHSW-PM", "A4CF12F45601", name="Lampa obývák"),
    8102: Gen1("SHSW-25", "A4CF12F45602", relays=2, mode="roller", name="Žaluzie ložnice"),
    8103: Gen2(2, "SNSW-102P16EU", "Plus2PM", "B0B21C1A2B03", switches=2, update=True, name="Kuchyň"),
    8104: Gen2(3, "S3DM-0010WW", "DimmerG3", "34B7DA112204", lights=1, name="Stmívač chodba"),
    8105: Gen1("SHPLG-S", "C45BBE7A0105", auth=True, name="Zásuvka pračka"),
    8106: Gen2(2, "SNSW-001X16EU", "Plus1", "A8032AB10106", switches=1, auth=True),
}


def main() -> None:
    servers = []
    for port, dev in DEVICES.items():
        handler = type(f"H{port}", (Handler,), {"device": dev})
        srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        print(f"  127.0.0.1:{port}  {type(dev).__name__}  {getattr(dev, 'type', None) or dev.app}"
              f"{'  (heslo: ' + PASSWORD + ')' if dev.auth else ''}")
    hosts = " ".join(f"--host 127.0.0.1:{p}" for p in DEVICES)
    print(f"\nSpusť:  python -m lancommander --no-mdns --config /tmp/lc-mock.json {hosts}\n")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
