"""Testy konwersji walut, pobierania kursów NBP, cache w SQLite i fallbacku."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from scanner.config import CurrencySettings
from scanner.core.currency import CurrencyConverter
from scanner.storage.db import ScannerDatabase


@pytest.mark.asyncio
async def test_nbp_fetch_and_sqlite_cache_reuse(db: ScannerDatabase) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        mock_rates = {
            "/eur/": 4.25,
            "/gbp/": 5.10,
            "/dkk/": 0.57,
            "/sek/": 0.38,
            "/nok/": 0.37,
            "/usd/": 4.05,
            "/chf/": 4.55,
            "/czk/": 0.17,
        }
        for path, mid in mock_rates.items():
            if path in str(request.url):
                return httpx.Response(
                    200,
                    json={"rates": [{"mid": mid, "effectiveDate": "2026-12-06"}]},
                )
        return httpx.Response(404)

    settings = CurrencySettings(cache_ttl_hours=24)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        conv1 = CurrencyConverter(settings, storage=db, client=client)
        rates1 = await conv1.refresh_rates()
        assert rates1["EUR"] == 4.25
        assert rates1["GBP"] == 5.10
        assert rates1["DKK"] == 0.57
        assert rates1["SEK"] == 0.38
        assert rates1["NOK"] == 0.37
        assert rates1["USD"] == 4.05
        assert rates1["CHF"] == 4.55
        assert rates1["CZK"] == 0.17
        assert len(calls) == 8

        # Drugie odświeżenie powinno użyć cache SQLite bez żadnego zapytania HTTP
        conv2 = CurrencyConverter(settings, storage=db, client=client)
        rates2 = await conv2.refresh_rates()
        assert rates2["EUR"] == 4.25
        assert rates2["GBP"] == 5.10
        assert len(calls) == 8
        assert conv2.sources["EUR"].startswith("cache:")


@pytest.mark.asyncio
async def test_nbp_failure_uses_config_fallback_or_stale_cache(db: ScannerDatabase) -> None:
    def failing_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    settings = CurrencySettings(
        cache_ttl_hours=24,
        fallback_rates={"PLN": 1.0, "EUR": 4.33, "GBP": 5.08},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
        conv = CurrencyConverter(settings, storage=db, client=client)
        rates = await conv.refresh_rates()
        assert rates["EUR"] == 4.33
        assert rates["GBP"] == 5.08
        assert conv.sources["EUR"] == "fallback"

        # Dodaj przeterminowany wpis w cache (48h temu) — przy awarii NBP powinien zostać użyty
        old_ts = datetime.now(timezone.utc) - timedelta(hours=48)
        db.upsert_fx_rate("EUR", 4.19, "2026-12-04", "nbp", now=old_ts)
        conv_stale = CurrencyConverter(settings, storage=db, client=client)
        rates_stale = await conv_stale.refresh_rates()
        assert rates_stale["EUR"] == 4.19
        assert conv_stale.sources["EUR"].startswith("stale_cache:")


def test_total_cost_with_free_shipping_threshold(db: ScannerDatabase) -> None:
    settings = CurrencySettings(fallback_rates={"PLN": 1.0, "EUR": 4.30, "GBP": 5.05})
    conv = CurrencyConverter(settings, storage=db)

    # Poniżej progu darmowej wysyłki (50 EUR < 150 EUR -> dolicza 10 EUR wysyłki)
    price_pln, ship_pln, total_pln = conv.calculate_total_cost_pln(
        price=50.0,
        currency="EUR",
        shipping_to_pl=10.0,
        free_shipping_from=150.0,
    )
    assert price_pln == 215.0
    assert ship_pln == 43.0
    assert total_pln == 258.0

    # Powyżej progu darmowej wysyłki (160 EUR >= 150 EUR -> wysyłka 0 PLN)
    price_pln2, ship_pln2, total_pln2 = conv.calculate_total_cost_pln(
        price=160.0,
        currency="EUR",
        shipping_to_pl=10.0,
        free_shipping_from=150.0,
    )
    assert price_pln2 == 688.0
    assert ship_pln2 == 0.0
    assert total_pln2 == 688.0
