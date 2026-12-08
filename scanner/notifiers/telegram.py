"""Klient Telegram Bot API: karty HTML ze zdjęciami, przyciski inline, wątki i obsługa 429."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import httpx

from scanner.config import TelegramSettings, proxy_from_env, resolve_thread_id
from scanner.models import DealType, EvaluatedDeal, StoreConfig, StoreHealthRecord

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"

_DEAL_BADGES: dict[DealType, str] = {
    DealType.PRICE_ERROR: "🚨 <b>BŁĄD CENOWY</b>",
    DealType.MEGA_DEAL: "🔥 <b>MEGA ZNIŻKA</b>",
    DealType.RESALE_CANDIDATE: "💰 <b>RESALE</b>",
}

_SPEED_LABELS: dict[str, str] = {
    "fast": "⚡ szybka",
    "medium": "⏱ średnia",
    "slow": "🐢 wolna",
}

_PROVIDER_LABELS: dict[str, str] = {
    "groq": "Groq",
    "groq_fast": "Groq Fast",
    "cerebras": "Cerebras",
    "github_models": "GitHub Models",
    "openrouter": "OpenRouter",
    "local_fallback": "kalkulator lokalny",
}

_CATEGORY_EMOJI: dict[str, str] = {
    "sneakers": "👟",
    "shoes": "👟",
    "jacket": "🧥",
    "hoodie": "👕",
    "sweater": "🧶",
    "pants": "👖",
    "shorts": "🩳",
    "tshirt": "👕",
    "other": "👕",
}


def _build_search_query(deal: EvaluatedDeal) -> str:
    cand = deal.candidate
    if cand.extracted_sku:
        return f"{cand.canonical_brand} {cand.extracted_sku}"
    # Usuń nazwę marki z początku tytułu, żeby nie dublować frazy w wyszukiwarce
    title_clean = cand.offer.title.strip()
    if title_clean.lower().startswith(cand.canonical_brand.lower()):
        return title_clean[:80]
    return f"{cand.canonical_brand} {title_clean}"[:80]


def build_deal_buttons(deal: EvaluatedDeal) -> dict[str, Any]:
    """Tworzy InlineKeyboardMarkup: Kup w sklepie, Sprawdź na Vinted, Sprawdź na StockX / Google."""
    query = _build_search_query(deal)
    encoded = quote_plus(query)
    vinted_url = f"https://www.vinted.pl/catalog?search_text={encoded}"
    stockx_url = f"https://stockx.com/search?s={encoded}"
    google_url = f"https://www.google.com/search?q={encoded}"

    is_footwear = deal.candidate.category in {"sneakers", "shoes"}
    rows: list[list[dict[str, str]]] = [
        [{"text": "🛒 Kup w sklepie", "url": deal.candidate.offer.url}],
        [
            {"text": "👕 Sprawdź na Vinted", "url": vinted_url},
            (
                {"text": "📈 Sprawdź na StockX", "url": stockx_url}
                if is_footwear
                else {"text": "🔍 Sprawdź w Google", "url": google_url}
            ),
        ],
    ]
    if is_footwear:
        rows.append([{"text": "🔍 Sprawdź w Google", "url": google_url}])

    return {"inline_keyboard": rows}


def format_deal_html(deal: EvaluatedDeal) -> str:
    """Formatuje kartę okazji w bezpiecznym HTML obsługiwanym przez Telegram Bot API."""
    cand = deal.candidate
    ev = deal.evaluation

    badge = _DEAL_BADGES[cand.deal_type]
    verified = cand.vinted_median_pln is not None and cand.vinted_offers_count >= 3
    market_ok = cand.market_median_pln is not None and cand.market_stores_count >= 1
    if verified:
        tier_line = "\n✅ <b>ZWERYFIKOWANA</b> — realna mediana Vinted"
    elif market_ok:
        tier_line = (
            "\n⚠️ <b>CZĘŚCIOWO ZWERYFIKOWANA</b> — mediana rynkowa, brak realnej mediany Vinted"
        )
    else:
        tier_line = "\n❓ <b>SZACUNEK</b> — brak realnych cen Vinted i rynku"
    speed_label = _SPEED_LABELS.get(ev.sell_speed, ev.sell_speed)
    verdict_note = (
        f"<b>{html.escape(ev.verdict)}</b> (alert wymuszony: błąd cenowy)"
        if (cand.deal_type == DealType.PRICE_ERROR and ev.verdict == "SKIP")
        else f"<b>{html.escape(ev.verdict)}</b>"
    )

    store_name = html.escape(cand.store.name)
    brand = html.escape(cand.canonical_brand)
    title = html.escape(cand.offer.title)
    sku_line = f"\n🏷 <b>SKU:</b> <code>{html.escape(cand.extracted_sku)}</code>" if cand.extracted_sku else ""

    display_ref = cand.reference_price_pln
    display_disc = cand.discount_pct
    if (
        (not display_ref or display_ref <= cand.price_pln * 1.02)
        and cand.original_price_pln
        and cand.price_pln * 1.05 < cand.original_price_pln <= cand.price_pln * 5.0
    ):
        display_ref = cand.original_price_pln
        display_disc = ((display_ref - cand.price_pln) / display_ref) * 100.0

    if display_ref and display_ref > cand.price_pln:
        price_line = (
            f"💸 <b>Cena:</b> <s>{display_ref:.2f} PLN</s> → "
            f"<b>{cand.price_pln:.2f} PLN</b> (<b>-{display_disc:.0f}%</b>)"
        )
    else:
        price_line = f"💸 <b>Cena:</b> <b>{cand.price_pln:.2f} PLN</b>"

    if cand.offer.currency != "PLN":
        price_line += f" <i>({cand.offer.price:.2f} {cand.offer.currency})</i>"

    shipping_txt = "darmowa" if cand.shipping_pln <= 0 else f"+{cand.shipping_pln:.2f} PLN"
    cost_line = f"📦 <b>Koszt całkowity (PL):</b> <b>{cand.total_cost_pln:.2f} PLN</b> (wysyłka: {shipping_txt})"
    fx_line = ""
    if cand.offer.currency != "PLN" and cand.offer.price > 0:
        fx_line = (
            f"\n💱 <b>Kurs:</b> 1 {cand.offer.currency} = {cand.price_pln / cand.offer.price:.2f} PLN"
        )
    market_line = (
        f"\n📊 <b>Inne sklepy (SKU):</b> mediana ~{cand.market_median_pln:.0f} PLN ({cand.market_stores_count} skl.)"
        if cand.market_median_pln and cand.market_stores_count >= 1
        else "\n📊 <b>Inne sklepy (SKU):</b> brak danych — SKU nie występuje w innych sklepach"
    )

    profit_sign = "+" if deal.estimated_profit_pln >= 0 else ""
    vinted_line = (
        f"📈 <b>Szac. Vinted:</b> {ev.estimated_vinted_min_pln:.0f}–{ev.estimated_vinted_max_pln:.0f} PLN "
        f"| zysk: <b>{profit_sign}{deal.estimated_profit_pln:.0f} PLN</b> "
        f"(<b>~{deal.return_multiplier:.2f}x</b>)"
    )
    # Realna mediana ofert z Vinted PL (gdy udało się ją pobrać) — to twardy
    # dowód ceny odsprzedaży, a nie szacunek z valuation.yaml.
    real_vinted_line = (
        f"\n✅ <b>Realne Vinted:</b> mediana {cand.vinted_median_pln:.0f} PLN "
        f"({cand.vinted_offers_count} ofert)"
        if cand.vinted_median_pln and cand.vinted_offers_count
        else "\n📈 <b>Realne Vinted:</b> brak danych — wycena szacunkowa"
    )

    sizes_text = ", ".join(cand.available_sizes) if cand.available_sizes else "brak danych"
    provider_label = _PROVIDER_LABELS.get(ev.provider, ev.provider)
    cache_suffix = ", cache" if ev.cached else ""
    reason = html.escape(ev.reason_pl)

    cat_emoji = _CATEGORY_EMOJI.get(cand.category, "👕")
    return (
        f"{badge} | AI: {verdict_note} ({ev.confidence}%) | Rotacja: {speed_label}{tier_line}\n"
        f"🏪 <b>Sklep:</b> {store_name}\n"
        f"{cat_emoji} <b>{brand}</b> — {title}{sku_line}\n\n"
        f"{price_line}\n"
        f"{cost_line}{fx_line}{market_line}\n"
        f"{vinted_line}{real_vinted_line}\n\n"
        f"📏 <b>Rozmiary:</b> <code>{html.escape(sizes_text)}</code>\n"
        f"🤖 <b>Ocena ({html.escape(provider_label)}{cache_suffix}):</b> {reason}"
    )


def format_healthcheck_html(
    *,
    stores: list[StoreConfig],
    health_records: list[StoreHealthRecord],
    stats_24h: dict[str, Any],
    now: datetime | None = None,
) -> str:
    """Formatuje dzienny raport kondycji skanera (--healthcheck)."""
    current = now or datetime.now(timezone.utc)
    health_by_id = {h.store_id: h for h in health_records}
    enabled_stores = [s for s in stores if s.enabled]

    ok_stores: list[str] = []
    cooldown_lines: list[str] = []
    error_lines: list[str] = []
    never_run: list[str] = []

    for store in enabled_stores:
        rec = health_by_id.get(store.id)
        if rec is None:
            never_run.append(store.name)
            continue
        if rec.cooldown_until and rec.cooldown_until > current:
            rem_h = max(0.1, (rec.cooldown_until - current).total_seconds() / 3600.0)
            reason = html.escape(rec.last_error or "blokada")
            cooldown_lines.append(f"• {html.escape(store.name)} (jeszcze ~{rem_h:.1f}h — {reason})")
        elif rec.status == "error":
            reason = html.escape(rec.last_error or "błąd")
            error_lines.append(f"• {html.escape(store.name)} ({reason})")
        else:
            ok_stores.append(store.name)

    deals = stats_24h.get("deals_by_type") or {}
    total_alerts = int(stats_24h.get("alerts_24h_total", 0))
    providers = stats_24h.get("ai_providers_24h") or {}
    provider_summary = (
        ", ".join(
            f"{_PROVIDER_LABELS.get(k, k)} ({v})"
            for k, v in providers.items()
        )
        if providers
        else "brak zapytań w ostatnich 24h"
    )

    fx_list = stats_24h.get("fx_rates") or []
    fx_text = (
        ", ".join(f"{r['currency']}={float(r['rate_to_pln']):.2f} PLN" for r in fx_list)
        if fx_list
        else "domyślne kursy z konfiguracji"
    )

    lines = [
        "🩺 <b>PerelkiGemini — Dzienny Healthcheck (24h)</b>",
        "",
        f"🏪 <b>Sklepy włączone:</b> {len(enabled_stores)} "
        f"(✅ działa: {len(ok_stores)} | ⏸ cooldown: {len(cooldown_lines)} | ❌ błąd: {len(error_lines)})",
    ]
    if never_run:
        lines.append(f"⏳ <b>Jeszcze nie skanowane:</b> {len(never_run)}")
    if cooldown_lines:
        lines.append("\n<b>Sklepy na cooldownie:</b>\n" + "\n".join(cooldown_lines))
    if error_lines:
        lines.append("\n<b>Sklepy z błędami:</b>\n" + "\n".join(error_lines))

    lines.extend(
        [
            "",
            f"🎯 <b>Okazje (24h):</b> {total_alerts} "
            f"(🚨 błędy: {deals.get('PRICE_ERROR', 0)}, "
            f"🔥 mega: {deals.get('MEGA_DEAL', 0)}, "
            f"💰 resale: {deals.get('RESALE_CANDIDATE', 0)})",
            f"🤖 <b>Dostawcy AI (24h):</b> {html.escape(provider_summary)}",
            f"💱 <b>Kursy NBP:</b> {html.escape(fx_text)}",
            f"📊 <b>Zapisane ceny (24h):</b> {int(stats_24h.get('price_observations_24h', 0))}",
        ]
    )
    return "\n".join(lines)


class TelegramNotifier:
    """Wysyłka alertów na Telegram z kolejkowaniem, obsługą wątków i retry przy HTTP 429."""

    def __init__(
        self,
        settings: TelegramSettings,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._bot_token = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self._chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        self._client = client
        self._send_lock = asyncio.Lock()
        self._last_sent_monotonic: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self._bot_token and self._chat_id)

    async def send_deal(self, deal: EvaluatedDeal) -> bool:
        """Wysyła kartę okazji (sendPhoto z fallbackiem do sendMessage)."""
        if not self.is_configured:
            logger.warning("Brak TELEGRAM_BOT_TOKEN lub TELEGRAM_CHAT_ID — pomijam wysyłkę alertu.")
            return False

        text = format_deal_html(deal)
        reply_markup = build_deal_buttons(deal)
        thread_id = resolve_thread_id(deal.candidate.deal_type.value, self._settings)
        image_url = deal.candidate.offer.image_url

        image_url_lower = str(image_url or "").split("?", 1)[0].lower()
        can_send_photo = (
            self._settings.send_photos
            and bool(image_url)
            and str(image_url).startswith(("http://", "https://"))
            and not image_url_lower.endswith(".webp")
            and len(text) <= 1024
        )

        if can_send_photo:
            payload: dict[str, Any] = {
                "chat_id": self._chat_id,
                "photo": image_url,
                "caption": text,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            }
            if thread_id is not None:
                payload["message_thread_id"] = thread_id

            if await self._post_with_retry("sendPhoto", payload):
                return True
            logger.info("Fallback z sendPhoto do sendMessage dla %s", deal.candidate.offer.title)

        msg_payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "reply_markup": reply_markup,
        }
        if thread_id is not None:
            msg_payload["message_thread_id"] = thread_id

        return await self._post_with_retry("sendMessage", msg_payload)

    async def send_html_message(
        self,
        html_text: str,
        *,
        thread_key: str = "HEALTHCHECK",
    ) -> bool:
        """Wysyła zwykłą wiadomość HTML (np. raport --healthcheck)."""
        if not self.is_configured:
            logger.warning("Brak TELEGRAM_BOT_TOKEN lub TELEGRAM_CHAT_ID — pomijam wysyłkę wiadomości.")
            return False

        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        thread_id = resolve_thread_id(thread_key, self._settings)
        if thread_id is not None:
            payload["message_thread_id"] = thread_id

        return await self._post_with_retry("sendMessage", payload)

    async def _post_with_retry(self, method: str, payload: dict[str, Any]) -> bool:
        url = f"{TELEGRAM_API_BASE}/bot{self._bot_token}/{method}"
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=20.0, proxy=proxy_from_env(), trust_env=False
        )

        try:
            async with self._send_lock:
                for attempt in range(self._settings.max_retries + 1):
                    elapsed = time.monotonic() - self._last_sent_monotonic
                    if (
                        self._last_sent_monotonic > 0
                        and elapsed < self._settings.min_interval_seconds
                    ):
                        await asyncio.sleep(self._settings.min_interval_seconds - elapsed)

                    try:
                        resp = await client.post(url, json=payload)
                    except (httpx.TimeoutException, httpx.TransportError) as exc:
                        logger.warning("Błąd sieciowy Telegram (%s): %s", method, exc)
                        if attempt < self._settings.max_retries:
                            await asyncio.sleep(1.5 * (2**attempt))
                            continue
                        return False

                    self._last_sent_monotonic = time.monotonic()

                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("ok"):
                            return True
                        logger.warning("Telegram zwrócił ok=false (%s): %s", method, data)
                        return False

                    if resp.status_code == 429:
                        retry_after = 2.0
                        try:
                            retry_after = float(
                                resp.json().get("parameters", {}).get("retry_after", 2.0)
                            )
                        except ValueError:
                            pass
                        if attempt < self._settings.max_retries:
                            logger.warning(
                                "Telegram 429 Too Many Requests — czekam %.1fs (próba %d)",
                                retry_after,
                                attempt + 1,
                            )
                            await asyncio.sleep(min(retry_after, 30.0))
                            continue
                        return False

                    if 500 <= resp.status_code < 600 and attempt < self._settings.max_retries:
                        await asyncio.sleep(1.5 * (2**attempt))
                        continue

                    logger.warning(
                        "Telegram %s błąd HTTP %s: %s",
                        method,
                        resp.status_code,
                        resp.text[:300],
                    )
                    return False
        finally:
            if owns_client:
                await client.aclose()

        return False
