#!/usr/bin/env python3
"""Falešná Tasmota zařízení pro vývoj bez hardwaru (HTTP API /cm?cmnd=…).

Spuštění:  python tools/mock_tasmota.py
Pak:       python -m lancommander --no-mdns --no-mndp --host 127.0.0.1:8301 --host 127.0.0.1:8302 --host 127.0.0.1:8303

Porty:
  8301  Sonoff Basic (ESP8266), 1 relé, starší FW 13.4.0
  8302  ESP32 4CH s elektroměrem a čidly DS18B20 + AM2301, heslo  admin / tajne
  8303  ESP8266 se stmívačem (Dimmer)
  8304  ESP32 roleta (Shutter1)
"""

from __future__ import annotations

import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

START = time.time()
PASSWORD = "tajne"


def uptime_str(s: int) -> str:
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{d}T{h:02d}:{m:02d}:{s:02d}"


class Tasmota:
    def __init__(self, name: str, mac: str, hw: str, relays: int = 1, version: str = "14.3.0",
                 password: str = "", energy: bool = False, sensors: bool = False, dimmer: bool = False,
                 shutter: bool = False) -> None:
        self.name, self.mac, self.hw, self.version, self.password = name, mac, hw, version, password
        self.power = [False] * relays
        self.friendly = [f"{name} {i + 1}" if relays > 1 else name for i in range(relays)]
        self.energy, self.sensors = energy, sensors
        self.dimmer = 60 if dimmer else None
        self.shutter = {"Position": 30, "Direction": 0, "Target": 30} if shutter else None
        self.ip = ["0.0.0.0", "192.168.1.1", "255.255.255.0", "192.168.1.1", "0.0.0.0"]
        self.down_until = 0.0
        self.total = 12.345

    @property
    def topic(self) -> str:
        return "tasmota_" + self.mac.replace(":", "")[-6:]

    def _tick_shutter(self) -> None:
        s = self.shutter
        if s and s["Direction"]:
            s["Position"] = max(0, min(100, s["Position"] + 10 * s["Direction"]))
            if s["Position"] == s["Target"] or s["Position"] in (0, 100):
                s["Direction"] = 0

    def status0(self) -> dict:
        up = int(time.time() - START) + 7200
        sts: dict = {"Time": time.strftime("%Y-%m-%dT%H:%M:%S"), "Uptime": uptime_str(up), "UptimeSec": up,
                     "Heap": 25, "LoadAvg": 19,
                     "Wifi": {"AP": 1, "SSId": "Domov", "Channel": 6, "RSSI": 78, "Signal": -61, "LinkCount": 1}}
        if len(self.power) == 1:
            sts["POWER"] = "ON" if self.power[0] else "OFF"
        else:
            for i, p in enumerate(self.power, 1):
                sts[f"POWER{i}"] = "ON" if p else "OFF"
        if self.dimmer is not None:
            sts["Dimmer"] = self.dimmer
        sns: dict = {"Time": sts["Time"]}
        if self.energy:
            on = sum(self.power)
            pw = round(on * random.uniform(40, 60), 0)
            self.total += pw / 3600 / 1000
            sns["ENERGY"] = {"Total": round(self.total, 3), "Today": 0.42, "Power": pw, "Voltage": 231,
                             "Current": round(pw / 231, 3)}
        if self.sensors:
            sns["DS18B20"] = {"Id": "01144A1B2C3D", "Temperature": round(random.uniform(21, 23), 1)}
            sns["AM2301"] = {"Temperature": 24.1, "Humidity": 48.0, "DewPoint": 12.4}
            sns["TempUnit"] = "C"
        if self.shutter:
            self._tick_shutter()
            sns["Shutter1"] = dict(self.shutter, Tilt=0)
        return {
            "Status": {"Module": 0, "DeviceName": self.name, "FriendlyName": self.friendly, "Topic": self.topic,
                       "Power": "".join("1" if p else "0" for p in self.power)},
            "StatusPRM": {"Uptime": sts["Uptime"], "BootCount": 7, "RestartReason": "Software/System restart"},
            "StatusFWR": {"Version": f"{self.version}(release-tasmota)", "BuildDateTime": "2024-11-12T10:00:00",
                          "Hardware": self.hw, "CpuFrequency": 80 if "8266" in self.hw else 160},
            "StatusNET": {"Hostname": f"tasmota-{self.mac.replace(':', '')[-6:]}-1234", "IPAddress": "127.0.0.1",
                          "Gateway": self.ip[1], "Subnetmask": self.ip[2], "DNSServer1": self.ip[3],
                          "DNSServer2": "0.0.0.0", "Mac": self.mac, "Webserver": 2, "HTTP_API": 1},
            "StatusMQT": {"MqttHost": "", "MqttPort": 1883},
            "StatusSNS": sns,
            "StatusSTS": sts,
        }

    def run(self, cmnd: str) -> dict:
        cmd, _, arg = cmnd.strip().partition(" ")
        c = cmd.lower()
        arg = arg.strip()
        if c == "backlog":
            res: dict = {}
            for part in arg.split(";"):
                if part.strip():
                    res.update(self.run(part))
            return res
        if c == "status":
            if arg == "0":
                return self.status0()
            return {"Status": self.status0()["Status"]}
        if c.startswith("power"):
            n = int(c[5:] or 1)
            if n > len(self.power):
                return {"Command": "Unknown"}
            if arg.upper() in ("ON", "1"):
                self.power[n - 1] = True
            elif arg.upper() in ("OFF", "0"):
                self.power[n - 1] = False
            elif arg.upper() in ("TOGGLE", "2"):
                self.power[n - 1] = not self.power[n - 1]
            key = "POWER" if len(self.power) == 1 else f"POWER{n}"
            return {key: "ON" if self.power[n - 1] else "OFF"}
        if c == "devicename":
            if arg:
                self.name = "Tasmota" if arg == "1" else arg
            return {"DeviceName": self.name}
        if c.startswith("friendlyname"):
            n = int(c[12:] or 1)
            if arg and n <= len(self.friendly):
                self.friendly[n - 1] = f"Tasmota{n if n > 1 else ''}" if arg == "1" else arg
            return {f"FriendlyName{n}": self.friendly[n - 1] if n <= len(self.friendly) else ""}
        if c == "ipaddress":
            return {f"IPAddress{i}": (f"{v} (127.0.0.1)" if i == 1 and v == "0.0.0.0" else v)
                    for i, v in enumerate(self.ip, 1)}
        if c.startswith("ipaddress") and c[9:].isdigit():
            n = int(c[9:])
            if arg:
                self.ip[n - 1] = arg
                self.down_until = time.time() + 3  # Tasmota se po změně IP restartuje
            return {f"IPAddress{n}": self.ip[n - 1]}
        if c == "restart":
            self.down_until = time.time() + 3
            return {"Restart": "Restarting"}
        if c == "upgrade":
            def done() -> None:
                self.version = "14.3.0"
            self.down_until = time.time() + 6
            threading.Timer(5, done).start()
            return {"Upgrade": "Version 14.3.0 from http://ota.tasmota.com/tasmota/release/tasmota.bin.gz"}
        if c == "dimmer" and self.dimmer is not None:
            if arg.isdigit():
                self.dimmer = int(arg)
            return {"Dimmer": self.dimmer}
        if c.startswith("shutter") and self.shutter:
            op = c[7:].rstrip("0123456789")
            if op == "open":
                self.shutter.update(Direction=1, Target=100)
            elif op == "close":
                self.shutter.update(Direction=-1, Target=0)
            elif op == "stop":
                self.shutter.update(Direction=0, Target=self.shutter["Position"])
            else:
                return {"Command": "Unknown"}
            return {f"Shutter{op.capitalize()}1": "Done"}
        return {"Command": "Unknown"}


