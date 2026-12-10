"""SNMP v2c: obecná zařízení (switche, UPS, tiskárny, NAS…). Heslo = community (výchozí "public").

Čte systémové údaje, rozhraní (IF-MIB), zátěž CPU (HOST-RESOURCES), UPS (UPS-MIB i APC) a náplně tiskáren
(Printer-MIB). Se zapisovací community lze rozhraní zapnout/vypnout a změnit sysName.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

from rich.text import Text

from ..fmt import LBL, link_state, rate_text, rates
from .base import Credentials, Device, DeviceError, Driver, MenuItem, split_host


class SnmpError(DeviceError):
    pass


# ====================================================================== BER / SNMP v2c
INT, OCTETS, NULL, OID, SEQ = 0x02, 0x04, 0x05, 0x06, 0x30
IPADDR, COUNTER32, GAUGE32, TIMETICKS, OPAQUE, COUNTER64 = 0x40, 0x41, 0x42, 0x43, 0x44, 0x46
NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB = 0x80, 0x81, 0x82
GET, GETNEXT, RESPONSE, SET, GETBULK = 0xA0, 0xA1, 0xA2, 0xA3, 0xA5
ERRORS = {1: "tooBig", 2: "noSuchName", 3: "badValue", 4: "readOnly", 5: "genErr", 6: "noAccess", 7: "wrongType",
          10: "wrongValue", 16: "authorizationError", 17: "notWritable"}


class EndOfMib:
    """Hodnota 'není' (noSuchObject / noSuchInstance / endOfMibView)."""


END = EndOfMib()


def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag: int, val: bytes) -> bytes:
    return bytes([tag]) + _len(len(val)) + val


def enc_int(n: int, tag: int = INT) -> bytes:
    return tlv(tag, n.to_bytes(max(1, (n.bit_length() + 8) // 8), "big", signed=True))


def enc_oid(oid: str) -> bytes:
    parts = [int(x) for x in oid.strip(".").split(".")]
    out = bytearray([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.append(0x80 | (p & 0x7F))
            p >>= 7
        out += bytes(reversed(chunk))
    return tlv(OID, bytes(out))


def enc_value(v: Any) -> bytes:
    if v is None:
        return tlv(NULL, b"")
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int):
        return enc_int(v)
    return tlv(OCTETS, str(v).encode())


def decode(data: bytes, pos: int = 0) -> tuple[int, bytes, int]:
    """-> (tag, hodnota, pozice za TLV)"""
    tag = data[pos]
    n = data[pos + 1]
    pos += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(data[pos:pos + k], "big")
        pos += k
    return tag, data[pos:pos + n], pos + n


def dec_oid(b: bytes) -> str:
    parts = [b[0] // 40, b[0] % 40]
    n = 0
    for x in b[1:]:
        n = (n << 7) | (x & 0x7F)
        if not x & 0x80:
            parts.append(n)
            n = 0
    return ".".join(map(str, parts))


def dec_value(tag: int, b: bytes) -> Any:
    if tag == INT:
        return int.from_bytes(b, "big", signed=True) if b else 0
    if tag in (COUNTER32, GAUGE32, TIMETICKS, COUNTER64):
        return int.from_bytes(b, "big") if b else 0
    if tag == OCTETS:
        return b
    if tag == OID:
        return dec_oid(b)
    if tag == IPADDR:
        return ".".join(map(str, b))
    if tag in (NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB):
        return END
    if tag == NULL:
        return None
    return b


def encode_request(community: str, pdu: int, req_id: int, varbinds: list[tuple[str, Any]],
                   non_rep: int = 0, max_rep: int = 0) -> bytes:
    vb = b"".join(tlv(SEQ, enc_oid(o) + enc_value(v)) for o, v in varbinds)
    body = enc_int(req_id) + enc_int(non_rep) + enc_int(max_rep) + tlv(SEQ, vb)
    return tlv(SEQ, enc_int(1) + tlv(OCTETS, community.encode()) + tlv(pdu, body))


def decode_response(data: bytes) -> tuple[int, int, int, list[tuple[str, Any]]]:
    """-> (request-id, error-status, error-index, [(oid, hodnota)])"""
    _, msg, _ = decode(data)
    _, _, p = decode(msg)  # verze
    _, _, p = decode(msg, p)  # community
    tag, pdu, _ = decode(msg, p)
    if tag != RESPONSE:
        raise SnmpError("neočekávaná odpověď")
    vals = []
    p = 0
    for _ in range(3):
        _, v, p = decode(pdu, p)
        vals.append(int.from_bytes(v, "big", signed=True) if v else 0)
    _, vbl, _ = decode(pdu, p)
    out = []
    p = 0
    while p < len(vbl):
        _, vb, p = decode(vbl, p)
        _, o, q = decode(vb)
        tag, v, _ = decode(vb, q)
        out.append((dec_oid(o), dec_value(tag, v)))
    return vals[0], vals[1], vals[2], out


class _Proto(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.waiting: dict[int, asyncio.Future] = {}

    def datagram_received(self, data: bytes, addr: tuple) -> None:  # noqa: ANN001
        try:
            rid, *rest = decode_response(data)
        except Exception:  # noqa: BLE001 - poškozený paket ignorujeme
            return
        fut = self.waiting.pop(rid, None)
        if fut and not fut.done():
            fut.set_result((rid, *rest))


async def snmp_request(host: str, community: str, pdu: int, varbinds: list[tuple[str, Any]],
                       timeout: float = 2.0, retries: int = 1, non_rep: int = 0, max_rep: int = 0
                       ) -> list[tuple[str, Any]]:
    _, addr, port = split_host(host)
    loop = asyncio.get_running_loop()
    try:
        transport, proto = await loop.create_datagram_endpoint(_Proto, remote_addr=(addr, port or 161))
    except OSError as e:
        raise SnmpError(e.strerror or str(e)) from None
    try:
        for _ in range(retries + 1):
            rid = random.randint(1, 2**31 - 1)
            fut = loop.create_future()
            proto.waiting[rid] = fut
            transport.sendto(encode_request(community, pdu, rid, varbinds, non_rep, max_rep))
            try:
                _, err, idx, vbs = await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                proto.waiting.pop(rid, None)
                continue
            if err:
                raise SnmpError(f"SNMP {ERRORS.get(err, err)}" + (f" ({varbinds[idx - 1][0]})" if 0 < idx <= len(
                    varbinds) else ""))
            return vbs
        raise SnmpError("neodpovídá (časový limit; špatná community?)")
    finally:
        transport.close()


async def snmp_walk(host: str, community: str, base: str, timeout: float = 2.0, limit: int = 2000
                    ) -> dict[str, Any]:
    """GETBULK walk podstromu -> {přípona OID za base: hodnota}."""
    out: dict[str, Any] = {}
    cur = base
    prefix = base + "."
    while len(out) < limit:
        vbs = await snmp_request(host, community, GETBULK, [(cur, None)], timeout, max_rep=25)
        if not vbs:
            break
        for oid, val in vbs:
            if not oid.startswith(prefix) or val is END:
                return out
            out[oid[len(prefix):]] = val
            cur = oid
    return out


def _s(v: Any) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace").strip("\x00").strip()
    return "" if v is None or v is END else str(v)


# ====================================================================== OID
SYS = "1.3.6.1.2.1.1"
SYS_DESCR, SYS_OBJID, SYS_UPTIME, SYS_CONTACT, SYS_NAME, SYS_LOCATION = (f"{SYS}.{i}.0" for i in (1, 2, 3, 4, 5, 6))
IF = "1.3.6.1.2.1.2.2.1"
IFX = "1.3.6.1.2.1.31.1.1.1"
IF_COLS = {"descr": f"{IF}.2", "type": f"{IF}.3", "admin": f"{IF}.7", "oper": f"{IF}.8", "in": f"{IF}.10",
           "out": f"{IF}.16", "name": f"{IFX}.1", "hcin": f"{IFX}.6", "hcout": f"{IFX}.10", "speed": f"{IFX}.15",
           "alias": f"{IFX}.18"}
HR_CPU = "1.3.6.1.2.1.25.3.3.1.2"
UPS = {"manuf": "1.3.6.1.2.1.33.1.1.1.0", "model": "1.3.6.1.2.1.33.1.1.2.0", "bat": "1.3.6.1.2.1.33.1.2.1.0",
       "minutes": "1.3.6.1.2.1.33.1.2.3.0", "charge": "1.3.6.1.2.1.33.1.2.4.0", "source": "1.3.6.1.2.1.33.1.4.1.0",
       "load": "1.3.6.1.2.1.33.1.4.4.1.5.1"}
APC = {"model": "1.3.6.1.4.1.318.1.1.1.1.1.1.0", "charge": "1.3.6.1.4.1.318.1.1.1.2.2.1.0",
       "runtime": "1.3.6.1.4.1.318.1.1.1.2.2.3.0", "load": "1.3.6.1.4.1.318.1.1.1.4.2.3.0",
       "status": "1.3.6.1.4.1.318.1.1.1.4.1.1.0"}
PRT_SUPPLY = "1.3.6.1.2.1.43.11.1.1"  # .6 popis, .8 kapacita, .9 stav
IF_SKIP_TYPES = {24}  # softwareLoopback
UPS_BAT = {1: "neznámý", 2: "normální", 3: "slabá", 4: "vybitá"}
UPS_SRC = {1: "jiné", 2: "vypnuto", 3: "síť", 4: "bypass", 5: "BATERIE", 6: "booster", 7: "reducer"}
APC_STATUS = {2: "síť", 3: "BATERIE", 4: "smart boost", 5: "spánek", 7: "vypnuto", 8: "restart", 9: "bypass",
              12: "smart trim"}


@dataclass
class Extra:
    """Řádek detailu, který není rozhraní (UPS, náplň tiskárny)."""
    key: str
    name: str
    type: str
    state: Text
    info: str = ""


@dataclass
class SnmpDevice(Device):
    kind: ClassVar[str] = "snmp"
    name: str = ""
    descr: str = ""
    object_id: str = ""
    location: str = ""
    contact: str = ""
    uptime: Optional[int] = None  # s
    cpu: Optional[int] = None
    ups_charge: Optional[int] = None
    ups_on_battery: bool = False
    interfaces: list = field(default_factory=list)  # list[Interface]
    extras: list[Extra] = field(default_factory=list)
    counters: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.name or self.host

    @property
    def model_name(self) -> str:
        d = self.descr.split("\n")[0]
        return d[:40] + ("…" if len(d) > 40 else "")


class SnmpDriver(Driver):
    kind = "snmp"
    label = "SNMP"
    device_cls = SnmpDevice
    detail_title = "Rozhraní a stav"
    columns = [("Položka", "name"), ("Typ", "type"), ("Stav", "state"), ("RX", "rx"), ("TX", "tx"),
               ("Info", "info")]
    refresh_interval = 15.0
    can_update = False
    cmd_help = "get 1.3.6.1.2.1.1.1.0, walk 1.3.6.1.2.1.2.2.1.2, set 1.3.6.1.2.1.1.5.0 nove-jmeno"
    help = """\
