"""Testy realnych cen Vinted (scanner/core/vinted_prices.py) — w 100% offline (mock httpx)."""

from __future__ import annotations

import json

import httpx
import pytest

from scanner.config import VintedSettings
from scanner.core.valuation import LocalValuator
from scanner.core.vinted_prices import (
    VintedPriceChecker,
    VintedPriceStats,
    build_price_stats,
    build_query,
    parse_catalog_pln_prices,
    parse_svc_catalogue_prices,
)
from scanner.models import CandidateDeal, DealType
from scanner.storage.db import ScannerDatabase

CATALOG_HTML = """
<html><body>
<div data-testid="product-item-id-111--price-text">134,40&nbsp;PLN</div>
<div data-testid="product-item-id-222--price-text">249,99 PLN</div>
<div data-testid="product-item-id-333--price-text">189,00 PLN</div>
<div data-testid="product-item-id-444--price-text">320,50 PLN</div>
<div data-testid="product-item-id-555--price-text">99,99 PLN</div>
</body></html>
"""

SVC_JSON = {
    "items": [
        {"id": 1, "title": "Nike Dunk Low", "price": {"amount": "37.00", "currency_code": "USD"}},
        {"id": 2, "title": "Nike Dunk Low", "price": {"amount": "23.00", "currency_code": "USD"}},
        {"id": 3, "title": "Nike Dunk Low", "price": {"amount": "45.00", "currency_code": "USD"}},
        {"id": 4, "title": "Nike Dunk Low", "price": {"amount": "30.00", "currency_code": "USD"}},
    ],
    "pagination": {"total_entries": 4},
}


def _settings(**overrides) -> VintedSettings:
    base = {
        "enabled": True,
        "cache_ttl_hours": 24,
        "timeout_seconds": 5.0,
        "min_interval_seconds": 0.0,
        "max_queries_per_run": 20,
        "min_offers": 3,
        "use_curl_cffi": False,  # w testach wymuszamy ścieżkę httpx (mock)
    }
    base.update(overrides)
    return VintedSettings(**base)


def test_parse_catalog_pln_prices() -> None:
    prices = parse_catalog_pln_prices(CATALOG_HTML)
    assert prices == [134.40, 249.99, 189.00, 320.50, 99.99]
    assert parse_catalog_pln_prices("<html>brak ofert</html>") == []
    # Z nagłówkiem pl-PL Vinted renderuje "zł" zamiast "PLN" — to też PLN.
    assert parse_catalog_pln_prices(
        '<div data-testid="product-item-id-1--price-text">179,00 zł</div>'
    ) == [179.00]
    # Ceny w innej walucie / bez PLN nie są brane pod uwagę.
    assert parse_catalog_pln_prices('<span data-testid="product-item-id-1--price-text">50,00 EUR</span>') == []


def test_parse_svc_catalogue_prices_converts_currency() -> None:
    prices = parse_svc_catalogue_prices(SVC_JSON, {"USD": 4.05, "EUR": 4.30})
    assert prices == [149.85, 93.15, 182.25, 121.50]
    assert parse_svc_catalogue_prices({"items": []}, {"USD": 4.05}) == []
    assert parse_svc_catalogue_prices({"items": [{"price": {"amount": "10", "currency_code": "JPY"}}]}, {"USD": 4.05}) == []


def test_build_price_stats_median() -> None:
    stats = build_price_stats([100.0, 200.0, 300.0, 400.0], query="DD1391-100", source="catalog_pl")
    assert stats is not None
    assert stats.median_pln == 250.0
    assert stats.min_pln == 100.0
    assert stats.max_pln == 400.0
    assert stats.offers_count == 4
    assert build_price_stats([], query="X", source="catalog_pl") is None


def test_build_query_prefers_sku() -> None:
    assert build_query("Nike", "Nike Dunk Low Retro", "dd1391-100") == "DD1391-100"
    assert build_query("Nike", "Nike Dunk Low Retro", None) == "Dunk Low Retro"
    assert build_query("adidas", "adidas Samba OG", "") == "Samba OG"


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://www.vinted.pl")


@pytest.mark.asyncio
async def test_get_prices_from_catalog_html(db: ScannerDatabase) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "vinted.pl/catalog" in str(request.url)
        return httpx.Response(200, text=CATALOG_HTML)

    checker = VintedPriceChecker(_settings(), db, http_client=_mock_client(handler))
    stats = await checker.get_prices("Nike", "Nike Dunk Low Retro", "DD1391-100")
    assert stats is not None
    assert stats.median_pln == 189.00
    assert stats.min_pln == 99.99
    assert stats.max_pln == 320.50
    assert stats.offers_count == 5
    assert stats.source == "catalog_pl"
    # Drugie zapytanie o to samo SKU idzie z cache SQLite (handler nie powinien
    # zostać wywołany ponownie — _seen_queries i tak by to zablokowało, więc
    # sprawdzamy cache bezpośrednio).
    cached = db.get_vinted_prices("DD1391-100", ttl_hours=24)
    assert cached is not None and cached.median_pln == 189.00


