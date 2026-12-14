#!/usr/bin/env bash
# Spuštění LAN Commanderu - při prvním spuštění vytvoří virtuální prostředí a nainstaluje závislosti.
#
#   ./lc.sh                          normální spuštění (argumenty se předají aplikaci)
#   ./lc.sh --host 192.168.1.50      přidat zařízení (typ se rozpozná sám)
#   ./lc.sh --demo                   vyzkoušet na falešných zařízeních (bez hardwaru)
# Spuštěno přes "sh lc.sh" (dash)? Spustit znovu v bashi.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
set -euo pipefail

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
VENV="$DIR/.venv"

STAMP="$VENV/.lc-deps"  # po změně závislostí (pyproject.toml) se doinstaluje
if [[ ! -x "$VENV/bin/lc" || "$DIR/pyproject.toml" -nt "$STAMP" ]]; then
    echo "Připravuji prostředí v $VENV ..."
    [[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet -e "$DIR"
    touch "$STAMP"
fi

if [[ "${1:-}" == "--demo" ]]; then
    shift
    PIDS=()
    for mock in mock_shelly mock_tasmota mock_mikrotik mock_http_devices mock_snmp; do
        "$VENV/bin/python" "$DIR/tools/$mock.py" >/dev/null &
        PIDS+=($!)
    done
    trap 'kill "${PIDS[@]}" 2>/dev/null' EXIT
    sleep 1
    HOSTS=()
    for p in 8101 8102 8103 8104 8105 8106 8301 8302 8303 8304; do HOSTS+=(--host "127.0.0.1:$p"); done
    HOSTS+=(--host http://127.0.0.1:8201 --host api://127.0.0.1:8731 --host api://127.0.0.1:8732 --host http://127.0.0.1:8202)
    for p in 8401 8402 8411 8412 8421 8441 8442; do HOSTS+=(--host "127.0.0.1:$p"); done
    HOSTS+=(--host http://127.0.0.1:8431)
    for p in 1161 1162; do HOSTS+=(--host "snmp:127.0.0.1:$p"); done
    HOSTS+=(--host printer:127.0.0.1:1163)
    DEMO_CFG="${TMPDIR:-/tmp}/lc-demo.json"
    rm -f "$DEMO_CFG"
    LC_TASMOTA_LATEST=14.3.0 LC_WLED_LATEST=0.15.0 LC_ESPHOME_LATEST=2024.12.0 LC_OPENWRT_LATEST=24.10.0 \
        "$VENV/bin/lc" --no-mdns --no-mndp --config "$DEMO_CFG" "${HOSTS[@]}" "$@"
else
    exec "$VENV/bin/lc" "$@"
fi
