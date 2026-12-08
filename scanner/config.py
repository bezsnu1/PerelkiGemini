"""Ładowanie i walidacja konfiguracji YAML oraz zmiennych środowiskowych."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from scanner.models import StoreConfig


class ScannerSettings(BaseModel):
    max_concurrency: int = Field(default=6, ge=1, le=50)
    http_timeout_seconds: float = Field(default=25.0, gt=0.0)
    max_retries: int = Field(default=3, ge=0, le=10)
    # Prawdziwy User-Agent przeglądarki Chrome. Stary "PerelkiGeminiScanner/1.0"
    # przedstawiał skaner stronom jako bota i ułatwiał blokadę 403.
    # Można nadpisać przez config/rules.yaml (scanner.user_agent).
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    max_alerts_per_store_per_run: int = Field(default=10, ge=1)
    max_footwear_alert_share: float = Field(default=0.30, ge=0.0, le=1.0)
    dedup_days: int = Field(default=7, ge=1)
    dedup_price_drop_pct: float = Field(default=10.0, gt=0.0)
    min_history_samples_for_fake_discount_guard: int = Field(default=2, ge=1)
    fake_discount_tolerance_ratio: float = Field(default=0.90, gt=0.0, le=1.0)


class CurrencySettings(BaseModel):
    nbp_base_url: str = "https://api.nbp.pl/api/exchangerates/rates/a"
    cache_ttl_hours: int = Field(default=24, ge=1)
    fallback_rates: dict[str, float] = Field(
        default_factory=lambda: {"PLN": 1.0, "EUR": 4.30, "GBP": 5.05}
    )


class BrandSettings(BaseModel):
    whitelist: list[str] = Field(default_factory=list)
    aliases: dict[str, str] = Field(default_factory=dict)


class BlacklistSettings(BaseModel):
    accessory_substrings: list[str] = Field(default_factory=list)
    kids_tokens: list[str] = Field(default_factory=list)


class SizeSettings(BaseModel):
    footwear_eu_min: float = 38.0
    footwear_eu_max: float = 46.0
    apparel_allowed: list[str] = Field(default_factory=lambda: ["S", "M", "L", "XL"])
    allow_missing_sizes: bool = False


class DetectionSettings(BaseModel):
    price_error_history_drop_pct: float = 65.0
    mega_deal_discount_pct: float = 65.0
    min_resale_multiplier: float = 1.5
    min_profit_pln: float = 50.0
    max_price_pln: dict[str, float] = Field(default_factory=dict)
    max_total_cost_pln: float | None = 250.0
    hard_price_thresholds_pln: dict[str, float] = Field(
        default_factory=lambda: {
            "sneakers": 120.0,
            "shoes": 120.0,
            "jacket": 80.0,
            "hoodie": 80.0,
            "sweater": 80.0,
            "pants": 70.0,
            "shorts": 50.0,
            "tshirt": 40.0,
        }
    )


class AIProviderConfig(BaseModel):
    name: str
    display_name: str
    base_url: str
    api_key_env: str
    model: str
    enabled: bool = True
    extra_headers: dict[str, str] = Field(default_factory=dict)


class AISettings(BaseModel):
    enabled: bool = True
    batch_size: int = Field(default=8, ge=1, le=20)
    max_ai_batches_per_run: int = Field(default=5, ge=0)
    cache_ttl_days: int = Field(default=7, ge=1)
    price_bucket_pln: int = Field(default=10, ge=1)
    timeout_seconds: float = Field(default=30.0, gt=0.0)
    providers: list[AIProviderConfig] = Field(default_factory=list)


class TelegramSettings(BaseModel):
    min_interval_seconds: float = Field(default=1.1, ge=0.0)
    max_retries: int = Field(default=4, ge=0)
    send_photos: bool = True
    threads: dict[str, int | None] = Field(default_factory=dict)


class VintedSettings(BaseModel):
    """Realne ceny odsprzedaży z Vinted PL (scanner/core/vinted_prices.py).

    Darmowe i read-only: publiczna wyszukiwarka Vinted, bez logowania.
    Przy braku danych (blokada / brak ofert) skaner wraca do wyceny lokalnej.
    """

    enabled: bool = True
    cache_ttl_hours: int = Field(default=24, ge=1)
    timeout_seconds: float = Field(default=20.0, gt=0.0)
    min_interval_seconds: float = Field(default=2.0, ge=0.0)
    max_queries_per_run: int = Field(default=20, ge=0, le=100)
    min_offers: int = Field(default=3, ge=1)
    use_curl_cffi: bool = True
    cookie_env: str = "VINTED_COOKIE"


class RulesConfig(BaseModel):
    scanner: ScannerSettings = Field(default_factory=ScannerSettings)
    currency: CurrencySettings = Field(default_factory=CurrencySettings)
    brands: BrandSettings = Field(default_factory=BrandSettings)
    blacklist: BlacklistSettings = Field(default_factory=BlacklistSettings)
    sizes: SizeSettings = Field(default_factory=SizeSettings)
    detection: DetectionSettings = Field(default_factory=DetectionSettings)
    ai: AISettings = Field(default_factory=AISettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    vinted: VintedSettings = Field(default_factory=VintedSettings)


class ValuationRange(BaseModel):
    min_pln: float = Field(ge=0.0)
    max_pln: float = Field(ge=0.0)
    sell_speed: str = "medium"


class ModelValuationRule(BaseModel):
    brand: str
    keywords: list[str]
    categories: list[str] = Field(default_factory=list)
    min_pln: float = Field(ge=0.0)
    max_pln: float = Field(ge=0.0)
    sell_speed: str = "medium"
    note: str = ""


class ValuationConfig(BaseModel):
    model_rules: list[ModelValuationRule] = Field(default_factory=list)
    brand_category_baselines: dict[str, dict[str, ValuationRange]] = Field(default_factory=dict)
    default_category_baselines: dict[str, ValuationRange] = Field(default_factory=dict)


class AppConfig(BaseModel):
    stores: list[StoreConfig]
    rules: RulesConfig
    valuation: ValuationConfig


def load_dotenv_file(path: Path | str = ".env") -> None:
    """Lekki loader pliku .env (nie nadpisuje już ustawionych zmiennych środowiskowych)."""
    env_path = Path(path)
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Brak pliku konfiguracyjnego: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _resolve_store_env_url(item: dict[str, Any]) -> dict[str, Any]:
    """Podstawia ${ENV_VAR} w URL sklepu/feedu; przy braku zmiennej bezpiecznie wyłącza źródło."""
    raw_url = str(item.get("url") or "")
    if "${" not in raw_url:
        return item

    missing = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal missing
        val = os.getenv(match.group(1), "").strip()
        if not val:
            missing = True
            return match.group(0)
        return val

    resolved = _ENV_VAR_RE.sub(_replace, raw_url)
    updated = dict(item)
    updated["url"] = resolved
    if missing:
        updated["enabled"] = False
    return updated


def load_stores(path: Path | str) -> list[StoreConfig]:
    raw = _read_yaml(Path(path))
    stores_raw = raw.get("stores", []) or []
    return [StoreConfig.model_validate(_resolve_store_env_url(item)) for item in stores_raw]


def load_rules(path: Path | str) -> RulesConfig:
    raw = _read_yaml(Path(path))
    return RulesConfig.model_validate(raw)


def load_valuation(path: Path | str) -> ValuationConfig:
    raw = _read_yaml(Path(path))
    return ValuationConfig.model_validate(raw)


def load_app_config(
    config_dir: Path | str = "config",
    stores_file: Path | str | None = None,
) -> AppConfig:
    """Ładuje kompletną konfigurację skanera z katalogu config/."""
    base = Path(config_dir)
    stores_path = Path(stores_file) if stores_file else base / "stores.yaml"
    return AppConfig(
        stores=load_stores(stores_path),
        rules=load_rules(base / "rules.yaml"),
        valuation=load_valuation(base / "valuation.yaml"),
    )


def proxy_from_env() -> str | None:
    """Proxy z env (HTTPS_PROXY/HTTP_PROXY, duże i małe litery) albo None.

    Używany zamiast domyślnego trust_env=True: httpx potrafi się wywrócić
    na NO_PROXY ze znakami IPv6 w nawiasach (np. "[::1]" -> InvalidURL),
    a jawne proxy w zupełności wystarcza.
    """
    return (
        os.getenv("HTTPS_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("HTTP_PROXY")
        or os.getenv("http_proxy")
        or None
    )


def resolve_thread_id(deal_key: str, telegram_settings: TelegramSettings) -> int | None:
    """Zwraca opcjonalne message_thread_id z ENV lub config/rules.yaml."""
    env_map = {
        "PRICE_ERROR": "TELEGRAM_THREAD_PRICE_ERROR",
        "MEGA_DEAL": "TELEGRAM_THREAD_MEGA_DEAL",
        "RESALE_CANDIDATE": "TELEGRAM_THREAD_RESALE",
        "HEALTHCHECK": "TELEGRAM_THREAD_HEALTHCHECK",
    }
    env_name = env_map.get(deal_key)
    if env_name:
        env_val = os.getenv(env_name, "").strip()
        if env_val.isdigit():
            return int(env_val)
    cfg_val = telegram_settings.threads.get(deal_key)
    return int(cfg_val) if cfg_val is not None else None
