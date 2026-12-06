"""Konektory źródeł danych (Feed XML/CSV/TSV/JSON, Shopify JSON, HTML)."""

from scanner.connectors.base import (
    BaseStoreConnector,
    StoreBlockedError,
    StoreFetchError,
)
from scanner.connectors.feed import FeedConnector
from scanner.connectors.html import HtmlConnector
from scanner.connectors.shopify import ShopifyConnector
from scanner.models import StoreConfig

import httpx


def create_connector(
    store: StoreConfig,
    client: httpx.AsyncClient,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    max_retries: int = 3,
    retry_base_delay: float = 1.0,
) -> BaseStoreConnector:
    """Tworzy odpowiedni konektor na podstawie pola store.connector."""
    connector_map: dict[str, type[BaseStoreConnector]] = {
        "feed": FeedConnector,
        "shopify": ShopifyConnector,
        "html": HtmlConnector,
    }
    cls = connector_map.get(store.connector)
    if cls is None:
        raise ValueError(f"Nieznany typ konektora: {store.connector}")
    return cls(
        store=store,
        client=client,
        etag=etag,
        last_modified=last_modified,
        max_retries=max_retries,
        retry_base_delay=retry_base_delay,
    )


__all__ = [
    "BaseStoreConnector",
    "FeedConnector",
    "HtmlConnector",
    "ShopifyConnector",
    "StoreBlockedError",
    "StoreFetchError",
    "create_connector",
]
