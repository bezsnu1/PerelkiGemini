"""Etap B: batchowa weryfikacja i wycena kandydatów przez darmowe API AI z automatycznym fallbackiem."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from scanner.config import AIProviderConfig, AISettings, DetectionSettings, proxy_from_env
from scanner.core.valuation import LocalValuator
from scanner.models import AIEvaluation, CandidateDeal, EvaluatedDeal
from scanner.storage.db import ScannerDatabase

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """Jesteś doświadczonym resellerem oryginalnej odzieży i sneakersów na polskim Vinted (PL).
Oceniasz listę kandydatów zakupowych ze sklepów pod kątem realnej, opłacalnej odsprzedaży nowych produktów z metką (DS) w Polsce.

Zasady:
1. Podaj realistyczne, ostrożne widełki ceny sprzedaży na polskim Vinted w PLN (estimated_vinted_min_pln, estimated_vinted_max_pln) — nie używaj cen katalogowych ani życzeniowych.
2. Uwzględnij chodliwość modelu, marki, kolorystyki i dostępnych rozmiarów.
3. Rozróżniaj kolekcje streetwear/retro od taniej odzieży treningowej:
   - WYSOKI POPYT (często BUY przy dobrej cenie): adidas Originals / Trefoil / OG / Beckenbauer / Firebird / SST / Adicolor / retro bluzy i kurtki reprezentacji (FIGC Italia, DFB Niemcy, Argentyna, Arsenal, Real, Bayern — uwaga: niemieckie sklepy jak PickSport często tłumaczą "Trainingsjacke" / Track Jacket jako "bluza treningowa", patrz na pole description i kod produktu!), Nike Tech Fleece / ACG / Solo Swoosh / retro sneakersy, Carhartt WIP, The North Face, Patagonia, Ralph Lauren, Stüssy, Asics Gel / Salomon XT.
   - NISKI POPYT (zwykle SKIP): podstawowy teamwear klubowy/treningowy (Entrada, Squadra, Tiro, Park, Academy, Teamrise, Teamgoal, Teamliga, zwykłe koszulki poliestrowe do ćwiczeń).
4. verdict:
   - "BUY": realny zysk min. 1,5x i min. 50 zł po koszcie całkowitym (progi skanera) lub oczywisty błąd cenowy chodliwego produktu. Priorytet: odzież (bluzy, kurtki, spodnie, koszulki). Sneakersy: BUY tylko przy błędzie cenowym, głębokiej zniżce (min. −60%) albo bardzo wysokim zwrocie; zwykły resale sneakersów 1,5x to zwykle MAYBE/SKIP,
   - "MAYBE": sensowna marża, ale słabsza rotacja / mniej popularny wariant lub mniejszy zapas zysku,
   - "SKIP": model/kolorystyka słabo rotuje, zwykły tani teamwear lub brak realnej marży po koszcie zakupu z wysyłką.
5. sell_speed: "fast" (dni), "medium" (1–3 tygodnie), "slow" (ponad miesiąc).
6. confidence: liczba całkowita 0–100.
7. reason_pl: jedno zwięzłe, konkretne zdanie po polsku (bez ogólników).
8. Jeśli kandydat ma real_vinted_median_pln (prawdziwa mediana ofert z Vinted PL,
   nie szacunek), traktuj ją jako główny punkt odniesienia ceny odsprzedaży:
   widełki sprzedaży ustaw blisko tej mediany, a verdict BUY dawaj tylko, gdy
   zysk po koszcie całkowitym jest realny względem tej mediany.

