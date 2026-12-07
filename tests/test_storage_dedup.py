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


def test_currency_scoped_history_and_purge(db: ScannerDatabase) -> None:
    db.record_price_observation(
        store_id="stress95_sale",
        product_key="sku:IB5673-063",
        sku="IB5673-063",
        brand="Nike",
        title="NOCTA Tee",
        price_pln=1480.0,
        original_price_pln=None,
        currency="EUR",
        raw_price=349.0,
    )
    db.record_price_observation(
        store_id="stress95_sale",
        product_key="sku:IB5673-063",
        sku="IB5673-063",
        brand="Nike",
        title="NOCTA Tee",
        price_pln=144.5,
        original_price_pln=None,
        currency="NOK",
        raw_price=349.0,
    )

    nok_stats = db.get_price_history_stats("stress95_sale", "sku:IB5673-063", currency="NOK")
    assert nok_stats.sample_count == 1
    assert nok_stats.median_30d_pln == 144.5

    purged = db.purge_mismatched_currency_history({"stress95_sale": "NOK"})
    assert purged == 1
    all_stats = db.get_price_history_stats("stress95_sale", "sku:IB5673-063")
    assert all_stats.sample_count == 1
    assert all_stats.median_30d_pln == 144.5


def test_site_export_cleans_dedups_and_diversifies(tmp_path) -> None:
    import json
    from scanner.notifiers.site_export import clean_display_title, clean_store_name, export_public_deals_json

    assert clean_store_name("Desportivo — Outlet (Nike/adidas/Puma)") == "Desportivo"
    assert clean_store_name("END. Clothing — Sale (UK/UE)") == "END. Clothing"
    assert clean_display_title("Nike Bluza Dry Park 20 EUR XXL OUTLET") == "Nike Bluza Dry Park 20"

    out_file = tmp_path / "deals.json"
    now_iso = datetime.now(timezone.utc).isoformat()
    out_file.write_text(
        json.dumps(
            {
                "deals": [
                    {
                        "id": "kids:1",
                        "brand": "Nike",
                        "title": "Nike bluza dla dzieci Park 20",
                        "store_name": "Desportivo — Outlet",
                        "price_pln": 80.0,
                        "old_price_pln": 160.0,
                        "discount_pct": 50.0,
                        "updated_at": now_iso,
                    },
                    {
                        "id": "dup:1",
                        "brand": "Nike",
                        "title": "Buty Nike Sb Force 58",
                        "store_name": "Miniramp — Outlet 50-70%",
                        "price_pln": 165.0,
                        "old_price_pln": 329.0,
                        "discount_pct": 50.0,
                        "sizes": ["EU 42"],
                        "image_url": "https://img.example/1.jpg",
                        "updated_at": now_iso,
                    },
                    {
                        "id": "dup:2",
                        "brand": "Nike",
                        "title": "Buty Nike Sb Force 58",
                        "store_name": "Miniramp — Outlet 50-70%",
                        "price_pln": 165.0,
                        "old_price_pln": 329.0,
                        "discount_pct": 50.0,
                        "sizes": ["EU 42", "EU 43", "EU 44"],
                        "image_url": "https://img.example/2.jpg",
                        "updated_at": now_iso,
                    },
                    {
                        "id": "bad_disc:1",
                        "brand": "Carhartt WIP",
                        "title": "Carhartt WIP Painter T-Shirt",
                        "store_name": "END. Clothing — Sale (UK/UE)",
                        "price_pln": 149.0,
                        "old_price_pln": 759.0,
                        "discount_pct": 80.0,
                        "sizes": ["M", "L"],
                        "image_url": "https://img.example/3.jpg",
                        "updated_at": now_iso,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    export_public_deals_json([], out_file, stores_count=68)
    result = json.loads(out_file.read_text(encoding="utf-8"))
    titles = [d["title"] for d in result["deals"]]
    assert "Nike bluza dla dzieci Park 20" not in titles
    assert titles.count("Buty Nike Sb Force 58") == 1
    dup_kept = next(d for d in result["deals"] if d["title"] == "Buty Nike Sb Force 58")
    assert dup_kept["store_name"] == "Miniramp"
    assert len(dup_kept["sizes"]) == 3
    bad_disc = next(d for d in result["deals"] if d["brand"] == "Carhartt WIP")
    assert bad_disc["store_name"] == "END. Clothing"
    assert bad_disc["old_price_pln"] is None
    assert bad_disc["discount_pct"] == 0.0

    # Teamwear (np. Entrada 26 / Park 26) jest wykluczony ze strony publicznej, a showcase marek trafia na górę
    export_public_deals_json(
        [],
        out_file,
        showcase_items=[
            {
                "id": "tw:1",
                "brand": "adidas",
                "title": "Koszulka męska adidas Entrada 26 Jersey biała JZ2508",
                "store_name": "Sporttiw",
                "price_pln": 50.0,
                "old_price_pln": 99.0,
                "discount_pct": 49.0,
                "currency": "PLN",
                "sizes": ["M", "L"],
                "image_url": "https://img.example/e26.jpg",
            },
            {
                "id": "nb:1",
                "brand": "New Balance",
                "title": "New Balance 2002R M2002RDA",
                "store_name": "Asphaltgold — Sale (DE/UE)",
                "price_pln": 350.0,
                "old_price_pln": 640.0,
                "discount_pct": 45.0,
                "currency": "EUR",
                "sizes": ["EU 42", "EU 43"],
                "image_url": "https://img.example/nb2002r.jpg",
            },
        ],
        stores_count=68,
    )
    result2 = json.loads(out_file.read_text(encoding="utf-8"))
    titles2 = [d["title"] for d in result2["deals"]]
    assert not any("Entrada 26" in t for t in titles2)
    assert "New Balance 2002R M2002RDA" in titles2
    nb_item = next(d for d in result2["deals"] if d["brand"] == "New Balance")
    assert nb_item["region"] == "UE"
    assert nb_item["store_name"] == "Asphaltgold"

    # Gdy bieżący skan zwraca >=12 świeżych ofert, stare wpisy znikają, a GBP ma region UK
    fresh_batch = [
        {
            "id": f"fresh:{idx}",
            "brand": "Nike",
            "title": f"Nike Air Max Model {idx}",
            "store_name": "Goodhood — Sale (UK)",
            "price_pln": 250.0 + idx,
            "old_price_pln": 550.0,
            "discount_pct": 54.0,
            "currency": "GBP",
            "raw_price": 47.0,
            "sizes": ["EU 42"],
            "image_url": f"https://img.example/{idx}.jpg",
        }
        for idx in range(12)
    ]
    export_public_deals_json([], out_file, showcase_items=fresh_batch, stores_count=67)
    result3 = json.loads(out_file.read_text(encoding="utf-8"))
    assert all(d["id"].startswith("fresh:") for d in result3["deals"])
    assert all(d["region"] == "UK" for d in result3["deals"])
