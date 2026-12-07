"""Lekki, konfigurowalny konektor HTML oparty na selectolax i selektorach CSS z YAML."""

from __future__ import annotations

import hashlib
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser, LexborNode

from scanner.connectors.base import (
    BaseStoreConnector,
    infer_category,
    parse_price,
    resolve_local_file_url,
)
from scanner.models import ConnectorResult, ProductOffer, ProductVariant


class HtmlConnector(BaseStoreConnector):
    """Parsuje proste strony kategorii/wyprzedaży HTML bez obchodzenia blokad."""

    async def fetch_offers(self) -> ConnectorResult:
        selectors: dict[str, str] = dict(self.store.extra.get("selectors") or {})
        card_selector = selectors.get("product_card")
        if not card_selector:
            raise ValueError(
                f"Sklep {self.store.id}: konektor html wymaga extra.selectors.product_card"
            )

        max_pages = int(self.store.extra.get("max_pages", 3))
        is_local = resolve_local_file_url(self.store.url) is not None
        public_base = str(self.store.extra.get("base_public_url") or self.store.url)

        current_url: str | None = self.store.url
        visited: set[str] = set()
        offers: list[ProductOffer] = []
        latest_etag: str | None = self.etag
        latest_last_modified: str | None = self.last_modified
        items_parsed = 0

        for page_num in range(1, max_pages + 1):
            if not current_url or current_url in visited:
                break
            visited.add(current_url)

            use_cond = (page_num == 1) and (not is_local)
            res = await self._fetch_bytes(current_url, use_conditional=use_cond)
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

            for card in cards:
                offer = self._parse_card(card, selectors, public_base)
                if offer is not None:
                    offers.append(offer)

            if is_local:
                break

            next_sel = selectors.get("next_page")
            next_node = tree.css_first(next_sel) if next_sel else None
            next_href = next_node.attributes.get("href") if next_node is not None else None
            current_url = urljoin(current_url, next_href) if next_href else None

        return ConnectorResult(
            offers=offers,
            not_modified=False,
            etag=latest_etag,
            last_modified=latest_last_modified,
            items_parsed=items_parsed,
        )

    def _parse_card(
        self,
        card: LexborNode,
        selectors: dict[str, str],
        public_base: str,
    ) -> ProductOffer | None:
        title_node = card.css_first(selectors["title"]) if selectors.get("title") else None
        title = (
            " ".join(title_node.text(separator=" ", strip=True).split())
            if title_node is not None
            else ""
        )
        if not title:
            return None

        price_node = card.css_first(selectors["price"]) if selectors.get("price") else None
        price = parse_price(price_node.text(strip=True) if price_node is not None else None)
        if price is None or price <= 0:
            return None

        orig_node = (
            card.css_first(selectors["original_price"])
            if selectors.get("original_price")
            else None
        )
        original_price = parse_price(orig_node.text(strip=True) if orig_node is not None else None)
        if original_price is not None and original_price <= price:
            original_price = None

        brand_node = card.css_first(selectors["brand"]) if selectors.get("brand") else None
        brand = brand_node.text(strip=True) if brand_node is not None else ""

        url_node = card.css_first(selectors["url"]) if selectors.get("url") else None
        raw_href = url_node.attributes.get("href") if url_node is not None else None
        if not raw_href:
            raw_href = card.attributes.get("data-url") or ""
        url = urljoin(public_base, raw_href) if raw_href else public_base

        image_url: str | None = None
        if selectors.get("image"):
            img_node = card.css_first(selectors["image"])
            if img_node is not None:
                img_attr = selectors.get("image_attr", "src")
                raw_img = (
                    img_node.attributes.get(img_attr)
                    or img_node.attributes.get("data-src")
                    or img_node.attributes.get("src")
                )
                if raw_img:
                    if img_attr == "srcset":
                        raw_img = raw_img.split(",")[0].strip().split()[0]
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

        variants: list[ProductVariant] = []
        if selectors.get("sizes"):
            delimiter = selectors.get("sizes_delimiter")
            for size_node in card.css(selectors["sizes"]):
                raw_text = size_node.text(strip=True)
                if not raw_text:
                    continue
                if delimiter == " ":
                    tokens = [tok.strip() for tok in raw_text.split() if tok.strip()]
                elif delimiter:
                    tokens = [tok.strip() for tok in raw_text.split(delimiter) if tok.strip()]
                else:
                    tokens = [raw_text]
                for raw_size in tokens:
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
            or card.attributes.get("data-id")
            or sku
            or hashlib.sha1(f"{self.store.id}:{url}:{title}".encode("utf-8")).hexdigest()[:16]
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
            currency=self.store.currency,
            url=url,
            image_url=image_url,
            variants=variants,
            raw_category=raw_category,
        )
