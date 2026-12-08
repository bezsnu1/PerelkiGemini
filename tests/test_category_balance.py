"""Testy równowagi kategorii: priorytet odzieży, limit butów, rozmiary.

Zasady użytkownika (grudzień 2026):
- priorytet to ORYGINALNE UBRANIA (bluzy, kurtki, spodnie, koszulki),
- buty tylko CZASEM, przy ogromnych zniżkach lub błędach cenowych,
- progi opłacalności ZOSTAJĄ: 1,5x / 50 zł (korekta użytkownika z 2026-12-08),
- maksymalne ceny zostają: obuwie 200 PLN, odzież 150 PLN (cena po promocji),
  plus nowy globalny limit kosztu całkowitego 250 PLN.

Uruchomienie: ``python -m pytest tests/test_category_balance.py -v``
"""

from __future__ import annotations

import pytest

from scanner.config import RulesConfig
from scanner.connectors.base import infer_category
from scanner.core.sizes import SizeNormalizer
from scanner.pipeline import category_rank, footwear_budget


def test_apparel_sorts_before_footwear() -> None:
    assert category_rank("jacket") == 0
    assert category_rank("hoodie") == 0
    assert category_rank("sweater") == 0
    assert category_rank("pants") == 0
    assert category_rank("tshirt") == 0
    assert category_rank("shorts") == 0
    assert category_rank("sneakers") == 1
    assert category_rank("shoes") == 1
    assert category_rank("other") == 2

    categories = ["sneakers", "jacket", "other", "hoodie", "shoes", "pants"]
    ordered = sorted(categories, key=category_rank)
    assert ordered[0] in {"jacket", "hoodie", "pants"}
    assert ordered[-1] == "other"
    assert all(category_rank(c) == 0 for c in ordered[:3])


def test_footwear_budget_is_30_percent_of_alerts() -> None:
    # 7 alertów, w tym odzież -> max 2 alerty z butami (poza PRICE_ERROR).
    assert footwear_budget(total_notify=7, apparel_count=2) == 2
    assert footwear_budget(total_notify=10, apparel_count=3) == 3
    # Zawsze co najmniej 1, nawet przy małej liczbie alertów.
    assert footwear_budget(total_notify=3, apparel_count=1) == 1
    # Gdy nie ma w ogóle odzieży do faworyzowania, limitu nie ma.
    assert footwear_budget(total_notify=7, apparel_count=0) is None
    assert footwear_budget(total_notify=0, apparel_count=0) is None


def test_profit_thresholds_stay_1_5x_and_50_pln(rules_config: RulesConfig) -> None:
    """Korekta użytkownika: zysk 50 zł przy wkładzie 100 zł (1,5x) jest OK.
    Poprawka NIE podnosi tych progów — weryfikacja ma być lepsza, nie progi."""
    det = rules_config.detection
    assert det.min_resale_multiplier == pytest.approx(1.5)
    assert det.min_profit_pln == pytest.approx(50.0)


def test_price_caps_and_total_cost_cap(rules_config: RulesConfig) -> None:
    det = rules_config.detection
    # Limity ceny po promocji bez zmian (testy test_detector.py na nich polegają).
    assert det.max_price_pln == {"footwear": 200.0, "apparel": 150.0}
    # Nowy, drugi zamek: koszt całkowity z wysyłką nie może przekroczyć 250 PLN,
    # czyli skaner nie proponuje rzeczy „po kilkaset złotych za sztukę".
    assert det.max_total_cost_pln == pytest.approx(250.0)
    # Twarde progi błędu cenowego bez zmian.
    assert det.hard_price_thresholds_pln["sneakers"] == pytest.approx(120.0)
    assert det.hard_price_thresholds_pln["jacket"] == pytest.approx(65.0)


def test_footwear_share_setting(rules_config: RulesConfig) -> None:
    assert rules_config.scanner.max_footwear_alert_share == pytest.approx(0.30)


def test_apparel_sizes_xs_and_xxl_are_liquid(rules_config: RulesConfig) -> None:
    """Odzież w XS i XXL też się sprzedaje — wcześniej chodliwe były tylko S–XL,
    co ucinało część ofert odzieżowych. Buty bez zmian: EU 38–46."""
    normalizer = SizeNormalizer(rules_config.sizes)
    assert "XS" in rules_config.sizes.apparel_allowed
    assert "XXL" in rules_config.sizes.apparel_allowed
    assert normalizer.normalize("XS", "hoodie") == "XS"
    assert normalizer.is_liquid("XS", "hoodie") is True
    assert normalizer.normalize("XXL", "jacket") == "XXL"
    assert normalizer.is_liquid("XXL", "jacket") is True
    assert normalizer.is_liquid("EU 42", "sneakers") is True
    assert normalizer.is_liquid("EU 47", "sneakers") is False


def test_infer_category_does_not_turn_apparel_into_sneakers() -> None:
    assert infer_category("Nike Tech Fleece Hoodie", None) == "hoodie"
    assert infer_category("adidas Beckenbauer Track Jacket", None) == "jacket"
    assert infer_category("Carhartt WIP Chase Sweatpants", None) == "pants"
    # Kontrola: prawdziwe sneakersy nadal są sneakersami.
    assert infer_category("Nike Dunk Low Retro", None) == "sneakers"
    assert infer_category("adidas Samba OG", None) == "sneakers"
