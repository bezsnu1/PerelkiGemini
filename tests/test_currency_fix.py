"""Testy regresyjne poprawki walutowej (perelki-fix-v2).

Dotyczą zgłoszonego błędu: oferta 117 EUR była pokazywana jako ~134 PLN
(117 potraktowane jak PLN + ~17 PLN wysyłki) zamiast ~503 PLN.

Testy zakładają, że zastosowano PATCH.md z tego deliverable:
- ``parse_price_with_currency`` w ``scanner/connectors/base.py``,
- wykrywanie waluty ze źródła w konektorach feed/html (Shopify ma już
  wykrywanie ``cart_currency`` od commita e0ef8c6 na mainie),
- strażnik rozsądnych kursów i koniec cichego fallbacku 1.0
  w ``scanner/core/currency.py``.

Uruchomienie: ``python -m pytest tests/test_currency_fix.py -v``
"""

from __future__ import annotations

import httpx
import pytest

from scanner.config import CurrencySettings
from scanner.connectors.base import parse_price, parse_price_with_currency
from scanner.connectors.feed import FeedConnector
from scanner.connectors.shopify import ShopifyConnector
from scanner.core.currency import CurrencyConverter
from scanner.models import StoreConfig
from scanner.storage.db import ScannerDatabase

FULL_FALLBACK = {
    "PLN": 1.0,
    "EUR": 4.30,
    "GBP": 5.05,
    "DKK": 0.58,
    "SEK": 0.38,
    "NOK": 0.37,
    "USD": 4.05,
    "CHF": 4.55,
    "CZK": 0.17,
}


def test_117_eur_is_about_503_pln_not_134(offline_currency: CurrencyConverter) -> None:
    """117 EUR przy kursie 4,30 + wysyłka 16,99 EUR (Outlet46) = 576,16 PLN."""
    price_pln, ship_pln, total_pln = offline_currency.calculate_total_cost_pln(
        price=117.0,
        currency="EUR",
        shipping_to_pl=16.99,
        free_shipping_from=None,
    )
    assert price_pln == pytest.approx(503.10)
    assert ship_pln == pytest.approx(73.06)
    assert total_pln == pytest.approx(576.16)
    # To jest dokładnie ten błąd, który zgłosił użytkownik:
    assert total_pln != pytest.approx(134.0, abs=1.0)
    assert total_pln > 500.0


def test_gbp_dkk_sek_nok_conversion(offline_currency: CurrencyConverter) -> None:
    assert offline_currency.to_pln(89.95, "GBP") == pytest.approx(454.25)
    assert offline_currency.to_pln(117.0, "DKK") == pytest.approx(67.86)
    assert offline_currency.to_pln(117.0, "SEK") == pytest.approx(44.46)
    assert offline_currency.to_pln(117.0, "NOK") == pytest.approx(43.29)
    assert offline_currency.to_pln(117.0, "USD") == pytest.approx(473.85)
    assert offline_currency.to_pln(117.0, "CHF") == pytest.approx(532.35)
    assert offline_currency.to_pln(117.0, "CZK") == pytest.approx(19.89)


def test_parse_price_with_currency_formats() -> None:
    assert parse_price_with_currency("117,00 €") == (117.0, "EUR")
    assert parse_price_with_currency("EUR 117,00") == (117.0, "EUR")
    assert parse_price_with_currency("£89.95") == (89.95, "GBP")
    assert parse_price_with_currency("89.95 GBP") == (89.95, "GBP")
    assert parse_price_with_currency("1 299,00") == (1299.0, None)
    assert parse_price_with_currency("1 299,00 zł") == (1299.0, "PLN")
    assert parse_price_with_currency("1 299,00 PLN") == (1299.0, "PLN")
    assert parse_price_with_currency("79.95 USD") == (79.95, "USD")
    assert parse_price_with_currency("1 299,00 Kč") == (1299.0, "CZK")
    # "kr" jest niejednoznaczne (DKK/SEK/NOK) — cena tak, waluta nie.
    assert parse_price_with_currency("299 kr") == (299.0, None)
    assert parse_price_with_currency(None) == (None, None)
    assert parse_price_with_currency("") == (None, None)
    assert parse_price_with_currency("za darmo") == (None, None)


def test_parse_price_still_returns_number_only() -> None:
    assert parse_price("117,00 €") == 117.0
    assert parse_price("£89.95") == 89.95
    assert parse_price("1 299,00") == 1299.0


