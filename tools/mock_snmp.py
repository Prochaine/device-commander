#!/usr/bin/env python3
"""Falešní SNMP v2c agenti (UDP) pro vývoj bez hardwaru.

Spuštění:  python tools/mock_snmp.py

  127.0.0.1:1161   switch "sw-patro" (8 portů, CPU), community public (čtení) / private (zápis)
  127.0.0.1:1162   UPS (UPS-MIB), community public
  127.0.0.1:1163   tiskárna (Printer-MIB: 4 tonery, zásobníky, počítadlo stran), community public
"""

from __future__ import annotations

import asyncio
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lancommander.drivers.snmp import (  # noqa: E402
    COUNTER64, GAUGE32, GET, GETBULK, GETNEXT, INT, OCTETS, OID, RESPONSE, SEQ, SET, TIMETICKS, decode, dec_oid,
    dec_value, enc_int, enc_oid, tlv,
)

START = time.time()
END_OF_MIB = 0x82


def key(oid: str) -> tuple[int, ...]:
    return tuple(int(x) for x in oid.split("."))


class Agent:
    def __init__(self, name: str, descr: str, write: str = "") -> None:
        self.write = write
        self.mib: dict[str, tuple[int, object]] = {}
        s = "1.3.6.1.2.1.1"
        self.set(f"{s}.1.0", OCTETS, descr)
        self.set(f"{s}.2.0", OID, "1.3.6.1.4.1.8072.3.2.10")
        self.set(f"{s}.4.0", OCTETS, "admin@example.com")
        self.set(f"{s}.5.0", OCTETS, name)
        self.set(f"{s}.6.0", OCTETS, "Serverovna")

    def set(self, oid: str, tag: int, val: object) -> None:
        self.mib[oid] = (tag, val)

    def dynamic(self) -> None:
        self.set("1.3.6.1.2.1.1.3.0", TIMETICKS, int((time.time() - START + 86400 * 3) * 100))

    def sorted(self) -> list[str]:
        return sorted(self.mib, key=key)

    def next(self, oid: str) -> str | None:
        k = key(oid)
        return next((o for o in self.sorted() if key(o) > k), None)


