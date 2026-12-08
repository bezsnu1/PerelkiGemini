"""Obsługa bazy SQLite: historia cen, deduplikacja alertów, cache AI, healthcheck i kursy FX."""

from __future__ import annotations

import json
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from scanner.models import AIEvaluation, PriceHistoryStats, StoreHealthRecord

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id TEXT NOT NULL,
    product_key TEXT NOT NULL,
    sku TEXT,
    brand TEXT NOT NULL,
    title TEXT NOT NULL,
    price_pln REAL NOT NULL,
    original_price_pln REAL,
    currency TEXT NOT NULL,
    raw_price REAL NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_price_history_lookup
    ON price_history (store_id, product_key, observed_at DESC);

CREATE TABLE IF NOT EXISTS sent_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id TEXT NOT NULL,
    product_key TEXT NOT NULL,
    sku TEXT,
    deal_type TEXT NOT NULL,
    price_pln REAL NOT NULL,
    total_cost_pln REAL NOT NULL,
    sizes_json TEXT NOT NULL,
    verdict TEXT NOT NULL,
    ai_provider TEXT NOT NULL,
    sent_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sent_alerts_lookup
    ON sent_alerts (store_id, product_key, sent_at DESC);

CREATE INDEX IF NOT EXISTS idx_sent_alerts_recent
    ON sent_alerts (sent_at DESC);