@pytest.mark.asyncio
async def test_nbp_implausible_dkk_mid_is_rejected(db: ScannerDatabase) -> None:
    """NBP tabela A kwotuje DKK za 1 jednostkę (~0,59 PLN, stan 2026-12-08).

    Kurs 57,00 dla DKK oznaczałby dane 'za 100 jednostek' albo śmieci —
    taki kurs NBP musi zostać odrzucony i zastąpiony fallbackiem z YAML,
    a nie zapisany do cache SQLite.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        mids = {
            "/eur/": 4.30,
            "/gbp/": 5.05,
            "/dkk/": 57.00,  # nieprawdopodobne: ~100x za dużo
            "/sek/": 0.38,
            "/nok/": 0.37,
            "/usd/": 4.05,
            "/chf/": 4.55,
            "/czk/": 0.17,
        }
        for path, mid in mids.items():
            if path in url:
                return httpx.Response(
                    200, json={"rates": [{"mid": mid, "effectiveDate": "2026-12-06"}]}
                )
        return httpx.Response(404)

    settings = CurrencySettings(cache_ttl_hours=24, fallback_rates=dict(FULL_FALLBACK))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        conv = CurrencyConverter(settings, storage=db, client=client)
        rates = await conv.refresh_rates()

    assert rates["DKK"] == pytest.approx(0.58)  # fallback, nie 57,00
    assert "nbp" not in conv.sources["DKK"]
    assert rates["EUR"] == pytest.approx(4.30)
    assert conv.sources["EUR"].startswith("nbp:")
    # Odrzucony kurs nie może zatruć cache SQLite.
    assert db.get_fx_rate("DKK") is None or db.get_fx_rate("DKK")[0] == pytest.approx(0.58)


@pytest.mark.asyncio
async def test_missing_fallback_is_never_silently_1_to_1(db: ScannerDatabase) -> None:
    """Gdy NBP nie odpowiada i nie ma kursu fallback dla waluty, konwerter
    NIE może po cichu przyjąć kursu 1.0 (to dokładnie daje '117 EUR = 117 PLN').

    Kurs ma pozostać nieustawiony, a ``to_pln`` ma głośno rzucić ValueError.
    """

    def failing_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    settings = CurrencySettings(
        cache_ttl_hours=24,
        fallback_rates={"PLN": 1.0, "EUR": 4.33},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
        conv = CurrencyConverter(settings, storage=db, client=client)
        rates = await conv.refresh_rates()

    assert rates["EUR"] == pytest.approx(4.33)
    assert rates.get("GBP") is None
    with pytest.raises(ValueError, match="GBP"):
        conv.to_pln(10.0, "GBP")


@pytest.mark.asyncio
async def test_feed_detects_currency_from_price_text() -> None:
    """Feed Google Merchant podaje cenę razem z walutą ('117.00 EUR').

    Wykryta waluta ze źródła wygrywa z deklarowaną w stores.yaml —
    sklep zadeklarowany jako PLN, którego feed jest w EUR, nie może
    przeliczać EUR jak PLN.
    """
    store = StoreConfig(
        id="feed_test_eur",
        name="Feed Test EUR",
        url="https://example.com/feed.xml",
        connector="feed",
        currency="PLN",
        shipping_to_pl=15.0,
        free_shipping_from=250.0,
    )
    rows = [
        {
            "title": "Nike Dunk Low Retro",
            "link": "https://example.com/p/dunk",
            "price": "117.00 EUR",
            "brand": "Nike",
            "id": "feed-1",
            "availability": "in stock",
        }
    ]
    async with httpx.AsyncClient() as client:
        connector = FeedConnector(store=store, client=client)
        offers, items_parsed = connector._build_grouped_offers(iter(rows))

    assert items_parsed == 1
    assert len(offers) == 1
    assert offers[0].price == pytest.approx(117.0)
    assert offers[0].currency == "EUR"


@pytest.mark.asyncio
async def test_shopify_effective_currency_skips_price_multiplier() -> None:
    """Sklep Shopify zadeklarowany jako DKK, którego Markets serwuje ceny
    w EUR, nie może dostać ani kursu DKK, ani mnożnika VAT dla DKK."""
    store = StoreConfig(
        id="shopify_test_dkk",
        name="Shopify Test DKK",
        url="https://demo-boutique.example",
        connector="shopify",
        currency="DKK",
        shipping_to_pl=15.0,
        free_shipping_from=200.0,
        extra={"price_multiplier": 1.19},
    )
    products = [
        {
            "id": 1,
            "title": "Nike Dunk Low Retro",
            "handle": "dunk-low",
            "vendor": "Nike",
            "product_type": "Shoes",
            "tags": [],
            "images": [],
            "options": [{"name": "Size", "position": 1}],
            "variants": [
                {
                    "id": 11,
                    "available": True,
                    "price": "117.00",
                    "compare_at_price": "200.00",
                    "option1": "EU 42",
                    "sku": "DD1391-100",
                }
            ],
        }
    ]
    async with httpx.AsyncClient() as client:
        connector = ShopifyConnector(store=store, client=client)
        offers_eur = connector._products_to_offers(
            products, "https://demo-boutique.example", effective_currency="EUR"
        )
        offers_dkk = connector._products_to_offers(
            products, "https://demo-boutique.example", effective_currency="DKK"
        )

    assert len(offers_eur) == 1
    assert offers_eur[0].currency == "EUR"
    assert offers_eur[0].price == pytest.approx(117.0)  # bez mnożnika 1.19
    assert len(offers_dkk) == 1
    assert offers_dkk[0].currency == "DKK"
    assert offers_dkk[0].price == pytest.approx(139.23)  # 117 * 1.19
