"""Spuštění: python -m lancommander [volby]"""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__
from .config import Config, default_path


def main() -> None:
    p = argparse.ArgumentParser(
        prog="lc",
        description="LAN Commander - správa zařízení v lokální síti (Shelly, Tasmota, WLED, ESPHome, MikroTik, OpenWrt, UniFi, Hikvision, tiskárny, SNMP) "
                    "(TUI ve stylu Midnight Commanderu).",
    )
    p.add_argument("--host", action="append", default=[], metavar="[TYP:]ADRESA|SÍŤ",
                   help="přidat zařízení (lze opakovat), nebo celou síť 192.168.1.0/24 (prohledá ji); "
                        "typ se rozpozná sám, nebo ho lze vynutit: "
                        "shelly:, tasmota:, wled:, esphome:, mikrotik:, openwrt:, unifi:, hikvision:, printer:, snmp: + IP; "
                        "MikroTik i s protokolem api://IP")
    p.add_argument("--subnet", action="append", default=[], metavar="CIDR",
                   help="podsíť pro hledání, např. 192.168.1.0/24 (výchozí: sítě lokálních rozhraní)")
    p.add_argument("--scan", action="store_true", help="po startu spustit hledání zařízení (i s --host / --last)")
    p.add_argument("--last", action="store_true",
                   help="načíst zařízení z minulého spuštění (jinak se začíná s prázdným seznamem a hledáním)")
    p.add_argument("--type", default="", metavar="TYP[,TYP…]",
                   help="zobrazit jen zařízení daných typů, oddělte čárkou (shelly, tasmota, wled, esphome, mikrotik, openwrt, "
                        "unifi, hikvision, printer, snmp); v aplikaci F4")
    p.add_argument("--no-mdns", action="store_true", help="nehledat přes mDNS (Shelly)")
    p.add_argument("--no-mndp", action="store_true", help="nehledat přes MNDP (MikroTik Neighbor Discovery)")
    p.add_argument("--config", type=Path, default=None, help=f"konfigurační soubor (výchozí {default_path()})")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args()

    from .app import DeviceManager

    from .discovery import raise_fd_limit

    raise_fd_limit()  # hledání v síti otevírá stovky spojení; výchozí limit 1024 by nestačil
    cfg = Config.load(args.config)
    DeviceManager(
        cfg,
        extra_hosts=args.host,
        subnets=args.subnet,
        use_mdns=not args.no_mdns,
        use_mndp=not args.no_mndp,
        scan_on_start=args.scan,
        load_last=args.last,
        kind_filter=args.type.lower().strip(),
    ).run()


if __name__ == "__main__":
    main()
