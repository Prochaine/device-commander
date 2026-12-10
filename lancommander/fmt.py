"""Formátování hodnot pro panely."""

from __future__ import annotations

from typing import Optional

from rich.text import Text

LBL = "#55ffff"  # barva popisků v detailu


def fmt_power(w: Optional[float]) -> str:
    if w is None:
        return ""
    return f"{w:,.0f}".replace(",", " ") if abs(w) >= 100 else f"{w:.1f}"


def power_text(w: Optional[float], unit: str = "") -> Text:
    """Výkon zarovnaný vpravo; nenulový zvýrazněný."""
    style = "bold #ffffff" if w is not None and abs(w) >= 0.5 else ""
    s = fmt_power(w)
    return Text(s + (unit if s else ""), style=style, justify="right")


def fmt_energy(wh: Optional[float]) -> str:
    if wh is None:
        return ""
    return f"{wh / 1000:.2f}"


def fmt_dur(s: float) -> str:
    s = int(round(s))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min" + (f" {s} s" if s else "")
    h, m = divmod(m, 60)
    return f"{h} h" + (f" {m} min" if m else "")


def fmt_uptime(s: Optional[float]) -> str:
    if s is None:
        return "?"
    d, s = divmod(int(s), 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    return f"{d}d {h}h {m}m" if d else f"{h}h {m}m"


def fmt_rate(bps: Optional[float]) -> str:
    if bps is None:
        return ""
    for unit, div in (("Gb", 1e9), ("Mb", 1e6), ("kb", 1e3)):
        if bps >= div:
            v = bps / div
            return f"{v:.1f} {unit}" if v < 100 else f"{v:.0f} {unit}"
    return f"{bps:.0f} b"


def rate_text(bps: Optional[float]) -> Text:
    style = "bold #ffffff" if bps is not None and bps >= 1000 else ""
    return Text(fmt_rate(bps), style=style, justify="right")


def fmt_bytes(n: Optional[int]) -> str:
    if n is None:
        return "?"
    for unit, div in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n} B"


def onoff(on: Optional[bool]) -> Text:
    if on is None:
        return Text("")
    return Text("ZAP", style="bold #55ff55") if on else Text("vyp", style="#808080")


def prefix_of(netmask: str) -> str:
    """'255.255.255.0' -> '/24' (neplatná maska se vrátí beze změny)."""
    import ipaddress

    try:
        return "/" + str(ipaddress.IPv4Network(f"0.0.0.0/{netmask}").prefixlen)
    except ValueError:
        return netmask


KIND_LABEL = {
    "switch": "Relé",
    "light": "Světlo",
    "rgb": "RGB",
    "rgbw": "RGBW",
    "cct": "CCT",
    "cover": "Roleta",
    "pm": "Měření",
    "em": "Elektroměr",
    "input": "Vstup",
    "temperature": "Teplota",
    "humidity": "Vlhkost",
    "pressure": "Tlak",
    "lux": "Osvětlení",
    "battery": "Baterie",
    "script": "Skript",
    "segment": "Segment",
    "sensor": "Senzor",
    "binary": "Stav",
    "text": "Text",
    "button": "Tlačítko",
    "fan": "Ventilátor",
    "number": "Číslo",
    "select": "Volba",
    "lock": "Zámek",
    "climate": "Termostat",
}


def rates(counters: dict, key: str, rx: Optional[int], tx: Optional[int], now: float
          ) -> tuple[Optional[float], Optional[float]]:
    """Rychlost RX/TX v bit/s z rozdílu čítačů bajtů od minulého čtení (counters si to pamatuje)."""
    if rx is None or tx is None:
        return None, None
    prev = counters.get(key)
    counters[key] = (rx, tx, now)
    if prev and now > prev[2] and rx >= prev[0] and tx >= prev[1]:
        return (rx - prev[0]) * 8 / (now - prev[2]), (tx - prev[1]) * 8 / (now - prev[2])
    return None, None


def link_state(disabled: bool, running: bool) -> Text:
    if disabled:
        return Text("vypnuto", style="#808080")
    if running:
        return Text("běží", style="bold #55ff55")
    return Text("bez linky", style="#ff5555")
