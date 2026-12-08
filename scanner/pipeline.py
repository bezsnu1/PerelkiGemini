"""Główny asynchroniczny pipeline skanera: równoległe skanowanie, Etap A, Etap B, deduplikacja i wysyłka."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Literal

import httpx

from scanner.config import AppConfig, proxy_from_env
from scanner.connectors import StoreBlockedError, create_connector
from scanner.core.ai_evaluator import AIEvaluator
from scanner.core.currency import CurrencyConverter
from scanner.core.detector import StageADetector
from scanner.core.valuation import LocalValuator
from scanner.core.vinted_prices import VintedPriceChecker
from scanner.models import CandidateDeal, ConnectorResult, EvaluatedDeal, RunSummary, StoreConfig
from scanner.notifiers.telegram import TelegramNotifier, format_deal_html, format_healthcheck_html
from scanner.storage.db import ScannerDatabase

logger = logging.getLogger(__name__)

ScanMode = Literal["once", "seed", "dry-run", "healthcheck"]


@dataclass
class _StoreScanOutcome:
    store: StoreConfig
    status: Literal["ok", "not_modified", "cooldown_skip", "blocked", "error"]
    result: ConnectorResult | None = None
    error_message: str | None = None


class ScannerPipeline:
    """Orkiestruje cały przebieg skanera z pełną izolacją błędów per sklep."""

    def __init__(
        self,
        config: AppConfig,
        db: ScannerDatabase,
        *,
        http_client: httpx.AsyncClient | None = None,
        currency_client: httpx.AsyncClient | None = None,
        ai_client: httpx.AsyncClient | None = None,
        telegram_client: httpx.AsyncClient | None = None,
        retry_base_delay: float = 1.0,
    ) -> None:
        self._config = config
        self._db = db
        self._http_client = http_client
        self._currency_client = currency_client
        self._ai_client = ai_client
        self._telegram_client = telegram_client
        self._retry_base_delay = retry_base_delay

        self._currency = CurrencyConverter(
            config.rules.currency,
            storage=db,
            client=currency_client,
        )
        self._valuator = LocalValuator(config.valuation)
        self._detector = StageADetector(config.rules, self._currency, self._valuator)
        self._ai = AIEvaluator(
            config.rules.ai,
            config.rules.detection,
            db=db,
            valuator=self._valuator,
            client=ai_client,
        )
        self._telegram = TelegramNotifier(
            config.rules.telegram,
            client=telegram_client,
        )
        # Realne ceny Vinted PL (darmowe, read-only). Checker tworzy własną
        # sesję (curl_cffi z impersonacją Chrome, gdy dostępny) i cache w SQLite.
        self._vinted = VintedPriceChecker(
            config.rules.vinted,
            db=db,
            fx_rates=dict(config.rules.currency.fallback_rates),
        )
        self.last_evaluated_deals: list[EvaluatedDeal] = []
        self.last_showcase_items: list[dict[str, object]] = []

    async def run(
        self,
        mode: ScanMode = "once",
        *,
        store_filter: str | None = None,
        allow_remote_fx: bool = True,
        allow_remote_ai: bool = True,
    ) -> tuple[RunSummary, list[EvaluatedDeal]]:
        """Uruchamia wybrany tryb pracy: once, seed, dry-run lub healthcheck."""
        started = time.monotonic()
        self.last_evaluated_deals = []
        self.last_showcase_items = []

        if mode == "healthcheck":
            summary = await self._run_healthcheck(started)
            return summary, []

        if allow_remote_fx:
            await self._currency.refresh_rates()

        if mode != "dry-run":
            purged = self._db.purge_mismatched_currency_history(
                {
                    s.id: ({s.currency, "PLN"} if s.connector == "shopify" else s.currency)
                    for s in self._config.stores
                }
            )
            if purged:
                logger.info(
                    "Usunięto %d archiwalnych obserwacji price_history z nieaktualną walutą sklepu.",
                    purged,
                )

        enabled_stores = [
            s
            for s in self._config.stores
            if s.enabled and (store_filter is None or s.id == store_filter)
        ]

        summary = RunSummary(mode=mode, stores_total=len(enabled_stores))
        if not enabled_stores:
            logger.info("Brak włączonych sklepów do przeskanowania.")
            summary.duration_seconds = round(time.monotonic() - started, 2)
            return summary, []

        # 1. Równoległe pobieranie danych ze sklepów (Semaphore + izolacja błędów)
        owns_client = self._http_client is None
        # Nagłówki zwykłej przeglądarki (Chrome + pl-PL). Stary User-Agent
        # "PerelkiGeminiScanner/1.0" przedstawiał skaner jako bota.
        # Proxy TYLKO z env (HTTP_PROXY/HTTPS_PROXY) — domyślnie brak proxy.
        # trust_env=False: httpx potrafi się wywrócić na NO_PROXY ze znakami
        # IPv6 w nawiasach (np. "[::1]" -> InvalidURL); proxy podajemy jawnie.
        proxy = proxy_from_env()
        client = self._http_client or httpx.AsyncClient(
            timeout=self._config.rules.scanner.http_timeout_seconds,
            headers={
                "User-Agent": self._config.rules.scanner.user_agent,
                "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
            proxy=proxy,
            trust_env=False,
            follow_redirects=True,
        )
        try:
            sem = asyncio.Semaphore(self._config.rules.scanner.max_concurrency)
            # Shopify współdzieli limit zapytań per IP na Cloudflare — skanujemy je sekwencyjnie, żeby unikać 429
            shopify_sem = asyncio.Semaphore(1)
            tasks = [
                self._scan_single_store(
                    shopify_sem if store.connector == "shopify" else sem,
                    client,
                    store,
                    post_delay_seconds=0.8 if store.connector == "shopify" else 0.0,
                )
                for store in enabled_stores
            ]
            outcomes = await asyncio.gather(*tasks)
        finally:
            if owns_client:
                await client.aclose()

        # 2. Etap A + zapis historii cen i aktualizacja store_health
        all_candidates: list[CandidateDeal] = []
        is_seed = mode == "seed"
        is_dry_run = mode == "dry-run"
        persist_state = not is_dry_run

        for outcome in outcomes:
            store = outcome.store
            if outcome.status == "cooldown_skip":
                summary.stores_skipped_cooldown += 1
                continue

            if outcome.status == "blocked":
                summary.stores_blocked += 1
                if persist_state:
                    self._db.mark_store_cooldown(
                        store.id,
                        cooldown_hours=store.cooldown_hours,
                        reason=outcome.error_message or "Blokada HTTP 403/429/CAPTCHA",
                    )
                continue

            if outcome.status == "error" or outcome.result is None:
                summary.stores_failed += 1
                if persist_state:
                    self._db.mark_store_error(
                        store.id,
                        error=outcome.error_message or "Nieznany błąd pobierania",
                    )
                continue

            res = outcome.result
            if res.not_modified:
                summary.stores_not_modified += 1
                summary.stores_scanned += 1
                if persist_state:
                    self._db.mark_store_success(
                        store.id,
                        offers_count=0,
                        not_modified=True,
                        etag=res.etag,
                        last_modified=res.last_modified,
                    )
                continue

            summary.stores_scanned += 1
            summary.offers_fetched += len(res.offers)
            if persist_state:
                if res.offers:
                    live_currencies = {o.currency for o in res.offers}
                    self._db.purge_mismatched_currency_history({store.id: live_currencies})
                self._db.mark_store_success(
                    store.id,
                    offers_count=len(res.offers),
                    not_modified=False,
                    etag=res.etag,
                    last_modified=res.last_modified,
                )

            store_candidates = self._detector.process_store_offers(
                store=store,
                offers=res.offers,
                db=self._db,
                record_history=persist_state,
                seed_only=is_seed,
            )
            all_candidates.extend(store_candidates)
            if not is_seed:
                self.last_showcase_items.extend(
                    self._detector.collect_showcase_items(store=store, offers=res.offers)
                )

        summary.candidates_stage_a = len(all_candidates)
        if is_seed or not all_candidates:
            if persist_state:
                self._db.prune_old_records()
            summary.duration_seconds = round(time.monotonic() - started, 2)
            return summary, []

        # Globalne sortowanie i deduplikacja kandydatów między podstronami tego samego sklepu
        # (np. picksport_70_90 i picksport_bestseller albo sportspar_outlet i sportspar_puma),
        # żeby najmocniejsze okazje (najwyższy realny zysk PLN i kluczowe kategorie) trafiały do AI pierwsze.
        deal_priority = {
            "PRICE_ERROR": 0,
            "MEGA_DEAL": 1,
            "RESALE_CANDIDATE": 2,
        }
        core_categories = {"sneakers", "shoes", "jacket", "hoodie", "sweater", "pants"}

        def _cand_profit(c: CandidateDeal) -> float:
            lv = c.local_valuation
            return ((lv.estimated_vinted_min_pln + lv.estimated_vinted_max_pln) / 2.0) - c.total_cost_pln

        all_candidates.sort(
            key=lambda c: (
                deal_priority.get(c.deal_type.value, 9),
                0 if c.category in core_categories else 1,
                -_cand_profit(c),
                -c.prelim_multiplier,
                -c.discount_pct,
            )
        )
        deduped_candidates: list[CandidateDeal] = []
        seen_domain_keys: set[tuple[str, str]] = set()
        seen_urls: set[str] = set()
        for cand in all_candidates:
            host = cand.offer.url.split("://", 1)[-1].split("/", 1)[0].lower()
            norm_url = cand.offer.url.split("?", 1)[0].rstrip("/").lower()
            dom_key = (host, cand.product_key)
            if norm_url in seen_urls or dom_key in seen_domain_keys:
                continue
            seen_urls.add(norm_url)
            seen_domain_keys.add(dom_key)
            deduped_candidates.append(cand)
        all_candidates = deduped_candidates
        summary.candidates_stage_a = len(all_candidates)

        # 2b. Realne ceny Vinted PL (darmowe, read-only, z cache SQLite).
        # Wzbogaca kandydatów prawdziwą medianą ofert z Vinted zamiast samego
        # szacunku z valuation.yaml. Przy braku danych (blokada / za mało ofert)
        # kandydat zostaje z wyceną lokalną — skan nigdy nie pada przez Vinted.
        # W trybie offline (--offline) pomijane.
        if allow_remote_ai:
            try:
                summary.vinted_enriched = await self._vinted.enrich_candidates(
                    all_candidates, allow_remote=allow_remote_ai
                )
                if summary.vinted_enriched:
                    logger.info(
                        "Vinted: wzbogacono %d/%d kandydatów realną medianą cen.",
                        summary.vinted_enriched,
                        len(all_candidates),
                    )
                    # Mnożnik/zysk zmieniły się po urealnieniu wyceny — sortuj ponownie.
                    all_candidates.sort(
                        key=lambda c: (
                            deal_priority.get(c.deal_type.value, 9),
                            0 if c.category in core_categories else 1,
                            -_cand_profit(c),
                            -c.prelim_multiplier,
                            -c.discount_pct,
                        )
                    )
            finally:
                await self._vinted.aclose()

        # 3. Etap B: weryfikacja i wycena przez darmowe AI (z cache i fallbackiem)
        evaluated = await self._ai.evaluate_candidates(
            all_candidates,
            allow_remote_ai=allow_remote_ai,
            write_cache=persist_state,
        )
        self.last_evaluated_deals = [d for d in evaluated if d.should_notify]
        summary.ai_evaluated = len(evaluated)
        summary.ai_providers_used = list(self._ai.providers_used)

        # 4. Bramka werdyktu, sortowanie wg jakości (BUY i najwyższy zysk PLN najpierw),
        # deduplikacja 7d, bezpiecznik per sklep i wysyłka na Telegram
        verdict_rank = {"BUY": 0, "MAYBE": 1, "SKIP": 2}
        evaluated.sort(
            key=lambda d: (
                verdict_rank.get(d.evaluation.verdict, 9),
                deal_priority.get(d.candidate.deal_type.value, 9),
                0 if d.candidate.category in core_categories else 1,
                -d.estimated_profit_pln,
                -d.return_multiplier,
            )
        )
        max_per_store = self._config.rules.scanner.max_alerts_per_store_per_run
        sent_per_store: dict[str, int] = {}
        notified_deals: list[EvaluatedDeal] = []

        for deal in evaluated:
            if not deal.should_notify:
                continue

            store_id = deal.candidate.store.id
            if sent_per_store.get(store_id, 0) >= max_per_store:
                summary.alerts_capped += 1
                logger.info(
                    "Osiągnięto limit max_alerts_per_store_per_run=%d dla sklepu %s.",
                    max_per_store,
                    store_id,
                )
                continue

            should_send, dedup_reason = self._db.should_send_alert(
                store_id=store_id,
                product_key=deal.candidate.product_key,
                total_cost_pln=deal.candidate.total_cost_pln,
                available_sizes=deal.candidate.available_sizes,
                dedup_days=self._config.rules.scanner.dedup_days,
                price_drop_pct=self._config.rules.scanner.dedup_price_drop_pct,
            )
            if not should_send:
                summary.alerts_deduplicated += 1
                logger.debug(
                    "Pominięto duplikat %s/%s (%s).",
                    store_id,
                    deal.candidate.product_key,
                    dedup_reason,
                )
                continue

            if is_dry_run:
                sent_per_store[store_id] = sent_per_store.get(store_id, 0) + 1
                summary.alerts_sent += 1
                notified_deals.append(deal)
                logger.info(
                    "[DRY-RUN] Alert (%s): %s — %s | %.2f PLN (~%.2fx)\n%s",
                    deal.candidate.deal_type.value,
                    deal.candidate.canonical_brand,
                    deal.candidate.offer.title,
                    deal.candidate.total_cost_pln,
                    deal.return_multiplier,
                    format_deal_html(deal),
                )
                continue

            sent_ok = await self._telegram.send_deal(deal)
            if sent_ok:
                sent_per_store[store_id] = sent_per_store.get(store_id, 0) + 1
                summary.alerts_sent += 1
                notified_deals.append(deal)
                self._db.record_sent_alert(
                    store_id=store_id,
                    product_key=deal.candidate.product_key,
                    sku=deal.candidate.extracted_sku,
                    deal_type=deal.candidate.deal_type.value,
                    price_pln=deal.candidate.price_pln,
                    total_cost_pln=deal.candidate.total_cost_pln,
                    available_sizes=deal.candidate.available_sizes,
                    verdict=deal.evaluation.verdict,
                    ai_provider=deal.evaluation.provider,
                )

        if persist_state:
            self._db.prune_old_records()

        summary.duration_seconds = round(time.monotonic() - started, 2)
        return summary, notified_deals

    async def _scan_single_store(
        self,
        sem: asyncio.Semaphore,
        client: httpx.AsyncClient,
        store: StoreConfig,
        *,
        post_delay_seconds: float = 0.0,
    ) -> _StoreScanOutcome:
        on_cooldown, until = self._db.is_store_on_cooldown(store.id)
        if on_cooldown:
            logger.info(
                "Sklep %s jest na cooldownie do %s — pomijam.",
                store.id,
                until.isoformat() if until else "?",
            )
            return _StoreScanOutcome(store=store, status="cooldown_skip")

        health = self._db.get_store_health(store.id)
        connector = create_connector(
            store=store,
            client=client,
            etag=health.etag if health else None,
            last_modified=health.last_modified if health else None,
            max_retries=self._config.rules.scanner.max_retries,
            retry_base_delay=self._retry_base_delay,
        )

        async with sem:
            try:
                res = await connector.fetch_offers()
                return _StoreScanOutcome(
                    store=store,
                    status="not_modified" if res.not_modified else "ok",
                    result=res,
                )
            except StoreBlockedError as exc:
                logger.warning(
                    "Sklep %s zablokowany (%s) — ustawiam cooldown na %.1fh.",
                    store.id,
                    exc.reason,
                    store.cooldown_hours,
                )
                return _StoreScanOutcome(store=store, status="blocked", error_message=exc.reason)
            except Exception as exc:
                logger.exception("Błąd skanowania sklepu %s: %s", store.id, exc)
                return _StoreScanOutcome(store=store, status="error", error_message=str(exc))
            finally:
                if post_delay_seconds > 0 and not store.url.lower().startswith("file://"):
                    await asyncio.sleep(post_delay_seconds)

    async def _run_healthcheck(self, started: float) -> RunSummary:
        health_records = self._db.list_store_health()
        stats_24h = self._db.get_24h_health_stats()
        report_html = format_healthcheck_html(
            stores=self._config.stores,
            health_records=health_records,
            stats_24h=stats_24h,
        )
        sent = await self._telegram.send_html_message(report_html, thread_key="HEALTHCHECK")
        if not sent:
            logger.info("Raport healthcheck (lokalny podgląd):\n%s", report_html)

        enabled_count = sum(1 for s in self._config.stores if s.enabled)
        return RunSummary(
            mode="healthcheck",
            stores_total=enabled_count,
            alerts_sent=1 if sent else 0,
            ai_providers_used=list((stats_24h.get("ai_providers_24h") or {}).keys()),
            duration_seconds=round(time.monotonic() - started, 2),
        )
