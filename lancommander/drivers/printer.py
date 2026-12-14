"""Síťové tiskárny přes SNMP (Printer-MIB, RFC 3805): stav, počet vytištěných stran, náplně a zásobníky papíru.

U tiskáren HP se navíc čte XML rozhraní webového serveru (LEDM, /DevMgmt/…): stránky barevně / černobíle
a odhad zbývajících stran pro každou náplň. Heslo = SNMP community (výchozí "public").
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

import httpx
from rich.text import Text

from ..fmt import LBL
from .base import Device
from .snmp import (END, GETNEXT, SYS_CONTACT, SYS_DESCR, SYS_LOCATION, SYS_NAME, SYS_OBJID, SYS_UPTIME, SnmpDevice,
                   SnmpDriver, SnmpError, _s, snmp_request, snmp_walk)

PRT = "1.3.6.1.2.1.43"
PRT_NAME, PRT_SERIAL = f"{PRT}.5.1.1.16.1", f"{PRT}.5.1.1.17.1"
PRT_LIFE_COUNT = f"{PRT}.10.2.1.4"  # prtMarkerLifeCount (.marker)
PRT_SUPPLY = f"{PRT}.11.1.1"  # .3 barva (index do colorant), .5 typ, .6 popis, .8 kapacita, .9 úroveň
PRT_COLORANT = f"{PRT}.12.1.1.4"  # název barvy
PRT_INPUT = f"{PRT}.8.2.1"  # zásobníky: .9 kapacita, .10 úroveň, .18 název
PRT_CONSOLE = f"{PRT}.16.5.1.2"  # text na displeji
PRT_ALERT = f"{PRT}.18.1.1.8"  # aktivní hlášení
HR_PRINTER_STATUS = "1.3.6.1.2.1.25.3.5.1.1"
HR_PRINTER_ERRORS = "1.3.6.1.2.1.25.3.5.1.2"
HP_ENTERPRISE = "1.3.6.1.4.1.11."

PRINTER_STATUS = {1: "jiný", 2: "neznámý", 3: "připraveno", 4: "tiskne", 5: "zahřívá se"}
# hrPrinterDetectedErrorState - bity od nejvyššího bitu prvního bajtu; (text, závažné)
ERROR_BITS = [("málo papíru", False), ("bez papíru", True), ("dochází toner", False), ("bez toneru", True),
              ("otevřená dvířka", True), ("uvíznutý papír", True), ("offline", True), ("vyžaduje servis", True),
              ("chybí zásobník", True), ("chybí výstupní přihrádka", True), ("chybí náplň", True),
              ("výstup téměř plný", False), ("výstup plný", True), ("prázdný zásobník", False),
              ("nutná údržba", False)]
SUPPLY_TYPES = {3: "toner", 4: "odpad. toner", 5: "inkoust", 6: "inkoust. kazeta", 7: "odpad. inkoust",
                9: "válec", 10: "vývojnice", 15: "fixační jedn.", 20: "přenos. pás", 21: "přenos. válec",
                32: "sešívačka"}
LOW_PCT = 10


@dataclass
class Supply:
    key: str
    name: str
    type: str
    color: str
    pct: Optional[int]  # None = tiskárna úroveň nehlásí
    level: str  # "OK" / "?" když pct není
    pages_left: Optional[int] = None  # HP: odhad zbývajících stran
    pages_printed: Optional[int] = None  # HP: strany vytištěné touto náplní
    raw: dict = field(default_factory=dict)


@dataclass
class Tray:
    key: str
    name: str
    state: str
    empty: bool
    raw: dict = field(default_factory=dict)


@dataclass
class PrinterDevice(SnmpDevice):
    kind: ClassVar[str] = "printer"
    model: str = ""
    serial: str = ""
    status: Optional[int] = None  # hrPrinterStatus
    errors: list[tuple[str, bool]] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    display: str = ""
    pages: Optional[int] = None
    pages_color: Optional[int] = None
    pages_mono: Optional[int] = None
    supplies: list[Supply] = field(default_factory=list)
    trays: list[Tray] = field(default_factory=list)

    @property
    def title(self) -> str:
        # výchozí síťové jméno HP (NPI + konec MAC) nic neříká - pak raději model
        if self.model and (not self.name or re.fullmatch(r"NPI[0-9A-F]{6}", self.name)):
            return self.model
        return self.name or self.host

    @property
    def model_name(self) -> str:
        return self.model or super().model_name

    @property
    def min_supply(self) -> Optional[Supply]:
        known = [s for s in self.supplies if s.pct is not None]
        return min(known, key=lambda s: s.pct) if known else None  # type: ignore[arg-type,return-value]


def _bits(v: Any) -> list[int]:
    """BITS (OCTET STRING) -> indexy nastavených bitů (bit 0 = nejvyšší bit prvního bajtu)."""
    if not isinstance(v, bytes):
        return []
    return [i * 8 + b for i, byte in enumerate(v) for b in range(8) if byte & (0x80 >> b)]


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) else None


def _xml_int(xml: str, tag: str) -> Optional[int]:
    m = re.search(rf"<dd:{tag}>(\d+)</dd:{tag}>", xml)
    return int(m.group(1)) if m else None


class PrinterDriver(SnmpDriver):
    kind = "printer"
    label = "Tiskárna"
    device_cls = PrinterDevice
    detail_title = "Náplně a zásobníky"
    columns = [("Položka", "name"), ("Typ", "type"), ("Stav", "state"), ("Info", "info")]
    refresh_interval = 30.0
    help = """\
