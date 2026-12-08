"""Testy pliku config/stores_local.yaml (darmowy runner lokalny)."""

from __future__ import annotations

from pathlib import Path

from scanner.config import load_stores

ROOT_DIR = Path(__file__).resolve().parent.parent

EXPECTED_LOCAL_IDS = {
    "supersklep_wyprzedaz",
    "8a_outlet_kurtki",
    "8a_outlet_bluzy",
    "8a_outlet_buty",
    "butyjana_outlet_m",
    "spectrumstore_sale",
    "wss_buty_meskie",
    "skstore_buty_meskie",
}


def test_stores_local_has_only_blocked_stores_all_enabled() -> None:
    stores = load_stores(ROOT_DIR / "config" / "stores_local.yaml")
    assert {s.id for s in stores} == EXPECTED_LOCAL_IDS
    assert all(s.enabled for s in stores)
    for store in stores:
        assert store.url.startswith("https://")
        assert store.connector in {"html", "shopify"}
        if store.connector == "html":
            selectors = store.extra.get("selectors") or {}
            assert selectors.get("product_card"), f"{store.id}: brak selectors.product_card"
            assert selectors.get("price"), f"{store.id}: brak selectors.price"
        if store.connector == "shopify":
            assert store.extra.get("collections"), f"{store.id}: brak collections"


def test_blocked_stores_are_disabled_in_main_stores_yaml() -> None:
    main_stores = load_stores(ROOT_DIR / "config" / "stores.yaml")
    by_id = {s.id: s for s in main_stores}
    for store_id in EXPECTED_LOCAL_IDS:
        assert store_id in by_id, f"{store_id} zniknął z głównego stores.yaml"
        assert by_id[store_id].enabled is False, f"{store_id} powinien być disabled w stores.yaml"
    # Główny plik nadal ma 83 włączone sklepy (nic nie zostało przypadkowo włączone).
    assert sum(1 for s in main_stores if s.enabled) == 83


def test_templates_not_in_local_file() -> None:
    stores = load_stores(ROOT_DIR / "config" / "stores_local.yaml")
    ids = {s.id for s in stores}
    assert "template_google_merchant_pl" not in ids
    assert "template_awin_eu_csv" not in ids
    assert "freshcotton_sale" not in ids  # duplikat, nie blokada 403
