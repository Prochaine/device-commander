# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

LAN Commander (`lc`) is a Midnight Commander–style TUI (Textual) for managing LAN devices: Shelly, Tasmota, WLED, ESPHome, MikroTik (RouterOS 6/7), OpenWrt, UniFi controller, Hikvision and generic SNMP. It is a merge of two earlier tools, `shellyc` and `mtc` (config is migrated from their `~/.config` dirs on first run).

**Language:** the UI, comments, docstrings, help text, README and CLI help are all in Czech. Keep new user-facing strings and comments in Czech to match.

**Cross-platform:** the app must keep working on both Linux and Windows. Linux is launched via `lc.sh` (venv in `.venv/`, `bin/` layout), Windows via `run.bat` (venv in `.venv-win/`, `Scripts\` layout) — the two venvs are separate on purpose. OS-specific code is isolated in `discovery.py` behind the `WINDOWS` flag (`ip`/`/proc/net/arp`/`resource` on Linux; PowerShell `Get-NetIPAddress`/`Get-NetRoute` and `arp -a` on Windows, with interface names URL-escaped to dodge console code pages). Open text files with `encoding="utf-8"` explicitly (Windows default is cp1250). `run.bat` must stay ASCII with CRLF line endings, and avoid `%VAR%` set inside `( … )` blocks (parse-time expansion).

## Commands

```bash
run.bat                 # Windows: creates .venv-win + `pip install -e .`, reinstalls when pyproject.toml changes; run.bat --demo
python tools/demo.py    # cross-platform: start all mocks + lc against them, kill mocks on exit (extra args go to lc)
./lc.sh                 # Linux: creates .venv + `pip install -e .` on first run (re-installs when pyproject.toml is newer than .venv/.lc-deps)
./lc.sh --demo          # starts all mock servers from tools/ and launches lc against them (no hardware needed)
./lc.sh --host 192.168.1.50            # add device, type auto-detected; force with prefix e.g. tasmota:, snmp:, api://
python -m lancommander --help          # entry point is lancommander/__main__.py:main
```

Manual testing against individual mocks (ports are listed in README "Vývoj bez hardwaru"):

```bash
.venv/bin/python tools/mock_shelly.py &
LC_TASMOTA_LATEST=14.3.0 .venv/bin/lc --no-mdns --no-mndp --config /tmp/lc-mock.json --host 127.0.0.1:8101
```

Always pass `--config <tmp file>` when testing so the real `~/.config/lc/config.json` (contains passwords) is not touched. `LC_TASMOTA_LATEST`, `LC_WLED_LATEST`, `LC_ESPHOME_LATEST`, `LC_OPENWRT_LATEST` stub the "latest firmware" internet lookup.

There is no test suite, linter config, or CI in the repo. The mock servers in `tools/` are the testing mechanism; when adding a driver feature, extend the corresponding mock so `--demo` exercises it.

## Architecture

- **`app.py` — `DeviceManager(App)`**: the single Textual app. Owns the device list, the detail panel, F-key actions, search/scan, marking, refresh scheduling, and runs driver calls in workers. It is device-type agnostic: everything type-specific is delegated to the driver for `dev.kind`.
- **`drivers/base.py`**: the contract. `Device` is a dataclass base (each driver subclasses it with its own fields; `id` is the stable identifier used for dedup and credential lookup, surviving IP changes). `Driver` defines every hook the app calls — `probe`, `refresh`, `state/load/info/rows` (rendering, returning Rich `Text`), `switch_item`, `cover`, `reboot`, `check_updates/install_update`, `rename_*`, `network`, `audit/audit_probe`, `clients/kick_client`, `ports_scope/ports_on_enter/ports` (UniFi switch/gateway port table, `Port` dataclass, `PortsScreen`), `cameras/snapshot`, `raw` (the `:` command line) — plus ClassVar capability flags (`can_update`, `can_rename`, `item_reboot`, `refresh_interval`, `columns`, `help`…). Default implementations mean "not supported". Drivers open dialogs via `self.app`, so methods that prompt must only be called from app workers.
- **`drivers/__init__.py` — `DRIVERS`**: registry. **List order is the probe order for auto-detection** and matters (e.g. Hikvision must come before ESPHome/MikroTik, which would otherwise claim its auth rejection; `printer` before generic `snmp`). `HTTP_KINDS` are the types probed on port 80 during scans.
- **Scan pipeline** (`DeviceManager` scan worker in `app.py`): port scan → HTTP probes on :80 → MikroTik verified by probe on 8291/8728 hosts → UniFi on 443/8443 → SNMP on every remaining address → `printer` probe only on SNMP hits → unverifiable Winbox-only hosts added as MikroTik unless they have printer ports (631/9100). An open port alone must never decide the type — other devices (e.g. HP printers) expose 8291 too.
- **`drivers/printer.py`** subclasses `SnmpDriver` (Printer-MIB + hrPrinter status bits); for HP (`sysObjectID` under `1.3.6.1.4.1.11.`) it also reads LEDM XML over HTTP for per-cartridge page counts. Note SNMP agents may answer GETNEXT past the end of the MIB with endOfMibView on the requested OID — always check the value is not `END`.
- **Adding a device type** = new module in `drivers/` subclassing `Driver` (+ `Device`), add it to `DRIVERS`, and add the kind to the `--host`/`--type` help in `__main__.py` and the README.
- **`discovery.py`**: subnet port scan (80 / 443,8443 / 8291,8728 / SNMP), mDNS, MNDP (MikroTik), SADP (Hikvision), ARP, active DHCP discover, plus `raise_fd_limit`/socket semaphore because scans open hundreds of connections.
- **`audit.py`**: network analysis (`a` key). Cross-device checks (IP/MAC conflicts, multiple DHCP servers, unknown hosts) live here; per-type checks live in each driver's `audit`/`audit_probe`. Findings are `(severity, title, recommendation)` tuples.
- **`config.py`**: `~/.config/lc/config.json` (mode 600) — devices, per-device `credentials`, per-type `defaults`, saved `subnets`, `refresh_interval`, `layout`.
- **`tools/make_screenshots.py`** regenerates the README screenshots in `docs/` from the mocks.
- **`widgets.py`** (dialogs, viewers, F-key bar), **`fmt.py`** (formatting helpers), **`asciiart.py`** (camera snapshot → block/ASCII art via Pillow), **`app.tcss`** (Textual styles, shipped as package data).

## Behavioural constraints worth preserving

- Credential retry: working credentials are auto-tried on other devices of the same type that reject login, each combination only once. Hikvision locks accounts after failed logins, so rejected credentials are never resent and foreign passwords are tried at most twice; empty-password audit probes skip Hikvision and UniFi.
- MikroTik: the interface used to reach the router is marked `◂` and the app warns before disabling it or changing its address. OpenWrt network changes rely on auto-rollback if the connection is lost.
- Firmware update completion is tracked by watching `fw_version` change (`track_update`, `update_timeout`).