[b #ffff55]Tiskárna[/] (SNMP Printer-MIB; heslo = community, výchozí [i]public[/])
  stav tiskárny, počet vytištěných stran, náplně (toner, inkoust, válce…) a zásobníky papíru;
  u HP navíc stránky barevně / černobíle a odhad zbývajících stran na náplň
  [b]F2[/]             jméno (sysName) - jen se zapisovací community
  [b]:[/]              [i]get OID[/], [i]walk OID[/], [i]set OID hodnota[/]
"""

    async def probe(self, host: str, timeout: Optional[float] = None) -> PrinterDevice:
        """Tiskárna = SNMP agent s Printer-MIB (strom 1.3.6.1.2.1.43)."""
        dev = PrinterDevice(host=host)
        comm = self.community(dev)
        vbs = await snmp_request(host, comm, GETNEXT, [(f"{PRT}.5", None)], timeout or 1.5, retries=0)
        if not vbs or vbs[0][1] is END or not vbs[0][0].startswith(PRT + "."):
            raise SnmpError("není tiskárna (chybí Printer-MIB)")
        await self.refresh(dev)
        if not dev.online:
            raise SnmpError(dev.error or "neodpovídá")
        return dev

    async def refresh(self, dev: PrinterDevice) -> None:  # type: ignore[override]
        comm = self.community(dev)
        try:
            sysv = await self._get(dev, [SYS_DESCR, SYS_OBJID, SYS_UPTIME, SYS_CONTACT, SYS_NAME, SYS_LOCATION])
            if SYS_DESCR not in sysv:
                raise SnmpError("zařízení nevrací sysDescr")
            gen = await self._get(dev, [PRT_NAME, PRT_SERIAL, f"{HR_PRINTER_STATUS}.1", f"{HR_PRINTER_ERRORS}.1"])

            async def walk(base: str) -> dict[str, Any]:
                try:
                    return await snmp_walk(dev.host, comm, base)
                except SnmpError:
                    return {}

            names = ["life", "supply", "colorant", "input", "console", "alert"]
            res = await asyncio.gather(*(walk(b) for b in (PRT_LIFE_COUNT, PRT_SUPPLY, PRT_COLORANT, PRT_INPUT,
                                                            PRT_CONSOLE, PRT_ALERT)))
            cols = dict(zip(names, res))
            self._parse_printer(dev, sysv, gen, cols)
            if dev.object_id.startswith(HP_ENTERPRISE):
                await self._hp_ledm(dev)
            dev.online, dev.needs_auth, dev.error = True, False, ""
            dev.last_seen = time.time()
        except SnmpError as e:
            dev.online = False
            dev.error = str(e)

    def _parse_printer(self, dev: PrinterDevice, sysv: dict, gen: dict, cols: dict) -> None:
        dev.descr = _s(sysv.get(SYS_DESCR))
        dev.object_id = _s(sysv.get(SYS_OBJID))
        dev.name = _s(sysv.get(SYS_NAME))
        dev.contact, dev.location = _s(sysv.get(SYS_CONTACT)), _s(sysv.get(SYS_LOCATION))
        ticks = sysv.get(SYS_UPTIME)
        dev.uptime = ticks // 100 if isinstance(ticks, int) else None
        dev.model = _s(gen.get(PRT_NAME))
        dev.serial = _s(gen.get(PRT_SERIAL))
        dev.id = "printer-" + (dev.serial or dev.name or dev.address).lower()
        dev.status = _int(gen.get(f"{HR_PRINTER_STATUS}.1"))
        dev.errors = [ERROR_BITS[b] for b in _bits(gen.get(f"{HR_PRINTER_ERRORS}.1")) if b < len(ERROR_BITS)]
        dev.display = " / ".join(t for t in (_s(v) for v in cols["console"].values()) if t)
        dev.alerts = [t for t in (_s(v) for v in cols["alert"].values()) if t]
        counts = [v for v in cols["life"].values() if isinstance(v, int) and v >= 0]
        dev.pages = max(counts) if counts else None
        dev.pages_color = dev.pages_mono = None

        sup, colorants = cols["supply"], cols["colorant"]
        supplies = []
        for k in sorted((k for k in sup if k.startswith("6.")), key=lambda k: [int(x) for x in k[2:].split(".")]):
            idx = k[2:]
            cap, lvl = _int(sup.get(f"8.{idx}")), _int(sup.get(f"9.{idx}"))
            pct = round(lvl * 100 / cap) if cap and cap > 0 and lvl is not None and lvl >= 0 else None
            if pct is not None:
                pct = max(0, min(100, pct))
            marker = idx.split(".")[0]
            color = _s(colorants.get(f"{marker}.{sup.get(f'3.{idx}')}")) if sup.get(f"3.{idx}") else ""
            supplies.append(Supply(
                key=f"sup.{idx}", name=_s(sup[k]), type=SUPPLY_TYPES.get(_int(sup.get(f"5.{idx}")) or 0, "náplň"),
                color=color, pct=pct, level={-3: "OK", -2: "?"}.get(lvl or 0, "?") if pct is None else "",
                raw={"popis": _s(sup[k]), "barva": color, "kapacita": cap, "úroveň": lvl}))
        dev.supplies = supplies

        inp = cols["input"]
        trays = []
        for k in sorted((k for k in inp if k.startswith("18.")), key=lambda k: [int(x) for x in k[3:].split(".")]):
            idx = k[3:]
            cap, lvl = _int(inp.get(f"9.{idx}")), _int(inp.get(f"10.{idx}"))
            if lvl == 0:
                state, empty = "prázdný", True
            elif cap and cap > 0 and lvl is not None and lvl > 0:
                state, empty = f"{round(lvl * 100 / cap)} %", False
            else:
                state, empty = "papír je" if lvl == -3 else "?", False
            trays.append(Tray(key=f"tray.{idx}", name=_s(inp[k]), state=state, empty=empty,
                              raw={"název": _s(inp[k]), "kapacita": cap, "úroveň": lvl}))
        dev.trays = trays
        dev.raw = {"system": {k: _s(v) for k, v in sysv.items()}, "printer": {k: _s(v) for k, v in gen.items()},
                   "life_count": cols["life"]}

    async def _hp_ledm(self, dev: PrinterDevice) -> None:
        """HP: počty stran a odhad zbývajících stran na náplň z /DevMgmt/ProductUsageDyn.xml (když existuje)."""
        try:
            async with httpx.AsyncClient(timeout=4.0, verify=False) as http:
                r = await http.get(f"http://{dev.address}/DevMgmt/ProductUsageDyn.xml")
        except httpx.HTTPError:
            return
        if r.status_code != 200 or "ProductUsageDyn" not in r.text:
            return
        xml = r.text
        printer = re.search(r"<pudyn:PrinterSubunit>(.*?)</pudyn:PrinterSubunit>", xml, re.S)
        if printer:
            body = re.sub(r"<dd:A4EquivalentImpressions>.*?</dd:A4EquivalentImpressions>", "", printer.group(1),
                          flags=re.S)
            dev.pages = _xml_int(body, "TotalImpressions") if _xml_int(body, "TotalImpressions") is not None \
                else dev.pages
            dev.pages_color = _xml_int(body, "ColorImpressions")
            dev.pages_mono = _xml_int(body, "MonochromeImpressions")
        for m in re.finditer(r"<pudyn:Consumable>(.*?)</pudyn:Consumable>", xml, re.S):
            c = re.sub(r"<pudyn:PreviousCartridgeData>.*?</pudyn:PreviousCartridgeData>", "", m.group(1), flags=re.S)
            color = re.search(r"<dd:MarkerColor>([^<]*)</dd:MarkerColor>", c)
            left = _xml_int(c, "EstimatedPagesRemaining")
            printed = _xml_int(re.sub(r"<dd:A4EquivalentImpressions>.*?</dd:A4EquivalentImpressions>", "", c,
                                      flags=re.S), "TotalImpressions")
            if not color:
                continue
            col = color.group(1).lower()
            for s in dev.supplies:
                if s.color.lower() == col or (not s.color and col in s.name.lower()):
                    s.pages_left, s.pages_printed = left, printed
                    break

    # ------------------------------------------------------------------ zobrazení
    def state(self, dev: PrinterDevice) -> Text:  # type: ignore[override]
        serious = [t for t, bad in dev.errors if bad]
        if serious:
            return Text(", ".join(serious), style="bold #ff5555")
        t = Text(PRINTER_STATUS.get(dev.status or 0, "online"), style="#55ff55")
        warn = [e for e, _ in dev.errors]
        if warn:
            t.append(", " + ", ".join(warn), style="bold #ffff55")
        return t

    def load(self, dev: PrinterDevice) -> Text:  # type: ignore[override]
        s = dev.min_supply
        if s is None:
            return Text("")
        label = s.color or s.name
        return Text(f"{label[:10]} {s.pct} %", style="bold #ff5555" if s.pct < LOW_PCT else "",  # type: ignore[operator]
                    justify="right")

    def info(self, dev: PrinterDevice) -> Text:  # type: ignore[override]
        from ..fmt import fmt_uptime

        t = Text()
        t.append("Model:   ", LBL)
        t.append((dev.model or dev.descr.split("\n")[0])[:80] + (f"  (S/N {dev.serial})" if dev.serial else "") + "\n")
        if dev.location:
            t.append("Místo:   ", LBL)
            t.append(dev.location + "\n")
        t.append("Adresa:  ", LBL)
        t.append(f"{dev.host} (SNMP v2c)\n")
        if not dev.ok:
            return t
        t.append("Stav:    ", LBL)
        t.append_text(self.state(dev))
        t.append(f" · běží {fmt_uptime(dev.uptime)}\n")
        t.append("Stran:   ", LBL)
        if dev.pages is None:
            t.append("? (tiskárna počet nehlásí)")
        else:
            t.append(f"{dev.pages:,}".replace(",", " "), style="bold")
            if dev.pages_color is not None or dev.pages_mono is not None:
                t.append(f" (barevně {dev.pages_color or 0}, černobíle {dev.pages_mono or 0})")
            most = max((s for s in dev.supplies if s.pages_printed), key=lambda s: s.pages_printed or 0, default=None)
            if most and most.pages_printed and most.pages_printed > dev.pages:
                t.append(f"\n         náplň {most.color or most.name} má za sebou {most.pages_printed} stran – "
                         "počítadlo tiskárny bylo zřejmě vynulováno (výměna desky / reset)", style="#ffff55")
        if dev.display:
            t.append("\nDisplej: ", LBL)
            t.append(dev.display[:100])
        for a in dev.alerts[:3]:
            t.append("\nHlášení: ", LBL)
            t.append(a[:100], style="#ffff55")
        return t

    def rows(self, dev: PrinterDevice) -> list[tuple[str, tuple]]:  # type: ignore[override]
        rows = []
        for s in dev.supplies:
            if s.pct is None:
                st = Text(s.level)
            else:
                bar = "█" * round(s.pct / 10) + "░" * (10 - round(s.pct / 10))
                st = Text(f"{bar} {s.pct:3d} %",
                          style="bold #ff5555" if s.pct < LOW_PCT else ("#ffff55" if s.pct < 25 else "#55ff55"))
            info = s.color
            if s.pages_printed is not None:
                info += (", " if info else "") + f"vytištěno {s.pages_printed}"
            if s.pages_left is not None:
                info += (", " if info else "") + f"zbývá ~{s.pages_left} stran"
            rows.append((s.key, (Text(s.name), Text(s.type), st, Text(info))))
        for tr in dev.trays:
            rows.append((tr.key, (Text(tr.name), Text("zásobník"),
                                  Text(tr.state, style="bold #ffff55" if tr.empty else ""), Text(""))))
        return rows

    def item(self, dev: PrinterDevice, key: str) -> Any:  # type: ignore[override]
        return next((x for x in [*dev.supplies, *dev.trays] if x.key == key), None)

    def raw_data(self, dev: PrinterDevice, item: Any) -> tuple[str, Any]:  # type: ignore[override]
        if item is None:
            return f"{dev.title} ({dev.host})", dev.raw
        return f"{dev.title} - {item.name}", item.raw

    def menu_control(self, dev: Device, item: Any, tgt: str) -> list:  # type: ignore[override]
        return []

    async def switch_item(self, dev: Device, item: Any, enable: Optional[bool]) -> None:  # type: ignore[override]
        self.app.bell()

    async def switch_devices(self, devs: list, on: Optional[bool]) -> None:  # type: ignore[override]
        self.app.set_status("Tiskárna: nic se nepřepíná.")

    def rename_item_prompt(self, dev: Device, item: Any) -> None:  # type: ignore[override]
        return None

    # ------------------------------------------------------------------ analýza
    async def audit_probe(self, dev: PrinterDevice) -> list[tuple[int, str, str]]:  # type: ignore[override]
        out = await super().audit_probe(dev)
        for s in dev.supplies:
            if s.pct is not None and s.pct < LOW_PCT:
                out.append((1, f"dochází {s.name} ({s.pct} %)", "objednat náhradní náplň"))
        for t, bad in dev.errors:
            out.append((2 if bad else 1, f"tiskárna hlásí: {t}", "zkontrolovat tiskárnu"))
        return out
