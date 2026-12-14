"""Uložená konfigurace: známá zařízení (adresa + typ), přihlašovací údaje a nastavení."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .drivers.base import Credentials, Device


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"))


def default_path() -> Path:
    return config_home() / "lc" / "config.json"


# Konfigurace jiných nástrojů - pokud existuje, při prvním spuštění se z ní převezmou zařízení a hesla.
LEGACY = {"shelly": "shellyc", "mikrotik": "mtc"}


@dataclass
class Config:
    path: Path = field(default_factory=default_path)
    devices: dict[str, str] = field(default_factory=dict)  # host -> typ ("" = zatím nezjištěn)
    # klíč = ID zařízení (preferováno, přežije změnu IP) nebo host
    credentials: dict[str, dict] = field(default_factory=dict)
    defaults: dict[str, dict] = field(default_factory=dict)  # typ -> {"user", "password"}
    subnets: list[str] = field(default_factory=list)
    refresh_interval: Optional[float] = None  # None = podle typu zařízení (Shelly/Tasmota 5 s, MikroTik 10 s)
    layout: str = "bottom"  # "bottom" = detail pod seznamem, "side" = detail vpravo
    migrated: list[str] = field(default_factory=list)  # odkud se převzala data (jen pro informaci)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Config":
        cfg = cls(path=path or default_path())
        try:
            data = json.loads(cfg.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if path is None:
                cfg._migrate()
            return cfg
        except (OSError, ValueError) as e:
            raise SystemExit(f"Nelze načíst konfiguraci {cfg.path}: {e}")
        devs = data.get("devices", [])
        cfg.devices = {d["host"]: d.get("type", "") for d in devs if isinstance(d, dict) and d.get("host")}
        cfg.credentials = dict(data.get("credentials", {}))
        cfg.defaults = {k: dict(v) for k, v in (data.get("defaults") or {}).items() if isinstance(v, dict)}
        cfg.subnets = list(data.get("subnets", []))
        ri = data.get("refresh_interval")
        cfg.refresh_interval = float(ri) if ri else None
        cfg.layout = data.get("layout", "bottom")
        return cfg

    def _migrate(self) -> None:
        """Převezme zařízení a hesla z konfigurace jiných nástrojů (ty soubory nemění)."""
        for kind, app in LEGACY.items():
            p = config_home() / app / "config.json"
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for h in data.get("hosts", []):
                self.devices.setdefault(h, kind)
            for k, v in (data.get("credentials") or {}).items():
                self.credentials.setdefault(k, v)
            d = {"user": data.get("default_user") or "admin", "password": data.get("default_password") or ""}
            if d["password"] or d["user"] != "admin":
                self.defaults[kind] = d
            if data.get("layout"):
                self.layout = data["layout"]
            for s in data.get("subnets", []):
                if s not in self.subnets:
                    self.subnets.append(s)
            self.migrated.append(str(p))
        if self.migrated:
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "devices": [{"host": h, "type": t} for h, t in sorted(self.devices.items())],
            "credentials": self.credentials,
            "defaults": self.defaults,
            "subnets": self.subnets,
            "refresh_interval": self.refresh_interval,
            "layout": self.layout,
        }
        tmp = self.path.with_suffix(".tmp")
        # soubor obsahuje hesla -> jen pro vlastníka
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def default_credentials(self, kind: str) -> Credentials:
        d = self.defaults.get(kind) or {}
        return Credentials(user=d.get("user") or "admin", password=d.get("password") or "")

    def credentials_for(self, dev: Device) -> Credentials:
        for key in (dev.id, dev.host):
            if key and key in self.credentials:
                c = self.credentials[key]
                return Credentials(user=c.get("user") or "admin", password=c.get("password", ""))
        return self.default_credentials(dev.kind)

    def set_credentials(self, dev: Device, user: str, password: str) -> None:
        """Prázdné jméno = smazat vlastní údaje (použijí se výchozí pro daný typ)."""
        key = dev.id or dev.host
        self.credentials.pop(dev.host, None)
        if user:
            self.credentials[key] = {"user": user, "password": password}
        else:
            self.credentials.pop(key, None)
