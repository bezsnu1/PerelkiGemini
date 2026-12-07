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

    # 2. Spadek >= 65% względem 30-dniowej historii cen (powyżej twardego progu 80 PLN, poniżej limitu 150 PLN)
    now = datetime.now(timezone.utc)
    for days_ago in (10, 5, 2):
        db.record_price_observation(
            store_id=sample_store.id,
            product_key="sku:NF0A3C8D",
            sku="NF0A3C8D",
            brand="The North Face",
            title="The North Face 1996 Retro Nuptse Jacket NF0A3C8D",
            price_pln=480.0,
            original_price_pln=599.0,
            currency="PLN",
            raw_price=480.0,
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
        price=140.0,  # spadek 70.8% z 480 PLN (> 80 PLN twardy próg, <= 150 PLN limit ciuchów!)
        original_price=599.0,
        currency="PLN",
        url="https://test-store.example/p/tnf-nuptse",
        variants=[ProductVariant(raw_size="L", in_stock=True, price=140.0)],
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


def test_max_price_caps_filter_shoes_over_200_and_apparel_over_150(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)

    offers = [
        ProductOffer(
            store_id=sample_store.id,
            store_name=sample_store.name,
            product_id="shoe-ok",
            brand="Nike",
            title="Nike Dunk Low Panda DD1391-100",
            category="sneakers",
            price=200.0,
            original_price=599.0,
            currency="PLN",
            url="https://test-store.example/p/shoe-ok",
            variants=[ProductVariant(raw_size="EU 42", in_stock=True, price=200.0)],
        ),
        ProductOffer(
            store_id=sample_store.id,
            store_name=sample_store.name,
            product_id="shoe-too-high",
            brand="Salomon",
            title="Salomon XT-6 Black L41086600",
            category="sneakers",
            price=201.0,
            original_price=799.0,
            currency="PLN",
            url="https://test-store.example/p/shoe-high",
            variants=[ProductVariant(raw_size="EU 42", in_stock=True, price=201.0)],
        ),
        ProductOffer(
            store_id=sample_store.id,
            store_name=sample_store.name,
            product_id="hoodie-ok",
            brand="Carhartt WIP",
            title="Carhartt WIP Chase Hoodie Black",
            category="hoodie",
            price=150.0,
            original_price=499.0,
            currency="PLN",
            url="https://test-store.example/p/hoodie-ok",
            variants=[ProductVariant(raw_size="L", in_stock=True, price=150.0)],
        ),
        ProductOffer(
            store_id=sample_store.id,
            store_name=sample_store.name,
            product_id="jacket-too-high",
            brand="The North Face",
            title="The North Face 1996 Retro Nuptse Jacket",
            category="jacket",
            price=151.0,
            original_price=1299.0,
            currency="PLN",
            url="https://test-store.example/p/jacket-high",
            variants=[ProductVariant(raw_size="L", in_stock=True, price=151.0)],
        ),
    ]

    cands = detector.process_store_offers(
        store=sample_store,
        offers=offers,
        db=db,
        record_history=False,
    )
    kept_ids = {c.offer.product_id for c in cands}
    assert kept_ids == {"shoe-ok", "hoodie-ok"}


def test_cross_store_market_median_detects_price_error(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    # Inne sklepy mają ten sam SKU za ~500 PLN
    for other_store, price in [("other_store_a", 499.0), ("other_store_b", 520.0)]:
        db.record_price_observation(
            store_id=other_store,
            product_key="sku:DD1391-100",
            sku="DD1391-100",
            brand="Nike",
            title="Nike Dunk Low Retro Panda DD1391-100",
            price_pln=price,
            original_price_pln=549.0,
            currency="PLN",
            raw_price=price,
        )

    detector = _make_detector(rules_config, offline_currency, local_valuator)
    offer = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="p-market",
        brand="Nike",
        title="Nike Dunk Low Retro Panda DD1391-100",
        sku="DD1391-100",
        category="sneakers",
        price=149.0,  # >70% taniej niż mediana w innych sklepach, mimo braku przekreślonej ceny
        original_price=None,
        currency="PLN",
        url="https://test-store.example/p/dunk-market",
        variants=[ProductVariant(raw_size="EU 42", in_stock=True, price=149.0)],
    )

    cands = detector.process_store_offers(
        store=sample_store,
        offers=[offer],
        db=db,
        record_history=False,
    )
    assert len(cands) == 1
    assert cands[0].deal_type == DealType.PRICE_ERROR
    assert cands[0].market_stores_count == 2
    assert cands[0].market_median_pln == 509.5
    assert cands[0].discount_pct >= 70.0


def test_infer_category_avoids_sku_990_and_short_sleeve_false_positives() -> None:
    from scanner.connectors.base import infer_category

    assert infer_category("adidas Bluza męska Squadra 25 Hoody JD2990") == "hoodie"
    assert infer_category("Koszulka męska adidas Squadra 25 Jersey Short Sleeve JG5831") == "tshirt"
    assert infer_category("New Balance 990v6 Made in USA Grey") == "sneakers"


def test_polish_kids_phrases_are_blacklisted(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    for title in [
        "Nike bluza dla dzieci M Dry Park 20 BV6906 100",
        "adidas Buty dla dzieci Tensaur Sport 2.0 K GW6427",
        "Nike Air Force 1 Młodzieżowe",
    ]:
        blocked, reason = detector.is_blacklisted(title)
        assert blocked is True, f"Powinno zablokować: {title}"
        assert reason and reason.startswith("blacklist_kids:")


def test_liquid_variant_price_ignores_cheap_unliquid_size(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    offer = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="var-price-1",
        brand="Nike",
        title="Nike Dunk Low Grey Fog DD1391-103",
        sku="DD1391-103",
        category="sneakers",
        price=99.0,  # pochodzi z niechodliwego EU 35
        original_price=549.0,
        currency="PLN",
        url="https://test-store.example/p/dunk-grey",
        variants=[
            ProductVariant(raw_size="EU 35", in_stock=True, price=99.0, compare_at_price=549.0),
            ProductVariant(raw_size="EU 42", in_stock=True, price=450.0, compare_at_price=549.0),
        ],
    )
    # Ponieważ EU 42 kosztuje 450 PLN (> limit 200 PLN), oferta musi zostać odrzucona (nie 99 PLN z EU 35!)
    cands = detector.process_store_offers(store=sample_store, offers=[offer], db=db, record_history=False)
    assert cands == []


def test_same_day_scans_do_not_trigger_fake_discount_guard(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    now = datetime.now(timezone.utc)
    # 3 obserwacje w tym samym dniu co 15 min -> distinct_days=1 (<3), nie blokuje świeżej wyprzedaży!
    for mins_ago in (45, 30, 15):
        db.record_price_observation(
            store_id=sample_store.id,
            product_key="id:fresh-sale-1",
            sku=None,
            brand="Nike",
            title="Nike Air Max 90 Fresh Sale",
            price_pln=170.0,
            original_price_pln=549.0,
            currency="PLN",
            raw_price=170.0,
            observed_at=now - timedelta(minutes=mins_ago),
        )
    offer = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="fresh-sale-1",
        brand="Nike",
        title="Nike Air Max 90 Fresh Sale",
        category="sneakers",
        price=170.0,
        original_price=549.0,
        currency="PLN",
        url="https://test-store.example/p/am90",
        variants=[ProductVariant(raw_size="EU 42", in_stock=True, price=170.0, compare_at_price=549.0)],
    )
    cands = detector.process_store_offers(store=sample_store, offers=[offer], db=db, record_history=False)
    assert len(cands) == 1
    assert cands[0].deal_type == DealType.MEGA_DEAL
    assert cands[0].discount_pct >= 65.0


def test_collect_showcase_items_captures_multibrand_seasonal_sales(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    offers = [
        ProductOffer(
            store_id=sample_store.id,
            store_name="Asphaltgold — Sale (DE/UE)",
            product_id="nb-2002r",
            brand="New Balance",
            title="New Balance 2002R Protection Pack M2002RDA",
            category="sneakers",
            price=360.0,
            original_price=640.0,
            currency="PLN",
            url="https://asphaltgold.example/nb-2002r",
            image_url="https://img.example/nb.jpg",
            variants=[ProductVariant(raw_size="EU 42.5", in_stock=True, price=360.0, compare_at_price=640.0)],
        ),
        ProductOffer(
            store_id=sample_store.id,
            store_name="Asphaltgold — Sale (DE/UE)",
            product_id="rl-sweater",
            brand="Polo Ralph Lauren",
            title="Polo Ralph Lauren Cable Knit Sweater",
            category="sweater",
            price=390.0,
            original_price=720.0,
            currency="PLN",
            url="https://asphaltgold.example/rl-sweater",
            image_url="https://img.example/rl.jpg",
            variants=[ProductVariant(raw_size="M", in_stock=True, price=390.0, compare_at_price=720.0)],
        ),
    ]
    showcase = detector.collect_showcase_items(store=sample_store, offers=offers)
    brands = {item["brand"] for item in showcase}
    assert brands == {"New Balance", "Ralph Lauren"}
    assert all(item["discount_pct"] >= 40.0 for item in showcase)


def test_multi_price_variants_only_list_sizes_at_deal_price(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    sample_store: StoreConfig,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    offer = ProductOffer(
        store_id=sample_store.id,
        store_name=sample_store.name,
        product_id="rezet-multi",
        brand="adidas",
        title="adidas Tailored Track Top JX5311",
        category="hoodie",
        price=140.0,
        original_price=500.0,
        currency="PLN",
        url="https://test-store.example/p/jx5311",
        variants=[
            ProductVariant(raw_size="S", in_stock=True, price=320.0, compare_at_price=500.0),
            ProductVariant(raw_size="M", in_stock=True, price=140.0, compare_at_price=500.0),
        ],
    )
    cands = detector.process_store_offers(store=sample_store, offers=[offer], db=db, record_history=False)
    assert len(cands) == 1
    assert cands[0].available_sizes == ["M"]
    assert cands[0].price_pln == 140.0


def test_picksport_adidas_figc_originals_is_detected_as_mega_deal_with_originals_valuation(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
    db: ScannerDatabase,
) -> None:
    detector = _make_detector(rules_config, offline_currency, local_valuator)
    picksport = StoreConfig(
        id="picksport_70_90",
        name="PickSport — Outlet 70-90% (DE/UE)",
        url="https://www.picksport.de/pl/70-90",
        connector="html",
        currency="EUR",
        shipping_to_pl=5.99,
    )
    offer = ProductOffer(
        store_id=picksport.id,
        store_name=picksport.name,
        product_id="figc-jy9630",
        brand="ADIDAS",
        title="MĘSKA BLUZA TRENINGOWA ADIDAS FIGC AERO NIEBIESKA (JY9630)",
        category="hoodie",
        price=29.99,
        original_price=100.0,
        currency="EUR",
        url="https://www.picksport.de/pl/meska-bluza-treningowa-adidas-figc-aero-niebieska-jy9630",
        image_url="https://www.picksport.de/media/jy9630.webp",
        description="Model należy do kolekcji adidas Originals Italy OG z herbem FIGC i logo adidas Trefoil.",
        variants=[
            ProductVariant(raw_size="S", in_stock=True, price=29.99, compare_at_price=100.0),
            ProductVariant(raw_size="L", in_stock=True, price=29.99, compare_at_price=100.0),
            ProductVariant(raw_size="XL", in_stock=True, price=29.99, compare_at_price=100.0),
        ],
    )
    cands = detector.process_store_offers(store=picksport, offers=[offer], db=db, record_history=False)
    assert len(cands) == 1
    cand = cands[0]
    assert cand.deal_type == DealType.MEGA_DEAL
    assert cand.extracted_sku == "JY9630"
    assert cand.available_sizes == ["S", "L", "XL"]
    assert cand.discount_pct >= 69.0
    assert cand.local_valuation.estimated_vinted_min_pln >= 250.0
    assert cand.prelim_multiplier >= 1.9

    # T-shirt adidas Originals NIE może dostać wyceny bluzy/kurtki Originals (reguła ograniczona kategoriami)
    tee_val = local_valuator.estimate(
        brand="adidas",
        title="ADIDAS FIGC OG T-SHIRT KRYSZTAŁOWA BIEL (KC6611)",
        category="tshirt",
        description="Z herbem FIGC i logo adidas Trefoil.",
    )
    assert tee_val.estimated_vinted_max_pln < 220.0


def test_german_outlet_categories_and_blacklist(
    rules_config: RulesConfig,
    offline_currency: CurrencyConverter,
    local_valuator: LocalValuator,
) -> None:
    from scanner.connectors.base import infer_category

    assert infer_category("adidas Essentials 3-Streifen ClimaWarm Herren Winterjacke JY3014") == "jacket"
    assert infer_category("Manchester City PUMA Herren Trainingshose mit Taschen 782011-15") == "pants"
    assert infer_category("PUMA PUMATECH Full-Zip Herren Kapuzen Sweatjacke 692185-01") == "hoodie"
    assert infer_category("adidas Laufschuhe Herren Schwarz") == "shoes"

    detector = _make_detector(rules_config, offline_currency, local_valuator)
    assert detector.is_blacklisted("adidas Towel Unisex Handtuch 1 x 0,5 m IA7057")[0] is True
    assert detector.is_blacklisted("PUMA PWRTRAIN Kinder Trainingsjacke 528949-01")[0] is True
    assert detector.is_blacklisted("PUMA LIGA Baselayer Short Tight Herren Radlerhose")[0] is True
    assert detector.is_blacklisted("MĘSKA BLUZA TRENINGOWA ADIDAS FIGC AERO NIEBIESKA (JY9630)")[0] is False
