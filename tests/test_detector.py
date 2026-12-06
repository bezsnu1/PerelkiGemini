"""Testy Etapu A: biała lista marek, czarna lista, fałszywe przeceny, PRICE_ERROR/MEGA_DEAL/RESALE i grupowanie."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scanner.config import RulesConfig
from scanner.core.currency import CurrencyConverter
from scanner.core.detector import StageADetector
from scanner.core.valuation import LocalValuator
from scanner.models import DealType, ProductOffer, ProductVariant, StoreConfig
from scanner.storage.db import ScannerDatabase


def _make_detector(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
) -> StageADetector:
    return StageADetector(rules_config, offline_currency, local_valuator)


def test_whitelist_blacklist_and_kids_regex_precision(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)

    assert detector.resolve_whitelisted_brand("adidas Originals", "Samba") == "adidas"
    assert detector.resolve_whitelisted_brand("TNF", "Nuptse") == "The North Face"
    assert detector.resolve_whitelisted_brand("Unknown", "Nike Dunk Low") == "Nike"
    assert detector.resolve_whitelisted_brand("FastFashion", "Basic Tee") is None

    # Czarna lista odrzuca skarpetki, sznurówki i dziecięce TD/PS/toddler
    assert detector.is_blacklisted("Nike Everyday Socks 3-Pack")[0] is True
    assert detector.is_blacklisted("Jordan 1 Low (TD) Black")[0] is True
    assert detector.is_blacklisted("Nike Dunk Low PS White")[0] is True
    assert detector.is_blacklisted("adidas Samba Toddler")[0] is True

    # Brak fałszywych trafień dla słów zawierających 'td'/'ps' w środku wyrazu
    assert detector.is_blacklisted("Nike Dunk Low Limited Edition")[0] is False
    assert detector.is_blacklisted("Salomon XT-6 Outdoor Steps")[0] is False

    # Odrzucanie czapek, klapek i rozmiarówki GS
    assert detector.is_blacklisted("Czapka Nike SB Skate Cap")[0] is True
    assert detector.is_blacklisted("klapki Adidas Adilette 00s")[0] is True
    assert detector.is_blacklisted("Buty Nike SB Janoski (GS)")[0] is True

    # Jordan 40 nie może dopasować reguły Jordan 4
    v_j40 = local_valuator.estimate(
        brand="Jordan",
        title="Air Jordan 40 Metallic Copper",
        category="sneakers",
    )
    assert not v_j40.matched_rule.endswith("jordan 4")
    v_j4 = local_valuator.estimate(
        brand="Jordan",
        title="Air Jordan 4 Retro Military Blue",
        category="sneakers",
    )
    assert v_j4.matched_rule.startswith("model:Jordan:jordan 4")


def test_price_error_via_hard_threshold_and_via_history_crash(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    sample_offer: ProductOffer,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)

    # 1. Twardy próg kategorii: sneakersy Nike < 120 PLN -> PRICE_ERROR
    cands = detector.process_store_offers(
        store=sample_store,
        offers=[sample_offer],  # price=110 PLN
        db=db,
        record_history=False,
    )
    assert len(cands) == 1
    assert cands[0].deal_type == DealType.PRICE_ERROR
    assert cands[0].extracted_sku == "DD1391-100"

    # 2. Spadek >= 65% względem 30-dniowej historii cen (nawet powyżej twardego progu 120 PLN)
    now = datetime.now(timezone.utc)
    for days_ago in (10, 5, 2):
        db.record_price_observation(
            store_id=sample_store.id,
            product_key="sku:NF0A3C8D",
            sku="NF0A3C8D",
            brand="The North Face",
            title="The North Face 1996 Retro Nuptse Jacket NF0A3C8D",
            price_pln=1200.0,
            original_price_pln=1399.0,
            currency="PLN",
            raw_price=1200.0,
            observed_at=now - timedelta(days=days_ago),
        )

    crashed_nuptse = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="tnf-1",
        brand="The North Face",
        title="The North Face 1996 Retro Nuptse Jacket NF0A3C8D",
        sku="NF0A3C8D",
        category="jacket",
        price=350.0,  # spadek 70.8% z 1200 PLN (> 80 PLN twardy próg, ale >= 65% spadek historii!)
        original_price=1399.0,
        currency="PLN",
        url="https://test-store.example/p/tnf-nuptse",
        variants=[ProductVariant(raw_size="L", in_stock=True, price=350.0)],
    )
    cands2 = detector.process_store_offers(
        store=sample_store,
        offers=[crashed_nuptse],
        db=db,
        record_history=False,
    )
    assert len(cands2) == 1
    assert cands2[0].deal_type == DealType.PRICE_ERROR
    assert cands2[0].discount_pct >= 65.0


def test_fake_discount_guard_blocks_permanent_inflated_rrp(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    now = datetime.now(timezone.utc)

    # Produkt od 20 dni kosztuje stale 260 PLN (mimo sztucznej przekreślonej ceny 899 PLN)
    for days_ago in (20, 12, 4):
        db.record_price_observation(
            store_id=sample_store.id,
            product_key="id:puma-basic-1",
            sku=None,
            brand="Puma",
            title="Puma Basic Runner Classic",
            price_pln=260.0,
            original_price_pln=899.0,
            currency="PLN",
            raw_price=260.0,
            observed_at=now - timedelta(days=days_ago),
        )

    fake_promo = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="puma-basic-1",
        brand="Puma",
        title="Puma Basic Runner Classic",
        category="sneakers",
        price=255.0,  # praktycznie identyczna cena jak 30d mediana (260 PLN)
        original_price=899.0,  # niby -72% od katalogu, ale historia mówi że to normalna cena
        currency="PLN",
        url="https://test-store.example/p/puma-basic",
        variants=[ProductVariant(raw_size="EU 42", in_stock=True, price=255.0)],
    )

    cands = detector.process_store_offers(
        store=sample_store,
        offers=[fake_promo],
        db=db,
        record_history=False,
    )
    assert cands == []


def test_grouping_merges_multiple_offers_with_same_sku_into_one_candidate(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)

    offer_a = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="row-1",
        brand="adidas",
        title="adidas Originals Samba OG B75806",
        sku="B75806",
        category="sneakers",
        price=159.0,
        original_price=499.0,
        currency="PLN",
        url="https://test-store.example/p/samba-1",
        variants=[ProductVariant(raw_size="42 2/3", in_stock=True, price=159.0)],
    )
    offer_b = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="row-2",
        brand="adidas",
        title="adidas Originals Samba OG B75806",
        sku="B75806",
        category="sneakers",
        price=149.0,
        original_price=499.0,
        currency="PLN",
        url="https://test-store.example/p/samba-2",
        variants=[
            ProductVariant(raw_size="UK 8", in_stock=True, price=149.0),
            ProductVariant(raw_size="EU 48", in_stock=True, price=149.0),  # niechodliwy
        ],
    )

    cands = detector.process_store_offers(
        store=sample_store,
        offers=[offer_a, offer_b],
        db=db,
        record_history=False,
    )
    assert len(cands) == 1
    assert cands[0].deal_type == DealType.MEGA_DEAL
    assert cands[0].price_pln == 149.0
    assert cands[0].available_sizes == ["EU 42", "EU 42.5"]
