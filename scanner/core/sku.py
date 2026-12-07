"""Ekstrakcja kodów modeli producentów (Style Code / SKU / MPN) z SKU, tytułu i URL."""

from __future__ import annotations

import re

# Wzorce marek (od najbardziej specyficznych do ogólnych; obsługują też spację w polskich sklepach)
_NIKE_JORDAN_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{2}\d{4}[-\s]\d{3}|\d{6}[-\s]\d{3})(?![A-Z0-9])"
)
_ASICS_RE = re.compile(r"(?<![A-Z0-9])(\d{4}[A-Z]\d{3}[-\s]\d{3})(?![A-Z0-9])")
_PUMA_RE = re.compile(r"(?<![A-Z0-9])(\d{6}[-\s]\d{2})(?![A-Z0-9])")
_TNF_RE = re.compile(r"(?<![A-Z0-9])(NF0A[A-Z0-9]{4,7})(?![A-Z0-9])")
_SALOMON_RE = re.compile(r"(?<![A-Z0-9])(L\d{6}00)(?![A-Z0-9])")
_CARHARTT_RE = re.compile(r"(?<![A-Z0-9])(I0\d{5}(?:\.[A-Z0-9]{2,4})?)(?![A-Z0-9])")
_NEW_BALANCE_RE = re.compile(
    r"(?<![A-Z0-9])((?:CM|ML|MR|MS|MT|BB|GC|WR|WS|WL|M|U|W)\d{3,4}[A-Z0-9]{2,4})(?![A-Z0-9])"
)
_ADIDAS_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{2}\d{4}|[A-Z]\d{5})(?![A-Z0-9])"
)

# Fałszywe trafienia dla krótkich kodów typu XX1234 (rozmiary, daty, parametry techniczne)
_ADIDAS_FALSE_PREFIXES = {
    "EU",
    "UK",
    "US",
    "FR",
    "JP",
    "CM",
    "MM",
    "XL",
    "XS",
    "SS",
    "FW",
    "AW",
    "SP",
    "FA",
    "HO",
}

_BRAND_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "nike": [_NIKE_JORDAN_RE],
    "jordan": [_NIKE_JORDAN_RE],
    "adidas": [_ADIDAS_RE],
    "new balance": [_NEW_BALANCE_RE],
    "asics": [_ASICS_RE],
    "salomon": [_SALOMON_RE],
    "puma": [_PUMA_RE],
    "the north face": [_TNF_RE],
    "carhartt wip": [_CARHARTT_RE],
}

_ALL_PATTERNS: list[re.Pattern[str]] = [
    _ASICS_RE,
    _NIKE_JORDAN_RE,
    _TNF_RE,
    _SALOMON_RE,
    _CARHARTT_RE,
    _NEW_BALANCE_RE,
    _PUMA_RE,
    _ADIDAS_RE,
]


def _is_valid_match(code: str, pattern: re.Pattern[str]) -> bool:
    upper = code.upper()
    if pattern is _ADIDAS_RE:
        prefix = upper[:2]
        if prefix in _ADIDAS_FALSE_PREFIXES:
            return False
        # Unikaj roczników/zapisów typu S2024 lub M2025
        if len(upper) == 6 and upper[1] == "2" and upper[2] == "0" and upper[0] in {"S", "M", "L"}:
            return False
    if pattern is _NEW_BALANCE_RE:
        # Wymagaj co najmniej jednej litery po cyfrach (np. M2002RDA, BB550WT1, MR530SG)
        if not re.search(r"\d[A-Z]", upper):
            return False
    return True


def _search_patterns(text: str, patterns: list[re.Pattern[str]]) -> str | None:
    if not text:
        return None
    upper = text.upper()
    for pattern in patterns:
        for match in pattern.finditer(upper):
            candidate = re.sub(r"\s+", "-", match.group(1).strip())
            if _is_valid_match(candidate, pattern):
                return candidate
    return None


def extract_style_code(
    *,
    brand: str = "",
    sku: str | None = None,
    title: str = "",
    url: str = "",
    variant_skus: list[str] | None = None,
) -> str | None:
    """Wykrywa kod modelu producenta z SKU, wariantów, tytułu lub URL."""
    brand_key = (brand or "").strip().lower()
    patterns = _BRAND_PATTERNS.get(brand_key, _ALL_PATTERNS)

    # Kolejność priorytetów: jawny SKU -> SKU wariantów -> tytuł -> URL
    sources: list[str] = []
    if sku:
        sources.append(sku)
    if variant_skus:
        sources.extend(s for s in variant_skus if s)
    if title:
        sources.append(title)
    if url:
        sources.append(url)

    for text in sources:
        found = _search_patterns(text, patterns)
        if found:
            return found

    # Jeśli marka była podana, spróbuj jeszcze pozostałych wzorców (np. Jordan w tytule sklepu jako Nike)
    if brand_key in _BRAND_PATTERNS:
        for text in sources:
            found = _search_patterns(text, _ALL_PATTERNS)
            if found:
                return found

    return None
