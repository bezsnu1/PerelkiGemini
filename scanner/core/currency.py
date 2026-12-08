"""Pobieranie kursów walut z API NBP, cache w SQLite i przeliczanie kosztów na PLN."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx

from scanner.config import CurrencySettings, proxy_from_env

logger = logging.getLogger(__name__)

PLAUSIBLE_RANGES: dict[str, tuple[float, float]] = {
    "EUR": (3.0, 6.0),
    "GBP": (4.0, 7.0),
    "USD": (2.5, 5.5),
    "CHF": (3.0, 6.5),
    "DKK": (0.40, 0.80),
    "SEK": (0.25, 0.55),
    "NOK": (0.25, 0.55),
    "CZK": (0.10, 0.30),
}


def _is_plausible_rate(code: str, rate: float) -> bool:
    rng = PLAUSIBLE_RANGES.get(code.upper())
    return True if rng is None else rng[0] <= rate <= rng[1]


class FxCacheStore(Protocol):
    """Minimalny interfejs cache kursów walut implementowany przez bazę SQLite."""

    def get_fx_rate(self, currency: str) -> tuple[float, datetime, str] | None: ...

    def upsert_fx_rate(
        self,
        currency: str,
        rate_to_pln: float,
        effective_date: str,
        source: str,
    ) -> None: ...


class CurrencyConverter:
    """Konwerter walut EUR/GBP/PLN korzystający z darmowego API NBP i cache SQLite."""

    SUPPORTED_FOREIGN = ("EUR", "GBP", "DKK", "SEK", "NOK", "USD", "CHF", "CZK")

    def __init__(
        self,
        settings: CurrencySettings,
        storage: FxCacheStore | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._storage = storage
        self._client = client
        self._rates: dict[str, float] = {
            k.upper(): float(v) for k, v in settings.fallback_rates.items()
        }
        self._rates["PLN"] = 1.0
        self._sources: dict[str, str] = {k: "fallback" for k in self._rates}

    @property
    def rates(self) -> dict[str, float]:
        return dict(self._rates)

    @property
    def sources(self) -> dict[str, str]:
        return dict(self._sources)

    async def refresh_rates(self, force: bool = False) -> dict[str, float]:
        """Odświeża dzienne kursy EUR i GBP z cache SQLite lub API NBP."""
        now = datetime.now(timezone.utc)
        ttl = timedelta(hours=self._settings.cache_ttl_hours)

        to_fetch: list[str] = []
        for code in self.SUPPORTED_FOREIGN:
            if not force and self._storage is not None:
                cached = self._storage.get_fx_rate(code)
                if cached is not None:
                    rate, fetched_at, source = cached
                    if now - fetched_at <= ttl and rate > 0:
                        if _is_plausible_rate(code, rate):
                            self._rates[code] = rate
                            self._sources[code] = f"cache:{source}"
                            continue
                        logger.warning(
                            "Nieprawdopodobny kurs %s w cache SQLite: %s — ignoruję wpis.",
                            code,
                            rate,
                        )
            to_fetch.append(code)

        if not to_fetch:
            return self.rates

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=10.0, proxy=proxy_from_env(), trust_env=False
        )
        fallback_map = {k.upper(): float(v) for k, v in self._settings.fallback_rates.items()}
        try:
            for code in to_fetch:
                fetched = await self._fetch_nbp_rate(client, code)
                if fetched is not None:
                    rate, effective_date = fetched
                    if not _is_plausible_rate(code, rate):
                        logger.warning(
                            "Nieprawdopodobny kurs %s z NBP: %s — odrzucam i używam ścieżki awaryjnej.",
                            code,
                            rate,
                        )
                        fetched = None
                if fetched is not None:
                    rate, effective_date = fetched
                    self._rates[code] = rate
                    self._sources[code] = f"nbp:{effective_date}"
                    if self._storage is not None:
                        self._storage.upsert_fx_rate(code, rate, effective_date, "nbp")
                else:
                    # Jeśli API NBP chwilowo niedostępne, użyj przeterminowanego cache lub fallbacku z YAML
                    stale = self._storage.get_fx_rate(code) if self._storage is not None else None
                    if stale is not None and stale[0] > 0 and _is_plausible_rate(code, stale[0]):
                        self._rates[code] = stale[0]
                        self._sources[code] = f"stale_cache:{stale[2]}"
                    elif code in fallback_map:
                        self._rates[code] = fallback_map[code]
                        self._sources[code] = "fallback"
                    else:
                        self._rates.pop(code, None)
                        self._sources[code] = "missing"
                        logger.error(
                            "Brak kursu dla %s: NBP niedostępne i brak fallbacku — "
                            "oferty w %s będą pomijane.",
                            code,
                            code,
                        )
        finally:
            if owns_client:
                await client.aclose()

        return self.rates

    async def _fetch_nbp_rate(
        self,
        client: httpx.AsyncClient,
        currency: str,
    ) -> tuple[float, str] | None:
        base = self._settings.nbp_base_url.rstrip("/")
        url = f"{base}/{currency.lower()}/?format=json"
        try:
            resp = await client.get(url, headers={"Accept": "application/json"})
            if resp.status_code != 200:
                logger.warning("API NBP zwróciło status %s dla %s", resp.status_code, currency)
                return None
            payload = resp.json()
            rates_list = payload.get("rates") or []
            if not rates_list:
                return None
            mid = float(rates_list[0]["mid"])
            effective_date = str(rates_list[0].get("effectiveDate", ""))
            if mid <= 0:
                return None
            return mid, effective_date
        except Exception as exc:
            logger.warning("Błąd pobierania kursu %s z NBP: %s", currency, exc)
            return None

    def get_rate(self, currency: str) -> float:
        code = currency.strip().upper()
        if code == "PLN":
            return 1.0
        if code not in self._rates:
            raise ValueError(f"Nieobsługiwana waluta: {currency}")
        return self._rates[code]

    def to_pln(self, amount: float, currency: str) -> float:
        """Przelicza kwotę z podanej waluty na PLN z zaokrągleniem do 2 miejsc."""
        return round(float(amount) * self.get_rate(currency), 2)

    def calculate_total_cost_pln(
        self,
        price: float,
        currency: str,
        shipping_to_pl: float = 0.0,
        free_shipping_from: float | None = None,
        shipping_currency: str | None = None,
    ) -> tuple[float, float, float]:
        """Zwraca (price_pln, shipping_pln, total_cost_pln) z uwzględnieniem darmowej wysyłki."""
        price_pln = self.to_pln(price, currency)
        ship_cur = shipping_currency or currency
        if free_shipping_from is not None:
            free_from_pln = self.to_pln(free_shipping_from, ship_cur)
            is_free = price_pln >= free_from_pln
        else:
            is_free = False
        shipping_pln = 0.0 if is_free else self.to_pln(shipping_to_pl, ship_cur)
        total_cost_pln = round(price_pln + shipping_pln, 2)
        return price_pln, shipping_pln, total_cost_pln
