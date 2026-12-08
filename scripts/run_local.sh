#!/bin/sh
# Lokalny runner PerelkiGemini (Linux / Raspberry Pi).
# Użycie:  sh scripts/run_local.sh --once
#          sh scripts/run_local.sh --seed     (pierwszy raz)
# Cron co 15 min:
#   */15 * * * * cd /home/pi/PerelkiGemini && sh scripts/run_local.sh --once >> data/local.log 2>&1
set -e
cd "$(dirname "$0")/.."
exec python3 scripts/run_local.py "$@"
