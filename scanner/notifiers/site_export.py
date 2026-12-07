"""Eksport publicznej listy okazji do JSON dla strony-wizytówki na GitHub Pages."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from scanner.models import DealType, EvaluatedDeal

_DEAL_LABELS_PL: dict[DealType, str] = {
    DealType.PRICE_ERROR: "Super okazja",
    DealType.MEGA_DEAL: "Głęboka wyprzedaż",
    DealType.RESALE_CANDIDATE: "Wyprzedaż",
}

_FOOTWEAR_CATEGORIES = {"sneakers", "shoes"}


def export_public_deals_json(
    deals: list[EvaluatedDeal],
    output_path: Path | str,
    *,
    max_items: int = 80,
    stores_count: int = 0,
) -> Path:
    """Łączy nowe okazje z istniejącym deals.json i zapisuje czystą listę pod stronę www."""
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
        # Usuń stare wpisy (>36h) oraz anomalie cenowe ze starych uruchomień
        raw_ts = str(item.get("updated_at") or "")
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if ts < cutoff:
                continue
        except ValueError:
            pass
        p_val = float(item.get("price_pln") or 0.0)
        old_val = item.get("old_price_pln")
        if old_val is not None and (float(old_val) <= p_val * 1.02 or float(old_val) > p_val * 6.0):
            item = dict(item)
            item["old_price_pln"] = None
            item["discount_pct"] = 0.0
        merged[key] = item

    for deal in deals:
        if not deal.should_notify:
            continue
        c = deal.candidate
        item_key = f"{c.store.id}:{c.product_key}"
        group = "footwear" if c.category in _FOOTWEAR_CATEGORIES else "apparel"
        valid_old_price = (
            round(c.reference_price_pln, 2)
            if c.reference_price_pln and c.price_pln * 1.02 < c.reference_price_pln <= c.price_pln * 6.0
            else None
        )
        valid_discount = round(c.discount_pct, 0) if valid_old_price else 0.0
        merged[item_key] = {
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
            "old_price_pln": valid_old_price,
            "discount_pct": valid_discount,
            "shipping_pln": round(c.shipping_pln, 2),
            "total_cost_pln": round(c.total_cost_pln, 2),
            "currency": c.offer.currency,
            "raw_price": round(c.offer.price, 2),
            "sizes": c.available_sizes,
            "url": c.offer.url,
            "image_url": c.offer.image_url,
            "updated_at": now_iso,
        }

    # Najnowsze i największe realne rabaty na górze
    sorted_items = sorted(
        merged.values(),
        key=lambda x: (
            bool(x.get("is_hot")),
            float(x.get("discount_pct") or 0.0),
            str(x.get("updated_at") or ""),
        ),
        reverse=True,
    )[:max_items]

    payload = {
        "updated_at": now_iso,
        "stores_monitored": stores_count,
        "total_deals": len(sorted_items),
        "deals": sorted_items,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
