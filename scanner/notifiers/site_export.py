"""Eksport publicznej listy wyprzedaży do JSON dla serwisu www na GitHub Pages."""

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
    r"(?:teamrise|teamgoal|teamliga|entrada\s*\d{2}|park\s*\d{2}|dry\s*park|squadra\s*\d{2}|academy\s*\d{2}|tiro\s*\d{2}|league\s*training|tempo\s*short|training\s*jersey|match\s*jersey)",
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
    return re.sub(r"[^a-z0-9]+", " ", f"{brand} {title}".lower()).strip()


def _sanitize_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """Czyści pojedynczy wpis pod stronę publiczną i odrzuca pozycje niespełniające standardu."""
    raw_title = str(item.get("title") or "").strip()
    if not raw_title or _KIDS_RE.search(raw_title) or _TEAMWEAR_RE.search(raw_title):
        return None

    price_pln = float(item.get("price_pln") or 0.0)
    if price_pln <= 0:
        return None

    clean_item = dict(item)
    clean_item["title"] = clean_display_title(raw_title)
    clean_item["store_name"] = clean_store_name(str(item.get("store_name") or ""))
    currency = str(item.get("currency") or "PLN").upper()
    default_region = "PL" if currency == "PLN" else ("UK" if currency == "GBP" else "UE")
    clean_item["region"] = str(item.get("region") or default_region)

    old_val = item.get("old_price_pln")
    # Na stronie publicznej pokazujemy wyłącznie wiarygodne przekreślone ceny (do 5x / max -80%)
    if old_val is not None:
        old_f = float(old_val)
        if price_pln * 1.05 < old_f <= price_pln * 5.0:
            clean_item["old_price_pln"] = round(old_f, 2)
            clean_item["discount_pct"] = round(((old_f - price_pln) / old_f) * 100.0, 0)
        else:
            clean_item["old_price_pln"] = None
            clean_item["discount_pct"] = 0.0
    else:
        clean_item["discount_pct"] = 0.0

    clean_item["is_hot"] = bool(clean_item["discount_pct"] >= 45.0)
    return clean_item


def _item_quality_key(x: dict[str, Any]) -> tuple[Any, ...]:
    has_img = bool(x.get("image_url"))
    sizes_cnt = len(x.get("sizes") or [])
    disc = float(x.get("discount_pct") or 0.0)
    has_real_disc = disc >= 20.0
    return (
        has_img,
        has_real_disc,
        sizes_cnt > 0,
        disc >= 40.0,
        disc,
        sizes_cnt,
        str(x.get("updated_at") or ""),
    )


