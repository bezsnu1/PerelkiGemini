"""Testy ekstrakcji kodów modeli producentów (Style Code / SKU)."""

from __future__ import annotations

import pytest

from scanner.core.sku import extract_style_code


@pytest.mark.parametrize(
    ("brand", "sku", "title", "url", "expected"),
    [
        ("Nike", None, "Nike Dunk Low Retro Panda DD1391-100", "", "DD1391-100"),
        ("Jordan", None, "Air Jordan 1 Retro High OG", "https://shop.example/p/555088-101", "555088-101"),
        ("adidas", None, "adidas Originals Samba OG B75806 White", "", "B75806"),
        ("adidas", "HQ8708", "adidas Campus 00s Core Black", "", "HQ8708"),
        ("New Balance", None, "New Balance 2002R Protection Pack M2002RDA", "", "M2002RDA"),
        ("New Balance", None, "NB 9060 Sea Salt", "https://shop.example/u9060eca-grey", "U9060ECA"),
        ("Asics", None, "Asics Gel-Kayano 14 1201A789-001", "", "1201A789-001"),
        ("Salomon", None, "Salomon XT-6 Black L41086600", "", "L41086600"),
        ("The North Face", "NF0A3C8DLE4-M", "1996 Retro Nuptse Jacket", "", "NF0A3C8DLE4"),
        ("Carhartt WIP", "I030267.89.XX", "Detroit Jacket Black", "", "I030267.89"),
        ("Nike", None, "Nike Spodnie Dri-Fit HM7171 410", "", "HM7171-410"),
        ("Puma", None, "Buty sportowe PUMA UP [372605 07]", "", "372605-07"),
    ],
)
def test_extract_style_code_known_brands(
    brand: str,
    sku: str | None,
    title: str,
    url: str,
    expected: str,
) -> None:
    assert extract_style_code(brand=brand, sku=sku, title=title, url=url) == expected


def test_extract_style_code_avoids_false_positives() -> None:
    # Nie powinno traktować EU42 / UK10 / S2024 jako kodu adidas
    assert (
        extract_style_code(
            brand="adidas",
            title="adidas Originals Classic Tee EU4200 UK1000 S2024",
            url="https://shop.example/products/classic-tee",
        )
        is None
    )
