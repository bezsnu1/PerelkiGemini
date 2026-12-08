"""Strumieniowy konektor feedów produktowych XML/CSV/TSV/JSON (z obsługą .gz)."""

from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import xml.etree.ElementTree as ET
from typing import Any, BinaryIO, Iterator

from scanner.connectors.base import (
    BaseStoreConnector,
    infer_category,
    parse_in_stock,
    parse_price_with_currency,
)
from scanner.models import ConnectorResult, ProductOffer, ProductVariant

logger = logging.getLogger(__name__)

# Domyślne mapowania pól obsługujące Google Merchant, Awin, TradeTracker, Admitad
DEFAULT_FIELD_CANDIDATES: dict[str, tuple[str, ...]] = {
    "id": ("id", "aw_product_id", "product_id", "offer_id", "sku"),
    "group_id": ("item_group_id", "product_group_id", "group_id", "parent_id", "model_id"),
    "title": ("title", "product_name", "name"),
    "brand": ("brand", "brand_name", "manufacturer", "vendor"),
    "price": ("sale_price", "search_price", "price", "current_price"),
    "fallback_price": ("price", "regular_price", "store_price"),
    "original_price": ("price", "rrp_price", "original_price", "old_price", "compare_at_price"),
    "url": ("link", "aw_deep_link", "url", "product_url", "deep_link"),
    "image_url": ("image_link", "merchant_image_url", "image_url", "image", "picture"),
    "size": ("size", "sizes", "rozmiar", "variant_size"),
    "availability": ("availability", "in_stock", "stock_status", "available"),
    "sku": ("mpn", "manufacturer_part_number", "sku", "style_code", "model_number"),
    "category": (
        "product_type",
        "google_product_category",
        "merchant_category",
        "category_name",
        "category",
    ),
    "description": ("description", "short_description"),
}


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[-1].lower()
    return tag.lower()


def _detect_format(url: str, content_type: str, configured: str | None) -> str:
    if configured:
        return configured.strip().lower()
    lower_url = url.lower()
    if lower_url.endswith(".gz"):
        lower_url = lower_url[:-3]
    if lower_url.endswith((".xml", ".rss", ".atom")) or "xml" in content_type.lower():
        return "xml"
    if lower_url.endswith(".tsv") or "tab-separated" in content_type.lower():
        return "tsv"
    if lower_url.endswith(".csv") or "csv" in content_type.lower():
        return "csv"
    if lower_url.endswith((".json", ".ndjson", ".jsonl")) or "json" in content_type.lower():
        return "json"
    return "xml"


def _open_maybe_gzip(spool: BinaryIO) -> BinaryIO:
    head = spool.read(2)
    spool.seek(0)
    if head == b"\x1f\x8b":
        return gzip.GzipFile(fileobj=spool, mode="rb")  # type: ignore[return-value]
    return spool


