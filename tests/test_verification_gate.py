"""Testy bramki weryfikacji i karty Telegrama (perelki-fix-v2).

Zasada użytkownika (korekta z 2026-12-08): progi 1,5x / 50 zł ZOSTAJĄ.
Prawdziwy problem to weryfikacja — alert ma zawierać wszystko do decyzji
o kupnie, bez klikania i szukania, i ma uczciwie mówić, co jest faktem,
a co szacunkiem:
- ✅ ZWERYFIKOWANA — realna mediana Vinted (min. 3 oferty),
- ⚠️ CZĘŚCIOWO ZWERYFIKOWANA — mediana rynkowa po SKU, bez realnej mediany Vinted,
- ❓ SZACUNEK — ani realnej mediany Vinted, ani mediany rynkowej.

Dodatkowo: RESALE_CANDIDATE bez realnej mediany Vinted nie jest wysyłany
jako perełka, gdy Vinted w danym przebiegu w ogóle działał (bramka
``passes_verification_gate`` w ``scanner/pipeline.py``). Gdy Vinted jest
niedostępny w całym przebiegu, oferta może wyjść, ale tylko z etykietą
SZACUNEK — nigdy nie udaje zweryfikowanej.

Uruchomienie: ``python -m pytest tests/test_verification_gate.py -v``
"""

from __future__ import annotations

from scanner.config import RulesConfig
from scanner.core.currency import CurrencyConverter
from scanner.core.detector import StageADetector
from scanner.core.valuation import LocalValuator
from scanner.models import AIEvaluation, EvaluatedDeal, ProductOffer, StoreConfig
from scanner.notifiers.telegram import format_deal_html
from scanner.pipeline import passes_verification_gate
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
    assert len(cands) == 1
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


def test_verification_gate_blocks_unverified_resale() -> None:
    # Zwykły RESALE bez realnej mediany Vinted, gdy Vinted działał: nie wysyłaj.
    assert passes_verification_gate("RESALE_CANDIDATE", False, True) is False
    # Z realną medianą: wysyłaj.
    assert passes_verification_gate("RESALE_CANDIDATE", True, True) is True
    # Gdy Vinted padł w całym przebiegu: wysyłaj, ale karta powie SZACUNEK.
    assert passes_verification_gate("RESALE_CANDIDATE", False, False) is True
    # Błąd cenowy / mega zniżka: dowodem jest sama anomalia ceny, nie Vinted.
    assert passes_verification_gate("PRICE_ERROR", False, True) is True
    assert passes_verification_gate("MEGA_DEAL", False, True) is True


def test_card_marks_unverified_offer_as_estimate(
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
    assert "SZACUNEK" in html_msg
    # Brak danych nie może być przemilczany — karta mówi to wprost, w obu liniach.
    assert "brak danych" in html_msg
    assert "Realne Vinted" in html_msg
    assert "Inne sklepy" in html_msg


def test_card_shows_verified_tier_with_real_vinted_median(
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
    deal.candidate.vinted_median_pln = 410.0
    deal.candidate.vinted_offers_count = 12
    html_msg = format_deal_html(deal)
    assert "ZWERYFIKOWANA" in html_msg
    assert "Realne Vinted" in html_msg
    assert "410 PLN" in html_msg
    assert "12 ofert" in html_msg


def test_card_shows_partial_tier_with_market_median_only(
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
    deal.candidate.market_median_pln = 380.0
    deal.candidate.market_stores_count = 2
    html_msg = format_deal_html(deal)
    assert "CZĘŚCIOWO ZWERYFIKOWANA" in html_msg
    assert "380 PLN" in html_msg
    assert "2 skl." in html_msg
    # Vinted nadal bez danych — karta to pokazuje zamiast udawać.
    assert "brak danych" in html_msg


def test_card_shows_fx_rate_for_foreign_currency_offer(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    sample_offer: ProductOffer,
    db: ScannerDatabase,
) -> None:
    """117 EUR ma być widoczne jako 503,10 PLN przy kursie 1 EUR = 4,30 PLN —
    kurs na karcie, żeby każdy błąd przeliczenia było widać od razu."""
    deal = _make_evaluated_deal(
        rules_config, offline_currency, local_valuator, sample_store, sample_offer, db
    )
    deal.candidate.offer.currency = "EUR"
    deal.candidate.offer.price = 117.0
    deal.candidate.price_pln = 503.10
    deal.candidate.shipping_pln = 73.06
    deal.candidate.total_cost_pln = 576.16
    html_msg = format_deal_html(deal)
    assert "(117.00 EUR)" in html_msg
    assert "503.10 PLN" in html_msg
    assert "1 EUR = 4.30 PLN" in html_msg
    assert "576.16 PLN" in html_msg
