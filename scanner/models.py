"""Modele domenowe Pydantic v2 dla skanera PerelkiGemini."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


def utc_now() -> datetime:
    """Zwraca aktualny czas UTC ze strefą czasową."""
    return datetime.now(timezone.utc)


class DealType(str, Enum):
    """Kategoria wstępnie zakwalifikowanej okazji."""

    PRICE_ERROR = "PRICE_ERROR"
    MEGA_DEAL = "MEGA_DEAL"
    RESALE_CANDIDATE = "RESALE_CANDIDATE"


class StoreConfig(BaseModel):
    """Konfiguracja pojedynczego sklepu lub feedu z pliku config/stores.yaml."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    connector: Literal["feed", "shopify", "html"]
    currency: Literal["PLN", "EUR", "GBP", "DKK", "SEK", "NOK", "USD", "CHF", "CZK"] = "PLN"
    shipping_to_pl: float = Field(default=0.0, ge=0.0)
    free_shipping_from: float | None = Field(default=None, ge=0.0)
    enabled: bool = True
    rate_limit_rps: float = Field(default=1.0, gt=0.0)
    cooldown_hours: float = Field(default=12.0, gt=0.0)
    extra: dict[str, Any] = Field(default_factory=dict)


class ProductVariant(BaseModel):
    """Pojedynczy wariant (rozmiar / dostępność) oferty produktu."""

    raw_size: str = ""
    normalized_size: str | None = None
    in_stock: bool = True
    price: float | None = Field(default=None, ge=0.0)
    compare_at_price: float | None = Field(default=None, ge=0.0)
    sku: str | None = None
    variant_id: str | None = None


class ProductOffer(BaseModel):
    """Znormalizowana oferta produktu zwracana przez wszystkie konektory."""

    store_id: str
    store_name: str
    product_id: str
    brand: str = ""
    title: str
    sku: str | None = None
    category: str = "other"
    price: float = Field(gt=0.0)
    original_price: float | None = Field(default=None, gt=0.0)
    currency: Literal["PLN", "EUR", "GBP", "DKK", "SEK", "NOK", "USD", "CHF", "CZK"] = "PLN"
    url: str
    image_url: str | None = None
    variants: list[ProductVariant] = Field(default_factory=list)
    raw_category: str | None = None
    description: str | None = None

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: Any) -> str:
        text = str(value or "PLN").strip().upper()
        if text in {"ZŁ", "ZL"}:
            return "PLN"
        if text == "€":
            return "EUR"
        if text == "£":
            return "GBP"
        return text


class ConnectorResult(BaseModel):
    """Wynik pobrania ofert z jednego sklepu."""

    offers: list[ProductOffer] = Field(default_factory=list)
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    items_parsed: int = 0


class PriceHistoryStats(BaseModel):
    """Statystyki 30-dniowej historii cen produktu z SQLite."""

    sample_count: int = 0
    distinct_days: int = 0
    median_30d_pln: float | None = None
    min_30d_pln: float | None = None
    max_30d_pln: float | None = None
    last_price_pln: float | None = None


class LocalValuation(BaseModel):
    """Wycena odsprzedaży na polskim Vinted wyliczona lokalnie z valuation.yaml."""

    estimated_vinted_min_pln: float = Field(ge=0.0)
    estimated_vinted_max_pln: float = Field(ge=0.0)
    sell_speed: Literal["fast", "medium", "slow"] = "medium"
    confidence: int = Field(default=55, ge=0, le=100)
    reason_pl: str
    matched_rule: str = "default"


