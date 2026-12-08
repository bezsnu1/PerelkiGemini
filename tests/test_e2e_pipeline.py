"""Test end-to-end pełnego pipeline'u na fixtures XML Google Merchant, Shopify JSON i HTML."""

from __future__ import annotations

import json

import httpx
import pytest

from scanner.models import DealType, StoreConfig
from scanner.pipeline import ScannerPipeline
from scanner.storage.db import ScannerDatabase
from tests.conftest import FIXTURES_DIR, build_app_config


@pytest.mark.asyncio
async def test_e2e_xml_shopify_html_pipeline_with_dedup_and_seed(
    monkeypatch: pytest.MonkeyPatch,
    db: ScannerDatabase,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST_TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-e2e")
    monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    stores = [
        StoreConfig(
            id="fixture_xml",
            name="Fixture XML PL",
            url=f"file://{(FIXTURES_DIR / 'google_merchant_feed.xml').as_posix()}",
            connector="feed",
            currency="PLN",
            shipping_to_pl=15.0,
            free_shipping_from=250.0,
        ),
        StoreConfig(
            id="fixture_shopify",
            name="Fixture Shopify EU",
            url=f"file://{(FIXTURES_DIR / 'shopify_products.json').as_posix()}",
            connector="shopify",
            currency="EUR",
            shipping_to_pl=12.0,
            free_shipping_from=180.0,
            extra={"base_public_url": "https://demo-boutique.example"},
        ),
        StoreConfig(
            id="fixture_html",
            name="Fixture HTML PL",
            url=f"file://{(FIXTURES_DIR / 'simple_store.html').as_posix()}",
            connector="html",
            currency="PLN",
            shipping_to_pl=14.0,
            free_shipping_from=299.0,
            extra={
                "base_public_url": "https://demo-outlet.example",
                "selectors": {
                    "product_card": "article.product-card",
                    "title": "h2.product-title",
                    "brand": ".product-brand",
                    "price": ".price-current",
                    "original_price": ".price-old",
                    "url": "a.product-link",
                    "image": "img.product-image",
                    "sizes": ".sizes-list span.size.in-stock",
                    "sku": ".product-sku",
                    "category": ".product-category",
                },
            },
        ),
    ]

    app_cfg = build_app_config(stores)
    app_cfg.rules.telegram.min_interval_seconds = 0.0
    app_cfg.rules.detection.max_price_pln = {}  # w pełnym teście E2E sprawdzamy wszystkie fixtures bez limitu budżetu
    app_cfg.rules.detection.max_total_cost_pln = None  # bez limitu budżetu, jak wyżej
    app_cfg.rules.vinted.enabled = False  # test E2E jest w pełni offline/mock (Vinted testowane w test_vinted_prices.py)

    # Mock NBP
    def fx_handler(request: httpx.Request) -> httpx.Response:
        if "/eur/" in str(request.url):
            return httpx.Response(200, json={"rates": [{"mid": 4.30, "effectiveDate": "2026-12-06"}]})
        return httpx.Response(200, json={"rates": [{"mid": 5.05, "effectiveDate": "2026-12-06"}]})

    # Mock AI (Groq batch JSON)
    ai_calls = 0

    def ai_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        payload = json.loads(user_msg.split("\n", 1)[1])
        evals = []
        for item in payload["candidates"]:
            evals.append(
                {
                    "candidate_id": item["candidate_id"],
                    "verdict": "BUY",
                    "estimated_vinted_min_pln": round(item["total_cost_pln"] * 2.0, 0),
                    "estimated_vinted_max_pln": round(item["total_cost_pln"] * 2.6, 0),
                    "sell_speed": "fast",
                    "confidence": 88,
                    "reason_pl": f"Bardzo atrakcyjna cena zakupu modelu {item['brand']} z dobrą marżą.",
                }
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"evaluations": evals})}}]},
        )

    # Mock Telegram
    sent_messages: list[dict[str, object]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_messages.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_messages)}})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(fx_handler)) as fx_client,
        httpx.AsyncClient(transport=httpx.MockTransport(ai_handler)) as ai_client,
        httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_client,
    ):
        pipeline = ScannerPipeline(
            app_cfg,
            db,
            currency_client=fx_client,
            ai_client=ai_client,
            telegram_client=tg_client,
        )

        # 1. Dry-run znajduje okazje, nie zapisuje bazy i nie wysyła nic na Telegram
        dry_summary, dry_deals = await pipeline.run(mode="dry-run")
        assert dry_summary.stores_scanned == 3
        assert len(dry_deals) >= 6  # Dunk, Samba, Patagonia, NB 2002R, TNF Nuptse, Asics, Salomon
        assert len(sent_messages) == 0

        # Sprawdź grupowanie rozmiarów dla Nike Dunk Low (EU 36 niechodliwy i EU 44 OOS odrzucone!)
        dunk = next(d for d in dry_deals if d.candidate.extracted_sku == "DD1391-100")
        assert dunk.candidate.deal_type == DealType.PRICE_ERROR
        assert dunk.candidate.available_sizes == ["EU 42", "EU 42.5", "EU 43"]

        # Sprawdź konwersję US -> EU dla New Balance 2002R z Shopify (US 9=42.5, US 10=44; US 14 i US 8 OOS odrzucone!)
        nb = next(d for d in dry_deals if d.candidate.extracted_sku == "M2002RDA")
        assert nb.candidate.available_sizes == ["EU 42.5", "EU 44"]

        # Upewnij się, że skarpetki, sznurówki, dziecięce TD i NoName zostały odrzucone w Etapie A
        titles_lower = [d.candidate.offer.title.lower() for d in dry_deals]
        assert not any("socks" in t or "skarpety" in t or "shoelaces" in t for t in titles_lower)
        assert not any("toddler" in t or "(td)" in t for t in titles_lower)
        assert not any("noname" in t for t in titles_lower)

        # 2. Pierwszy realny skan (--once): wysyła zgrupowane alerty i zapisuje historię + ai_cache + sent_alerts
        summary_live, live_deals = await pipeline.run(mode="once")
        assert summary_live.alerts_sent == len(live_deals) >= 6
        assert len(sent_messages) == summary_live.alerts_sent
        assert ai_calls == 2  # 1 batch w dry-run (bez zapisu do bazy) + 1 batch w once (z zapisem do ai_cache)

        # 3. Natychmiastowy drugi skan (--once): AI idzie w 100% z cache (0 nowych wywołań), a alerty są zdeduplikowane
        summary_repeat, repeat_deals = await pipeline.run(mode="once")
        assert ai_calls == 2
        assert summary_repeat.alerts_sent == 0
        assert summary_repeat.alerts_deduplicated >= 1
        assert repeat_deals == []
        assert len(sent_messages) == summary_live.alerts_sent

        # 4. Healthcheck wysyła 1 podsumowanie na Telegram
        hc_summary, _ = await pipeline.run(mode="healthcheck")
        assert hc_summary.alerts_sent == 1
        assert "Dzienny Healthcheck" in str(sent_messages[-1].get("text", ""))


@pytest.mark.asyncio
async def test_seed_mode_records_prices_without_sending_alerts(db: ScannerDatabase) -> None:
    store = StoreConfig(
        id="seed_xml",
        name="Seed XML PL",
        url=f"file://{(FIXTURES_DIR / 'google_merchant_feed.xml').as_posix()}",
        connector="feed",
        currency="PLN",
    )
    app_cfg = build_app_config([store])
    pipeline = ScannerPipeline(app_cfg, db)
    summary, deals = await pipeline.run(mode="seed", allow_remote_fx=False, allow_remote_ai=False)
    assert summary.stores_scanned == 1
    assert summary.alerts_sent == 0
    assert deals == []

    stats = db.get_price_history_stats("seed_xml", "sku:DD1391-100")
    assert stats.sample_count == 1
    assert stats.median_30d_pln == 99.0