Zwróć WYŁĄCZNIE poprawny JSON w formacie:
{
  "evaluations": [
    {
      "candidate_id": "<dokładne ID z wejścia>",
      "verdict": "BUY" | "MAYBE" | "SKIP",
      "estimated_vinted_min_pln": 350,
      "estimated_vinted_max_pln": 460,
      "sell_speed": "fast" | "medium" | "slow",
      "confidence": 82,
      "reason_pl": "Jedno konkretne zdanie po polsku."
    }
  ]
}"""


class _BatchEvaluationItem(BaseModel):
    candidate_id: str
    verdict: str
    estimated_vinted_min_pln: float = Field(ge=0.0)
    estimated_vinted_max_pln: float = Field(ge=0.0)
    sell_speed: str
    confidence: int = Field(ge=0, le=100)
    reason_pl: str = Field(min_length=1, max_length=500)


class _BatchEvaluationPayload(BaseModel):
    evaluations: list[_BatchEvaluationItem]


class ProviderRequestError(Exception):
    """Błąd zapytania do pojedynczego dostawcy AI (wyzwala automatyczny fallback)."""

    def __init__(self, message: str, *, disable_for_run: bool = False) -> None:
        super().__init__(message)
        self.disable_for_run = disable_for_run


def _extract_json_text(raw_content: str) -> str:
    text = raw_content.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


class AIEvaluator:
    """Klient OpenAI-compatible z batchowaniem, cache SQLite i łańcuchem dostawców AI."""

    def __init__(
        self,
        settings: AISettings,
        detection_settings: DetectionSettings,
        db: ScannerDatabase,
        valuator: LocalValuator,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._detection = detection_settings
        self._db = db
        self._valuator = valuator
        self._client = client
        self._disabled_providers: set[str] = set()
        self.providers_used: list[str] = []

    def build_cache_key(self, candidate: CandidateDeal) -> str:
        """Klucz cache per produkt (SKU lub marka+tytuł) i przedział cenowy PLN."""
        bucket_step = max(1, self._settings.price_bucket_pln)
        price_bucket = int(round(candidate.total_cost_pln / bucket_step) * bucket_step)
        if candidate.extracted_sku:
            product_fp = f"sku:{candidate.extracted_sku.upper()}"
        else:
            norm_title = re.sub(r"[^a-z0-9]+", " ", candidate.offer.title.lower()).strip()
            product_fp = f"title:{norm_title[:80]}"
        raw = f"{candidate.canonical_brand.lower()}|{product_fp}|{price_bucket}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    async def evaluate_candidates(
        self,
        candidates: list[CandidateDeal],
        *,
        allow_remote_ai: bool = True,
        write_cache: bool = True,
    ) -> list[EvaluatedDeal]:
        """Ocenia listę kandydatów z Etapu A (cache -> batche AI -> fallback lokalny)."""
        if not candidates:
            return []

        results_by_id: dict[str, AIEvaluation] = {}
        pending_by_key: dict[str, list[CandidateDeal]] = {}

        # 1. Sprawdź cache SQLite i zdeduplikuj identyczne cache_key w ramach jednego uruchomienia
        for cand in candidates:
            cache_key = self.build_cache_key(cand)
            cached = self._db.get_ai_cache(cache_key, ttl_days=self._settings.cache_ttl_days)
            if cached is not None:
                results_by_id[cand.candidate_id] = cached
                self._record_provider(f"{cached.provider} (cache)")
            else:
                pending_by_key.setdefault(cache_key, []).append(cand)

        to_evaluate = [group[0] for group in pending_by_key.values()]

        # 2. Batchowe odpytywanie łańcucha darmowych dostawców AI
        can_call_ai = (
            allow_remote_ai
            and self._settings.enabled
            and self._settings.max_ai_batches_per_run > 0
            and bool(self._active_providers())
        )

        if to_evaluate and can_call_ai:
            owns_client = self._client is None
            client = self._client or httpx.AsyncClient(
                timeout=self._settings.timeout_seconds,
                proxy=proxy_from_env(),
                trust_env=False,
            )
            try:
                batch_size = max(1, self._settings.batch_size)
                batches = [
                    to_evaluate[i : i + batch_size]
                    for i in range(0, len(to_evaluate), batch_size)
                ]
                for batch_idx, batch in enumerate(batches):
                    if batch_idx >= self._settings.max_ai_batches_per_run:
                        logger.info(
                            "Osiągnięto limit max_ai_batches_per_run=%s — reszta używa fallbacku lokalnego.",
                            self._settings.max_ai_batches_per_run,
                        )
                        break

                    if batch_idx > 0 and self._client is None:
                        await asyncio.sleep(1.5)

                    batch_evals = await self._evaluate_batch_with_failover(client, batch)
                    for cand in batch:
                        ev = batch_evals.get(cand.candidate_id)
                        if ev is not None:
                            ckey = self.build_cache_key(cand)
                            for peer in pending_by_key.get(ckey, [cand]):
                                results_by_id[peer.candidate_id] = ev
                            if write_cache:
                                self._db.save_ai_cache(
                                    cache_key=ckey,
                                    brand=cand.canonical_brand,
                                    sku=cand.extracted_sku,
                                    title=cand.offer.title,
                                    price_pln=cand.total_cost_pln,
                                    evaluation=ev,
                                )
            finally:
                if owns_client:
                    await client.aclose()

        # 3. Fallback na lokalny kalkulator dla wszystkiego, czego nie oceniło AI
        evaluated_deals: list[EvaluatedDeal] = []
        for cand in candidates:
            ev = results_by_id.get(cand.candidate_id)
            if ev is None:
                ev = self._valuator.to_ai_evaluation(
                    cand,
                    min_resale_multiplier=self._detection.min_resale_multiplier,
                    min_profit_pln=self._detection.min_profit_pln,
                )
                self._record_provider("local_fallback")
            evaluated_deals.append(EvaluatedDeal(candidate=cand, evaluation=ev))

        return evaluated_deals

    def _active_providers(self) -> list[tuple[AIProviderConfig, str]]:
        active: list[tuple[AIProviderConfig, str]] = []
        for provider in self._settings.providers:
            if not provider.enabled or provider.name in self._disabled_providers:
                continue
            api_key = os.getenv(provider.api_key_env, "").strip()
            if api_key:
                active.append((provider, api_key))
        return active

    def _record_provider(self, label: str) -> None:
        if label not in self.providers_used:
            self.providers_used.append(label)

    async def _evaluate_batch_with_failover(
        self,
        client: httpx.AsyncClient,
        batch: list[CandidateDeal],
    ) -> dict[str, AIEvaluation]:
        providers = self._active_providers()
        if not providers:
            return {}

        for provider, api_key in providers:
            try:
                parsed = await self._call_provider(client, provider, api_key, batch)
                self._record_provider(provider.name)
                return parsed
            except ProviderRequestError as exc:
                logger.warning("Dostawca AI %s nie powiódł się: %s", provider.name, exc)
                if exc.disable_for_run:
                    self._disabled_providers.add(provider.name)
                continue
            except Exception as exc:
                logger.warning("Nieoczekiwany błąd dostawcy AI %s: %s", provider.name, exc)
                continue

        return {}

    async def _call_provider(
        self,
        client: httpx.AsyncClient,
        provider: AIProviderConfig,
        api_key: str,
        batch: list[CandidateDeal],
    ) -> dict[str, AIEvaluation]:
        endpoint = f"{provider.base_url.rstrip('/')}/chat/completions"
        headers: dict[str, str] = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if provider.name == "openrouter":
            headers.setdefault("HTTP-Referer", "https://github.com/bezsnu1/PerelkiGemini")
            headers.setdefault("X-Title", "PerelkiGemini Scanner")
        headers.update(provider.extra_headers)

        items_payload = [
            {
                "candidate_id": c.candidate_id,
                "deal_type": c.deal_type.value,
                "store": c.store.name,
                "brand": c.canonical_brand,
                "title": c.offer.title,
                "description": (c.offer.description[:180] if c.offer.description else None),
                "sku": c.extracted_sku,
                "category": c.category,
                "price_pln": c.price_pln,
                "shipping_pln": c.shipping_pln,
                "total_cost_pln": c.total_cost_pln,
                "reference_price_pln": c.reference_price_pln,
                "market_median_other_stores_pln": c.market_median_pln,
                "market_stores_count": c.market_stores_count,
                "real_vinted_median_pln": c.vinted_median_pln,
                "real_vinted_offers_count": c.vinted_offers_count,
                "discount_pct": c.discount_pct,
                "available_sizes": c.available_sizes,
            }
            for c in batch
        ]

        user_prompt = (
            "Oceń poniższych kandydatów pod kątem odsprzedaży na polskim Vinted (PLN):\n"
            + json.dumps({"candidates": items_payload}, ensure_ascii=False)
        )

        body: dict[str, Any] = {
            "model": provider.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }

        try:
            resp = await client.post(
                endpoint,
                headers=headers,
                json=body,
                timeout=self._settings.timeout_seconds,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProviderRequestError(f"Błąd połączenia: {exc}") from exc

        # Część darmowych modeli nie obsługuje parametru response_format — ponów raz bez niego przy 400
        if resp.status_code == 400 and "response_format" in resp.text.lower():
            body.pop("response_format", None)
            try:
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json=body,
                    timeout=self._settings.timeout_seconds,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise ProviderRequestError(f"Błąd połączenia po ponowieniu: {exc}") from exc

        if resp.status_code == 429 and self._client is None:
            retry_after_raw = resp.headers.get("Retry-After", "")
            try:
                wait_s = max(2.0, min(float(retry_after_raw), 6.0))
            except ValueError:
                wait_s = 3.0
            await asyncio.sleep(wait_s)
            try:
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json=body,
                    timeout=self._settings.timeout_seconds,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise ProviderRequestError(f"Błąd połączenia po 429: {exc}") from exc

        if resp.status_code == 429:
            raise ProviderRequestError("HTTP 429 Rate Limit", disable_for_run=True)
        if resp.status_code in {401, 403}:
            raise ProviderRequestError(
                f"HTTP {resp.status_code} Błąd autoryzacji klucza",
                disable_for_run=True,
            )
        if resp.status_code >= 400:
            raise ProviderRequestError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        try:
            data = resp.json()
            content = str(data["choices"][0]["message"]["content"])
            extracted = _extract_json_text(content)
            raw_obj = json.loads(extracted)
            if isinstance(raw_obj, list):
                raw_obj = {"evaluations": raw_obj}
            validated = _BatchEvaluationPayload.model_validate(raw_obj)
        except (KeyError, IndexError, ValueError, ValidationError) as exc:
            raise ProviderRequestError(f"Nieprawidłowa odpowiedź JSON AI: {exc}") from exc

        result: dict[str, AIEvaluation] = {}
        valid_ids = {c.candidate_id for c in batch}
        for item in validated.evaluations:
            if item.candidate_id not in valid_ids:
                continue
            verdict_upper = item.verdict.strip().upper()
            if verdict_upper not in {"BUY", "MAYBE", "SKIP"}:
                verdict_upper = "MAYBE"
            speed_lower = item.sell_speed.strip().lower()
            if speed_lower not in {"fast", "medium", "slow"}:
                speed_lower = "medium"

            result[item.candidate_id] = AIEvaluation(
                verdict=verdict_upper,  # type: ignore[arg-type]
                estimated_vinted_min_pln=round(item.estimated_vinted_min_pln, 2),
                estimated_vinted_max_pln=round(item.estimated_vinted_max_pln, 2),
                sell_speed=speed_lower,  # type: ignore[arg-type]
                confidence=item.confidence,
                reason_pl=item.reason_pl.strip(),
                provider=provider.name,
                cached=False,
            )

        if not result:
            raise ProviderRequestError("AI zwróciło pustą listę ocen dla batcha")

        return result