[b #ffff55]SNMP[/] v2c (switche, UPS, tiskárny…; heslo = community, výchozí [i]public[/])
  zobrazí rozhraní s provozem, zátěž CPU, stav UPS (UPS-MIB, APC) a náplně tiskáren
  [b]+[/] / [b]-[/], [b]F2[/]        rozhraní up/down a sysName - jen se zapisovací community
  [b]:[/]              [i]get OID[/], [i]walk OID[/], [i]set OID hodnota[/] (číslo = INTEGER, jinak text)
"""

    def credentials(self, dev: Device) -> Credentials:
        c = super().credentials(dev)
        return Credentials(user=c.user, password=c.password or "public")

    def community(self, dev: Device) -> str:
        return self.credentials(dev).password

    async def _get(self, dev: Device, oids: list[str], timeout: float = 2.0) -> dict[str, Any]:
        vbs = await snmp_request(dev.host, self.community(dev), GET, [(o, None) for o in oids], timeout)
        return {o: v for o, v in vbs if v is not END}

    async def probe(self, host: str, timeout: Optional[float] = None) -> SnmpDevice:
        dev = SnmpDevice(host=host)
        vbs = await snmp_request(host, self.community(dev), GET, [(SYS_DESCR, None), (SYS_NAME, None)],
                                 timeout or 1.5, retries=0)
        vals = {o: v for o, v in vbs if v is not END}
        if SYS_DESCR not in vals:
            raise SnmpError("bez sysDescr")
        dev.descr, dev.name = _s(vals.get(SYS_DESCR)), _s(vals.get(SYS_NAME))
        dev.online = True
        return dev

    async def refresh(self, dev: SnmpDevice) -> None:
        comm = self.community(dev)
        try:
            sysv = await self._get(dev, [SYS_DESCR, SYS_OBJID, SYS_UPTIME, SYS_CONTACT, SYS_NAME, SYS_LOCATION])
            if SYS_DESCR not in sysv:
                raise SnmpError("zařízení nevrací sysDescr")

            async def walk(base: str) -> dict[str, Any]:
                try:
                    return await snmp_walk(dev.host, comm, base)
                except SnmpError:
                    return {}

            keys = list(IF_COLS) + ["cpu", "prt"]
            res = await asyncio.gather(*(walk(IF_COLS[k]) for k in IF_COLS), walk(HR_CPU), walk(PRT_SUPPLY))
            cols = dict(zip(keys, res))
            try:
                ups = await self._get(dev, list(UPS.values()) + list(APC.values()))
            except SnmpError:
                ups = {}
            self._parse(dev, sysv, cols, ups)
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
        except SnmpError as e:
            dev.online = False
            dev.error = str(e)

    def _parse(self, dev: SnmpDevice, sysv: dict, cols: dict, ups: dict) -> None:
        from .mikrotik import Interface

        dev.raw = {"system": {k: _s(v) for k, v in sysv.items()}, "ups": {k: _s(v) for k, v in ups.items()}}
        dev.descr = _s(sysv.get(SYS_DESCR))
        dev.object_id = _s(sysv.get(SYS_OBJID))
        dev.name = _s(sysv.get(SYS_NAME))
        dev.contact, dev.location = _s(sysv.get(SYS_CONTACT)), _s(sysv.get(SYS_LOCATION))
        ticks = sysv.get(SYS_UPTIME)
        dev.uptime = ticks // 100 if isinstance(ticks, int) else None
        dev.id = "snmp-" + (dev.name or dev.address).lower()
        loads = [v for v in cols["cpu"].values() if isinstance(v, int)]
        dev.cpu = round(sum(loads) / len(loads)) if loads else None

        now = time.time()
        ifaces = []
        for idx in sorted(cols["descr"], key=lambda x: int(x) if x.isdigit() else 0):
            if cols["type"].get(idx) in IF_SKIP_TYPES:
                continue
            name = _s(cols["name"].get(idx)) or _s(cols["descr"].get(idx))
            i = Interface(id=idx, name=name, comment=_s(cols["alias"].get(idx)))
            i.disabled = cols["admin"].get(idx) == 2
            i.running = cols["oper"].get(idx) == 1
            sp = cols["speed"].get(idx)
            i.type = (f"{sp // 1000} G" if sp >= 1000 else f"{sp} M") if isinstance(sp, int) and sp else ""
            rx = cols["hcin"].get(idx, cols["in"].get(idx))
            tx = cols["hcout"].get(idx, cols["out"].get(idx))
            i.rx_rate, i.tx_rate = rates(dev.counters, idx, rx if isinstance(rx, int) else None,
                                         tx if isinstance(tx, int) else None, now)
            i.raw = {k: _s(v.get(idx)) for k, v in cols.items() if k not in ("cpu", "prt") and idx in v}
            ifaces.append(i)
        dev.interfaces = ifaces

        extras: list[Extra] = []
        dev.ups_charge, dev.ups_on_battery = None, False
        if UPS["charge"] in ups or UPS["bat"] in ups:
            charge, src = ups.get(UPS["charge"]), ups.get(UPS["source"])
            dev.ups_charge, dev.ups_on_battery = charge, src == 5
            st = Text(f"{UPS_BAT.get(ups.get(UPS['bat']), '?')} {charge if charge is not None else '?'} %",
                      style="bold #ff5555" if src == 5 else "bold #55ff55")
            info = []
            if ups.get(UPS["minutes"]) is not None:
                info.append(f"zbývá {ups[UPS['minutes']]} min")
            if ups.get(UPS["load"]) is not None:
                info.append(f"zátěž {ups[UPS['load']]} %")
            if src is not None:
                info.append(f"napájení: {UPS_SRC.get(src, src)}")
            extras.append(Extra("ups", _s(ups.get(UPS["model"])) or "UPS", "UPS", st, ", ".join(info)))
        elif APC["charge"] in ups:
            charge, status = ups.get(APC["charge"]), ups.get(APC["status"])
            dev.ups_charge, dev.ups_on_battery = charge, status == 3
            st = Text(f"baterie {charge} %", style="bold #ff5555" if status == 3 else "bold #55ff55")
            info = []
            if isinstance(ups.get(APC["runtime"]), int):
                info.append(f"zbývá {ups[APC['runtime']] // 6000} min")
            if ups.get(APC["load"]) is not None:
                info.append(f"zátěž {ups[APC['load']]} %")
            if status is not None:
                info.append(f"stav: {APC_STATUS.get(status, status)}")
            extras.append(Extra("ups", _s(ups.get(APC["model"])) or "APC UPS", "UPS", st, ", ".join(info)))
        prt = cols["prt"]
        for k, v in sorted(prt.items()):
            if not k.startswith("6."):
                continue
            idx = k[2:]
            cap, lvl = prt.get(f"8.{idx}"), prt.get(f"9.{idx}")
            if isinstance(cap, int) and cap > 0 and isinstance(lvl, int) and lvl >= 0:
                pct = round(lvl * 100 / cap)
                st = Text(f"{pct} %", style="bold #ff5555" if pct < 10 else "")
            else:
                st = Text({-3: "OK", -2: "?"}.get(lvl, "?") if isinstance(lvl, int) else "?")
            extras.append(Extra(f"prt.{idx}", _s(v), "náplň", st))
        dev.extras = extras

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: SnmpDevice) -> Text:
        if dev.ups_charge is not None:
            return Text(f"{'BATERIE' if dev.ups_on_battery else 'síť'} {dev.ups_charge} %",
                        style="bold #ff5555" if dev.ups_on_battery else "#55ff55")
        up = sum(1 for i in dev.interfaces if i.running)
        if dev.interfaces:
            return Text(f"online, {up}/{len(dev.interfaces)} linek", style="#55ff55")
        return Text("online", style="#55ff55")

    def load(self, dev: SnmpDevice) -> Text:
        if dev.cpu is None:
            return Text("")
        return Text(f"CPU {dev.cpu} %", style="bold #ff5555" if dev.cpu >= 80 else "", justify="right")

    def info(self, dev: SnmpDevice) -> Text:
        from ..fmt import fmt_uptime

        t = Text()
        t.append("Popis:   ", LBL)
        t.append(dev.descr.replace("\r", "").replace("\n", " ")[:120] + "\n")
        if dev.location:
            t.append("Místo:   ", LBL)
            t.append(dev.location + "\n")
        if dev.contact:
            t.append("Kontakt: ", LBL)
            t.append(dev.contact + "\n")
        t.append("Adresa:  ", LBL)
        t.append(f"{dev.host} (SNMP v2c)\n")
        if dev.ok:
            t.append("Běží:    ", LBL)
            t.append(fmt_uptime(dev.uptime))
            if dev.cpu is not None:
                t.append(f" · CPU {dev.cpu} %")
        return t

    def rows(self, dev: SnmpDevice) -> list[tuple[str, tuple]]:
        rows = [(e.key, (Text(e.name), Text(e.type), e.state, Text(""), Text(""), Text(e.info))) for e in dev.extras]
        for i in dev.interfaces:
            rows.append((i.id, (Text(i.name), Text(i.type), link_state(i.disabled, i.running), rate_text(i.rx_rate),
                                rate_text(i.tx_rate), Text(i.comment))))
        return rows

    def item(self, dev: SnmpDevice, key: str) -> Any:
        return next((i for i in dev.interfaces if i.id == key), None) or next(
            (e for e in dev.extras if e.key == key), None)

    def raw_data(self, dev: SnmpDevice, item: Any) -> tuple[str, Any]:
        if item is None:
            return f"{dev.title} ({dev.host})", dev.raw
        if isinstance(item, Extra):
            return f"{dev.title} - {item.name}", {"state": item.state.plain, "info": item.info}
        return f"{dev.title} - {item.name}", item.raw

    def menu_control(self, dev: SnmpDevice, item: Any, tgt: str) -> list[MenuItem]:
        iface = item if item is not None and not isinstance(item, Extra) else None
        name = f" {iface.name}" if iface else ""
        return [("Zapnout rozhraní" + name, "+", "set_on(True)", iface is not None and iface.disabled),
                ("Vypnout rozhraní" + name, "-", "set_on(False)", iface is not None and not iface.disabled)]

    # ------------------------------------------------------------------ akce
    async def switch_item(self, dev: SnmpDevice, iface: Any, enable: Optional[bool]) -> None:
        if isinstance(iface, Extra):
            self.app.bell()
            return
        if enable is None:
            enable = iface.disabled
        if not enable and not await self.app.confirm(
                "Vypnout rozhraní", f"Vypnout (ifAdminStatus down) {iface.name} na {dev.title}?\n\n"
                                    "Pokud jde o port, přes který se k zařízení připojujete, spojení se ztratí."):
            return
        await self.app.run_on([dev], f"{'Zapnout' if enable else 'Vypnout'} {iface.name}", lambda d: snmp_request(
            d.host, self.community(d), SET, [(f"{IF}.7.{iface.id}", 1 if enable else 2)]), delay=1)

    async def switch_devices(self, devs: list[SnmpDevice], on: Optional[bool]) -> None:
        self.app.set_status("SNMP: rozhraní se ovládají v detailu (vyžaduje zapisovací community).")

    def rename_prompt(self, dev: SnmpDevice) -> tuple[str, str, str]:
        return "sysName", "Jméno (vyžaduje zapisovací community):", dev.name

    async def rename_device(self, dev: SnmpDevice, name: str) -> None:
        await snmp_request(dev.host, self.community(dev), SET, [(SYS_NAME, name)])

    def rename_item_prompt(self, dev: SnmpDevice, item: Any) -> Optional[tuple[str, str, str]]:
        if isinstance(item, Extra):
            return None
        return "Popis rozhraní (ifAlias)", f"{item.name}:", item.comment

    async def rename_item(self, dev: SnmpDevice, iface: Any, name: str) -> None:
        await snmp_request(dev.host, self.community(dev), SET, [(f"{IFX}.18.{iface.id}", name)])

    async def network(self, dev: SnmpDevice, item: Any) -> None:
        self.app.set_status("SNMP: nastavení sítě přes SNMP není podporované - použijte webové rozhraní zařízení.")


    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: SnmpDevice) -> list[tuple[int, str, str]]:
        out: list[tuple[int, str, str]] = []
        comm = self.community(dev)
        if dev.ok and comm in ("public", "private"):
            out.append((2, f"SNMP s výchozí community '{comm}' - údaje o síti čte kdokoli",
                        "změnit community, omezit přístup na správcovskou síť, nebo SNMPv3"))
        if comm != "private":
            try:
                await snmp_request(dev.host, "private", GET, [(SYS_DESCR, None)], timeout=1.5, retries=0)
                out.append((3, "odpovídá na community 'private' (výchozí zapisovací) - kdokoli může měnit nastavení",
                            "zrušit / změnit zapisovací community"))
            except SnmpError:
                pass
        if dev.ups_on_battery:
            out.append((3, f"UPS běží z baterie ({dev.ups_charge} %)", "zkontrolovat napájení ze sítě"))
        for e in dev.extras:
            if e.type == "náplň" and e.state.plain.endswith("%") and int(e.state.plain.split()[0]) < 10:
                out.append((1, f"dochází {e.name} ({e.state.plain})", "objednat náhradní náplň"))
        return out

    async def raw(self, dev: SnmpDevice, command: str) -> Any:
        op, _, rest = command.strip().partition(" ")
        oid, _, value = rest.strip().partition(" ")
        if not oid:
            raise SnmpError("zadejte: get OID | walk OID | set OID hodnota")
        comm = self.community(dev)
        if op == "get":
            return {o: _s(v) for o, v in await snmp_request(dev.host, comm, GET, [(oid, None)])}
        if op == "walk":
            return {f"{oid}.{k}": _s(v) for k, v in (await snmp_walk(dev.host, comm, oid)).items()}
        if op == "set":
            val: Any = int(value) if value.lstrip("-").isdigit() else value
            return {o: _s(v) for o, v in await snmp_request(dev.host, comm, SET, [(oid, val)])}
        raise SnmpError("zadejte: get OID | walk OID | set OID hodnota")