class FeedConnector(BaseStoreConnector):
    """Konektor strumieniowo parsujący feedy XML/CSV/TSV/JSON (także .gz)."""

    async def fetch_offers(self) -> ConnectorResult:
        stream_res = await self._stream_to_spool(self.store.url, use_conditional=True)
        if stream_res.not_modified or stream_res.spool is None:
            return ConnectorResult(
                offers=[],
                not_modified=True,
                etag=stream_res.etag,
                last_modified=stream_res.last_modified,
                items_parsed=0,
            )

        feed_format = _detect_format(
            self.store.url,
            stream_res.content_type,
            self.store.extra.get("format"),
        )
        raw_stream = stream_res.spool
        try:
            decoded_stream = _open_maybe_gzip(raw_stream)
            try:
                rows_iter = self._iter_rows(decoded_stream, feed_format)
                offers, items_parsed = self._build_grouped_offers(rows_iter)
            finally:
                if decoded_stream is not raw_stream:
                    decoded_stream.close()
        finally:
            raw_stream.close()

        return ConnectorResult(
            offers=offers,
            not_modified=False,
            etag=stream_res.etag,
            last_modified=stream_res.last_modified,
            items_parsed=items_parsed,
        )

    def _iter_rows(
        self,
        binary_stream: BinaryIO,
        feed_format: str,
    ) -> Iterator[dict[str, Any]]:
        if feed_format == "xml":
            yield from self._iter_xml(binary_stream)
        elif feed_format in {"csv", "tsv"}:
            default_delim = "\t" if feed_format == "tsv" else ","
            delimiter = str(self.store.extra.get("delimiter", default_delim))
            encoding = str(self.store.extra.get("encoding", "utf-8-sig"))
            yield from self._iter_delimited(binary_stream, delimiter=delimiter, encoding=encoding)
        elif feed_format == "json":
            yield from self._iter_json(binary_stream)
        else:
            raise ValueError(f"Nieobsługiwany format feedu: {feed_format}")

    def _iter_xml(self, binary_stream: BinaryIO) -> Iterator[dict[str, Any]]:
        target_tag = str(self.store.extra.get("item_tag", "item")).strip().lower()
        target_tags = {target_tag, "entry", "offer", "product"} if target_tag == "item" else {target_tag}

        context = ET.iterparse(binary_stream, events=("end",))
        for _event, elem in context:
            tag = _strip_ns(elem.tag)
            if tag not in target_tags:
                continue
            # Pomijaj elementy-kontenery bez dzieci tekstowych (np. zewnętrzny <products>)
            if len(elem) == 0:
                continue
            row: dict[str, Any] = {}
            for child in elem:
                key = _strip_ns(child.tag)
                val = (child.text or "").strip()
                if val and key not in row:
                    row[key] = val
            # Obsłuż również atrybuty samego elementu (np. <offer id="...">)
            for attr_k, attr_v in elem.attrib.items():
                key = _strip_ns(attr_k)
                if attr_v and key not in row:
                    row[key] = attr_v.strip()

            elem.clear()
            if row:
                yield row

    def _iter_delimited(
        self,
        binary_stream: BinaryIO,
        *,
        delimiter: str,
        encoding: str,
    ) -> Iterator[dict[str, Any]]:
        text_stream = io.TextIOWrapper(binary_stream, encoding=encoding, errors="replace", newline="")
        try:
            reader = csv.DictReader(text_stream, delimiter=delimiter)
            for raw_row in reader:
                if not raw_row:
                    continue
                normalized = {
                    (k or "").strip().lower(): (v.strip() if isinstance(v, str) else v)
                    for k, v in raw_row.items()
                    if k is not None
                }
                if any(normalized.values()):
                    yield normalized
        finally:
            text_stream.detach()

    def _iter_json(self, binary_stream: BinaryIO) -> Iterator[dict[str, Any]]:
        encoding = str(self.store.extra.get("encoding", "utf-8"))
        items_path = self.store.extra.get("items_path")
        raw_bytes = binary_stream.read()
        text = raw_bytes.decode(encoding, errors="replace").strip()
        if not text:
            return

        # Najpierw spróbuj klasyczny JSON; jeśli nie — NDJSON linia po linii
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict):
                    yield {str(k).lower(): v for k, v in obj.items()}
            return

        node: Any = parsed
        if items_path and isinstance(node, dict):
            for part in str(items_path).split("."):
                if isinstance(node, dict):
                    node = node.get(part)
        elif isinstance(node, dict):
            for candidate_key in ("items", "products", "offers", "data"):
                if isinstance(node.get(candidate_key), list):
                    node = node[candidate_key]
                    break

        if isinstance(node, list):
            for item in node:
                if isinstance(item, dict):
                    yield {str(k).lower(): v for k, v in item.items()}

    def _get_field(self, row: dict[str, Any], logical_name: str) -> Any:
        mapping = self.store.extra.get("mapping") or {}
        if logical_name in mapping:
            mapped_col = str(mapping[logical_name]).strip().lower()
            val = row.get(mapped_col)
            if val not in (None, ""):
                return val

        for candidate in DEFAULT_FIELD_CANDIDATES.get(logical_name, ()):
            val = row.get(candidate)
            if val not in (None, ""):
                return val
        return None

    def _build_grouped_offers(
        self,
        rows: Iterator[dict[str, Any]],
    ) -> tuple[list[ProductOffer], int]:
        grouped: dict[str, dict[str, Any]] = {}
        items_parsed = 0

        for row in rows:
            items_parsed += 1
            title = str(self._get_field(row, "title") or "").strip()
            url = str(self._get_field(row, "url") or "").strip()
            if not title or not url:
                continue

            sale_price, sale_currency = parse_price_with_currency(self._get_field(row, "price"))
            fallback_price, fallback_currency = parse_price_with_currency(
                self._get_field(row, "fallback_price")
            )
            effective_price = sale_price or fallback_price
            if effective_price is None or effective_price <= 0:
                continue

            original_price, orig_currency = parse_price_with_currency(
                self._get_field(row, "original_price")
            )
            if original_price is not None and original_price <= effective_price:
                original_price = None

            detected_currency = (
                sale_currency
                if sale_price is not None and sale_currency is not None
                else (
                    fallback_currency
                    if fallback_price is not None and fallback_currency is not None
                    else None
                )
            )
            if detected_currency is None:
                detected_currency = sale_currency or fallback_currency or orig_currency

            item_id = str(self._get_field(row, "id") or "").strip()
            group_id = str(self._get_field(row, "group_id") or "").strip()
            sku = str(self._get_field(row, "sku") or "").strip() or None
            brand = str(self._get_field(row, "brand") or "").strip()
            image_url = str(self._get_field(row, "image_url") or "").strip() or None
            raw_category = str(self._get_field(row, "category") or "").strip() or None
            description = str(self._get_field(row, "description") or "").strip() or None
            raw_size = str(self._get_field(row, "size") or "").strip()
            in_stock = parse_in_stock(self._get_field(row, "availability"))

            # Klucz grupowania: item_group_id > mpn/sku > url > item_id
            group_key = group_id or (sku.upper() if sku else "") or item_id or url
            product_id = group_id or item_id or group_key

            # Obsługa listy rozmiarów rozdzielonych przecinkiem/średnikiem w jednej kolumnie CSV
            size_tokens = (
                [tok.strip() for tok in raw_size.replace("|", ",").replace(";", ",").split(",") if tok.strip()]
                if ("," in raw_size or ";" in raw_size or "|" in raw_size)
                else ([raw_size] if raw_size else [])
            )

            entry = grouped.get(group_key)
            if entry is None:
                entry = {
                    "product_id": product_id,
                    "brand": brand,
                    "title": title,
                    "sku": sku,
                    "category": infer_category(title, raw_category),
                    "price": effective_price,
                    "original_price": original_price,
                    "detected_currency": detected_currency,
                    "url": url,
                    "image_url": image_url,
                    "raw_category": raw_category,
                    "description": description,
                    "variants": [],
                    "has_any_in_stock": False,
                }
                grouped[group_key] = entry
            else:
                if in_stock and (not entry["has_any_in_stock"] or effective_price < entry["price"]):
                    entry["price"] = effective_price
                if original_price and (
                    entry["original_price"] is None or original_price > entry["original_price"]
                ):
                    entry["original_price"] = original_price
                if not entry["sku"] and sku:
                    entry["sku"] = sku
                if not entry["image_url"] and image_url:
                    entry["image_url"] = image_url
                if not entry["brand"] and brand:
                    entry["brand"] = brand
                if not entry["detected_currency"] and detected_currency:
                    entry["detected_currency"] = detected_currency

            if in_stock:
                entry["has_any_in_stock"] = True

            if size_tokens:
                for token in size_tokens:
                    entry["variants"].append(
                        ProductVariant(
                            raw_size=token,
                            in_stock=in_stock,
                            price=effective_price,
                            compare_at_price=original_price,
                            sku=sku,
                            variant_id=item_id or None,
                        )
                    )
            else:
                entry["variants"].append(
                    ProductVariant(
                        raw_size="",
                        in_stock=in_stock,
                        price=effective_price,
                        compare_at_price=original_price,
                        sku=sku,
                        variant_id=item_id or None,
                    )
                )

        offers: list[ProductOffer] = []
        for entry in grouped.values():
            if not entry["has_any_in_stock"]:
                continue
            detected = entry.get("detected_currency")
            if detected and detected != self.store.currency:
                logger.warning(
                    "Feed %s: cena w %s, konfiguracja mówi %s — używam %s.",
                    self.store.id,
                    detected,
                    self.store.currency,
                    detected,
                )
            offers.append(
                ProductOffer(
                    store_id=self.store.id,
                    store_name=self.store.name,
                    product_id=entry["product_id"],
                    brand=entry["brand"],
                    title=entry["title"],
                    sku=entry["sku"],
                    category=entry["category"],
                    price=entry["price"],
                    original_price=entry["original_price"],
                    currency=detected or self.store.currency,
                    url=entry["url"],
                    image_url=entry["image_url"],
                    variants=entry["variants"],
                    raw_category=entry["raw_category"],
                    description=entry["description"],
                )
            )

        return offers, items_parsed
