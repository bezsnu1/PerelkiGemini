"""Lekki, konfigurowalny konektor HTML oparty na selectolax i selektorach CSS z YAML."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from scanner.connectors.base import (
    BaseStoreConnector,
    StoreFetchError,
    infer_category,
    parse_price_with_currency,
    resolve_local_file_url,
)
from scanner.models import ConnectorResult, ProductOffer, ProductVariant

logger = logging.getLogger(__name__)


def _with_query_param(url: str, param: str, value: str) -> str:
    """Zwraca URL z dodanym lub zaktualizowanym parametrem query string (np. ?p=2)."""
    parts = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    params.append((param, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def _pick_srcset_url(raw_srcset: str, pick: str = "first") -> str:
    """Wyciąga pierwszy lub ostatni poprawny URL z atrybutu srcset."""
    candidates: list[str] = []
    for entry in raw_srcset.split(","):
        cleaned = entry.strip()
        if not cleaned:
            continue
        url_part = cleaned.split()[0].strip()
        if url_part and not url_part.lower().startswith("data:"):
            candidates.append(url_part)
    if not candidates:
        return ""
    return candidates[-1] if pick == "last" else candidates[0]


class HtmlConnector(BaseStoreConnector):
    """Parsuje strony kategorii/wyprzedaży HTML z opcjonalnym doczytywaniem rozmiarów z kart produktu."""

    async def fetch_offers(self) -> ConnectorResult:
        selectors: dict[str, str] = dict(self.store.extra.get("selectors") or {})
        card_selector = selectors.get("product_card")
        if not card_selector:
            raise ValueError(
                f"Sklep {self.store.id}: konektor html wymaga extra.selectors.product_card"
            )

        max_pages = int(self.store.extra.get("max_pages", 3))
        page_param = str(self.store.extra.get("page_param") or "").strip()
        page_start = int(self.store.extra.get("page_start", 1))
        is_local = resolve_local_file_url(self.store.url) is not None
        public_base = str(self.store.extra.get("base_public_url") or self.store.url)

        current_url: str | None = self.store.url
        visited: set[str] = set()
        seen_offer_keys: set[tuple[str, str]] = set()
        offers: list[ProductOffer] = []
        latest_etag: str | None = self.etag
        latest_last_modified: str | None = self.last_modified
        items_parsed = 0

        for page_num in range(1, max_pages + 1):
            if not current_url or current_url in visited:
                break
            visited.add(current_url)

            use_cond = (page_num == 1) and (not is_local)
            try:
                res = await self._fetch_bytes(current_url, use_conditional=use_cond)
            except StoreFetchError as exc:
                if page_num > 1 and "HTTP 404" in str(exc):
                    logger.debug(
                        "Koniec paginacji dla %s na stronie %d (HTTP 404).",
                        self.store.id,
                        page_num,
                    )
                    break
                raise
            if res.not_modified:
                return ConnectorResult(
                    offers=[],
                    not_modified=True,
                    etag=res.etag,
                    last_modified=res.last_modified,
                    items_parsed=0,
                )
            if page_num == 1:
                latest_etag = res.etag
                latest_last_modified = res.last_modified

            html_text = res.content.decode("utf-8", errors="replace")
            tree = LexborHTMLParser(html_text)
            cards = tree.css(card_selector)
            items_parsed += len(cards)

            new_on_page = 0
            for card in cards:
                offer = self._parse_card(card, selectors, public_base)
                if offer is None:
                    continue
                offer_sig = (offer.product_id, offer.url)
                if offer_sig in seen_offer_keys:
                    continue
                seen_offer_keys.add(offer_sig)
                offers.append(offer)
                new_on_page += 1

            if is_local or not cards or new_on_page == 0:
                break

            next_sel = selectors.get("next_page")
            next_node = tree.css_first(next_sel) if next_sel else None
            next_href = next_node.attributes.get("href") if next_node is not None else None
            if next_href:
                current_url = urljoin(current_url, next_href)
            elif page_param and page_num < max_pages:
                next_page_val = str(page_start + page_num)
                current_url = _with_query_param(self.store.url, page_param, next_page_val)
            else:
                current_url = None

        detail_cfg = self.store.extra.get("detail_sizes")
        if isinstance(detail_cfg, dict) and detail_cfg.get("selector") and not is_local:
            offers = await self._enrich_detail_sizes(offers, detail_cfg)

        return ConnectorResult(
            offers=offers,
            not_modified=False,
            etag=latest_etag,
            last_modified=latest_last_modified,
            items_parsed=items_parsed,
        )

    async def _enrich_detail_sizes(
        self,
        offers: list[ProductOffer],
        detail_cfg: dict[str, Any],
    ) -> list[ProductOffer]:
        """Doczytuje realne dostępne rozmiary z kart produktów wyłącznie dla najbardziej obiecujących ofert."""
        size_selector = str(detail_cfg.get("selector") or "").strip()
        if not size_selector:
            return offers

        max_fetches = max(0, int(detail_cfg.get("max_fetches", 24)))
        if max_fetches == 0:
            return offers

        max_raw_price = detail_cfg.get("max_raw_price")
        min_discount_pct = float(detail_cfg.get("min_discount_pct", 0.0) or 0.0)
        exclude_subs = [
            str(s).strip().lower()
            for s in (
                detail_cfg.get("exclude_substrings")
                or ["niedostępne", "niedostepne", "wybierz", "ausverkauft", "unavailable", "sold out"]
            )
            if str(s).strip()
        ]
        brand_hints = [
            str(b).strip().lower()
            for b in (detail_cfg.get("brand_hints") or [])
            if str(b).strip()
        ]
        skip_title_subs = [
            str(s).strip().lower()
            for s in (detail_cfg.get("skip_title_substrings") or [])
            if str(s).strip()
        ]

        candidates_idx: list[tuple[float, float, int]] = []
        for idx, offer in enumerate(offers):
            if offer.variants or not offer.url.startswith(("http://", "https://")):
                continue
            hay = f"{offer.brand} {offer.title}".lower()
            if brand_hints and not any(b in hay for b in brand_hints):
                continue
            if skip_title_subs and any(s in hay for s in skip_title_subs):
                continue
            if max_raw_price is not None and offer.price > float(max_raw_price):
                continue

            disc = 0.0
            if offer.original_price and offer.original_price > offer.price:
                disc = ((offer.original_price - offer.price) / offer.original_price) * 100.0
            if min_discount_pct > 0 and disc < min_discount_pct:
                # Pozwól też na bardzo tanie pozycje bez przekreślonej ceny
                if max_raw_price is None or offer.price > float(max_raw_price) * 0.65:
                    continue
            candidates_idx.append((-disc, offer.price, idx))

        candidates_idx.sort()
        fetched_by_url: dict[str, list[ProductVariant]] = {}
        fetches_done = 0

        for _, _, idx in candidates_idx:
            if fetches_done >= max_fetches:
                break
            offer = offers[idx]
            if offer.url in fetched_by_url:
                offers[idx] = offer.model_copy(update={"variants": list(fetched_by_url[offer.url])})
                continue

            fetches_done += 1
            try:
                res = await self._fetch_bytes(offer.url, use_conditional=False)
            except StoreFetchError as exc:
                logger.debug("Pomijam doczytanie rozmiarów dla %s: %s", offer.url, exc)
                continue

            page_html = res.content.decode("utf-8", errors="replace")
            page_tree = LexborHTMLParser(page_html)
            raw_sizes: list[str] = []
            seen_sz: set[str] = set()
            for node in page_tree.css(size_selector):
                txt = " ".join(node.text(separator=" ", strip=True).split())
                if not txt:
                    continue
                low = txt.lower()
                if any(sub in low for sub in exclude_subs):
                    continue
                if txt not in seen_sz:
                    seen_sz.add(txt)
                    raw_sizes.append(txt)

            if raw_sizes:
                variants = [
                    ProductVariant(
                        raw_size=sz,
                        in_stock=True,
                        price=offer.price,
                        compare_at_price=offer.original_price,
                        sku=offer.sku,
                    )
                    for sz in raw_sizes
                ]
            else:
                # Strona produktu została sprawdzona i nie wykazała dostępnych rozmiarów
                variants = [
                    ProductVariant(
                        raw_size="OUT_OF_STOCK",
                        in_stock=False,
                        price=offer.price,
                        compare_at_price=offer.original_price,
                        sku=offer.sku,
                    )
                ]

            fetched_by_url[offer.url] = variants
            offers[idx] = offer.model_copy(update={"variants": list(variants)})

        return offers

    def _parse_card(
        self,
        card: LexborNode,
        selectors: dict[str, str],
        public_base: str,
    ) -> ProductOffer | None:
        title_node = card.css_first(selectors["title"]) if selectors.get("title") else None
        title = ""
        if title_node is not None:
            title_attr = selectors.get("title_attr")
            raw_title = title_node.attributes.get(title_attr) if title_attr else None
            if not raw_title:
                raw_title = title_node.text(separator=" ", strip=True)
            title = " ".join(str(raw_title or "").split())
        if not title:
            return None

        price_node = card.css_first(selectors["price"]) if selectors.get("price") else None
        price, price_currency = parse_price_with_currency(
            price_node.text(strip=True) if price_node is not None else None
        )
        if price is None or price <= 0:
            return None

        orig_node = (
            card.css_first(selectors["original_price"])
            if selectors.get("original_price")
            else None
        )
        original_price, orig_currency = parse_price_with_currency(
            orig_node.text(strip=True) if orig_node is not None else None
        )
        if original_price is not None and original_price <= price:
            original_price = None

        detected_currency = price_currency or orig_currency

        brand_node = card.css_first(selectors["brand"]) if selectors.get("brand") else None
        brand = ""
        if brand_node is not None:
            brand_attr = selectors.get("brand_attr")
            raw_brand = brand_node.attributes.get(brand_attr) if brand_attr else None
            if not raw_brand:
                raw_brand = brand_node.text(strip=True)
            brand = " ".join(str(raw_brand or "").split())

        url_node = card.css_first(selectors["url"]) if selectors.get("url") else None
        raw_href = url_node.attributes.get("href") if url_node is not None else None
        if not raw_href:
            raw_href = card.attributes.get("href") or card.attributes.get("data-url") or ""
        url = urljoin(public_base, raw_href) if raw_href else public_base

        image_url: str | None = None
        if selectors.get("image"):
            img_node = card.css_first(selectors["image"])
            if img_node is not None:
                img_attr = selectors.get("image_attr", "src")
                srcset_pick = selectors.get("image_srcset_pick", "first")
                raw_img = img_node.attributes.get(img_attr) or ""
                if raw_img.strip().lower().startswith("data:"):
                    raw_img = ""
                if not raw_img:
                    for fallback_attr in ("data-src", "data-srcset", "srcset", "src"):
                        cand_img = img_node.attributes.get(fallback_attr) or ""
                        if cand_img and not cand_img.strip().lower().startswith("data:"):
                            raw_img = cand_img
                            if "srcset" in fallback_attr:
                                img_attr = fallback_attr
                            break
                if raw_img:
                    if "srcset" in img_attr:
                        raw_img = _pick_srcset_url(raw_img, pick=srcset_pick)
                    if raw_img and not raw_img.lower().startswith("data:"):
                        image_url = urljoin(public_base, raw_img)

        sku_node = card.css_first(selectors["sku"]) if selectors.get("sku") else None
        sku_attr = selectors.get("sku_attr")
        if sku_node is not None:
            raw_sku = sku_node.attributes.get(sku_attr) if sku_attr else sku_node.text(strip=True)
            sku = (raw_sku.strip() if raw_sku else "") or None
        else:
            sku = None

        cat_node = card.css_first(selectors["category"]) if selectors.get("category") else None
        raw_category = (cat_node.text(strip=True) if cat_node is not None else "") or None

        desc_node = card.css_first(selectors["description"]) if selectors.get("description") else None
        description: str | None = None
        if desc_node is not None:
            desc_clean = " ".join(desc_node.text(separator=" ", strip=True).split())
            if desc_clean:
                description = desc_clean[:320]

        variants: list[ProductVariant] = []
        if selectors.get("sizes"):
            delimiter = selectors.get("sizes_delimiter")
            strip_prefix = selectors.get("sizes_strip_prefix")
            seen_sizes: set[str] = set()
            for size_node in card.css(selectors["sizes"]):
                raw_text = " ".join(size_node.text(separator=" ", strip=True).split())
                if not raw_text:
                    continue
                if strip_prefix:
                    raw_text = re.sub(
                        rf"^{re.escape(strip_prefix)}\s*",
                        "",
                        raw_text,
                        flags=re.IGNORECASE,
                    ).strip()
                if not raw_text:
                    continue
                if delimiter == " ":
                    tokens = [tok.strip() for tok in raw_text.split() if tok.strip()]
                elif delimiter:
                    tokens = [tok.strip() for tok in raw_text.split(delimiter) if tok.strip()]
                else:
                    tokens = [raw_text]
                for raw_size in tokens:
                    if raw_size in seen_sizes:
                        continue
                    seen_sizes.add(raw_size)
                    variants.append(
                        ProductVariant(
                            raw_size=raw_size,
                            in_stock=True,
                            price=price,
                            compare_at_price=original_price,
                            sku=sku,
                        )
                    )

        product_id = (
            card.attributes.get("data-product-id")
            or card.attributes.get("data-product_id")
            or card.attributes.get("data-eg-item")
            or card.attributes.get("data-ordernumber")
            or card.attributes.get("data-id")
            or sku
            or hashlib.sha1(f"{self.store.id}:{url}:{title}".encode("utf-8")).hexdigest()[:16]
        )

        if detected_currency and detected_currency != self.store.currency:
            logger.warning(
                "HTML %s: cena w %s, konfiguracja mówi %s — używam %s.",
                self.store.id,
                detected_currency,
                self.store.currency,
                detected_currency,
            )

        return ProductOffer(
            store_id=self.store.id,
            store_name=self.store.name,
            product_id=str(product_id),
            brand=brand,
            title=title,
            sku=sku,
            category=infer_category(title, raw_category),
            price=price,
            original_price=original_price,
            currency=detected_currency or self.store.currency,
            url=url,
            image_url=image_url,
            variants=variants,
            raw_category=raw_category,
            description=description,
        )
