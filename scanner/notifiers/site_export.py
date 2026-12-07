"""Eksport publicznej listy okazji do JSON dla serwisu www na GitHub Pages."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from scanner.models import DealType, EvaluatedDeal

_DEAL_LABELS_PL: dict[DealType, str] = {
    DealType.PRICE_ERROR: "Wyjątkowa obniżka",
    DealType.MEGA_DEAL: "Głęboka wyprzedaż",
    DealType.RESALE_CANDIDATE: "Wyprzedaż",
}

_FOOTWEAR_CATEGORIES = {"sneakers", "shoes"}

_KIDS_RE = re.compile(
    r"(?<!\w)(?:dla\s+dzieci|dzieci[eę]c\w*|dzieci|dziecko|junior\w*|kids?|youth|toddler|infant\w*|baby|ch[łl]opi[eę]c\w*|dziewcz[eę]c\w*|m[łl]odzie[żz]\w*|jr)(?!\w)",
    re.IGNORECASE,
)

_TEAMWEAR_RE = re.compile(
    r"(?:teamrise|entrada\s*22|park\s*20|dry\s*park|squadra\s*25|academy\s*25|academy\s*21|tempo\s*short|training\s*jersey)",
    re.IGNORECASE,
)

_TITLE_NOISE_RE = re.compile(
    r"(?:\s*\bEUR\s+(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|\d{2}(?:[.,/]\d+)?)\b|\s*\bOUTLET\b)+",
    re.IGNORECASE,
)


def clean_store_name(raw_name: str) -> str:
    """Zamienia wewnętrzną nazwę źródła na czystą nazwę sklepu pod serwis redakcyjny."""
    name = str(raw_name or "").strip()
    if " — " in name:
        name = name.split(" — ", 1)[0].strip()
    elif " - " in name:
        name = name.split(" - ", 1)[0].strip()
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
    return name or str(raw_name or "").strip()


def clean_display_title(raw_title: str) -> str:
    """Czyści surowe dopiski z nazw produktów (np. 'EUR M OUTLET') pod wyświetlanie na stronie."""
    title = _TITLE_NOISE_RE.sub("", str(raw_title or "")).strip()
    title = re.sub(r"\s{2,}", " ", title).strip(" -|/")
    if title and title[0].islower():
        title = title[0].upper() + title[1:]
    return title


def _dedup_title_key(brand: str, title: str) -> str:
    norm = re.sub(r"[^a-z0-9]+", " ", f"{brand} {title}".lower()).strip()
    return norm


def _sanitize_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """Czyści pojedynczy wpis pod stronę publiczną i odrzuca pozycje niespełniające standardu."""
    raw_title = str(item.get("title") or "").strip()
    if not raw_title or _KIDS_RE.search(raw_title):
        return None

    price_pln = float(item.get("price_pln") or 0.0)
    if price_pln <= 0:
        return None

    clean_item = dict(item)
    clean_item["title"] = clean_display_title(raw_title)
    clean_item["store_name"] = clean_store_name(str(item.get("store_name") or ""))

    old_val = item.get("old_price_pln")
    # Na stronie publicznej pokazujemy wyłącznie wiarygodne przekreślone ceny (do 4x / max -75%)
    if old_val is not None:
        old_f = float(old_val)
        if price_pln * 1.05 < old_f <= price_pln * 4.0:
            clean_item["old_price_pln"] = round(old_f, 2)
            clean_item["discount_pct"] = round(((old_f - price_pln) / old_f) * 100.0, 0)
        else:
            clean_item["old_price_pln"] = None
            clean_item["discount_pct"] = 0.0
    else:
        clean_item["discount_pct"] = 0.0

    # Wyższe rabaty są podświetlane tylko jeśli mają potwierdzoną wiarygodną cenę odniesienia
    clean_item["is_hot"] = bool(clean_item["discount_pct"] >= 45.0)
    return clean_item


def _curate_and_diversify(
    items: list[dict[str, Any]],
    *,
    max_items: int,
    max_per_store: int = 6,
) -> list[dict[str, Any]]:
    """Deduplikuje powtarzające się modele i układa zróżnicowaną siatkę sklepów oraz marek."""
    # 1. Deduplikacja po (marka, oczyszczony tytuł) — np. 5 identycznych Nike SB Force 58 -> 1 karta
    by_title: dict[str, dict[str, Any]] = {}
    for item in items:
        tkey = _dedup_title_key(str(item.get("brand") or ""), str(item.get("title") or ""))
        prev = by_title.get(tkey)
        if prev is None:
            by_title[tkey] = item
            continue
        # Zachowaj kartę ze zdjęciem, większą liczbą rozmiarów i niższą ceną
        score_new = (
            bool(item.get("image_url")),
            len(item.get("sizes") or []),
            float(item.get("discount_pct") or 0.0),
            -float(item.get("price_pln") or 0.0),
        )
        score_prev = (
            bool(prev.get("image_url")),
            len(prev.get("sizes") or []),
            float(prev.get("discount_pct") or 0.0),
            -float(prev.get("price_pln") or 0.0),
        )
        if score_new > score_prev:
            by_title[tkey] = item

    # 2. Podział wg sklepu i sortowanie jakościowe w ramach każdego sklepu
    # Lifestyle sneakers/streetwear ze zdjęciem i realnym rabatem zawsze przed bazową odzieżą treningową
    by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in by_title.values():
        by_store[str(item.get("store_name") or "Sklep")].append(item)

    def _item_quality_key(x: dict[str, Any]) -> tuple[Any, ...]:
        is_teamwear = bool(_TEAMWEAR_RE.search(str(x.get("title") or "")))
        has_img = bool(x.get("image_url"))
        has_sizes = len(x.get("sizes") or []) > 0
        disc = float(x.get("discount_pct") or 0.0)
        return (
            not is_teamwear,
            has_img,
            has_sizes,
            disc >= 30.0,
            disc,
            str(x.get("updated_at") or ""),
        )

    for store_items in by_store.values():
        store_items.sort(key=_item_quality_key, reverse=True)

    # Kolejność sklepów: najpierw te z najwyższą jakością najlepszej oferty
    ordered_stores = sorted(
        by_store.keys(),
        key=lambda s: _item_quality_key(by_store[s][0]),
        reverse=True,
    )

    # 3. Round-robin pomiędzy sklepami (max `max_per_store` na sklep), żeby góra strony była różnorodna
    curated: list[dict[str, Any]] = []
    for round_idx in range(max_per_store):
        for store_name in ordered_stores:
            store_list = by_store[store_name]
            if round_idx < len(store_list):
                curated.append(store_list[round_idx])
                if len(curated) >= max_items:
                    return curated

    return curated


def export_public_deals_json(
    deals: list[EvaluatedDeal],
    output_path: Path | str,
    *,
    max_items: int = 72,
    stores_count: int = 0,
) -> Path:
    """Łączy nowe okazje z istniejącym deals.json i zapisuje czystą, zróżnicowaną listę pod stronę www."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()

    existing_items: list[dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("deals"), list):
                existing_items = [x for x in raw["deals"] if isinstance(x, dict)]
        except (ValueError, OSError):
            existing_items = []

    merged: dict[str, dict[str, Any]] = {}
    cutoff = datetime.now(timezone.utc) - timedelta(hours=36)
    for item in existing_items:
        key = str(item.get("id") or "")
        if not key:
            continue
        raw_ts = str(item.get("updated_at") or "")
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if ts < cutoff:
                continue
        except ValueError:
            pass
        sanitized = _sanitize_item(item)
        if sanitized is not None:
            merged[key] = sanitized

    for deal in deals:
        if not deal.should_notify:
            continue
        c = deal.candidate
        item_key = f"{c.store.id}:{c.product_key}"
        group = "footwear" if c.category in _FOOTWEAR_CATEGORIES else "apparel"
        raw_item = {
            "id": item_key,
            "badge": _DEAL_LABELS_PL[c.deal_type],
            "is_hot": c.deal_type in {DealType.PRICE_ERROR, DealType.MEGA_DEAL},
            "group": group,
            "category": c.category,
            "brand": c.canonical_brand,
            "title": c.offer.title,
            "sku": c.extracted_sku,
            "store_name": c.store.name,
            "price_pln": round(c.price_pln, 2),
            "old_price_pln": round(c.reference_price_pln, 2) if c.reference_price_pln else None,
            "discount_pct": round(c.discount_pct, 0),
            "shipping_pln": round(c.shipping_pln, 2),
            "total_cost_pln": round(c.total_cost_pln, 2),
            "currency": c.offer.currency,
            "raw_price": round(c.offer.price, 2),
            "sizes": c.available_sizes,
            "url": c.offer.url,
            "image_url": c.offer.image_url,
            "updated_at": now_iso,
        }
        sanitized = _sanitize_item(raw_item)
        if sanitized is not None:
            merged[item_key] = sanitized

    curated_items = _curate_and_diversify(list(merged.values()), max_items=max_items)

    payload = {
        "updated_at": now_iso,
        "stores_monitored": stores_count,
        "total_deals": len(curated_items),
        "deals": curated_items,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