@pytest.mark.asyncio
async def test_get_prices_falls_back_to_svc_catalogue(db: ScannerDatabase) -> None:
    few_prices_html = '<div data-testid="product-item-id-1--price-text">120,00 PLN</div>'

    def handler(request: httpx.Request) -> httpx.Response:
        if "svc-catalogue" in str(request.url):
            return httpx.Response(200, json=SVC_JSON)
        return httpx.Response(200, text=few_prices_html)

    checker = VintedPriceChecker(_settings(), db, http_client=_mock_client(handler))
    stats = await checker.get_prices("Nike", "Nike Dunk Low Retro", "DD1391-100")
    assert stats is not None
    assert stats.source == "svc_catalogue"
    assert stats.median_pln == pytest.approx(135.68, abs=0.01)  # mediana z [93.15, 121.50, 149.85, 182.25]
    assert stats.offers_count == 4


@pytest.mark.asyncio
async def test_get_prices_falls_back_to_brand_model_query(db: ScannerDatabase) -> None:
    """SKU bez ofert (np. Asics 1201A789-001) -> drugie zapytanie po marce+modelu."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = str(request.url)
        if "1201A789-001" in query:
            return httpx.Response(200, text="<html>brak ofert</html>")
        return httpx.Response(200, text=CATALOG_HTML)

    checker = VintedPriceChecker(_settings(), db, http_client=_mock_client(handler))
    stats = await checker.get_prices("Asics", "Asics Gel-Kayano 14 Cream Black", "1201A789-001")
    assert stats is not None
    assert stats.median_pln == 189.00
    assert stats.offers_count == 5


@pytest.mark.asyncio
async def test_get_prices_returns_none_on_block(db: ScannerDatabase) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Access denied")

    checker = VintedPriceChecker(_settings(), db, http_client=_mock_client(handler))
    assert await checker.get_prices("Nike", "Nike Dunk Low", "DD1391-100") is None


@pytest.mark.asyncio
async def test_get_prices_too_few_offers_returns_none(db: ScannerDatabase) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='<div data-testid="product-item-id-1--price-text">120,00 PLN</div>')

    checker = VintedPriceChecker(_settings(min_offers=3), db, http_client=_mock_client(handler))
    assert await checker.get_prices("Nike", "Nike Dunk Low", "DD1391-100") is None


@pytest.mark.asyncio
async def test_enrich_candidates_overrides_valuation_with_real_median(
    db: ScannerDatabase,
    local_valuator: LocalValuator,
    sample_store,
    sample_offer,
) -> None:
    checker = VintedPriceChecker(_settings(), db)

    async def fake_get_prices(brand, title, sku=None, *, allow_remote=True):
        return VintedPriceStats(
            query="DD1391-100", median_pln=400.0, min_pln=300.0, max_pln=500.0,
            offers_count=12, source="catalog_pl",
        )

    checker.get_prices = fake_get_prices  # type: ignore[method-assign]
    local_val = local_valuator.estimate(
        brand="Nike", title=sample_offer.title, category="sneakers"
    )
    cand = CandidateDeal(
        candidate_id="abc123",
        store=sample_store,
        offer=sample_offer,
        product_key="sku:DD1391-100",
        canonical_brand="Nike",
        extracted_sku="DD1391-100",
        category="sneakers",
        deal_type=DealType.RESALE_CANDIDATE,
        available_sizes=["EU 42", "EU 43"],
        price_pln=110.0,
        shipping_pln=15.0,
        total_cost_pln=125.0,
        local_valuation=local_val,
        prelim_multiplier=3.0,
    )
    enriched = await checker.enrich_candidates([cand])
    assert enriched == 1
    assert cand.vinted_median_pln == 400.0
    assert cand.vinted_offers_count == 12
    assert cand.vinted_source == "catalog_pl"
    # Widełki z realnej mediany ±15%, a nie ze statycznego valuation.yaml.
    assert cand.local_valuation.estimated_vinted_min_pln == 340.0
    assert cand.local_valuation.estimated_vinted_max_pln == 460.0
    assert cand.local_valuation.matched_rule == "vinted:real_median"
    assert cand.prelim_multiplier == pytest.approx(3.2)


def test_vinted_cache_ttl_expires(db: ScannerDatabase) -> None:
    from datetime import datetime, timedelta, timezone

    stats = VintedPriceStats(
        query="DD1391-100", median_pln=200.0, min_pln=150.0, max_pln=250.0,
        offers_count=5, source="catalog_pl",
    )
    db.save_vinted_prices(stats)
    assert db.get_vinted_prices("DD1391-100", ttl_hours=24) is not None
    future = datetime.now(timezone.utc) + timedelta(hours=25)
    assert db.get_vinted_prices("DD1391-100", ttl_hours=24, now=future) is None
    # Zapis nadpisuje (upsert), nie duplikuje.
    db.save_vinted_prices(stats)
    assert db.get_vinted_prices("DD1391-100", ttl_hours=24) is not None


@pytest.mark.asyncio
async def test_vinted_circuit_breaker_stops_after_429(db: ScannerDatabase) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, text="Too Many Requests")

    checker = VintedPriceChecker(_settings(max_queries_per_run=10), db, http_client=_mock_client(handler))
    assert await checker.get_prices("Nike", "Nike Dunk Low", "DD1391-100") is None
    assert await checker.get_prices("adidas", "adidas Samba OG", "B75806") is None
    # Po pierwszym 429 nie wysyła ani zapytania zapasowego, ani kolejnych produktów w tym przebiegu.
    assert calls == 1
