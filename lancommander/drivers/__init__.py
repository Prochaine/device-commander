"""Ovladače podporovaných typů zařízení. Nový typ = nový modul + záznam v DRIVERS."""

from .base import AuthRequired, Credentials, Device, DeviceError, Driver, Port
from .esphome import EsphomeDriver
from .hikvision import HikvisionDriver
from .mikrotik import MikrotikDriver
from .openwrt import OpenwrtDriver
from .printer import PrinterDriver
from .shelly import ShellyDriver
from .snmp import SnmpDriver
from .tasmota import TasmotaDriver
from .unifi import UnifiDriver
from .wled import WledDriver

# Pořadí = pořadí zkoušení při automatickém rozpoznání typu.
# Hikvision před ESPHome a MikroTikem (ti by jeho odmítnuté přihlášení vzali za své).
# Tiskárna před obecným SNMP (obojí odpovídá na SNMP, tiskárna má navíc Printer-MIB).
DRIVERS: list[type[Driver]] = [ShellyDriver, TasmotaDriver, WledDriver, HikvisionDriver, EsphomeDriver, OpenwrtDriver,
                               UnifiDriver, MikrotikDriver, PrinterDriver, SnmpDriver]
HTTP_KINDS = ["shelly", "tasmota", "wled", "hikvision", "esphome", "openwrt"]  # zkouší se na portu 80
KINDS = [d.kind for d in DRIVERS]

__all__ = ["AuthRequired", "Credentials", "Device", "DeviceError", "Driver", "Port", "DRIVERS", "HTTP_KINDS", "KINDS"]
