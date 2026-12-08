"""Normalizacja rozmiarów obuwia (EU co 0.5) i odzieży (XS-XXL) oraz filtrowanie chodliwych."""

from __future__ import annotations

import re

from scanner.config import SizeSettings

FOOTWEAR_CATEGORIES = {"sneakers", "shoes"}

# Standardowe tabele przeliczeniowe dla obuwia dorosłych (zaokrąglane do siatki EU 0.5)
UK_TO_EU_TABLE: dict[float, float] = {
    3.0: 35.5,
    3.5: 36.0,
    4.0: 36.5,
    4.5: 37.5,
    5.0: 38.0,
    5.5: 38.5,
    6.0: 39.0,
    6.5: 40.0,
    7.0: 40.5,
    7.5: 41.0,
    8.0: 42.0,
    8.5: 42.5,
    9.0: 43.0,
    9.5: 44.0,
    10.0: 44.5,
    10.5: 45.0,
    11.0: 46.0,
    11.5: 46.5,
    12.0: 47.0,
    12.5: 47.5,
    13.0: 48.0,
    14.0: 49.0,
}

US_MEN_TO_EU_TABLE: dict[float, float] = {
    4.0: 36.0,
    4.5: 36.5,
    5.0: 37.5,
    5.5: 38.0,
    6.0: 38.5,
    6.5: 39.0,
    7.0: 40.0,
    7.5: 40.5,
    8.0: 41.0,
    8.5: 42.0,
    9.0: 42.5,
    9.5: 43.0,
    10.0: 44.0,
    10.5: 44.5,
    11.0: 45.0,
    11.5: 45.5,
    12.0: 46.0,
    12.5: 46.5,
    13.0: 47.5,
    14.0: 48.5,
}

US_WOMEN_TO_EU_TABLE: dict[float, float] = {
    5.0: 35.5,
    5.5: 36.0,
    6.0: 36.5,
    6.5: 37.5,
    7.0: 38.0,
    7.5: 38.5,
    8.0: 39.0,
    8.5: 40.0,
    9.0: 40.5,
    9.5: 41.0,
    10.0: 42.0,
    10.5: 42.5,
    11.0: 43.0,
    11.5: 44.0,
    12.0: 44.5,
}

APPAREL_ORDER: dict[str, int] = {
    "XXS": 0,
    "XS": 1,
    "XS/S": 2,
    "S": 3,
    "S/M": 4,
    "M": 5,
    "M/L": 6,
    "L": 7,
    "L/XL": 8,
    "XL": 9,
    "XL/XXL": 10,
    "XXL": 11,
    "XXXL": 12,
}

APPAREL_ALIASES: dict[str, str] = {
    "2XS": "XXS",
    "XXS": "XXS",
    "XS": "XS",
    "EXTRA SMALL": "XS",
    "X-SMALL": "XS",
    "S": "S",
    "SMALL": "S",
    "M": "M",
    "MED": "M",
    "MEDIUM": "M",
    "L": "L",
    "LARGE": "L",
    "XL": "XL",
    "X-LARGE": "XL",
    "EXTRA LARGE": "XL",
    "2XL": "XXL",
    "XXL": "XXL",
    "XX-LARGE": "XXL",
    "3XL": "XXXL",
    "XXXL": "XXXL",
}

