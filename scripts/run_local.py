"""Darmowy runner LOKALNY dla sklepów zablokowanych na GitHub Actions.

Uruchamia ten sam pipeline co GitHub Actions, ale:
- ze sklepami z ``config/stores_local.yaml`` (8a.pl, WSS, SK Store, Supersklep,
  Butyjana, Spectrum Store — 403 z IP Azure, działają z polskiego IP),
- z lokalną bazą ``data/scanner_local.db`` (osobną od bazy z GitHub Actions),
- z tego samego konta Telegram (te same sekrety z pliku ``.env``).

Wymagania: Python 3.12 + ``pip install -r requirements.txt`` + plik ``.env``
z TELEGRAM_BOT_TOKEN i TELEGRAM_CHAT_ID (te same co w GitHub Secrets).

Użycie:
    python scripts/run_local.py --seed      # 1. raz: zbierz historię cen, bez alertów
    python scripts/run_local.py --dry-run   # 2. podgląd okazji bez wysyłki
    python scripts/run_local.py --once      # 3. normalny skan + wysyłka na Telegram
    python scripts/run_local.py --healthcheck

Harmonogram (po sprawdzeniu, że działa ręcznie):
- Windows: Harmonogram zadań → co 15 min → ``python scripts/run_local.py --once``
  (katalog roboczy: folder repozytorium).
- Linux / Raspberry Pi: cron co 15 min, np.:
    */15 * * * * cd /home/pi/PerelkiGemini && python3 scripts/run_local.py --once >> data/local.log 2>&1
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Pozwól odpalać skrypt z dowolnego katalogu — root repo to rodzic scripts/.
REPO_ROOT = Path(__file__).resolve().parent.parent
os.chdir(REPO_ROOT)
sys.path.insert(0, str(REPO_ROOT))

from scanner.cli import main as scanner_main  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/run_local.py",
        description="Lokalny runner PerelkiGemini dla sklepów zablokowanych na GitHub Actions.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Normalny skan + Telegram (domyślny).")
    mode.add_argument("--seed", action="store_true", help="Zbierz historię cen bez alertów.")
    mode.add_argument("--dry-run", action="store_true", help="Podgląd bez wysyłki i bez zapisu.")
    mode.add_argument("--healthcheck", action="store_true", help="Raport kondycji na Telegram.")
    parser.add_argument(
        "--stores-file",
        default="config/stores_local.yaml",
        help="Plik sklepów (domyślnie: config/stores_local.yaml).",
    )
    parser.add_argument(
        "--db",
        default="data/scanner_local.db",
        help="Lokalna baza SQLite (domyślnie: data/scanner_local.db).",
    )
    parser.add_argument(
        "--store",
        default=None,
        help="Ogranicz skan do jednego sklepu (np. --store wss_buty_meskie).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Bez zewnętrznych API (NBP/AI/Vinted) — tylko kursy z konfiguracji i wycena lokalna.",
    )
    parser.add_argument("--verbose", action="store_true", help="Logowanie DEBUG.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cli_argv = [
        "--stores-file",
        args.stores_file,
        "--db",
        args.db,
    ]
    if args.seed:
        cli_argv.append("--seed")
    elif args.dry_run:
        cli_argv.append("--dry-run")
    elif args.healthcheck:
        cli_argv.append("--healthcheck")
    else:
        cli_argv.append("--once")
    if args.store:
        cli_argv += ["--store", args.store]
    if args.offline:
        cli_argv.append("--offline")
    if args.verbose:
        cli_argv.append("--verbose")
    print(f"[run_local] stores={args.stores_file} db={args.db} tryb={' '.join(cli_argv)}")
    return scanner_main(cli_argv)


if __name__ == "__main__":
    sys.exit(main())
