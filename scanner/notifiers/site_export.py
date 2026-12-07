"""Eksport publicznej listy okazji do JSON dla strony-wizytówki na GitHub Pages."""

from __future__ import annotations

import json
from datetime import datetime, timezone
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
    for item in existing_items:
        key = str(item.get("id") or "")
        if key:
            merged[key] = item

    for deal in deals:
        if not deal.should_notify:
            continue
        c = deal.candidate
        item_key = f"{c.store.id}:{c.product_key}"
        group = "footwear" if c.category in _FOOTWEAR_CATEGORIES else "apparel"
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

    # Najnowsze i największe rabaty na górze
    sorted_items = sorted(
        merged.values(),
        key=lambda x: (str(x.get("updated_at") or ""), float(x.get("discount_pct") or 0.0)),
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