_FRACTION_RE = re.compile(r"(\d{1,2})\s*(?:(\d)\s*/\s*(\d)|[½⅓⅔¼¾])")
_EU_EXPLICIT_RE = re.compile(
    r"(?:\bEUR?\b|\bFR\b)\s*[:\-]?\s*(\d{2}(?:[.,]\d+)?(?:\s*\d\s*/\s*\d|\s*[½⅓⅔])?)",
    re.IGNORECASE,
)
_UK_RE = re.compile(
    r"\bUK\s*[:\-]?\s*(\d{1,2}(?:[.,]\d+)?(?:\s*\d\s*/\s*\d|\s*[½])?)",
    re.IGNORECASE,
)
_US_WOMEN_RE = re.compile(
    r"\bUS\s*(?:W|WMN|WOMEN|W'S)\s*[:\-]?\s*(\d{1,2}(?:[.,]\d+)?(?:\s*[½])?)",
    re.IGNORECASE,
)
_US_RE = re.compile(
    r"\bUS\s*(?:M|MEN)?\s*[:\-]?\s*(\d{1,2}(?:[.,]\d+)?(?:\s*[½])?)",
    re.IGNORECASE,
)
_BARE_NUMBER_RE = re.compile(
    r"^(\d{2}(?:[.,]\d+)?(?:\s*\d\s*/\s*\d|\s*[½⅓⅔])?)$"
)
_KIDS_SIZE_RE = re.compile(r"\b\d{1,2}(?:\.\d)?\s*(?:C|K|TD|PS)\b", re.IGNORECASE)
_DUAL_APPAREL_RE = re.compile(
    r"\b(XXS|XS|S|M|L|XL|XXL|2XL)\s*[/\-]\s*(XXS|XS|S|M|L|XL|XXL|2XL)\b",
    re.IGNORECASE,
)


def _round_half(value: float) -> float:
    """Zaokrągla rozmiar EU do najbliższego kroku 0.5."""
    return round(value * 2.0) / 2.0


def _format_eu(value: float) -> str:
    rounded = _round_half(value)
    if rounded.is_integer():
        return f"EU {int(rounded)}"
    return f"EU {rounded:.1f}"


def _parse_numeric_token(token: str) -> float | None:
    cleaned = token.strip().replace(",", ".")
    unicode_fracs = {"½": 0.5, "⅓": 1.0 / 3.0, "⅔": 2.0 / 3.0, "¼": 0.25, "¾": 0.75}
    for sym, frac_val in unicode_fracs.items():
        if sym in cleaned:
            base = cleaned.replace(sym, "").strip()
            try:
                return float(base) + frac_val
            except ValueError:
                return None

    frac_match = re.match(r"^(\d+(?:\.\d+)?)\s+(\d+)\s*/\s*(\d+)$", cleaned)
    if frac_match:
        whole = float(frac_match.group(1))
        num = float(frac_match.group(2))
        den = float(frac_match.group(3))
        if den > 0:
            return whole + (num / den)
        return None

    try:
        return float(cleaned)
    except ValueError:
        return None


def _convert_from_table(value: float, table: dict[float, float], offset: float) -> float:
    half = _round_half(value)
    if half in table:
        return table[half]
    return _round_half(half + offset)


