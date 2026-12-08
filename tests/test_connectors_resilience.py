"""Testy odporności konektorów: ETag/304, cooldown po 403/429/Cloudflare, .csv.gz i paginacja Shopify."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import httpx
import pytest

from scanner.connectors import FeedConnector, HtmlConnector, ShopifyConnector, StoreBlockedError
from scanner.models import StoreConfig
from scanner.pipeline import ScannerPipeline
from scanner.storage.db import ScannerDatabase
from tests.conftest import FIXTURES_DIR, build_app_config


@pytest.mark.asyncio
async def test_feed_connector_etag_304_not_modified() -> None:
    seen_if_none_match: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_if_none_match.append(request.headers.get("If-None-Match"))
        if request.headers.get("If-None-Match") == '"v1-etag"':
            return httpx.Response(304, headers={"ETag": '"v1-etag"'})
        xml_bytes = (FIXTURES_DIR / "google_merchant_feed.xml").read_bytes()
        return httpx.Response(
            200,
            content=xml_bytes,
            headers={"ETag": '"v1-etag"', "Content-Type": "application/xml"},
        )

    store = StoreConfig(
        id="xml_store",
        name="XML Store",
        url="https://feed.example/products.xml",
        connector="feed",
        currency="PLN",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        c1 = FeedConnector(store, client, retry_base_delay=0.01)
        r1 = await c1.fetch_offers()
        assert r1.not_modified is False
        assert r1.etag == '"v1-etag"'
        assert len(r1.offers) >= 3

        c2 = FeedConnector(store, client, etag=r1.etag, retry_base_delay=0.01)
        r2 = await c2.fetch_offers()
        assert r2.not_modified is True
        assert r2.offers == []
        assert seen_if_none_match == [None, '"v1-etag"']


@pytest.mark.asyncio
async def test_feed_connector_streams_gzipped_csv() -> None:
    gz_path = FIXTURES_DIR / "affiliate_feed.csv.gz"
    store = StoreConfig(
        id="awin_gz",
        name="Awin GZ",
        url=f"file://{gz_path.as_posix()}",
        connector="feed",
        currency="EUR",
        extra={"format": "csv"},
    )
    async with httpx.AsyncClient() as client:
        connector = FeedConnector(store, client)
        res = await connector.fetch_offers()
        assert res.items_parsed == 3
        assert len(res.offers) == 2
        nb = next(o for o in res.offers if o.sku == "BB550WT1")
        assert len(nb.variants) == 2


@pytest.mark.asyncio
async def test_shopify_connector_pagination() -> None:
    page_calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        page_calls.append(page)
        if page == 1:
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "id": 1,
                            "title": "Carhartt WIP Detroit Jacket I030267",
                            "handle": "detroit-jacket",
                            "vendor": "Carhartt WIP",
                            "product_type": "Jacket",
                            "options": [{"name": "Size", "position": 1}],
                            "variants": [
                                {
                                    "id": 11,
                                    "option1": "L",
                                    "price": "55.00",
                                    "compare_at_price": "220.00",
                                    "available": True,
                                }
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"products": []})

    store = StoreConfig(
        id="shopify_paged",
        name="Shopify Paged",
        url="https://shop.example",
        connector="shopify",
        currency="EUR",
        extra={"collections": ["sale"], "page_limit": 1, "max_pages": 5},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        connector = ShopifyConnector(store, client)
        res = await connector.fetch_offers()
        assert page_calls == [1, 2]
        assert len(res.offers) == 1
        assert res.offers[0].url == "https://shop.example/products/detroit-jacket"


@pytest.mark.asyncio
async def test_cooldown_triggered_after_403_and_429_and_store_skipped(db: ScannerDatabase) -> None:
    calls_403 = 0
    calls_429 = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_403, calls_429
        url = str(request.url)
        if "blocked403.example" in url:
            calls_403 += 1
            return httpx.Response(
                403,
                text="<html><title>Just a moment...</title></html>",
                headers={"Content-Type": "text/html"},
            )
        if "ratelimit429.example" in url:
            calls_429 += 1
            return httpx.Response(429, headers={"Retry-After": "0.01"})
        if "healthy.example" in url:
            return httpx.Response(200, content=json.dumps({"products": []}).encode("utf-8"))
        return httpx.Response(404)

    stores = [
        StoreConfig(
            id="store_403",
            name="Blocked 403",
            url="https://blocked403.example/products.json",
            connector="shopify",
            currency="EUR",
            cooldown_hours=12.0,
        ),
        StoreConfig(
            id="store_429",
            name="RateLimited 429",
            url="https://ratelimit429.example/products.json",
            connector="shopify",
            currency="EUR",
            cooldown_hours=8.0,
        ),
        StoreConfig(
            id="store_ok",
            name="Healthy Store",
            url="https://healthy.example/products.json",
            connector="shopify",
            currency="EUR",
        ),
    ]
    app_cfg = build_app_config(stores)
    app_cfg.rules.scanner.max_retries = 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        pipeline = ScannerPipeline(app_cfg, db, http_client=client, retry_base_delay=0.01)
        summary1, _ = await pipeline.run(mode="once", allow_remote_fx=False, allow_remote_ai=False)
        assert summary1.stores_blocked == 2
        assert summary1.stores_scanned == 1  # izolacja błędów: zdrowy sklep nadal się przeskanował!
        assert calls_403 == 1  # przy 403/Cloudflare brak ponowień i brak obchodzenia!
        assert calls_429 == 2  # 1 próba + 1 retry -> potem cooldown

        assert db.is_store_on_cooldown("store_403")[0] is True
        assert db.is_store_on_cooldown("store_429")[0] is True

        # Kolejny skan: oba sklepy na cooldownie zostają całkowicie pominięte (0 nowych requestów!)
        summary2, _ = await pipeline.run(mode="once", allow_remote_fx=False, allow_remote_ai=False)
        assert summary2.stores_skipped_cooldown == 2
        assert calls_403 == 1
        assert calls_429 == 2


@pytest.mark.asyncio
async def test_html_connector_supports_sku_attr_and_sizes_delimiter() -> None:
    html_doc = """
    <div class="listing-product" data-id="999">
      <button data-sku="CT2302-100"></button>
      <a class="listing-product__link" href="/af1.html"></a>
      <h3 class="listing-product__name">Nike Air Force 1 Low</h3>
      <div class="listing-product__price">299,99 zł</div>
      <div class="listing-product__lowest-price">
        <p>Najniższa cena z 30 dni: 399,99 zł</p>
        <p>Cena pierwsza: 519,99 zł</p>
      </div>
      <div class="listing-product__sizes">42 · 42.5 · 43</div>
    </div>
    """

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_doc)

    store = StoreConfig(
        id="html_delim",
        name="HTML Delim",
        url="https://shop.example/sale",
        connector="html",
        currency="PLN",
        extra={
            "max_pages": 1,
            "selectors": {
                "product_card": "div.listing-product",
                "title": "h3.listing-product__name",
                "price": ".listing-product__price",
                "original_price": ".listing-product__lowest-price p:last-child",
                "url": "a.listing-product__link",
                "sku": "button[data-sku]",
                "sku_attr": "data-sku",
                "sizes": ".listing-product__sizes",
                "sizes_delimiter": "·",
            },
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        connector = HtmlConnector(store, client)
        res = await connector.fetch_offers()
        assert len(res.offers) == 1
        offer = res.offers[0]
        assert offer.sku == "CT2302-100"
        assert offer.price == 299.99
        assert offer.original_price == 519.99
        assert [v.raw_size for v in offer.variants] == ["42", "42.5", "43"]


@pytest.mark.asyncio
async def test_html_connector_page_param_title_attr_and_detail_sizes() -> None:
    requested_urls: list[str] = []

    page1_html = """
    <div class="product-box" data-product-id="p1">
      <a class="product-name" href="/pl/adidas-figc-jy9630" title="MĘSKA BLUZA TRENINGOWA ADIDAS FIGC AERO NIEBIESKA (JY9630)">MĘSKA BLUZA...</a>
      <span class="product-manufacturer-text">ADIDAS</span>
      <p class="product-description">Model należy do kolekcji adidas Originals Italy OG z logo adidas Trefoil.</p>
      <p class="product-detail-price">29,<span class="price-fraction">99</span></p>
      <div class="product-detail-list-price-wrapper">zamiast <del>100,00 €</del></div>
      <img class="product-image" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="https://img.example/jy9630.webp" />
    </div>
    """
    page2_html = """
    <div class="product-box" data-product-id="p2">
      <a class="product-name" href="/pl/adidas-soldout" title="MĘSKA KURTKA ADIDAS SOLDOUT (AB1234)">MĘSKA KURTKA...</a>
      <span class="product-manufacturer-text">ADIDAS</span>
      <p class="product-detail-price">24,99</p>
      <div class="product-detail-list-price-wrapper">zamiast <del>90,00 €</del></div>
    </div>
    """
    detail_p1 = """
    <div class="product-detail-configurator">
      <select>
        <option title="Ta opcja jest obecnie niedostępna.">XS (Niedostępne)</option>
        <option>S</option>
        <option title="Ta opcja jest obecnie niedostępna.">M (Niedostępne)</option>
        <option selected="selected">L</option>
        <option>XL</option>
      </select>
    </div>
    """
    detail_p2 = """
    <div class="product-detail-configurator">
      <select>
        <option title="Ta opcja jest obecnie niedostępna.">M (Niedostępne)</option>
      </select>
    </div>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "/pl/70-90" in url and "p=2" in url:
            return httpx.Response(200, text=page2_html)
        if "/pl/70-90" in url and "p=3" in url:
            return httpx.Response(200, text=page2_html)  # duplikat -> stop paginacji
        if "/pl/70-90" in url:
            return httpx.Response(200, text=page1_html)
        if "/pl/adidas-figc-jy9630" in url:
            return httpx.Response(200, text=detail_p1)
        if "/pl/adidas-soldout" in url:
            return httpx.Response(200, text=detail_p2)
        return httpx.Response(404)

    store = StoreConfig(
        id="picksport_test",
        name="PickSport Test",
        url="https://www.picksport.de/pl/70-90?manufacturer=adidas",
        connector="html",
        currency="EUR",
        shipping_to_pl=5.99,
        rate_limit_rps=50.0,
        extra={
            "max_pages": 4,
            "page_param": "p",
            "selectors": {
                "product_card": "div.product-box",
                "title": "a.product-name",
                "title_attr": "title",
                "brand": ".product-manufacturer-text",
                "price": ".product-detail-price",
                "original_price": ".product-detail-list-price-wrapper del",
                "url": "a.product-name",
                "image": "img.product-image",
                "image_attr": "data-src",
                "description": "p.product-description",
            },
            "detail_sizes": {
                "selector": ".product-detail-configurator select option:not([title])",
                "exclude_substrings": ["niedostępne", "wybierz"],
                "max_fetches": 5,
                "max_raw_price": 50.0,
                "min_discount_pct": 40.0,
            },
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        connector = HtmlConnector(store, client)
        res = await connector.fetch_offers()
        assert len(res.offers) == 2
        figc = next(o for o in res.offers if "JY9630" in o.title)
        assert figc.price == 29.99
        assert figc.original_price == 100.0
        assert figc.image_url == "https://img.example/jy9630.webp"
        assert figc.description and "adidas Originals Italy OG" in figc.description
        assert [v.raw_size for v in figc.variants if v.in_stock] == ["S", "L", "XL"]

        soldout = next(o for o in res.offers if "AB1234" in o.title)
        assert [v.raw_size for v in soldout.variants if v.in_stock] == []
        assert any(v.in_stock is False for v in soldout.variants)
        # Paginacja zatrzymała się po wykryciu powtórzonej strony 3 (brak p=4)
        assert not any("p=4" in u for u in requested_urls)


@pytest.mark.asyncio
async def test_html_connector_stops_pagination_cleanly_on_404_after_page_1() -> None:
    page1_html = """
    <a class="product-item" href="https://shop.example/p/1">
      <span class="name">adidas Handball Spezial</span>
      <span class="price">189,00 zł</span>
      <span class="old">499,00 zł</span>
    </a>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if "page=2" in str(request.url):
            return httpx.Response(404, text="Not found")
        return httpx.Response(200, text=page1_html)

    store = StoreConfig(
        id="rgol_test",
        name="R-GOL Test",
        url="https://shop.example/sale",
        connector="html",
        currency="PLN",
        rate_limit_rps=50.0,
        extra={
            "max_pages": 3,
            "page_param": "page",
            "selectors": {
                "product_card": "a.product-item",
                "title": ".name",
                "price": ".price",
                "original_price": ".old",
            },
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await HtmlConnector(store, client).fetch_offers()
        assert len(res.offers) == 1
        assert res.offers[0].url == "https://shop.example/p/1"


@pytest.mark.asyncio
async def test_shopify_connector_detects_cart_currency_and_skips_multiplier_for_pln() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "naked" in str(request.url):
            return httpx.Response(
                200,
                headers={"Set-Cookie": "cart_currency=EUR; path=/; SameSite=Lax"},
                json={
                    "products": [
                        {
                            "id": 101,
                            "title": 'Air Max 95 SP "Paisley"',
                            "handle": "air-max-95-paisley",
                            "vendor": "Nike",
                            "options": [{"name": "Size", "position": 1}],
                            "variants": [
                                {
                                    "id": 1,
                                    "option1": "38",
                                    "price": "117.00",
                                    "compare_at_price": "195.00",
                                    "sku": "IQ0620-100",
                                    "available": True,
                                }
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            headers={"Set-Cookie": "cart_currency=PLN; path=/; SameSite=Lax"},
            json={
                "products": [
                    {
                        "id": 202,
                        "title": "Patagonia Retro Pile Jacket",
                        "handle": "patagonia-retro-pile",
                        "vendor": "Patagonia",
                        "options": [{"name": "Size", "position": 1}],
                        "variants": [
                            {
                                "id": 2,
                                "option1": "L",
                                "price": "633.00",
                                "compare_at_price": "850.00",
                                "available": True,
                            }
                        ],
                    }
                ]
            },
        )

    naked = StoreConfig(
        id="naked_dkk_cfg",
        name="Naked Copenhagen",
        url="https://naked.example",
        connector="shopify",
        currency="DKK",
        shipping_to_pl=110.0,
        extra={"collections": ["sale"], "max_pages": 1},
    )
    uk_store = StoreConfig(
        id="urban_gbp_cfg",
        name="Urban Industry",
        url="https://urban.example",
        connector="shopify",
        currency="GBP",
        shipping_to_pl=15.0,
        extra={"collections": ["sale"], "max_pages": 1, "price_multiplier": 1.11},
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res_naked = await ShopifyConnector(naked, client).fetch_offers()
        assert len(res_naked.offers) == 1
        assert res_naked.offers[0].currency == "EUR"
        assert res_naked.offers[0].price == 117.0

        res_uk = await ShopifyConnector(uk_store, client).fetch_offers()
        assert len(res_uk.offers) == 1
        assert res_uk.offers[0].currency == "PLN"
        # Gdy Shopify zwrócił już ceny PLN, price_multiplier=1.11 nie może zostać nałożony ponownie
        assert res_uk.offers[0].price == 633.0