CREATE TABLE IF NOT EXISTS ai_cache (
    cache_key TEXT PRIMARY KEY,
    brand TEXT NOT NULL,
    sku TEXT,
    title TEXT NOT NULL,
    price_pln REAL NOT NULL,
    verdict TEXT NOT NULL,
    estimated_vinted_min_pln REAL NOT NULL,
    estimated_vinted_max_pln REAL NOT NULL,
    sell_speed TEXT NOT NULL,
    confidence INTEGER NOT NULL,
    reason_pl TEXT NOT NULL,
    provider TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_cache_created
    ON ai_cache (created_at DESC);

CREATE TABLE IF NOT EXISTS store_health (
    store_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    last_run_at TEXT,
    last_success_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    cooldown_until TEXT,
    last_error TEXT,
    etag TEXT,
    last_modified TEXT,
    offers_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS fx_rates (
    currency TEXT PRIMARY KEY,
    rate_to_pln REAL NOT NULL,
    effective_date TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    source TEXT NOT NULL
);

-- Cache realnych cen z Vinted PL (klucz: zapytanie, np. SKU). TTL sprawdzany przy odczycie.
CREATE TABLE IF NOT EXISTS vinted_prices (
    query TEXT PRIMARY KEY,
    median_pln REAL NOT NULL,
    min_pln REAL NOT NULL,
    max_pln REAL NOT NULL,
    offers_count INTEGER NOT NULL,
    currency TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
"""


def _iso_now(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class ScannerDatabase:
    """Synchroniczna, lekka warstwa SQLite zoptymalizowana pod zapis na branchu `state`."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=DELETE;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ScannerDatabase:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Kursy walut (fx_rates)
    # ------------------------------------------------------------------
    def get_fx_rate(self, currency: str) -> tuple[float, datetime, str] | None:
        row = self._conn.execute(
            "SELECT rate_to_pln, fetched_at, source FROM fx_rates WHERE currency = ?",
            (currency.upper(),),
        ).fetchone()
        if row is None:
            return None
        fetched_at = _parse_iso(row["fetched_at"])
        if fetched_at is None:
            return None
        return float(row["rate_to_pln"]), fetched_at, str(row["source"])

    def upsert_fx_rate(
        self,
        currency: str,
        rate_to_pln: float,
        effective_date: str,
        source: str,
        now: datetime | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO fx_rates (currency, rate_to_pln, effective_date, fetched_at, source)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(currency) DO UPDATE SET
                rate_to_pln = excluded.rate_to_pln,
                effective_date = excluded.effective_date,
                fetched_at = excluded.fetched_at,
                source = excluded.source
            """,
            (currency.upper(), float(rate_to_pln), effective_date, _iso_now(now), source),
        )
        self._conn.commit()

    def list_fx_rates(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT currency, rate_to_pln, effective_date, fetched_at, source FROM fx_rates ORDER BY currency"
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Cache realnych cen Vinted (vinted_prices)
    # ------------------------------------------------------------------
    def get_vinted_prices(
        self, query: str, *, ttl_hours: int = 24, now: datetime | None = None
    ) -> Any | None:
        """Zwraca zapisane statystyki cen Vinted dla zapytania (None po wygaśnięciu TTL).

        Zwracany typ to VintedPriceStats — importowany lokalnie, żeby uniknąć
        cyklicznego importu (db nie zależy od core).
        """
        from scanner.core.vinted_prices import VintedPriceStats

        row = self._conn.execute(
            "SELECT * FROM vinted_prices WHERE query = ?",
            (query,),
        ).fetchone()
        if row is None:
            return None
        fetched_at = _parse_iso(row["fetched_at"])
        current = now or datetime.now(timezone.utc)
        if fetched_at is None or (current - fetched_at) > timedelta(hours=ttl_hours):
            return None
        return VintedPriceStats(
            query=str(row["query"]),
            median_pln=float(row["median_pln"]),
            min_pln=float(row["min_pln"]),
            max_pln=float(row["max_pln"]),
            offers_count=int(row["offers_count"]),
            currency=str(row["currency"]),
            source=str(row["source"]),
        )

    def save_vinted_prices(self, stats: Any, now: datetime | None = None) -> None:
        self._conn.execute(
            """
            INSERT INTO vinted_prices (
                query, median_pln, min_pln, max_pln, offers_count,
                currency, source, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(query) DO UPDATE SET
                median_pln = excluded.median_pln,
                min_pln = excluded.min_pln,
                max_pln = excluded.max_pln,
                offers_count = excluded.offers_count,
                currency = excluded.currency,
                source = excluded.source,
                fetched_at = excluded.fetched_at
            """,
            (
                stats.query,
                float(stats.median_pln),
                float(stats.min_pln),
                float(stats.max_pln),
                int(stats.offers_count),
                stats.currency,
                stats.source,
                _iso_now(now),
            ),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Historia cen (price_history)
    # ------------------------------------------------------------------
    def record_price_observation(
        self,
        *,
        store_id: str,
        product_key: str,
        sku: str | None,
        brand: str,
        title: str,
        price_pln: float,
        original_price_pln: float | None,
        currency: str,
        raw_price: float,
        observed_at: datetime | None = None,
        commit: bool = True,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO price_history (
                store_id, product_key, sku, brand, title,
                price_pln, original_price_pln, currency, raw_price, observed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                store_id,
                product_key,
                sku,
                brand,
                title,
                float(price_pln),
                float(original_price_pln) if original_price_pln is not None else None,
                currency.upper(),
                float(raw_price),
                _iso_now(observed_at),
            ),
        )
        if commit:
            self._conn.commit()

    def commit(self) -> None:
        self._conn.commit()

    def get_price_history_stats(
        self,
        store_id: str,
        product_key: str,
        *,
        days: int = 30,
        currency: str | None = None,
        now: datetime | None = None,
    ) -> PriceHistoryStats:
        cutoff = _iso_now((now or datetime.now(timezone.utc)) - timedelta(days=days))
        if currency:
            rows = self._conn.execute(
                """
                SELECT price_pln, observed_at
                FROM price_history
                WHERE store_id = ? AND product_key = ? AND UPPER(currency) = ? AND observed_at >= ?
                ORDER BY observed_at DESC
                """,
                (store_id, product_key, currency.upper(), cutoff),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT price_pln, observed_at
                FROM price_history
                WHERE store_id = ? AND product_key = ? AND observed_at >= ?
                ORDER BY observed_at DESC
                """,
                (store_id, product_key, cutoff),
            ).fetchall()
        if not rows:
            return PriceHistoryStats()
        prices = [float(r["price_pln"]) for r in rows]
        distinct_days = len({str(r["observed_at"])[:10] for r in rows if r["observed_at"]})
        return PriceHistoryStats(
            sample_count=len(prices),
            distinct_days=distinct_days,
            median_30d_pln=round(statistics.median(prices), 2),
            min_30d_pln=round(min(prices), 2),
            max_30d_pln=round(max(prices), 2),
            last_price_pln=round(prices[0], 2),
        )

    def purge_mismatched_currency_history(
        self,
        store_currencies: dict[str, str | set[str]],
    ) -> int:
        """Usuwa stare obserwacje w błędnej walucie po zmianie konfiguracji lub waluty Shopify Markets."""
        deleted = 0
        for store_id, expected in store_currencies.items():
            allowed = (
                {c.upper() for c in expected}
                if isinstance(expected, set)
                else {expected.upper()}
            )
            placeholders = ",".join("?" for _ in allowed)
            cur = self._conn.execute(
                f"DELETE FROM price_history WHERE store_id = ? AND UPPER(currency) NOT IN ({placeholders})",
                (store_id, *sorted(allowed)),
            )
            deleted += cur.rowcount or 0
        if deleted > 0:
            self._conn.commit()
        return deleted

    def get_cross_store_market_stats(
        self,
        sku: str | None,
        *,
        exclude_store_id: str,
        days: int = 30,
        now: datetime | None = None,
    ) -> tuple[float | None, int]:
        """Zwraca medianę ceny (PLN) i liczbę INNYCH sklepów dla tego samego SKU z ostatnich N dni."""
        if not sku or not sku.strip():
            return None, 0
        cutoff = _iso_now((now or datetime.now(timezone.utc)) - timedelta(days=days))
        rows = self._conn.execute(
            """
            SELECT store_id, AVG(price_pln) AS avg_price
            FROM price_history
            WHERE UPPER(sku) = ? AND store_id != ? AND observed_at >= ?
            GROUP BY store_id
            """,
            (sku.strip().upper(), exclude_store_id, cutoff),
        ).fetchall()
        if not rows:
            return None, 0
        store_prices = [float(r["avg_price"]) for r in rows]
        return round(statistics.median(store_prices), 2), len(store_prices)

    def prune_old_records(self, *, history_days: int = 60, alerts_days: int = 30) -> None:
        now = datetime.now(timezone.utc)
        hist_cutoff = _iso_now(now - timedelta(days=history_days))
        alert_cutoff = _iso_now(now - timedelta(days=alerts_days))
        self._conn.execute("DELETE FROM price_history WHERE observed_at < ?", (hist_cutoff,))
        self._conn.execute("DELETE FROM sent_alerts WHERE sent_at < ?", (alert_cutoff,))
        self._conn.commit()

    # ------------------------------------------------------------------
    # Deduplikacja i zapis wysłanych alertów (sent_alerts)
    # ------------------------------------------------------------------
    def should_send_alert(
        self,
        *,
        store_id: str,
        product_key: str,
        total_cost_pln: float,
        available_sizes: list[str],
        dedup_days: int = 7,
        price_drop_pct: float = 10.0,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """Sprawdza deduplikację 7-dniową z wyjątkami: spadek ceny >=10% lub nowy rozmiar."""
        cutoff = _iso_now((now or datetime.now(timezone.utc)) - timedelta(days=dedup_days))
        row = self._conn.execute(
            """
            SELECT total_cost_pln, sizes_json, sent_at
            FROM sent_alerts
            WHERE store_id = ? AND product_key = ? AND sent_at >= ?
            ORDER BY sent_at DESC
            LIMIT 1
            """,
            (store_id, product_key, cutoff),
        ).fetchone()
        if row is None:
            return True, "new_alert"

        prev_cost = float(row["total_cost_pln"])
        if prev_cost > 0:
            drop_pct = ((prev_cost - total_cost_pln) / prev_cost) * 100.0
            if drop_pct >= price_drop_pct:
                return True, f"price_drop_{drop_pct:.1f}pct"

        try:
            prev_sizes = set(json.loads(row["sizes_json"]))
        except (ValueError, TypeError):
            prev_sizes = set()
        new_sizes = set(available_sizes) - prev_sizes
        if new_sizes:
            return True, f"new_sizes:{','.join(sorted(new_sizes))}"

        return False, "duplicate_within_window"

    def record_sent_alert(
        self,
        *,
        store_id: str,
        product_key: str,
        sku: str | None,
        deal_type: str,
        price_pln: float,
        total_cost_pln: float,
        available_sizes: list[str],
        verdict: str,
        ai_provider: str,
        sent_at: datetime | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO sent_alerts (
                store_id, product_key, sku, deal_type, price_pln,
                total_cost_pln, sizes_json, verdict, ai_provider, sent_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                store_id,
                product_key,
                sku,
                deal_type,
                float(price_pln),
                float(total_cost_pln),
                json.dumps(available_sizes, ensure_ascii=False),
                verdict,
                ai_provider,
                _iso_now(sent_at),
            ),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Cache ocen AI (ai_cache)
    # ------------------------------------------------------------------
    def get_ai_cache(
        self,
        cache_key: str,
        *,
        ttl_days: int = 7,
        now: datetime | None = None,
    ) -> AIEvaluation | None:
        cutoff = _iso_now((now or datetime.now(timezone.utc)) - timedelta(days=ttl_days))
        row = self._conn.execute(
            """
            SELECT verdict, estimated_vinted_min_pln, estimated_vinted_max_pln,
                   sell_speed, confidence, reason_pl, provider
            FROM ai_cache
            WHERE cache_key = ? AND created_at >= ?
            """,
            (cache_key, cutoff),
        ).fetchone()
        if row is None:
            return None
        return AIEvaluation(
            verdict=row["verdict"],
            estimated_vinted_min_pln=float(row["estimated_vinted_min_pln"]),
            estimated_vinted_max_pln=float(row["estimated_vinted_max_pln"]),
            sell_speed=row["sell_speed"],
            confidence=int(row["confidence"]),
            reason_pl=str(row["reason_pl"]),
            provider=str(row["provider"]),
            cached=True,
        )

    def save_ai_cache(
        self,
        *,
        cache_key: str,
        brand: str,
        sku: str | None,
        title: str,
        price_pln: float,
        evaluation: AIEvaluation,
        now: datetime | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO ai_cache (
                cache_key, brand, sku, title, price_pln,
                verdict, estimated_vinted_min_pln, estimated_vinted_max_pln,
                sell_speed, confidence, reason_pl, provider, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                verdict = excluded.verdict,
                estimated_vinted_min_pln = excluded.estimated_vinted_min_pln,
                estimated_vinted_max_pln = excluded.estimated_vinted_max_pln,
                sell_speed = excluded.sell_speed,
                confidence = excluded.confidence,
                reason_pl = excluded.reason_pl,
                provider = excluded.provider,
                created_at = excluded.created_at
            """,
            (
                cache_key,
                brand,
                sku,
                title,
                float(price_pln),
                evaluation.verdict,
                float(evaluation.estimated_vinted_min_pln),
                float(evaluation.estimated_vinted_max_pln),
                evaluation.sell_speed,
                int(evaluation.confidence),
                evaluation.reason_pl,
                evaluation.provider,
                _iso_now(now),
            ),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Kondycja sklepów i cooldown (store_health)
    # ------------------------------------------------------------------
    def get_store_health(self, store_id: str) -> StoreHealthRecord | None:
        row = self._conn.execute(
            "SELECT * FROM store_health WHERE store_id = ?",
            (store_id,),
        ).fetchone()
        if row is None:
            return None
        return StoreHealthRecord(
            store_id=row["store_id"],
            status=row["status"],
            last_run_at=_parse_iso(row["last_run_at"]),
            last_success_at=_parse_iso(row["last_success_at"]),
            consecutive_failures=int(row["consecutive_failures"]),
            cooldown_until=_parse_iso(row["cooldown_until"]),
            last_error=row["last_error"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            offers_count=int(row["offers_count"]),
        )

    def is_store_on_cooldown(
        self,
        store_id: str,
        now: datetime | None = None,
    ) -> tuple[bool, datetime | None]:
        health = self.get_store_health(store_id)
        if health is None or health.cooldown_until is None:
            return False, None
        current = now or datetime.now(timezone.utc)
        if health.cooldown_until > current:
            return True, health.cooldown_until
        return False, None

    def mark_store_success(
        self,
        store_id: str,
        *,
        offers_count: int,
        not_modified: bool = False,
        etag: str | None = None,
        last_modified: str | None = None,
        now: datetime | None = None,
    ) -> None:
        prev = self.get_store_health(store_id)
        ts = _iso_now(now)
        status = "not_modified" if not_modified else "ok"
        final_etag = etag if etag is not None else (prev.etag if prev else None)
        final_lm = last_modified if last_modified is not None else (prev.last_modified if prev else None)
        final_offers = prev.offers_count if (not_modified and prev) else offers_count

        self._conn.execute(
            """
            INSERT INTO store_health (
                store_id, status, last_run_at, last_success_at,
                consecutive_failures, cooldown_until, last_error,
                etag, last_modified, offers_count
            ) VALUES (?, ?, ?, ?, 0, NULL, NULL, ?, ?, ?)
            ON CONFLICT(store_id) DO UPDATE SET
                status = excluded.status,
                last_run_at = excluded.last_run_at,
                last_success_at = excluded.last_success_at,
                consecutive_failures = 0,
                cooldown_until = NULL,
                last_error = NULL,
                etag = excluded.etag,
                last_modified = excluded.last_modified,
                offers_count = excluded.offers_count
            """,
            (store_id, status, ts, ts, final_etag, final_lm, final_offers),
        )
        self._conn.commit()

    def mark_store_cooldown(
        self,
        store_id: str,
        *,
        cooldown_hours: float,
        reason: str,
        now: datetime | None = None,
    ) -> datetime:
        current = now or datetime.now(timezone.utc)
        until = current + timedelta(hours=cooldown_hours)
        prev = self.get_store_health(store_id)
        failures = (prev.consecutive_failures if prev else 0) + 1
        last_success = _iso_now(prev.last_success_at) if (prev and prev.last_success_at) else None

        self._conn.execute(
            """
            INSERT INTO store_health (
                store_id, status, last_run_at, last_success_at,
                consecutive_failures, cooldown_until, last_error,
                etag, last_modified, offers_count
            ) VALUES (?, 'cooldown', ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(store_id) DO UPDATE SET
                status = 'cooldown',
                last_run_at = excluded.last_run_at,
                consecutive_failures = excluded.consecutive_failures,
                cooldown_until = excluded.cooldown_until,
                last_error = excluded.last_error
            """,
            (
                store_id,
                _iso_now(current),
                last_success,
                failures,
                _iso_now(until),
                reason[:500],
                prev.etag if prev else None,
                prev.last_modified if prev else None,
                prev.offers_count if prev else 0,
            ),
        )
        self._conn.commit()
        return until

    def mark_store_error(
        self,
        store_id: str,
        *,
        error: str,
        now: datetime | None = None,
    ) -> None:
        current = now or datetime.now(timezone.utc)
        prev = self.get_store_health(store_id)
        failures = (prev.consecutive_failures if prev else 0) + 1
        last_success = _iso_now(prev.last_success_at) if (prev and prev.last_success_at) else None

        self._conn.execute(
            """
            INSERT INTO store_health (
                store_id, status, last_run_at, last_success_at,
                consecutive_failures, cooldown_until, last_error,
                etag, last_modified, offers_count
            ) VALUES (?, 'error', ?, ?, ?, NULL, ?, ?, ?, ?)
            ON CONFLICT(store_id) DO UPDATE SET
                status = 'error',
                last_run_at = excluded.last_run_at,
                consecutive_failures = excluded.consecutive_failures,
                last_error = excluded.last_error
            """,
            (
                store_id,
                _iso_now(current),
                last_success,
                failures,
                error[:500],
                prev.etag if prev else None,
                prev.last_modified if prev else None,
                prev.offers_count if prev else 0,
            ),
        )
        self._conn.commit()

    def list_store_health(self) -> list[StoreHealthRecord]:
        rows = self._conn.execute("SELECT * FROM store_health ORDER BY store_id").fetchall()
        return [
            StoreHealthRecord(
                store_id=row["store_id"],
                status=row["status"],
                last_run_at=_parse_iso(row["last_run_at"]),
                last_success_at=_parse_iso(row["last_success_at"]),
                consecutive_failures=int(row["consecutive_failures"]),
                cooldown_until=_parse_iso(row["cooldown_until"]),
                last_error=row["last_error"],
                etag=row["etag"],
                last_modified=row["last_modified"],
                offers_count=int(row["offers_count"]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Statystyki do dziennego --healthcheck (ostatnie 24h)
    # ------------------------------------------------------------------
    def get_24h_health_stats(self, now: datetime | None = None) -> dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        since = _iso_now(current - timedelta(hours=24))

        deal_rows = self._conn.execute(
            """
            SELECT deal_type, COUNT(*) AS cnt
            FROM sent_alerts
            WHERE sent_at >= ?
            GROUP BY deal_type
            """,
            (since,),
        ).fetchall()
        deals_by_type = {str(r["deal_type"]): int(r["cnt"]) for r in deal_rows}

        provider_rows = self._conn.execute(
            """
            SELECT provider, COUNT(*) AS cnt
            FROM ai_cache
            WHERE created_at >= ?
            GROUP BY provider
            ORDER BY cnt DESC
            """,
            (since,),
        ).fetchall()
        ai_providers = {str(r["provider"]): int(r["cnt"]) for r in provider_rows}

        if not ai_providers:
            alert_providers = self._conn.execute(
                """
                SELECT ai_provider, COUNT(*) AS cnt
                FROM sent_alerts
                WHERE sent_at >= ?
                GROUP BY ai_provider
                ORDER BY cnt DESC
                """,
                (since,),
            ).fetchall()
            ai_providers = {str(r["ai_provider"]): int(r["cnt"]) for r in alert_providers}

        price_obs_count = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM price_history WHERE observed_at >= ?",
                (since,),
            ).fetchone()[0]
        )

        return {
            "alerts_24h_total": sum(deals_by_type.values()),
            "deals_by_type": deals_by_type,
            "ai_providers_24h": ai_providers,
            "price_observations_24h": price_obs_count,
            "fx_rates": self.list_fx_rates(),
        }
