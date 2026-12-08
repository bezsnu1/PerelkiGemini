"""Interfejs wiersza poleceń (CLI): python -m scanner [--once|--seed|--dry-run|--healthcheck]."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from scanner.config import load_app_config, load_dotenv_file
from scanner.notifiers.site_export import export_public_deals_json
from scanner.pipeline import ScanMode, ScannerPipeline
from scanner.storage.db import ScannerDatabase


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scanner",
        description="PerelkiGemini — skaner błędów cenowych i głębokich wyprzedaży pod Vinted.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--once",
        action="store_true",
        help="Pojedynczy pełny skan z wysyłką okazji na Telegram (domyślny tryb).",
    )
    mode_group.add_argument(
        "--seed",
        action="store_true",
        help="Zapisuje bazę cen początkowych bez wysyłania alertów i zapytań AI.",
    )
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Symulacja pełnego skanu bez zapisu do bazy i bez wysyłki na Telegram.",
    )
    mode_group.add_argument(
        "--healthcheck",
        action="store_true",
        help="Wysyła dzienny raport kondycji sklepów, dostawców AI i okazji z 24h na Telegram.",
    )

    parser.add_argument(
        "--config-dir",
        default="config",
        help="Katalog z plikami rules.yaml, valuation.yaml i stores.yaml (domyślnie: config).",
    )
    parser.add_argument(
        "--stores-file",
        default=None,
        help="Opcjonalna ścieżka do alternatywnego pliku ze sklepami (np. config/stores.demo.yaml).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Ścieżka do pliku SQLite (domyślnie z SCANNER_DB_PATH lub data/scanner.db).",
    )
    parser.add_argument(
        "--store",
        default=None,
        help="Ogranicz skan do jednego sklepu o podanym ID.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Nie odpytuj zewnętrznych API (NBP/AI) — użyj kursów z konfiguracji i wyceny lokalnej.",
    )
    parser.add_argument(
        "--export-site-json",
        default=None,
        help="Opcjonalna ścieżka do pliku deals.json dla publicznej strony z okazjami (GitHub Pages).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Szczegółowe logowanie (DEBUG).",
    )
    return parser


def _resolve_mode(args: argparse.Namespace) -> ScanMode:
    if args.seed:
        return "seed"
    if args.dry_run:
        return "dry-run"
    if args.healthcheck:
        return "healthcheck"
    return "once"


def main(argv: list[str] | None = None) -> int:
    load_dotenv_file()
    parser = build_parser()
    args = parser.parse_args(argv)

    log_level_name = "DEBUG" if args.verbose else os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level_name, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    mode = _resolve_mode(args)
    db_path = Path(args.db or os.getenv("SCANNER_DB_PATH", "data/scanner.db"))
    app_config = load_app_config(config_dir=args.config_dir, stores_file=args.stores_file)

    with ScannerDatabase(db_path) as db:
        pipeline = ScannerPipeline(app_config, db)
        summary, deals = asyncio.run(
            pipeline.run(
                mode=mode,
                store_filter=args.store,
                allow_remote_fx=not args.offline,
                allow_remote_ai=not args.offline,
            )
        )

    if args.export_site_json and mode in {"once", "dry-run"}:
        export_public_deals_json(
            pipeline.last_evaluated_deals or deals,
            args.export_site_json,
            showcase_items=pipeline.last_showcase_items,
            stores_count=summary.stores_total,
        )

    print(
        f"Zakończono tryb={summary.mode} w {summary.duration_seconds:.2f}s | "
        f"sklepy: {summary.stores_scanned}/{summary.stores_total} "
        f"(304: {summary.stores_not_modified}, cooldown: {summary.stores_skipped_cooldown}, "
        f"blokady: {summary.stores_blocked}, błędy: {summary.stores_failed}) | "
        f"oferty: {summary.offers_fetched} | kandydaci Etap A: {summary.candidates_stage_a} | "
        f"Vinted (realne ceny): {summary.vinted_enriched} | "
        f"alerty: {summary.alerts_sent} (duplikaty: {summary.alerts_deduplicated}, limit: {summary.alerts_capped})"
    )

    if mode == "dry-run" and deals:
        print("\n--- PODGLĄD KANDYDATÓW (DRY-RUN) ---")
        for idx, deal in enumerate(deals, start=1):
            c = deal.candidate
            ev = deal.evaluation
            print(
                f"{idx}. [{c.deal_type.value}] {c.canonical_brand} — {c.offer.title} "
                f"| koszt: {c.total_cost_pln:.2f} PLN | Vinted: "
                f"{ev.estimated_vinted_min_pln:.0f}-{ev.estimated_vinted_max_pln:.0f} PLN "
                f"(~{deal.return_multiplier:.2f}x) | AI: {ev.verdict} ({ev.provider}) "
                f"| rozmiary: {', '.join(c.available_sizes)}"
            )

    return 0


if __name__ == "__main__":
    sys.exit(main())
