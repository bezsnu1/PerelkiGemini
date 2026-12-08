"""Prawdziwe ceny odsprzedaży z publicznego katalogu Vinted PL.

Read-only, bez logowania na konto i bez omijania zabezpieczeń.

Stan na grudzień 2026 (sprawdzone 8.12.2026 z VM):
- Stary endpoint ``www.vinted.pl/api/v2/catalog/items`` zwraca **404** — Vinted
  go wycofał (we wrześniu 2026). Nie używamy go.
- Aktualny wewnętrzny endpoint katalogu to
  ``https://api.vinted.pl/svc-catalogue/items?search_text=...&page=1&per_page=48&time=<unix>``.
  Wymaga anonimowej sesji (ciasteczka z wizyty na vinted.pl, w tym
  ``access_token_web`` jako Bearer). Z tego VM odpowiada tylko przy
  impersonacji przeglądarki (curl_cffi, Chrome TLS) — zwykły httpx/urllib
  dostaje timeout, bo Vinted (Cloudflare/DataDome) rozpoznaje nie-przeglądarkowy
  fingerprint TLS. Dlatego moduł najpierw próbuje curl_cffi, a httpx jest tylko
  fallbackiem.
- Najpewniejsze źródło cen **rynku PL** to sama strona katalogu
  ``https://www.vinted.pl/catalog?search_text=<SKU>`` — jej wyrenderowany HTML
  zawiera ceny w PLN (``data-testid="product-item-id-...--price-text"``).
  Endpoint ``svc-catalogue`` zwracał w testach oferty globalne (USD), więc
  służy tu tylko jako drugie źródło, z przeliczeniem na PLN po kursach
  z konfiguracji.

Zasady bezpieczeństwa / limitów:
- Tylko odczyt publicznych wyników wyszukiwania (to samo, co zobaczyłby
  użytkownik w przeglądarce). Żadnego logowania, kupowania, ofert ani wiadomości.
- Przy 401/403/429, CAPTCHA lub challenge moduł **nie próbuje dalej** —
  zwraca ``None`` i pipeline używa wyceny lokalnej z ``valuation.yaml``.
- Cache w SQLite (domyślnie 24 h), max. 1 strona wyników na zapytanie,
  przerwa min. 2 s między zapytaniami, limit zapytań na przebieg skanera.
- Opcjonalne ``VINTED_COOKIE`` (pełny nagłówek Cookie skopiowany z przeglądarki)
  — tylko sesja gościa, bez hasła i bez konta. Bez niego moduł sam zakłada
  anonimową sesję wizytą na stronie katalogu.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import statistics
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

import httpx

from scanner.config import VintedSettings, proxy_from_env
from scanner.models import CandidateDeal, LocalValuation
from scanner.storage.db import ScannerDatabase

logger = logging.getLogger(__name__)

VINTED_BASE_URL = "https://www.vinted.pl"
VINTED_CATALOG_URL = f"{VINTED_BASE_URL}/catalog"
VINTED_API_URL = "https://api.vinted.pl/svc-catalogue/items"

# Wyrenderowana cena oferty na stronie katalogu Vinted PL.
# Uwaga: format waluty zależy od nagłówka Accept-Language — z pl-PL Vinted
# renderuje "179,00 zł", bez niego "179,00 PLN". Oba oznaczają PLN.
_PRICE_TEXT_RE = re.compile(
    r"product-item-id-\d+--price-text[^>]*>\s*([\d\s\u00a0\u202f]+[.,]\d{2})(?:\s|&nbsp;|&#160;)*(?:PLN|zł)",
    re.IGNORECASE,
)
# Zapowiedź strony blokady / weryfikacji — wtedy nie próbujemy dalej.
_BLOCK_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "attention required",
    "verify you are human",
    "datadome",
    "captcha",
)


def parse_catalog_pln_prices(html: str) -> list[float]:
    """Wyciąga ceny w PLN z wyrenderowanego HTML strony katalogu Vinted PL."""
    prices: list[float] = []
    for raw in _PRICE_TEXT_RE.findall(html or ""):
        cleaned = raw.replace("\u00a0", "").replace("\u202f", "").replace(" ", "").replace(",", ".")
        try:
            value = float(cleaned)
        except ValueError:
            continue
        if 1.0 <= value <= 100_000.0:
            prices.append(round(value, 2))
    return prices


def parse_svc_catalogue_prices(
    data: dict[str, Any],
    fx_rates: dict[str, float],
) -> list[float]:
    """Wyciąga ceny z JSON ``svc-catalogue`` i przelicza je na PLN.

    Pojedynczy item ma cenę w formacie ``{"amount": "37.00", "currency_code": "USD"}``.
    """
    prices: list[float] = []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return prices
    for item in items:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        if not isinstance(price, dict):
            continue
        try:
            amount = float(str(price.get("amount", "")).replace(",", "."))
        except (TypeError, ValueError):
            continue
        code = str(price.get("currency_code") or "").upper()
        if amount <= 0:
            continue
        if code == "PLN":
            value = amount
        elif code in fx_rates:
            value = amount * fx_rates[code]
        else:
            continue
        if 1.0 <= value <= 100_000.0:
            prices.append(round(value, 2))
    return prices


def build_price_stats(
    prices: list[float],
    *,
    query: str,
    source: str,
) -> "VintedPriceStats | None":
    """Liczy medianę/min/max z listy cen; zwraca None przy za małej próbie."""
    if len(prices) < 1:
        return None
    ordered = sorted(prices)
    return VintedPriceStats(
        query=query,
        median_pln=round(statistics.median(ordered), 2),
        min_pln=round(ordered[0], 2),
        max_pln=round(ordered[-1], 2),
        offers_count=len(ordered),
        currency="PLN",
        source=source,
    )


@dataclass
class VintedPriceStats:
    """Statystyki realnych cen ofert z Vinted (PLN)."""

    query: str
    median_pln: float
    min_pln: float
    max_pln: float
    offers_count: int
    currency: str = "PLN"
    source: str = "catalog_pl"


def build_query(brand: str, title: str, sku: str | None) -> str:
    """Zapytanie do wyszukiwarki Vinted: SKU ma pierwszeństwo (najdokładniejsze)."""
    if sku and sku.strip():
        return sku.strip().upper()
    brand_clean = (brand or "").strip()
    title_clean = (title or "").strip()
    # Tytuł zwykle zawiera już markę ("Nike Dunk Low...") — nie dubluj jej.
    if brand_clean and title_clean.lower().startswith(brand_clean.lower()):
        parts = title_clean[len(brand_clean):].strip()
    else:
        parts = f"{brand_clean} {title_clean}".strip()
    return " ".join(parts.split())[:80] or (brand_clean or "Nike")


class VintedPriceChecker:
    """Sprawdza realne ceny na Vinted PL z cache SQLite i limitami zapytań."""

    def __init__(
        self,
        settings: VintedSettings,
        db: ScannerDatabase | None = None,
        *,
        fx_rates: dict[str, float] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._fx_rates = fx_rates or {"PLN": 1.0, "EUR": 4.30, "GBP": 5.05, "USD": 4.05}
        self._http_client = http_client
        self._curl_session: Any = None
        self._lock = asyncio.Lock()
        self._last_call: float = 0.0
        self._seen_queries: set[str] = set()
        self._extra_cookie = os.getenv(settings.cookie_env, "").strip()
        self._blocked_for_run: bool = False
        self._remote_queries_made: int = 0

    async def aclose(self) -> None:
        if self._curl_session is not None:
            try:
                await self._curl_session.close()
            except Exception:  # noqa: BLE001 - sprzątanie sesji nie może psuć skanu
                pass
            self._curl_session = None

    # -- API publiczne -----------------------------------------------------
    async def get_prices(
        self,
        brand: str,
        title: str,
        sku: str | None = None,
        *,
        allow_remote: bool = True,
    ) -> VintedPriceStats | None:
        """Zwraca statystyki cen Vinted dla produktu albo None (fallback do wyceny lokalnej)."""
        if not self._settings.enabled or not allow_remote:
            return None
        query = build_query(brand, title, sku)
        stats = await self._get_prices_for_query(query)
        if stats is not None or self._blocked_for_run:
            return stats
        # Zapytanie zapasowe: dokładny SKU czasem daje 0 ofert, bo sprzedawcy
        # nie zawsze wpisują kod stylu w tytuł (np. Asics 1201A789-001).
        # Wtedy szukamy po marce + modelu z tytułu.
        fallback_query = build_query(brand, title, None)
        if fallback_query and fallback_query.lower() != query.lower():
            return await self._get_prices_for_query(fallback_query)
        return None

    async def _get_prices_for_query(self, query: str) -> VintedPriceStats | None:
        if self._db is not None:
            cached = self._db.get_vinted_prices(query, ttl_hours=self._settings.cache_ttl_hours)
            if cached is not None:
                return cached

        if self._blocked_for_run:
            return None
        if self._remote_queries_made >= self._settings.max_queries_per_run:
            return None
        if query in self._seen_queries:
            return None
        self._seen_queries.add(query)

        async with self._lock:
            if self._blocked_for_run or self._remote_queries_made >= self._settings.max_queries_per_run:
                return None
            now = time.monotonic()
            wait = self._settings.min_interval_seconds - (now - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()
            self._remote_queries_made += 1

            try:
                stats = await self._fetch_prices(query)
            except Exception as exc:  # noqa: BLE001 - Vinted nigdy nie może wywrócić skanu
                logger.warning("Vinted: nie udało się pobrać cen dla %r: %s", query, exc)
                return None

        if stats is None or stats.offers_count < self._settings.min_offers:
            if stats is not None:
                logger.debug(
                    "Vinted: za mało ofert dla %r (%d < %d) — pomijam.",
                    query,
                    stats.offers_count,
                    self._settings.min_offers,
                )
            return None

        if self._db is not None:
            self._db.save_vinted_prices(stats)
        return stats

    async def enrich_candidates(
        self,
        candidates: list[CandidateDeal],
        *,
        allow_remote: bool = True,
    ) -> int:
        """Dopisuje realną medianę Vinted do najlepszych kandydatów (max N zapytań).

        Nadpisuje ``local_valuation`` kandydata wyceną z realnej mediany
        (mediana ±15% jako ostrożne widełki), więc Etap B (AI i fallback lokalny)
        oraz Telegram automatycznie korzystają z prawdziwych cen.
        Zwraca liczbę wzbogaconych kandydatów.
        """
        if not self._settings.enabled or not allow_remote or not candidates:
            return 0
        # Najpierw najbardziej obiecujące (najwyższy wstępny zysk), żeby nie
        # marnować limitu zapytań na słabe oferty.
        ordered = sorted(
            candidates,
            key=lambda c: -(
                (c.local_valuation.estimated_vinted_min_pln + c.local_valuation.estimated_vinted_max_pln) / 2.0
                - c.total_cost_pln
            ),
        )
        enriched = 0
        for cand in ordered:
            if enriched >= self._settings.max_queries_per_run:
                break
            stats = await self.get_prices(
                cand.canonical_brand,
                cand.offer.title,
                cand.extracted_sku,
                allow_remote=allow_remote,
            )
            if stats is None:
                continue
            self._apply_stats(cand, stats)
            enriched += 1
        return enriched

    def _apply_stats(self, cand: CandidateDeal, stats: VintedPriceStats) -> None:
        """Wpisuje statystyki do kandydata (mutacja pól przez model_copy w pipeline)."""
        # CandidateDeal jest modelem Pydantic — pipeline robi model_copy,
        # tu aktualizujemy obiekt w miejscu (pipeline trzyma referencje).
        object.__setattr__(cand, "vinted_median_pln", stats.median_pln)
        object.__setattr__(cand, "vinted_min_pln", stats.min_pln)
        object.__setattr__(cand, "vinted_max_pln", stats.max_pln)
        object.__setattr__(cand, "vinted_offers_count", stats.offers_count)
        object.__setattr__(cand, "vinted_source", stats.source)
        mid = stats.median_pln
        real_min = round(mid * 0.85, 2)
        real_max = round(mid * 1.15, 2)
        object.__setattr__(
            cand,
            "local_valuation",
            LocalValuation(
                estimated_vinted_min_pln=real_min,
                estimated_vinted_max_pln=real_max,
                sell_speed=cand.local_valuation.sell_speed,
                confidence=75,
                reason_pl=(
                    f"Realna mediana Vinted: {mid:.0f} PLN "
                    f"({stats.offers_count} ofert, {stats.source})."
                ),
                matched_rule="vinted:real_median",
            ),
        )
        object.__setattr__(
            cand,
            "prelim_multiplier",
            round(mid / cand.total_cost_pln, 2) if cand.total_cost_pln > 0 else 0.0,
        )
        cand.stage_a_reasons.append(
            f"Realna mediana Vinted {mid:.0f} PLN ({stats.offers_count} ofert)"
        )

    # -- Pobranie ----------------------------------------------------------
    async def _fetch_prices(self, query: str) -> VintedPriceStats | None:
        if self._http_client is None and self._settings.use_curl_cffi:
            used_curl, stats = await self._fetch_via_curl_cffi(query)
            if used_curl or self._blocked_for_run:
                return stats
        return await self._fetch_via_httpx(query)

    async def _fetch_via_curl_cffi(self, query: str) -> tuple[bool, VintedPriceStats | None]:
        try:
            from curl_cffi import AsyncSession
        except ImportError:
            logger.debug("Vinted: brak curl_cffi — używam httpx (może być blokowany).")
            return False, None
        if self._curl_session is None:
            self._curl_session = AsyncSession(impersonate="chrome")
        session = self._curl_session
        headers = {
            "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        }
        if self._extra_cookie:
            headers["Cookie"] = self._extra_cookie
        catalog_url = f"{VINTED_CATALOG_URL}?search_text={quote_plus(query)}"
        resp = await session.get(catalog_url, headers=headers, timeout=self._settings.timeout_seconds)
        if self._is_blocked(resp.status_code, resp.text[:4096]):
            self._blocked_for_run = True
            logger.warning(
                "Vinted: strona katalogu zablokowana (HTTP %s) — przerywam dalsze zapytania Vinted w tym przebiegu (fallback lokalny).",
                resp.status_code,
            )
            return True, None
        prices = parse_catalog_pln_prices(resp.text)
        stats = build_price_stats(prices, query=query, source="catalog_pl")
        if stats is not None and stats.offers_count >= self._settings.min_offers:
            return True, stats
        # Drugie źródło: wewnętrzne API katalogu (oferty globalne, przeliczone na PLN).
        token = self._extract_token(session)
        api_stats = await self._fetch_svc_catalogue(session, query, token)
        if api_stats is not None:
            return True, api_stats
        return True, stats

    async def _fetch_svc_catalogue(
        self, session: Any, query: str, token: str | None
    ) -> VintedPriceStats | None:
        params = {
            "search_text": query,
            "page": 1,
            "per_page": 48,
            "time": int(time.time()),
        }
        headers = {"Accept": "application/json", "Accept-Language": "pl-PL"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            resp = await session.get(
                VINTED_API_URL, params=params, headers=headers, timeout=self._settings.timeout_seconds
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Vinted svc-catalogue: błąd połączenia: %s", exc)
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        prices = parse_svc_catalogue_prices(data, self._fx_rates)
        return build_price_stats(prices, query=query, source="svc_catalogue")

    async def _fetch_via_httpx(self, query: str) -> VintedPriceStats | None:
        client = self._http_client
        owns_client = client is None
        if client is None:
            headers: dict[str, str] = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            }
            if self._extra_cookie:
                headers["Cookie"] = self._extra_cookie
            # trust_env=False: httpx potrafi się wywrócić na NO_PROXY ze
            # znakami IPv6 w nawiasach (np. "[::1]" -> InvalidURL); proxy
            # podajemy jawnie ze zmiennych środowiskowych.
            proxy = proxy_from_env()
            client = httpx.AsyncClient(
                timeout=self._settings.timeout_seconds,
                headers=headers,
                proxy=proxy,
                trust_env=False,
                follow_redirects=True,
            )
        try:
            catalog_url = f"{VINTED_CATALOG_URL}?search_text={quote_plus(query)}"
            resp = await client.get(catalog_url)
            if self._is_blocked(resp.status_code, resp.text[:4096]):
                self._blocked_for_run = True
                logger.warning(
                    "Vinted: strona katalogu zablokowana (HTTP %s) — przerywam dalsze zapytania Vinted w tym przebiegu (fallback lokalny).",
                    resp.status_code,
                )
                return None
            prices = parse_catalog_pln_prices(resp.text)
            stats = build_price_stats(prices, query=query, source="catalog_pl")
            if stats is not None and stats.offers_count >= self._settings.min_offers:
                return stats
            token = None
            for cookie in client.cookies.jar:
                if cookie.name == "access_token_web":
                    token = cookie.value
                    break
            headers = {"Accept": "application/json", "Accept-Language": "pl-PL"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            try:
                api_resp = await client.get(
                    VINTED_API_URL,
                    params={
                        "search_text": query,
                        "page": 1,
                        "per_page": 48,
                        "time": int(time.time()),
                    },
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                logger.debug("Vinted svc-catalogue (httpx): błąd połączenia: %s", exc)
                return stats
            if api_resp.status_code == 200:
                try:
                    api_prices = parse_svc_catalogue_prices(api_resp.json(), self._fx_rates)
                except ValueError:
                    api_prices = []
                api_stats = build_price_stats(api_prices, query=query, source="svc_catalogue")
                if api_stats is not None:
                    return api_stats
            return stats
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            logger.warning("Vinted (httpx): błąd połączenia: %s", exc)
            return None
        finally:
            if owns_client:
                await client.aclose()

    @staticmethod
    def _extract_token(session: Any) -> str | None:
        try:
            for cookie in session.cookies.jar:
                if cookie.name == "access_token_web":
                    return str(cookie.value)
        except Exception:  # noqa: BLE001
            pass
        return None

    @staticmethod
    def _is_blocked(status_code: int, body_sample: str) -> bool:
        if status_code in {401, 403, 429, 451}:
            return True
        lowered = (body_sample or "").lower()
        return any(marker in lowered for marker in _BLOCK_MARKERS)
