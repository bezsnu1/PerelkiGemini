"""Wspólne fixtures pytest dla wszystkich modułów skanera."""

from __future__ import annotations

from pathlib import Path

import pytest

from scanner.config import AppConfig, RulesConfig, ValuationConfig, load_rules, load_valuation
from scanner.core.currency import CurrencyConverter
from scanner.core.valuation import LocalValuator
from scanner.models import ProductOffer, ProductVariant, StoreConfig
from scanner.storage.db import ScannerDatabase

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def rules_config() -> RulesConfig:
    return load_rules(CONFIG_DIR / "rules.yaml")


@pytest.fixture
def valuation_config() -> ValuationConfig:
    return load_valuation(CONFIG_DIR / "valuation.yaml")


@pytest.fixture
def db(tmp_path: Path) -> ScannerDatabase:
    database = ScannerDatabase(tmp_path / "test_scanner.db")
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def offline_currency(rules_config: RulesConfig, db: ScannerDatabase) -> CurrencyConverter:
    return CurrencyConverter(rules_config.currency, storage=db)


@pytest.fixture
def local_valuator(valuation_config: ValuationConfig) -> LocalValuator:
    return LocalValuator(valuation_config)


@pytest.fixture
def sample_store() -> StoreConfig:
    return StoreConfig(
        id="test_store_pl",
        name="Test Store PL",
        url="https://test-store.example/feed.xml",
        connector="feed",
        currency="PLN",
        shipping_to_pl=15.0,
        free_shipping_from=250.0,
        enabled=True,
        rate_limit_rps=10.0,
        cooldown_hours=6.0,
    )


@pytest.fixture
def sample_offer() -> ProductOffer:
    return ProductOffer(
        store_id="test_store_pl",
        store_name="Test Store PL",
        product_id="p-dd1391",
        brand="Nike",
        title="Nike Dunk Low Retro White Black DD1391-100",
        sku="DD1391-100",
        category="sneakers",
        price=110.0,
        original_price=549.0,
        currency="PLN",
        url="https://test-store.example/p/dd1391-100",
        image_url="https://test-store.example/img/dd1391-100.jpg",
        variants=[
            ProductVariant(raw_size="EU 42", in_stock=True, price=110.0),
            ProductVariant(raw_size="EU 42.5", in_stock=True, price=110.0),
            ProductVariant(raw_size="EU 43", in_stock=True, price=110.0),
        ],
    )


def build_app_config(stores: list[StoreConfig]) -> AppConfig:
    return AppConfig(
        stores=stores,
        rules=load_rules(CONFIG_DIR / "rules.yaml"),
        valuation=load_valuation(CONFIG_DIR / "valuation.yaml"),
    )