class SizeNormalizer:
    """Normalizuje rozmiary obuwia i ubrań oraz odfiltrowuje mało chodliwe rozmiary."""

    def __init__(self, settings: SizeSettings) -> None:
        self._settings = settings
        self._allowed_apparel = {s.strip().upper() for s in settings.apparel_allowed}

    def is_footwear(self, category: str) -> bool:
        return category.strip().lower() in FOOTWEAR_CATEGORIES

    def normalize(self, raw_size: str, category: str = "other") -> str | None:
        """Zwraca spójny zapis rozmiaru (np. 'EU 42.5', 'M', 'M/L') lub None."""
        text = re.sub(r"\s+", " ", (raw_size or "").strip())
        if not text:
            return None

        # Odrzuć oczywiste dziecięce oznaczenia rozmiarowe (np. 10C, 5K, 4TD)
        if _KIDS_SIZE_RE.search(text):
            return None

        if self.is_footwear(category):
            return self._normalize_footwear(text)

        apparel = self._normalize_apparel(text)
        if apparel is not None:
            return apparel

        # Fallback: gdy kategoria to 'other', ale rozmiar jest jawnie obuwniczy (np. EU 42.5, UK 8)
        if category == "other":
            return self._normalize_footwear(text)
        return None

    def _normalize_footwear(self, text: str) -> str | None:
        # 1. Jeśli napis ma jawne EU/EUR/FR (nawet w zapisie łączonym 'EU 42.5 / UK 8 / US 9')
        eu_match = _EU_EXPLICIT_RE.search(text)
        if eu_match:
            val = _parse_numeric_token(eu_match.group(1))
            if val is not None and 20.0 <= val <= 55.0:
                return _format_eu(val)

        # 2. UK
        uk_match = _UK_RE.search(text)
        if uk_match:
            val = _parse_numeric_token(uk_match.group(1))
            if val is not None and 1.0 <= val <= 18.0:
                eu = _convert_from_table(val, UK_TO_EU_TABLE, offset=34.0)
                return _format_eu(eu)

        # 3. US Women
        us_w_match = _US_WOMEN_RE.search(text)
        if us_w_match:
            val = _parse_numeric_token(us_w_match.group(1))
            if val is not None and 4.0 <= val <= 15.0:
                eu = _convert_from_table(val, US_WOMEN_TO_EU_TABLE, offset=31.0)
                return _format_eu(eu)

        # 4. US (domyślnie męski/unisex)
        us_match = _US_RE.search(text)
        if us_match:
            val = _parse_numeric_token(us_match.group(1))
            if val is not None and 3.0 <= val <= 18.0:
                eu = _convert_from_table(val, US_MEN_TO_EU_TABLE, offset=33.5)
                return _format_eu(eu)

        # 5. Sam zapis liczbowy, np. '42.5', '42 2/3', '43 1/3', '44'
        cleaned = re.sub(r"^(?:rozmiar|size)\s*[:\-]?\s*", "", text, flags=re.IGNORECASE).strip()
        bare_match = _BARE_NUMBER_RE.match(cleaned)
        if bare_match:
            val = _parse_numeric_token(bare_match.group(1))
            if val is not None and 20.0 <= val <= 55.0:
                return _format_eu(val)

        return None

    def _normalize_apparel(self, text: str) -> str | None:
        cleaned = re.sub(
            r"^(?:rozmiar|size|eu|int|us|uk)\s*[:\-]?\s*",
            "",
            text.upper(),
            flags=re.IGNORECASE,
        ).strip()

        # Rozmiary podwójne, np. M/L, S/M, L/XL
        dual_match = _DUAL_APPAREL_RE.search(cleaned)
        if dual_match:
            left = APPAREL_ALIASES.get(dual_match.group(1).upper(), dual_match.group(1).upper())
            right = APPAREL_ALIASES.get(dual_match.group(2).upper(), dual_match.group(2).upper())
            if left == right:
                return left
            return f"{left}/{right}"

        # Dokładne dopasowanie po oczyszczeniu
        if cleaned in APPAREL_ALIASES:
            return APPAREL_ALIASES[cleaned]

        # Dopasowanie pojedynczego tokenu rozmiaru w dłuższym tekście, np. 'M (EU)'
        token_match = re.match(
            r"^(XXS|2XS|XS|S|M|L|XL|XXL|2XL|3XL|XXXL)\b",
            cleaned,
        )
        if token_match:
            return APPAREL_ALIASES[token_match.group(1)]

        return None

    def is_liquid(self, normalized_size: str | None, category: str = "other") -> bool:
        """Sprawdza, czy znormalizowany rozmiar należy do chodliwych (EU 38-46 lub XS-XXL)."""
        if not normalized_size:
            return False

        if normalized_size.startswith("EU "):
            try:
                eu_val = float(normalized_size[3:])
            except ValueError:
                return False
            return self._settings.footwear_eu_min <= eu_val <= self._settings.footwear_eu_max

        if "/" in normalized_size:
            parts = [p.strip().upper() for p in normalized_size.split("/") if p.strip()]
            return bool(parts) and all(p in self._allowed_apparel for p in parts)

        return normalized_size.strip().upper() in self._allowed_apparel

    def sort_sizes(self, sizes: list[str]) -> list[str]:
        """Sortuje unikalne rozmiary logicznie (EU rosnąco, ubrania od XS do XXL)."""
        unique = list(dict.fromkeys(sizes))

        def sort_key(size: str) -> tuple[int, float, str]:
            if size.startswith("EU "):
                try:
                    return (0, float(size[3:]), size)
                except ValueError:
                    return (0, 999.0, size)
            if size in APPAREL_ORDER:
                return (1, float(APPAREL_ORDER[size]), size)
            return (2, 0.0, size)

        return sorted(unique, key=sort_key)
