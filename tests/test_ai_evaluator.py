"""Testy Etapu B: batchowanie JSON, cache AI w SQLite, failover 429/500 i fallback lokalny."""

from __future__ import annotations

import json

import httpx
import pytest

from scanner.config import RulesConfig
from scanner.core.ai_evaluator import AIEvaluator
from scanner.core.currency import CurrencyConverter
from scanner.core.detector import StageADetector
from scanner.core.valuation import LocalValuator
from scanner.models import CandidateDeal, DealType, ProductOffer, ProductVariant, StoreConfig
from scanner.storage.db import ScannerDatabase


def _make_candidates(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> list[CandidateDeal]:
    detector = StageADetector(rules_config, offline_currency, local_valuator)
    offers = [
        ProductOffer(
            store_id=sample_store.id,
            store_name=sample_store.name,
            product_id="p1",
            brand="Nike",
            title="Nike Dunk Low Panda DD1391-100",
            sku="DD1391-100",
            category="sneakers",
            price=99.0,
            original_price=549.0,
            currency="PLN",
            url="https://test-store.example/p/1",
            variants=[ProductVariant(raw_size="EU 42", in_stock=True, price=99.0)],
        ),
        ProductOffer(
            store_id=sample_store.id,
            store_name=sample_store.name,
            product_id="p2",
            brand="adidas",
            title="adidas Samba OG B75806",
            sku="B75806",
            category="sneakers",
            price=149.0,
            original_price=499.0,
            currency="PLN",
            url="https://test-store.example/p/2",
            variants=[ProductVariant(raw_size="EU 43", in_stock=True, price=149.0)],
        ),
    ]
    return detector.process_store_offers(
        store=sample_store,
        offers=offers,
        db=db,
        record_history=False,
    )


@pytest.mark.asyncio
async def test_ai_batch_failover_on_429_and_sqlite_cache_reuse(
    monkeypatch: pytest.MonkeyPatch,
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.setenv("CEREBRAS_API_KEY", "fake-cerebras-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-openrouter-key")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    candidates = _make_candidates(
        rules_config, offline_currency, local_valuator, sample_store, db
    )
    assert len(candidates) == 2

    request_log: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        request_log.append(url)
        # 1. Groq zwraca 429 -> automatyczny failover do Cerebras
        if "groq.com" in url:
            return httpx.Response(429, json={"error": "rate_limit_exceeded"})
        # 2. Cerebras zwraca 502 -> automatyczny failover do OpenRouter
        if "cerebras.ai" in url:
            return httpx.Response(502, text="Bad Gateway")
        # 3. OpenRouter zwraca jeden batchowy JSON dla OBU kandydatów naraz!
        if "openrouter.ai" in url:
            body = json.loads(request.content.decode("utf-8"))
            user_msg = body["messages"][1]["content"]
            payload_json = json.loads(user_msg.split("\n", 1)[1])
            sent_ids = [item["candidate_id"] for item in payload_json["candidates"]]
            assert len(sent_ids) == 2  # oba produkty wysłane w JEDNYM zapytaniu batch!
            evals = [
                {
                    "candidate_id": candidates[0].candidate_id,
                    "verdict": "SKIP",  # PRICE_ERROR powinien mimo SKIP nadal przejść bramkę should_notify!
                    "estimated_vinted_min_pln": 320,
                    "estimated_vinted_max_pln": 420,
                    "sell_speed": "fast",
                    "confidence": 85,
                    "reason_pl": "Błąd cenowy, bardzo chodliwy model Panda na Vinted PL.",
                },
                {
                    "candidate_id": candidates[1].candidate_id,
                    "verdict": "BUY",
                    "estimated_vinted_min_pln": 330,
                    "estimated_vinted_max_pln": 430,
                    "sell_speed": "fast",
                    "confidence": 90,
                    "reason_pl": "Samba OG w tej cenie daje ponad 2x zwrot przy szybkiej rotacji.",
                },
            ]
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"evaluations": evals})}}]},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evaluator = AIEvaluator(
            rules_config.ai,
            rules_config.detection,
            db=db,
            valuator=local_valuator,
            client=client,
        )
        results = await evaluator.evaluate_candidates(candidates)

        assert len(results) == 2
        assert len(request_log) == 4  # groq (429) -> groq_fast (429) -> cerebras (502) -> openrouter (200)
        assert results[0].evaluation.provider == "openrouter"
        assert results[0].candidate.deal_type == DealType.PRICE_ERROR
        assert results[0].evaluation.verdict == "SKIP"
        assert results[0].should_notify is True  # wyjątek dla PRICE_ERROR!

        assert results[1].evaluation.verdict == "BUY"
        assert results[1].should_notify is True

        # Drugie uruchomienie dla tych samych produktów/cen: 100% trafienie w cache SQLite (0 nowych HTTP!)
        evaluator2 = AIEvaluator(
            rules_config.ai,
            rules_config.detection,
            db=db,
            valuator=local_valuator,
            client=client,
        )
        results_cached = await evaluator2.evaluate_candidates(candidates)
        assert len(request_log) == 4
        assert all(r.evaluation.cached is True for r in results_cached)


@pytest.mark.asyncio
async def test_ai_falls_back_to_local_valuator_when_all_providers_fail(
    monkeypatch: pytest.MonkeyPatch,
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    candidates = _make_candidates(
        rules_config, offline_currency, local_valuator, sample_store, db
    )

    def always_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="Too Many Requests")

    async with httpx.AsyncClient(transport=httpx.MockTransport(always_429)) as client:
        evaluator = AIEvaluator(
            rules_config.ai,
            rules_config.detection,
            db=db,
            valuator=local_valuator,
            client=client,
        )
        results = await evaluator.evaluate_candidates(candidates)
        assert len(results) == 2
        assert all(r.evaluation.provider == "local_fallback" for r in results)
        assert results[0].evaluation.verdict == "BUY"
        assert results[0].return_multiplier >= 2.0


@pytest.mark.asyncio
async def test_ai_deduplicates_same_cache_key_within_single_run(
    monkeypatch: pytest.MonkeyPatch,
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-key")
    monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    base = _make_candidates(rules_config, offline_currency, local_valuator, sample_store, db)[0]
    twin = base.model_copy(update={"candidate_id": "twin-same-sku-price"})
    sent_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent_count
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        payload_obj = json.loads(user_msg.split(":\n", 1)[1])
        cands_in_req = payload_obj["candidates"]
        sent_count += len(cands_in_req)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "evaluations": [
                                        {
                                            "candidate_id": cands_in_req[0]["candidate_id"],
                                            "verdict": "BUY",
                                            "estimated_vinted_min_pln": 360,
                                            "estimated_vinted_max_pln": 440,
                                            "sell_speed": "fast",
                                            "confidence": 88,
                                            "reason_pl": "Dobra cena na klasyczny model.",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evaluator = AIEvaluator(
            rules_config.ai,
            rules_config.detection,
            db=db,
            valuator=local_valuator,
            client=client,
        )
        results = await evaluator.evaluate_candidates([base, twin])
        assert sent_count == 1
        assert len(results) == 2
        assert all(r.evaluation.verdict == "BUY" and r.evaluation.provider == "groq" for r in results)
