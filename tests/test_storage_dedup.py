"""Testy SQLite: deduplikacja 7-dniowa, spadek >=10%, nowy rozmiar, cooldown i statystyki 24h."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scanner.storage.db import ScannerDatabase


def test_dedup_suppresses_duplicates_but_allows_10pct_drop_or_new_size(
    db: ScannerDatabase,
) -> None:
    now = datetime.now(timezone.utc)

    # Brak historii wysłanych alertów -> wysyłamy
    ok, reason = db.should_send_alert(
        store_id="s1",
        product_key="sku:DD1391-100",
        total_cost_pln=200.0,
        available_sizes=["EU 42", "EU 43"],
        now=now,
    )
    assert ok is True
    assert reason == "new_alert"

    db.record_sent_alert(
        store_id="s1",
        product_key="sku:DD1391-100",
        sku="DD1391-100",
        deal_type="MEGA_DEAL",
        price_pln=185.0,
        total_cost_pln=200.0,
        available_sizes=["EU 42", "EU 43"],
        verdict="BUY",
        ai_provider="groq",
        sent_at=now,
    )

    # 1. Ta sama cena i te same rozmiary 2 dni później -> pominięte (duplikat)
    ok_same, _ = db.should_send_alert(
        store_id="s1",
        product_key="sku:DD1391-100",
        total_cost_pln=190.0,  # tylko -5% (< 10%)
        available_sizes=["EU 42"],
        now=now + timedelta(days=2),
    )
    assert ok_same is False

    # 2. Spadek ceny o kolejne >= 10% (200 -> 178 PLN = -11%) -> wysyłamy ponownie!
    ok_drop, drop_reason = db.should_send_alert(
        store_id="s1",
        product_key="sku:DD1391-100",
        total_cost_pln=178.0,
        available_sizes=["EU 42", "EU 43"],
        now=now + timedelta(days=2),
    )
    assert ok_drop is True
    assert drop_reason.startswith("price_drop_")

    # 3. Doszedł nowy chodliwy rozmiar (EU 44) przy tej samej cenie -> wysyłamy ponownie!
    ok_size, size_reason = db.should_send_alert(
        store_id="s1",
        product_key="sku:DD1391-100",
        total_cost_pln=200.0,
        available_sizes=["EU 42", "EU 43", "EU 44"],
        now=now + timedelta(days=2),
    )
    assert ok_size is True
    assert "EU 44" in size_reason

    # 4. Po upływie 7 dni (8 dni później) -> wysyłamy ponownie
    ok_expired, _ = db.should_send_alert(
        store_id="s1",
        product_key="sku:DD1391-100",
        total_cost_pln=200.0,
        available_sizes=["EU 42", "EU 43"],
        now=now + timedelta(days=8),
    )
    assert ok_expired is True


def test_store_cooldown_and_24h_health_stats(db: ScannerDatabase) -> None:
    now = datetime.now(timezone.utc)
    db.mark_store_cooldown("blocked_store", cooldown_hours=6.0, reason="HTTP 403", now=now)

    on_cd, until = db.is_store_on_cooldown("blocked_store", now=now + timedelta(hours=2))
    assert on_cd is True
    assert until is not None

    on_cd_after, _ = db.is_store_on_cooldown("blocked_store", now=now + timedelta(hours=7))
    assert on_cd_after is False

    db.record_sent_alert(
        store_id="ok_store",
        product_key="sku:B75806",
        sku="B75806",
        deal_type="PRICE_ERROR",
        price_pln=90.0,
        total_cost_pln=105.0,
        available_sizes=["EU 42"],
        verdict="BUY",
        ai_provider="groq",
        sent_at=now - timedelta(hours=3),
    )
    stats = db.get_24h_health_stats(now=now)
    assert stats["alerts_24h_total"] == 1
    assert stats["deals_by_type"]["PRICE_ERROR"] == 1
    assert stats["ai_providers_24h"]["groq"] == 1