def enc_val(tag: int, val: object) -> bytes:
    if tag == INT:
        return enc_int(int(val))  # type: ignore[arg-type]
    if tag in (TIMETICKS, GAUGE32, COUNTER64, 0x41):
        n = int(val)  # type: ignore[arg-type]
        return tlv(tag, n.to_bytes(max(1, (n.bit_length() + 8) // 8), "big"))
    if tag == OID:
        return enc_oid(str(val))
    if tag == OCTETS:
        return tlv(OCTETS, val if isinstance(val, bytes) else str(val).encode())
    return tlv(tag, b"")


def handle(agent: Agent, data: bytes) -> bytes | None:
    _, msg, _ = decode(data)
    _, _, p = decode(msg)
    _, comm, p = decode(msg, p)
    pdu_tag, pdu, _ = decode(msg, p)
    comm_s = comm.decode()
    if comm_s not in ("public", agent.write):
        return None  # špatná community - agent mlčí
    vals = []
    q = 0
    for _ in range(3):
        _, v, q = decode(pdu, q)
        vals.append(int.from_bytes(v, "big", signed=True))
    rid, non_rep, max_rep = vals
    _, vbl, _ = decode(pdu, q)
    reqs = []
    q = 0
    while q < len(vbl):
        _, vb, q = decode(vbl, q)
        _, o, r = decode(vb)
        t, v, _ = decode(vb, r)
        reqs.append((dec_oid(o), t, v))
    agent.dynamic()
    out: list[bytes] = []
    err = idx = 0
    if pdu_tag == GET:
        for o, _, _ in reqs:
            tv = agent.mib.get(o)
            out.append(tlv(SEQ, enc_oid(o) + (enc_val(*tv) if tv else tlv(0x81, b""))))
    elif pdu_tag in (GETNEXT, GETBULK):
        reps = max_rep if pdu_tag == GETBULK else 1
        for o, _, _ in reqs:
            cur = o
            for _ in range(max(1, reps)):
                nxt = agent.next(cur)
                if nxt is None:
                    out.append(tlv(SEQ, enc_oid(cur) + tlv(END_OF_MIB, b"")))
                    break
                out.append(tlv(SEQ, enc_oid(nxt) + enc_val(*agent.mib[nxt])))
                cur = nxt
    elif pdu_tag == SET:
        for i, (o, t, v) in enumerate(reqs, 1):
            if comm_s != agent.write:
                err, idx = 6, i  # noAccess
                break
            if o not in agent.mib:
                err, idx = 17, i
                break
            agent.mib[o] = (agent.mib[o][0], dec_value(t, v).decode() if t == OCTETS else dec_value(t, v))
        out = [tlv(SEQ, enc_oid(o) + enc_val(*agent.mib.get(o, (OCTETS, "")))) for o, _, _ in reqs]
    body = enc_int(rid) + enc_int(err) + enc_int(idx) + tlv(SEQ, b"".join(out))
    return tlv(SEQ, enc_int(1) + tlv(OCTETS, comm) + tlv(RESPONSE, body))


def switch() -> Agent:
    a = Agent("sw-patro", "Mock Switch 8P, firmware 2.1.4\nbuild 2024", write="private")
    counters = {}
    for i in range(1, 9):
        a.set(f"1.3.6.1.2.1.2.2.1.2.{i}", OCTETS, f"port{i}")
        a.set(f"1.3.6.1.2.1.2.2.1.3.{i}", INT, 6)
        a.set(f"1.3.6.1.2.1.2.2.1.7.{i}", INT, 1)
        a.set(f"1.3.6.1.2.1.2.2.1.8.{i}", INT, 1 if i <= 3 else 2)
        a.set(f"1.3.6.1.2.1.31.1.1.1.1.{i}", OCTETS, f"Gi0/{i}")
        a.set(f"1.3.6.1.2.1.31.1.1.1.15.{i}", GAUGE32, 1000)
        a.set(f"1.3.6.1.2.1.31.1.1.1.18.{i}", OCTETS, "uplink" if i == 1 else "")
        counters[i] = [0, 0]
    a.set("1.3.6.1.2.1.25.3.3.1.2.196608", INT, 7)
    orig = a.dynamic

    def dyn() -> None:
        orig()
        for i, c in counters.items():
            if a.mib[f"1.3.6.1.2.1.2.2.1.8.{i}"][1] == 1 and a.mib[f"1.3.6.1.2.1.2.2.1.7.{i}"][1] == 1:
                c[0] += random.randint(10**5, 10**7)
                c[1] += random.randint(10**5, 10**6)
            a.set(f"1.3.6.1.2.1.31.1.1.1.6.{i}", COUNTER64, c[0])
            a.set(f"1.3.6.1.2.1.31.1.1.1.10.{i}", COUNTER64, c[1])
    a.dynamic = dyn  # type: ignore[method-assign]
    return a


def ups() -> Agent:
    a = Agent("ups-rack", "Mock UPS 1500VA network card")
    u = "1.3.6.1.2.1.33.1"
    a.set(f"{u}.1.1.0", OCTETS, "Eaton")
    a.set(f"{u}.1.2.0", OCTETS, "5P 1550")
    a.set(f"{u}.2.1.0", INT, 2)
    a.set(f"{u}.2.3.0", INT, 37)
    a.set(f"{u}.2.4.0", INT, 100)
    a.set(f"{u}.4.1.0", INT, 3)
    a.set(f"{u}.4.4.1.5.1", INT, 22)
    a.set("1.3.6.1.2.1.2.2.1.2.1", OCTETS, "eth0")
    a.set("1.3.6.1.2.1.2.2.1.7.1", INT, 1)
    a.set("1.3.6.1.2.1.2.2.1.8.1", INT, 1)
    return a


def printer() -> Agent:
    a = Agent("tiskarna-2np", "HP Color LaserJet Mock M454dw")
    for i, (name, lvl) in enumerate([("Black Toner", 64), ("Cyan Toner", 8), ("Magenta Toner", 40),
                                     ("Yellow Toner", 55)], 1):
        a.set(f"1.3.6.1.2.1.43.11.1.1.6.1.{i}", OCTETS, name)
        a.set(f"1.3.6.1.2.1.43.11.1.1.8.1.{i}", INT, 100)
        a.set(f"1.3.6.1.2.1.43.11.1.1.9.1.{i}", INT, lvl)
        a.set(f"1.3.6.1.2.1.43.11.1.1.3.1.{i}", INT, i)  # barva = index v colorant tabulce
        a.set(f"1.3.6.1.2.1.43.11.1.1.5.1.{i}", INT, 3)  # toner
        a.set(f"1.3.6.1.2.1.43.12.1.1.4.1.{i}", OCTETS, name.split()[0].lower())
    # Printer-MIB: obecné údaje, počítadlo stran, zásobníky, displej; HOST-RESOURCES: stav tiskárny
    a.set("1.3.6.1.2.1.43.5.1.1.16.1", OCTETS, "HP Color LaserJet Mock M454dw")
    a.set("1.3.6.1.2.1.43.5.1.1.17.1", OCTETS, "MOCK12345")
    a.set("1.3.6.1.2.1.43.10.2.1.4.1.1", 0x41, 12873)  # prtMarkerLifeCount (Counter32)
    for i, (name, cap, lvl) in enumerate([("Tray 1", 100, -3), ("Tray 2", 250, 0)], 1):
        a.set(f"1.3.6.1.2.1.43.8.2.1.9.1.{i}", INT, cap)
        a.set(f"1.3.6.1.2.1.43.8.2.1.10.1.{i}", INT, lvl)
        a.set(f"1.3.6.1.2.1.43.8.2.1.18.1.{i}", OCTETS, name)
    a.set("1.3.6.1.2.1.43.16.5.1.2.1.1", OCTETS, "Ready")
    a.set("1.3.6.1.2.1.25.3.5.1.1.1", INT, 3)  # hrPrinterStatus idle
    a.set("1.3.6.1.2.1.25.3.5.1.2.1", OCTETS, bytes([0x20, 0x04]))  # dochází toner, prázdný zásobník
    return a


class Proto(asyncio.DatagramProtocol):
    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    def connection_made(self, transport) -> None:  # noqa: ANN001
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        try:
            resp = handle(self.agent, data)
        except Exception as e:  # noqa: BLE001
            print("chyba:", e)
            return
        if resp:
            self.transport.sendto(resp, addr)


async def main() -> None:
    loop = asyncio.get_running_loop()
    for port, agent in ((1161, switch()), (1162, ups()), (1163, printer())):
        await loop.create_datagram_endpoint(lambda a=agent: Proto(a), local_addr=("127.0.0.1", port))
        print(f"  udp 127.0.0.1:{port}  {agent.mib['1.3.6.1.2.1.1.5.0'][1]}")
    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
