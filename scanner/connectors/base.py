"""Klasa bazowa konektorów sklepów, rate-limiting, obsługa ETag i wykrywanie blokad."""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from scanner.models import ConnectorResult, StoreConfig

logger = logging.getLogger(__name__)

_BLOCK_STATUS_CODES = {403, 406, 451}
_CLOUDFLARE_EDGE_CODES = {520, 521, 522, 523, 524, 525, 530}
_BLOCK_BODY_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "challenge-platform",
    "attention required! | cloudflare",
    "g-recaptcha",
    "hcaptcha",
    "verify you are human",
    "captcha-delivery",
    "datadome",
    "perimeterx",
    "access denied",
)


class StoreBlockedError(Exception):
    """Wyjątek oznaczający blokadę anty-botową, 403, CAPTCHA lub trwałe 429 (cooldown)."""

    def __init__(self, reason: str, status_code: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


class StoreFetchError(Exception):
    """Przejściowy lub strukturalny błąd pobierania danych ze sklepu."""


_SUPPORTED_CURRENCIES = {"PLN", "EUR", "GBP", "DKK", "SEK", "NOK", "USD", "CHF", "CZK"}
_CART_CURRENCY_RE = re.compile(r"(?:^|;\s*)cart_currency=([A-Za-z]{3})(?:;|$)", re.IGNORECASE)


def extract_cart_currency(headers: httpx.Headers) -> str | None:
    """Wyciąga kod waluty z nagłówka Set-Cookie (np. Shopify: cart_currency=EUR/PLN)."""
    try:
        cookies = headers.get_list("set-cookie")
    except AttributeError:
        raw = headers.get("set-cookie")
        cookies = [raw] if raw else []
    detected: str | None = None
    for header_val in cookies:
        match = _CART_CURRENCY_RE.search(header_val)
        if match:
            code = match.group(1).upper()
            if code in _SUPPORTED_CURRENCIES:
                detected = code
    return detected


@dataclass
class HttpFetchResult:
    """Wynik pojedynczego zapytania HTTP z metadanymi warunkowego cache."""

    status_code: int
    content: bytes = b""
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    content_type: str = ""
    detected_currency: str | None = None


@dataclass
class StreamFetchResult:
    """Wynik strumieniowego pobrania dużego pliku (np. feedu XML/CSV.GZ) do bufora."""

    spool: tempfile.SpooledTemporaryFile[bytes] | None = None
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    content_type: str = ""


class AsyncRateLimiter:
    """Prosty asynchroniczny limiter zapytań na sekundę per sklep."""

    def __init__(self, rate_limit_rps: float) -> None:
        self._min_interval = 1.0 / max(rate_limit_rps, 0.05)
        self._last_call: float = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_call
            if self._last_call > 0 and elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
            self._last_call = time.monotonic()


def parse_price(raw: Any) -> float | None:
    """Parsuje zapis ceny w formatach PL/EU/UK/US (np. '299,99 zł', '€79.95', '1 299,00 PLN')."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if val > 0 else None

    text = str(raw).strip()
    if not text:
        return None

    # Usuń twarde spacje i wyodrębnij pierwszą sekwencję liczbową
    cleaned = text.replace("\xa0", " ").replace("\u202f", " ")
    match = re.search(r"(\d[\d\s.,]*\d|\d)", cleaned)
    if not match:
        return None

    num_str = re.sub(r"\s+", "", match.group(1))
    if "," in num_str and "." in num_str:
        # Ostatni separator to znak dziesiętny
        if num_str.rfind(",") > num_str.rfind("."):
            num_str = num_str.replace(".", "").replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "," in num_str:
        parts = num_str.split(",")
        if len(parts) == 2 and len(parts[1]) in {1, 2}:
            num_str = f"{parts[0]}.{parts[1]}"
        else:
            num_str = num_str.replace(",", "")
    elif num_str.count(".") > 1:
        parts = num_str.split(".")
        if len(parts[-1]) in {1, 2}:
            num_str = "".join(parts[:-1]) + "." + parts[-1]
        else:
            num_str = "".join(parts)

    try:
        val = float(num_str)
    except ValueError:
        return None
    return round(val, 2) if val > 0 else None


_CURRENCY_MARKERS: tuple[tuple[str, str], ...] = (
    ("€", "EUR"),
    ("eur", "EUR"),
    ("£", "GBP"),
    ("gbp", "GBP"),
    ("zł", "PLN"),
    ("zl", "PLN"),
    ("pln", "PLN"),
    ("$", "USD"),
    ("usd", "USD"),
    ("chf", "CHF"),
    ("kč", "CZK"),
    ("czk", "CZK"),
    # "kr" celowo pominięte: niejednoznaczne (DKK/SEK/NOK).
)


def parse_price_with_currency(raw: Any) -> tuple[float | None, str | None]:
    """Zwraca (cena, wykryta_waluta|None). Waluta szukana po symbolu/kodzie
    w całym tekście, przed albo po liczbie. Bez symbolu waluta to None."""
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, None
    lowered = text.lower()
    detected: str | None = None
    for marker, code in _CURRENCY_MARKERS:
        if marker in lowered:
            detected = code
            break
    return parse_price(text), detected


def parse_in_stock(raw: Any) -> bool:
    """Normalizuje flagę dostępności z feedów XML/CSV/JSON."""
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw > 0
    text = str(raw).strip().lower()
    if not text:
        return True
    out_markers = {
        "out of stock",
        "out_of_stock",
        "outofstock",
        "unavailable",
        "sold out",
        "sold_out",
        "false",
        "0",
        "no",
        "nie",
        "brak",
        "niedostępny",
        "niedostepny",
    }
    if text in out_markers or "out of stock" in text or "sold out" in text:
        return False
    return True


def infer_category(title: str, raw_category: str | None = None) -> str:
    """Klasyfikuje produkt do spójnej kategorii używanej przez reguły cenowe i rozmiary."""
    haystack = f"{raw_category or ''} {title or ''}".lower()

    sneaker_kw = (
        "sneaker",
        "trainer",
        "dunk",
        "air force",
        "air max",
        "jordan 1",
        "jordan 3",
        "jordan 4",
        "jordan 11",
        "samba",
        "gazelle",
        "spezial",
        "campus 00",
        "gel-kayano",
        "gel-nyc",
        "gel-1130",
        "xt-6",
        "acs pro",
        "speedcat",
        "palermo",
        "running shoe",
        "buty sportowe",
        "trampki",
    )
    if any(k in haystack for k in sneaker_kw):
        return "sneakers"

    shoes_kw = (
        "shoes",
        "shoe",
        "footwear",
        "buty",
        "obuwie",
        "boots",
        "botki",
        "trapery",
        "loafers",
        "clogs",
        "mules",
        "schuhe",
        "turnschuhe",
        "laufschuhe",
        "stiefel",
    )
    if any(k in haystack for k in shoes_kw):
        return "shoes"

    shorts_kw = ("shorts", "szorty", "spodenki", "bermuda", "swim trunks", "kurze hose")
    if any(k in haystack for k in shorts_kw):
        return "shorts"

    pants_kw = (
        "pants",
        "trousers",
        "jeans",
        "spodnie",
        "joggers",
        "cargo",
        "chinos",
        "double knee",
        "carpenter",
        "dresowe",
        "sweatpants",
        "track pants",
        "jogginghose",
        "trainingshose",
        "sweathose",
        "sporthose",
        "hose",
    )
    if any(k in haystack for k in pants_kw):
        return "pants"

    tshirt_strong_kw = ("t-shirt", "tshirt", "koszulka", "jersey", "longsleeve", "long sleeve", "trikot")
    if any(k in haystack for k in tshirt_strong_kw):
        return "tshirt"

    hoodie_strong_kw = ("sweatjacke", "kapuzenjacke", "kapuzenpullover")
    if any(k in haystack for k in hoodie_strong_kw):
        return "hoodie"

    jacket_kw = (
        "jacket",
        "kurtka",
        "puffer",
        "nuptse",
        "parka",
        "coat",
        "płaszcz",
        "plaszcz",
        "anorak",
        "windbreaker",
        "shell",
        "bomber",
        "gilet",
        "bezrękawnik",
        "kamizelka",
        "vest",
        "detroit jacket",
        "chore",
        "nimbus",
        "torrentshell",
        "track top",
        "track jacket",
        "trainingsjacke",
        "winterjacke",
        "bomberjacke",
        "steppjacke",
        "softshelljacke",
        "regenjacke",
        "fleecejacke",
        "übergangsjacke",
        "jacke",
        "weste",
        "mantel",
    )
    if any(k in haystack for k in jacket_kw):
        return "jacket"

    hoodie_kw = (
        "hoodie",
        "hoody",
        "bluza",
        "sweatshirt",
        "crewneck",
        "pullover",
        "kapuzenpullover",
        "sweatjacke",
        "kapuzenjacke",
        "zip-up",
        "full zip",
        "half zip",
        "quarter zip",
        "tech fleece",
    )
    if any(k in haystack for k in hoodie_kw):
        return "hoodie"

    # Numeryczne sylwetki sneakersów (dopasowanie na granicach słów, aby JD2990 nie pasowało do 990)
    if re.search(r"(?<![a-z0-9])(?:2002r|1906r|9060|550|530|(?:990|991)(?:v\d)?)(?![a-z0-9])", haystack):
        return "sneakers"

    sweater_kw = (
        "sweater",
        "sweter",
        "cable knit",
        "cardigan",
        "kardigan",
        "fleece",
        "polar",
        "synchilla",
        "denali",
    )
    if any(k in haystack for k in sweater_kw):
        return "sweater"

    tshirt_kw = (
        "tee",
        "polo",
        "shirt",
        "koszula",
    )
    if any(k in haystack for k in tshirt_kw):
        return "tshirt"

    return "other"


def detect_block_response(
    status_code: int,
    headers: httpx.Headers | dict[str, str],
    body_sample: bytes = b"",
) -> str | None:
    """Wykrywa 403 / Cloudflare / CAPTCHA (bez jakiegokolwiek obchodzenia zabezpieczeń)."""
    if status_code in _BLOCK_STATUS_CODES:
        return f"HTTP {status_code} (blokada dostępu)"

    lower_headers = {k.lower(): v.lower() for k, v in headers.items()}
    if lower_headers.get("cf-mitigated") == "challenge":
        return "Cloudflare challenge (cf-mitigated)"

    server_hdr = lower_headers.get("server", "")
    if "cloudflare" in server_hdr and status_code in _CLOUDFLARE_EDGE_CODES:
        return f"Cloudflare HTTP {status_code}"

    content_type = lower_headers.get("content-type", "")
    if body_sample and ("html" in content_type or not content_type):
        text = body_sample[:8192].decode("utf-8", errors="ignore").lower()
        for marker in _BLOCK_BODY_MARKERS:
            if marker in text:
                return f"Wykryto stronę blokady/CAPTCHA ({marker})"

    return None


def resolve_local_file_url(url: str) -> Path | None:
    """Rozpoznaje lokalny URL file:// używany do testów i plików fixture offline."""
    if not url.lower().startswith("file://"):
        return None
    raw_path = unquote(url[7:])
    # Obsługa ścieżek Windows typu file:///C:/... oraz względnych file://tests/fixtures/...
    if re.match(r"^/[A-Za-z]:/", raw_path):
        raw_path = raw_path[1:]
    return Path(raw_path)


def extract_retry_after_seconds(headers: httpx.Headers) -> float | None:
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return None


class BaseStoreConnector(ABC):
    """Wspólna klasa bazowa dla wszystkich konektorów sklepów."""

    def __init__(
        self,
        store: StoreConfig,
        client: httpx.AsyncClient,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 1.0,
    ) -> None:
        self.store = store
        self.client = client
        self.etag = etag
        self.last_modified = last_modified
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self._rate_limiter = AsyncRateLimiter(store.rate_limit_rps)

    @abstractmethod
    async def fetch_offers(self) -> ConnectorResult:
        """Pobiera i zwraca znormalizowaną listę ofert ze sklepu."""

    def _build_conditional_headers(self, use_conditional: bool) -> dict[str, str]:
        headers: dict[str, str] = {}
        extra_headers = self.store.extra.get("headers")
        if isinstance(extra_headers, dict):
            headers.update({str(k): str(v) for k, v in extra_headers.items()})
        if use_conditional:
            if self.etag:
                headers["If-None-Match"] = self.etag
            if self.last_modified:
                headers["If-Modified-Since"] = self.last_modified
        return headers

    async def _fetch_bytes(
        self,
        url: str,
        *,
        use_conditional: bool = True,
    ) -> HttpFetchResult:
        """Pobiera zasób HTTP z obsługą ETag, backoff dla 429/5xx oraz wykrywaniem blokad."""
        local_path = resolve_local_file_url(url)
        if local_path is not None:
            if not local_path.is_file():
                raise StoreFetchError(f"Brak lokalnego pliku fixture: {local_path}")
            return HttpFetchResult(status_code=200, content=local_path.read_bytes())

        headers = self._build_conditional_headers(use_conditional)
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self._rate_limiter.wait()
            try:
                resp = await self.client.get(url, headers=headers, follow_redirects=True)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_base_delay * (2**attempt))
                    continue
                raise StoreFetchError(f"Błąd sieciowy dla {url}: {exc}") from exc

            if resp.status_code == 304:
                return HttpFetchResult(
                    status_code=304,
                    not_modified=True,
                    etag=resp.headers.get("ETag") or self.etag,
                    last_modified=resp.headers.get("Last-Modified") or self.last_modified,
                )

            block_reason = detect_block_response(resp.status_code, resp.headers, resp.content)
            if block_reason is not None:
                raise StoreBlockedError(block_reason, status_code=resp.status_code)

            if resp.status_code == 429:
                retry_after = extract_retry_after_seconds(resp.headers)
                if retry_after is not None and retry_after > 15.0:
                    raise StoreBlockedError(
                        f"HTTP 429 Too Many Requests (Retry-After={retry_after:.0f}s)",
                        status_code=429,
                    )
                if attempt < self.max_retries:
                    delay = retry_after if retry_after is not None else self.retry_base_delay * (2**attempt)
                    await asyncio.sleep(delay)
                    continue
                raise StoreBlockedError("HTTP 429 Too Many Requests (wyczerpano próby)", status_code=429)

            if 500 <= resp.status_code < 600:
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_base_delay * (2**attempt))
                    continue
                raise StoreFetchError(f"HTTP {resp.status_code} dla {url}")

            if resp.status_code >= 400:
                raise StoreFetchError(f"HTTP {resp.status_code} dla {url}")

            return HttpFetchResult(
                status_code=resp.status_code,
                content=resp.content,
                etag=resp.headers.get("ETag"),
                last_modified=resp.headers.get("Last-Modified"),
                content_type=resp.headers.get("Content-Type", ""),
                detected_currency=extract_cart_currency(resp.headers),
            )

        raise StoreFetchError(f"Nie udało się pobrać {url}: {last_exc}")

    async def _stream_to_spool(
        self,
        url: str,
        *,
        use_conditional: bool = True,
        max_memory_bytes: int = 4 * 1024 * 1024,
    ) -> StreamFetchResult:
        """Strumieniowo pobiera duży feed (również .gz) do SpooledTemporaryFile z limitem RAM."""
        local_path = resolve_local_file_url(url)
        if local_path is not None:
            if not local_path.is_file():
                raise StoreFetchError(f"Brak lokalnego pliku fixture: {local_path}")
            spool: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
                max_size=max_memory_bytes
            )
            with local_path.open("rb") as src:
                while chunk := src.read(65536):
                    spool.write(chunk)
            spool.seek(0)
            return StreamFetchResult(spool=spool)

        headers = self._build_conditional_headers(use_conditional)
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self._rate_limiter.wait()
            try:
                async with self.client.stream(
                    "GET", url, headers=headers, follow_redirects=True
                ) as resp:
                    if resp.status_code == 304:
                        return StreamFetchResult(
                            not_modified=True,
                            etag=resp.headers.get("ETag") or self.etag,
                            last_modified=resp.headers.get("Last-Modified") or self.last_modified,
                        )

                    if resp.status_code in _BLOCK_STATUS_CODES:
                        sample = await resp.aread()
                        reason = (
                            detect_block_response(resp.status_code, resp.headers, sample)
                            or f"HTTP {resp.status_code}"
                        )
                        raise StoreBlockedError(reason, status_code=resp.status_code)

                    if resp.status_code == 429:
                        retry_after = extract_retry_after_seconds(resp.headers)
                        if retry_after is not None and retry_after > 15.0:
                            raise StoreBlockedError(
                                f"HTTP 429 Too Many Requests (Retry-After={retry_after:.0f}s)",
                                status_code=429,
                            )
                        if attempt < self.max_retries:
                            delay = (
                                retry_after
                                if retry_after is not None
                                else self.retry_base_delay * (2**attempt)
                            )
                            await asyncio.sleep(delay)
                            continue
                        raise StoreBlockedError(
                            "HTTP 429 Too Many Requests (wyczerpano próby)",
                            status_code=429,
                        )

                    if 500 <= resp.status_code < 600:
                        if attempt < self.max_retries:
                            await asyncio.sleep(self.retry_base_delay * (2**attempt))
                            continue
                        raise StoreFetchError(f"HTTP {resp.status_code} dla {url}")

                    if resp.status_code >= 400:
                        raise StoreFetchError(f"HTTP {resp.status_code} dla {url}")

                    spool = tempfile.SpooledTemporaryFile(max_size=max_memory_bytes)
                    sample_buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if len(sample_buf) < 8192:
                            sample_buf.extend(chunk[: 8192 - len(sample_buf)])
                        spool.write(chunk)

                    block_reason = detect_block_response(
                        resp.status_code, resp.headers, bytes(sample_buf)
                    )
                    if block_reason is not None:
                        spool.close()
                        raise StoreBlockedError(block_reason, status_code=resp.status_code)

                    spool.seek(0)
                    return StreamFetchResult(
                        spool=spool,
                        etag=resp.headers.get("ETag"),
                        last_modified=resp.headers.get("Last-Modified"),
                        content_type=resp.headers.get("Content-Type", ""),
                    )
            except (StoreBlockedError, StoreFetchError):
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_base_delay * (2**attempt))
                    continue
                raise StoreFetchError(f"Błąd sieciowy dla {url}: {exc}") from exc

        raise StoreFetchError(f"Nie udało się pobrać strumienia {url}: {last_exc}")

    @staticmethod
    def _base_origin(url: str, fallback: str = "") -> str:
        if fallback:
            return fallback.rstrip("/")
        parsed = urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""