class CandidateDeal(BaseModel):
    """Kandydat po przejściu Etapu A (szybkiego filtra lokalnego)."""

    candidate_id: str
    store: StoreConfig
    offer: ProductOffer
    product_key: str
    canonical_brand: str
    extracted_sku: str | None = None
    category: str
    deal_type: DealType
    available_sizes: list[str] = Field(default_factory=list)
    price_pln: float
    original_price_pln: float | None = None
    shipping_pln: float
    total_cost_pln: float
    reference_price_pln: float | None = None
    discount_pct: float = 0.0
    history_stats: PriceHistoryStats = Field(default_factory=PriceHistoryStats)
    market_median_pln: float | None = None
    market_stores_count: int = 0
    local_valuation: LocalValuation
    prelim_multiplier: float = 0.0
    stage_a_reasons: list[str] = Field(default_factory=list)
    # Realne ceny z Vinted PL (scanner/core/vinted_prices.py). None = brak danych,
    # wtedy obowiązuje szacunek z local_valuation (valuation.yaml / AI).
    vinted_median_pln: float | None = None
    vinted_min_pln: float | None = None
    vinted_max_pln: float | None = None
    vinted_offers_count: int = 0
    vinted_source: str | None = None


class AIEvaluation(BaseModel):
    """Ustrukturyzowana ocena okazji zwracana przez AI lub kalkulator lokalny."""

    verdict: Literal["BUY", "MAYBE", "SKIP"]
    estimated_vinted_min_pln: float = Field(ge=0.0)
    estimated_vinted_max_pln: float = Field(ge=0.0)
    sell_speed: Literal["fast", "medium", "slow"]
    confidence: int = Field(ge=0, le=100)
    reason_pl: str = Field(min_length=1, max_length=500)
    provider: str = "local_fallback"
    cached: bool = False

    @field_validator("estimated_vinted_max_pln")
    @classmethod
    def ensure_max_gte_min(cls, value: float, info: Any) -> float:
        min_val = info.data.get("estimated_vinted_min_pln", 0.0)
        if value < min_val:
            return min_val
        return value


class EvaluatedDeal(BaseModel):
    """Gotowa okazja po Etapie B, przeznaczona do deduplikacji i wysyłki."""

    candidate: CandidateDeal
    evaluation: AIEvaluation

    @property
    def estimated_vinted_mid_pln(self) -> float:
        return round(
            (self.evaluation.estimated_vinted_min_pln + self.evaluation.estimated_vinted_max_pln)
            / 2.0,
            2,
        )

    @property
    def estimated_profit_pln(self) -> float:
        return round(self.estimated_vinted_mid_pln - self.candidate.total_cost_pln, 2)

    @property
    def return_multiplier(self) -> float:
        if self.candidate.total_cost_pln <= 0:
            return 0.0
        return round(self.estimated_vinted_mid_pln / self.candidate.total_cost_pln, 2)

    @property
    def should_notify(self) -> bool:
        if self.candidate.deal_type == DealType.PRICE_ERROR:
            if self.candidate.category in {"tshirt", "shorts", "other"} and self.evaluation.verdict == "SKIP":
                return False
            return True
        return self.evaluation.verdict != "SKIP"


class StoreHealthRecord(BaseModel):
    """Stan kondycji sklepu zapisany w tabeli store_health."""

    store_id: str
    status: Literal["ok", "cooldown", "error", "not_modified"] = "ok"
    last_run_at: datetime | None = None
    last_success_at: datetime | None = None
    consecutive_failures: int = 0
    cooldown_until: datetime | None = None
    last_error: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    offers_count: int = 0


class RunSummary(BaseModel):
    """Podsumowanie pojedynczego uruchomienia skanera."""

    mode: str
    stores_total: int = 0
    stores_scanned: int = 0
    stores_not_modified: int = 0
    stores_skipped_cooldown: int = 0
    stores_blocked: int = 0
    stores_failed: int = 0
    offers_fetched: int = 0
    candidates_stage_a: int = 0
    ai_evaluated: int = 0
    ai_providers_used: list[str] = Field(default_factory=list)
    alerts_sent: int = 0
    alerts_deduplicated: int = 0
    alerts_capped: int = 0
    alerts_skipped_unverified: int = 0
    alerts_footwear_capped: int = 0
    vinted_enriched: int = 0
    duration_seconds: float = 0.0
