"""Testy normalizacji rozmiarów obuwia (EU/UK/US/ułamki) i odzieży (XS-XXL, M/L)."""

from __future__ import annotations

import pytest

from scanner.config import SizeSettings
from scanner.core.sizes import SizeNormalizer


@pytest.fixture
def normalizer() -> SizeNormalizer:
    return SizeNormalizer(SizeSettings())


@pytest.mark.parametrize(
    ("raw", "category", "expected"),
    [
        ("EU 42.5", "sneakers", "EU 42.5"),
        ("EUR 42,5", "sneakers", "EU 42.5"),
        ("42 2/3", "sneakers", "EU 42.5"),
        ("43 1/3", "sneakers", "EU 43.5"),
        ("44 2/3", "sneakers", "EU 44.5"),
        ("42½", "sneakers", "EU 42.5"),
        ("UK 8", "sneakers", "EU 42"),
        ("UK 8.5", "sneakers", "EU 42.5"),
        ("US 9", "sneakers", "EU 42.5"),
        ("US 10", "sneakers", "EU 44"),
        ("US W 8", "sneakers", "EU 39"),
        ("EU 42.5 / UK 8 / US 9", "sneakers", "EU 42.5"),
        ("M/L", "hoodie", "M/L"),
        ("S/M", "jacket", "S/M"),
        ("2XL", "hoodie", "XXL"),
        ("Large", "tshirt", "L"),
        ("Medium", "jacket", "M"),
        ("10C", "sneakers", None),
        ("5K", "sneakers", None),
    ],
)
def test_size_normalization(
    normalizer: SizeNormalizer,
    raw: str,
    category: str,
    expected: str | None,
) -> None:
    assert normalizer.normalize(raw, category) == expected


def test_liquid_size_filtering_and_sorting(normalizer: SizeNormalizer) -> None:
    assert normalizer.is_liquid("EU 38", "sneakers") is True
    assert normalizer.is_liquid("EU 42.5", "sneakers") is True
    assert normalizer.is_liquid("EU 46", "sneakers") is True
    assert normalizer.is_liquid("EU 36", "sneakers") is False
    assert normalizer.is_liquid("EU 48.5", "sneakers") is False

    assert normalizer.is_liquid("S", "hoodie") is True
    assert normalizer.is_liquid("M/L", "hoodie") is True
    assert normalizer.is_liquid("XL", "hoodie") is True
    assert normalizer.is_liquid("XS", "hoodie") is False
    assert normalizer.is_liquid("XXL", "hoodie") is False

    assert normalizer.sort_sizes(["EU 44", "EU 42.5", "EU 42", "EU 42.5"]) == [
        "EU 42",
        "EU 42.5",
        "EU 44",
    ]
    assert normalizer.sort_sizes(["XL", "S", "M/L", "M", "L"]) == ["S", "M", "M/L", "L", "XL"]
