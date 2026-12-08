"""Konektor publicznych endpointów JSON sklepów opartych na Shopify."""

from __future__ import annotations

import json
import logging
from typing import Any

from scanner.connectors.base import (
    BaseStoreConnector,
    StoreFetchError,
    infer_category,
    parse_price,
    resolve_local_file_url,
)
from scanner.models import ConnectorResult, ProductOffer, ProductVariant

logger = logging.getLogger(__name__)

DEFAULT_SIZE_OPTION_NAMES = ("size", "rozmiar", "größe", "grosse", "taille", "eu", "uk", "us")


class ShopifyConnector(BaseStoreConnector):
    """Obsługuje /products.json oraz /collections/<handle>/products.json z paginacją."""

    async def fetch_offers(self) -> ConnectorResult:
        # Tryb lokalnego pliku fixture (file://...)
        if resolve_local_file_url(self.store.url) is not None:
            res = await self._fetch_bytes(self.store.url, use_conditional=False)
            products = self._parse_payload(res.content)
            base_url = str(self.store.extra.get("base_public_url", "https://shopify.example")).rstrip("/")
            offers = self._products_to_offers(products, base_url)
            return ConnectorResult(
                offers=offers,
                not_modified=False,
                items_parsed=len(products),
            )

        base_url = self.store.url.rstrip("/")
        collections = self.store.extra.get("collections") or []
        page_limit = min(int(self.store.extra.get("page_limit", 250)), 250)
        max_pages = int(self.store.extra.get("max_pages", 10))

        endpoints: list[str]
        if base_url.endswith(".json"):
            endpoints = [base_url]
        elif collections:
            endpoints = [
                f"{base_url}/collections/{str(col).strip().strip('/')}/products.json"
                for col in collections
            ]
        else:
            endpoints = [f"{base_url}/products.json"]

        public_origin = self._base_origin(
            base_url, fallback=str(self.store.extra.get("base_public_url", ""))
        )

        all_products: dict[str, dict[str, Any]] = {}
        latest_etag: str | None = self.etag
        latest_last_modified: str | None = self.last_modified
        single_endpoint = len(endpoints) == 1
        items_parsed = 0
        detected_currency: str | None = None

        for ep_idx, endpoint in enumerate(endpoints):
            for page in range(1, max_pages + 1):
                sep = "&" if "?" in endpoint else "?"
                page_url = f"{endpoint}{sep}limit={page_limit}&page={page}"
                use_cond = single_endpoint and ep_idx == 0 and page == 1
                try:
                    res = await self._fetch_bytes(page_url, use_conditional=use_cond)
                except StoreFetchError:
                    # Jeśli kolekcja /collections/<handle>/products.json zwraca 404, spróbuj /products.json
                    if page == 1 and "/collections/" in endpoint:
                        fallback_url = f"{base_url}/products.json?limit={page_limit}&page=1"
                        res = await self._fetch_bytes(fallback_url, use_conditional=use_cond)
                        endpoint = f"{base_url}/products.json"
                    else:
                        raise

                if res.not_modified:
                    return ConnectorResult(
                        offers=[],
                        not_modified=True,
                        etag=res.etag,
                        last_modified=res.last_modified,
                        items_parsed=0,
                    )

                if use_cond:
                    latest_etag = res.etag
                    latest_last_modified = res.last_modified
                if res.detected_currency:
                    detected_currency = res.detected_currency

                products = self._parse_payload(res.content)
                items_parsed += len(products)
                for product in products:
                    pid = str(product.get("id") or product.get("handle") or "")
                    if pid:
                        all_products[pid] = product

                if len(products) < page_limit:
                    break

        effective_currency = detected_currency or self._cookie_currency(public_origin) or self.store.currency
        if effective_currency != self.store.currency:
            logger.info(
                "Sklep %s: Shopify zwrócił walutę %s (konfiguracja: %s) — używam %s.",
                self.store.id,
                effective_currency,
                self.store.currency,
                effective_currency,
            )

        offers = self._products_to_offers(
            list(all_products.values()),
            public_origin,
            effective_currency=effective_currency,
        )
        return ConnectorResult(
            offers=offers,
            not_modified=False,
            etag=latest_etag,
            last_modified=latest_last_modified,
            items_parsed=items_parsed,
        )

    @staticmethod
    def _parse_payload(content: bytes) -> list[dict[str, Any]]:
        try:
            data = json.loads(content.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise StoreFetchError(f"Nieprawidłowy JSON Shopify: {exc}") from exc

        if isinstance(data, dict) and isinstance(data.get("products"), list):
            return [p for p in data["products"] if isinstance(p, dict)]
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict)]
        return []

    def _find_size_option_position(self, product: dict[str, Any]) -> int:
        configured = [
            str(n).strip().lower()
            for n in (self.store.extra.get("size_option_names") or DEFAULT_SIZE_OPTION_NAMES)
        ]
        options = product.get("options") or []
        for idx, opt in enumerate(options, start=1):
            if not isinstance(opt, dict):
                continue
            name = str(opt.get("name") or "").strip().lower()
            if any(target in name for target in configured):
                return int(opt.get("position") or idx)
        return 1

    def _cookie_currency(self, public_origin: str) -> str | None:
        """Odczytuje ciasteczko cart_currency dla domeny sklepu z sesji klienta HTTP."""
        host = public_origin.split("://", 1)[-1].split("/", 1)[0].lower()
        if not host:
            return None
        for cookie in self.client.cookies.jar:
            if cookie.name == "cart_currency" and cookie.value:
                domain = (cookie.domain or "").lstrip(".").lower()
                if not domain or host == domain or host.endswith(f".{domain}"):
                    code = cookie.value.strip().upper()
                    if code in {"PLN", "EUR", "GBP", "DKK", "SEK", "NOK", "USD", "CHF", "CZK"}:
                        return code
        return None

    def _products_to_offers(
        self,
        products: list[dict[str, Any]],
        public_origin: str,
        *,
        effective_currency: str | None = None,
    ) -> list[ProductOffer]:
        offers: list[ProductOffer] = []
        offer_currency = effective_currency or self.store.currency
        # price_multiplier służy wyłącznie jako korekta VAT/DDP dla bazowej waluty sklepu (np. GBP).
        # Gdy Shopify Markets sam przeliczył ceny na PLN/EUR dla Polski, nie nakładamy mnożnika drugi raz.
        raw_multiplier = float(self.store.extra.get("price_multiplier", 1.0) or 1.0)
        price_multiplier = raw_multiplier if offer_currency == self.store.currency else 1.0

        for product in products:
            title = str(product.get("title") or "").strip()
            handle = str(product.get("handle") or "").strip()
            if not title:
                continue

            vendor = str(product.get("vendor") or "").strip()
            product_type = str(product.get("product_type") or "").strip()
            tags_raw = product.get("tags") or []
            tags_text = " ".join(tags_raw) if isinstance(tags_raw, list) else str(tags_raw)
            raw_category = f"{product_type} {tags_text}".strip() or None

            images = product.get("images") or []
            image_url: str | None = None
            if images and isinstance(images[0], dict):
                image_url = str(images[0].get("src") or "").strip() or None

            size_pos = self._find_size_option_position(product)
            size_option_key = f"option{size_pos}"

            raw_variants = product.get("variants") or []
            variants: list[ProductVariant] = []
            in_stock_prices: list[float] = []
            compare_prices: list[float] = []
            first_sku: str | None = None

            for var in raw_variants:
                if not isinstance(var, dict):
                    continue
                available = bool(var.get("available", True))
                v_price = parse_price(var.get("price"))
                v_compare = parse_price(var.get("compare_at_price"))
                if price_multiplier != 1.0:
                    if v_price is not None:
                        v_price = round(v_price * price_multiplier, 2)
                    if v_compare is not None:
                        v_compare = round(v_compare * price_multiplier, 2)
                v_sku = str(var.get("sku") or "").strip() or None
                if v_sku and first_sku is None:
                    first_sku = v_sku

                raw_size = str(var.get(size_option_key) or var.get("title") or "").strip()
                if raw_size.lower() == "default title":
                    raw_size = ""

                variants.append(
                    ProductVariant(
                        raw_size=raw_size,
                        in_stock=available,
                        price=v_price,
                        compare_at_price=v_compare,
                        sku=v_sku,
                        variant_id=str(var.get("id") or "") or None,
                    )
                )

                if available and v_price is not None:
                    in_stock_prices.append(v_price)
                    if v_compare is not None and v_compare > v_price:
                        compare_prices.append(v_compare)

            if not in_stock_prices:
                continue

            min_price = min(in_stock_prices)
            max_compare = max(compare_prices) if compare_prices else None
            if max_compare is not None and max_compare <= min_price:
                max_compare = None

            product_url = (
                f"{public_origin}/products/{handle}"
                if public_origin and handle
                else (str(product.get("url") or self.store.url))
            )

            offers.append(
                ProductOffer(
                    store_id=self.store.id,
                    store_name=self.store.name,
                    product_id=str(product.get("id") or handle or title),
                    brand=vendor,
                    title=title,
                    sku=first_sku,
                    category=infer_category(title, raw_category),
                    price=min_price,
                    original_price=max_compare,
                    currency=offer_currency,  # type: ignore[arg-type]
                    url=product_url,
                    image_url=image_url,
                    variants=variants,
                    raw_category=raw_category,
                    description=str(product.get("body_html") or "")[:400] or None,
                )
            )

        return offers