class Handler(BaseHTTPRequestHandler):
    device: Tasmota = None  # type: ignore[assignment]  # nastaví se v podtřídě

    def log_message(self, *a) -> None:  # ticho
        pass

    def send(self, code: int, data: dict) -> None:
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        dev = self.device
        if time.time() < dev.down_until:
            self.close_connection = True
            return  # "restartuje se" - spojení bez odpovědi
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path != "/cm":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if dev.password and (q.get("user") != "admin" or q.get("password") != dev.password):
            return self.send(401, {"WARNING": "Need user=<username>&password=<password>"})
        self.send(200, dev.run(q.get("cmnd", "")))


DEVICES = {
    8301: Tasmota("Sonoff Garáž", "84:F3:EB:11:22:01", "ESP8266EX", version="13.4.0"),
    8302: Tasmota("Rozvaděč", "A4:CF:12:33:44:02", "ESP32-D0WD-V3", relays=4, password=PASSWORD, energy=True,
                  sensors=True),
    8303: Tasmota("Světlo terasa", "84:F3:EB:55:66:03", "ESP8266EX", dimmer=True),
    8304: Tasmota("Roleta pracovna", "A4:CF:12:77:88:04", "ESP32-C3", relays=2, shutter=True),
}


def main() -> None:
    for port, dev in DEVICES.items():
        handler = type(f"H{port}", (Handler,), {"device": dev})
        srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"  127.0.0.1:{port}  {dev.name} ({dev.hw}, {dev.version})"
              + (f"  heslo: {dev.password}" if dev.password else ""))
    hosts = " ".join(f"--host 127.0.0.1:{p}" for p in DEVICES)
    print(f"\nSpusť:  python -m lancommander --no-mdns --no-mndp --config /tmp/lc-mock.json {hosts}\n")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
