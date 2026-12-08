"""Testy notyfikatora Telegram: HTML, przyciski inline, fallback sendPhoto->sendMessage i retry 429."""

from __future__ import annotations

import json

import httpx
import pytest

from scanner.config import RulesConfig, TelegramSettings
from scanner.core.currency import CurrencyConverter
from scanner.core.detector import StageADetector
from scanner.core.valuation import LocalValuator
from scanner.models import AIEvaluation, EvaluatedDeal, ProductOffer, StoreConfig
from scanner.notifiers.telegram import TelegramNotifier, build_deal_buttons, format_deal_html
from scanner.storage.db import ScannerDatabase


def _make_evaluated_deal(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    sample_offer: ProductOffer,
    db: ScannerDatabase,
) -> EvaluatedDeal:
    detector = StageADetector(rules_config, offline_currency, local_valuator)
    cands = detector.process_store_offers(
        store=sample_store,
        offers=[sample_offer],
        db=db,
        record_history=False,
    )
    return EvaluatedDeal(
        candidate=cands[0],
        evaluation=AIEvaluation(
            verdict="BUY",
            estimated_vinted_min_pln=340.0,
            estimated_vinted_max_pln=460.0,
            sell_speed="fast",
            confidence=91,
            reason_pl="Kultowy model Panda w tej cenie schodzi na Vinted w 1–2 dni.",
            provider="groq",
        ),
    )


def test_format_html_and_inline_buttons(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    sample_offer: ProductOffer,
    db: ScannerDatabase,
) -> None:
    deal = _make_evaluated_deal(
        rules_config, offline_currency, local_valuator, sample_store, sample_offer, db
    )
    html_msg = format_deal_html(deal)
    assert "BŁĄD CENOWY" in html_msg
    assert "DD1391-100" in html_msg
    assert "EU 42, EU 42.5, EU 43" in html_msg
    assert "Groq" in html_msg

    markup = build_deal_buttons(deal)
    all_buttons = [btn for row in markup["inline_keyboard"] for btn in row]
    texts = [b["text"] for b in all_buttons]
    assert any("Kup w sklepie" in t for t in texts)
    assert any("Sprawdź na Vinted" in t for t in texts)
    assert any("StockX" in t for t in texts)
    assert any("Google" in t for t in texts)


def test_format_html_shows_real_vinted_median_when_present(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    sample_offer: ProductOffer,
    db: ScannerDatabase,
) -> None:
    deal = _make_evaluated_deal(
        rules_config, offline_currency, local_valuator, sample_store, sample_offer, db
    )
    # Bez realnych danych karta pokazuje wprost "brak danych".
    assert "brak danych" in format_deal_html(deal)
    # Z realną medianą linia się pojawia.
    deal.candidate.vinted_median_pln = 410.0
    deal.candidate.vinted_offers_count = 12
    html_msg = format_deal_html(deal)
    assert "Realne Vinted" in html_msg
    assert "410 PLN" in html_msg
    assert "12 ofert" in html_msg


@pytest.mark.asyncio
async def test_telegram_send_photo_fallback_and_429_retry(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    sample_offer: ProductOffer,
    db: ScannerDatabase,
) -> None:
    deal = _make_evaluated_deal(
        rules_config, offline_currency, local_valuator, sample_store, sample_offer, db
    )
    methods_called: list[str] = []
    send_msg_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal send_msg_attempts
        method = request.url.path.rsplit("/", 1)[-1]
        methods_called.append(method)
        body = json.loads(request.content.decode("utf-8"))
        assert body["message_thread_id"] == 77

        if method == "sendPhoto":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: failed to get HTTP URL content"})
        if method == "sendMessage":
            send_msg_attempts += 1
            if send_msg_attempts == 1:
                return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 0.01}})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 123}})
        return httpx.Response(404)

    settings = TelegramSettings(
        min_interval_seconds=0.0,
        max_retries=3,
        send_photos=True,
        threads={"PRICE_ERROR": 77},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = TelegramNotifier(
            settings,
            bot_token="123:TEST",
            chat_id="-100999",
            client=client,
        )
        ok = await notifier.send_deal(deal)
        assert ok is True
        assert methods_called == ["sendPhoto", "sendMessage", "sendMessage"]