def _curate_and_diversify(
    items: list[dict[str, Any]],
    *,
    max_items: int,
    max_per_store: int = 6,
    max_per_brand: int = 12,
) -> list[dict[str, Any]]:
    """Deduplikuje modele oraz układa zróżnicowaną siatkę obejmującą wszystkie dostępne marki i sklepy."""
    # 1. Deduplikacja po (marka, oczyszczony tytuł)
    by_title: dict[str, dict[str, Any]] = {}
    for item in items:
        tkey = _dedup_title_key(str(item.get("brand") or ""), str(item.get("title") or ""))
        prev = by_title.get(tkey)
        if prev is None:
            by_title[tkey] = item
            continue
        score_new = (
            bool(item.get("image_url")),
            float(item.get("discount_pct") or 0.0) >= 20.0,
            len(item.get("sizes") or []),
            float(item.get("discount_pct") or 0.0),
            -float(item.get("price_pln") or 0.0),
        )
        score_prev = (
            bool(prev.get("image_url")),
            float(prev.get("discount_pct") or 0.0) >= 20.0,
            len(prev.get("sizes") or []),
            float(prev.get("discount_pct") or 0.0),
            -float(prev.get("price_pln") or 0.0),
        )
        if score_new > score_prev:
            by_title[tkey] = item

    unique_items = list(by_title.values())
    if not unique_items:
        return []

    curated: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    store_counts: dict[str, int] = defaultdict(int)
    brand_counts: dict[str, int] = defaultdict(int)

    def _try_add(item: dict[str, Any]) -> bool:
        item_id = str(item.get("id") or "")
        if item_id in used_ids:
            return False
        s_name = str(item.get("store_name") or "Sklep")
        b_name = str(item.get("brand") or "Marka")
        if store_counts[s_name] >= max_per_store or brand_counts[b_name] >= max_per_brand:
            return False
        used_ids.add(item_id)
        store_counts[s_name] += 1
        brand_counts[b_name] += 1
        curated.append(item)
        return True

    # 2. Runda otwierająca (hero): po 1 topowej ofercie z każdej dostępnej marki (różne sklepy)
    by_brand: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in unique_items:
        by_brand[str(item.get("brand") or "Marka")].append(item)
    for b_items in by_brand.values():
        b_items.sort(key=_item_quality_key, reverse=True)

    ordered_brands = sorted(
        by_brand.keys(),
        key=lambda b: _item_quality_key(by_brand[b][0]),
        reverse=True,
    )
    hero_stores_used: set[str] = set()
    for brand in ordered_brands:
        chosen = next(
            (x for x in by_brand[brand] if str(x.get("store_name") or "") not in hero_stores_used),
            by_brand[brand][0],
        )
        if _try_add(chosen):
            hero_stores_used.add(str(chosen.get("store_name") or ""))
            if len(curated) >= max_items:
                return curated

    # 3. Round-robin pomiędzy sklepami (z poszanowaniem limitów per sklep i per marka)
    by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in unique_items:
        if str(item.get("id") or "") not in used_ids:
            by_store[str(item.get("store_name") or "Sklep")].append(item)
    for store_items in by_store.values():
        store_items.sort(key=_item_quality_key, reverse=True)

    ordered_stores = sorted(
        by_store.keys(),
        key=lambda s: _item_quality_key(by_store[s][0]),
        reverse=True,
    )

    progress = True
    while progress and len(curated) < max_items:
        progress = False
        for store_name in ordered_stores:
            if store_counts[store_name] >= max_per_store:
                continue
            store_list = by_store[store_name]
            while store_list:
                cand = store_list.pop(0)
                if _try_add(cand):
                    progress = True
                    break
            if len(curated) >= max_items:
                return curated

    return curated


def export_public_deals_json(
    deals: list[EvaluatedDeal],
    output_path: Path | str,
    *,
    showcase_items: list[dict[str, Any]] | None = None,
    max_items: int = 72,
    stores_count: int = 0,
) -> Path:
    """Łączy okazje ze skanera i wyselekcjonowane wyprzedaże marek w czysty deals.json dla strony."""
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

    fresh_merged: dict[str, dict[str, Any]] = {}

    # Dodaj wyselekcjonowane wyprzedaże ze wszystkich marek z bieżącego skanu
    for raw_sc in showcase_items or []:
        key = str(raw_sc.get("id") or "")
        if not key:
            continue
        item_with_ts = dict(raw_sc)
        item_with_ts["updated_at"] = now_iso
        sanitized = _sanitize_item(item_with_ts)
        if sanitized is not None:
            fresh_merged[key] = sanitized

    # Najważniejsze okazje z Etapu B nadpisują/uzupełniają wpisy dla tego samego produktu
    for deal in deals:
        if not deal.should_notify:
            continue
        c = deal.candidate
        item_key = f"{c.store.id}:{c.product_key}"
        group = "footwear" if c.category in _FOOTWEAR_CATEGORIES else "apparel"
        # Zachowaj przekreśloną cenę sklepową, jeśli reference_price_pln z historii == cena promocyjna
        best_old_price = c.reference_price_pln
        if (not best_old_price or best_old_price <= c.price_pln * 1.05) and c.original_price_pln:
            best_old_price = c.original_price_pln

        deal_region = "PL" if c.offer.currency == "PLN" else ("UK" if c.offer.currency == "GBP" else "UE")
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
            "region": deal_region,
            "price_pln": round(c.price_pln, 2),
            "old_price_pln": round(best_old_price, 2) if best_old_price else None,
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
            fresh_merged[item_key] = sanitized

    # Jeśli bieżący skan zwrócił pełny katalog (>= 12 ofert), publikuj wyłącznie świeże aktywne oferty
    # (nie trzymaj wyprzedanych/404 ofert przez 36h). Starsze wpisy służą wyłącznie jako awaryjny fallback.
    if len(fresh_merged) >= 12:
        merged = fresh_merged
    else:
        merged = {}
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
        merged.update(fresh_merged)

    curated_items = _curate_and_diversify(list(merged.values()), max_items=max_items)

    payload = {
        "updated_at": now_iso,
        "stores_monitored": stores_count,
        "total_deals": len(curated_items),
        "deals": curated_items,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
