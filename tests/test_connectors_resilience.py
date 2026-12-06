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
