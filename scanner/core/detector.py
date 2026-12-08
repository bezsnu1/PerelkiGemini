"""Etap A: szybki filtr lokalny, grupowanie wariantów, ochrona przed fałszywymi przecenami."""

from __future__ import annotations

import hashlib
import logging
import re

from scanner.config import RulesConfig
from scanner.connectors.base import infer_category
from scanner.core.currency import CurrencyConverter
from scanner.core.sizes import SizeNormalizer
from scanner.core.sku import extract_style_code
from scanner.core.valuation import LocalValuator
from scanner.models import (
    CandidateDeal,
    DealType,
    PriceHistoryStats,
    ProductOffer,
    ProductVariant,
    StoreConfig,
)
from scanner.storage.db import ScannerDatabase

logger = logging.getLogger(__name__)


class StageADetector:
    """Odrzuca ~99% szumu bez zapytań do AI i klasyfikuje kandydatów do Etapu B."""

    def __init__(
        self,
        rules: RulesConfig,
        currency: CurrencyConverter,
        valuator: LocalValuator,
    ) -> None:
        self._rules = rules
        self._currency = currency
        self._valuator = valuator
        self._size_normalizer = SizeNormalizer(rules.sizes)

        # Mapa nazwa_lowercase -> nazwa kanoniczna marki
        self._brand_map: dict[str, str] = {}
        for brand in rules.brands.whitelist:
            self._brand_map[brand.strip().lower()] = brand.strip()
        for alias, canonical in rules.brands.aliases.items():
            self._brand_map[alias.strip().lower()] = canonical.strip()

        # Posortowane od najdłuższych nazw, żeby np. 'air jordan' wygrywało z krótszym prefiksem
        self._brand_patterns: list[tuple[re.Pattern[str], str]] = [
            (
                re.compile(rf"(?<!\w){re.escape(key)}(?!\w)", re.IGNORECASE),
                canonical,
            )
            for key, canonical in sorted(
                self._brand_map.items(), key=lambda kv: len(kv[0]), reverse=True
            )
        ]

        self._accessory_substrings = [
            s.lower() for s in rules.blacklist.accessory_substrings if s.strip()
        ]
        self._kids_patterns = [
            re.compile(rf"(?<!\w){re.escape(tok.strip())}(?!\w)", re.IGNORECASE)
            for tok in rules.blacklist.kids_tokens
            if tok.strip()
        ]

    def resolve_whitelisted_brand(self, raw_brand: str, title: str) -> str | None:
        """Dopasowuje markę z pola brand lub tytułu do białej listy marek."""
        cleaned_brand = (raw_brand or "").strip().lower()
        if cleaned_brand in self._brand_map:
            return self._brand_map[cleaned_brand]

        for pattern, canonical in self._brand_patterns:
            if cleaned_brand and pattern.search(cleaned_brand):
                return canonical

        for pattern, canonical in self._brand_patterns:
            if title and pattern.search(title):
                return canonical

        return None

    def is_blacklisted(self, title: str, raw_category: str | None = None) -> tuple[bool, str | None]:
        """Odrzuca drobne akcesoria (skarpetki, sznurówki itp.) oraz produkty dziecięce."""
        haystack = f"{title} {raw_category or ''}".lower()

        for pattern in self._kids_patterns:
            if pattern.search(haystack):
                return True, f"blacklist_kids:{pattern.pattern}"

        for sub in self._accessory_substrings:
            if sub in haystack:
                return True, f"blacklist_accessory:{sub}"

        return False, None

    @staticmethod
    def build_product_key(
        offer: ProductOffer,
        canonical_brand: str,
        extracted_sku: str | None,
    ) -> str:
        """Stabilny klucz produktu w ramach sklepu (do grupowania, historii i deduplikacji)."""
        if extracted_sku:
            return f"sku:{extracted_sku.upper()}"
        if offer.product_id and offer.product_id.strip():
            pid = re.sub(r"\s+", "_", offer.product_id.strip().lower())
            return f"id:{pid}"
        slug = re.sub(r"[^a-z0-9]+", "-", f"{canonical_brand}-{offer.title}".lower()).strip("-")
        digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:12]
        return f"slug:{slug[:48]}:{digest}"

    def group_store_offers(
        self,
        offers: list[ProductOffer],
    ) -> list[tuple[ProductOffer, str, str | None, str]]:
        """Grupuje wielokrotne wpisy tego samego produktu z jednego sklepu w jeden obiekt."""
        grouped: dict[str, tuple[ProductOffer, str, str | None, str]] = {}

        for offer in offers:
            canonical_brand = self.resolve_whitelisted_brand(offer.brand, offer.title)
            if canonical_brand is None:
                continue

            variant_skus = [v.sku for v in offer.variants if v.sku]
            extracted_sku = extract_style_code(
                brand=canonical_brand,
                sku=offer.sku,
                title=offer.title,
                url=offer.url,
                variant_skus=variant_skus,
            )
            product_key = self.build_product_key(offer, canonical_brand, extracted_sku)

            if product_key not in grouped:
                cloned = offer.model_copy(
                    update={
                        "brand": canonical_brand,
                        "sku": extracted_sku or offer.sku,
                        "category": (
                            offer.category
                            if offer.category and offer.category != "other"
                            else infer_category(offer.title, offer.raw_category)
                        ),
                        "variants": list(offer.variants),
                    }
                )
                grouped[product_key] = (cloned, canonical_brand, extracted_sku, product_key)
            else:
                existing, _, prev_sku, _ = grouped[product_key]
                merged_variants: list[ProductVariant] = list(existing.variants) + list(offer.variants)
                lowest_price = min(existing.price, offer.price)
                highest_orig = existing.original_price
                if offer.original_price is not None and (
                    highest_orig is None or offer.original_price > highest_orig
                ):
                    highest_orig = offer.original_price
                merged = existing.model_copy(
                    update={
                        "price": lowest_price,
                        "original_price": highest_orig,
                        "image_url": existing.image_url or offer.image_url,
                        "sku": prev_sku or extracted_sku or existing.sku,
                        "variants": merged_variants,
                    }
                )
                grouped[product_key] = (
                    merged,
                    canonical_brand,
                    prev_sku or extracted_sku,
                    product_key,
                )

        return list(grouped.values())

    def _resolve_max_price_pln(self, category: str) -> float | None:
        caps = self._rules.detection.max_price_pln
        if not caps:
            return None
        if category in caps:
            return caps[category]
        group_key = "footwear" if self._size_normalizer.is_footwear(category) else "apparel"
        return caps.get(group_key)

    def extract_liquid_offer_data(
        self,
        offer: ProductOffer,
        category: str,
    ) -> tuple[list[str], float, float | None]:
        """Zwraca (chodliwe_rozmiary_w_cenie_okazji, najniższa_cena_chodliwych, najwyższa_cena_przed_promocją)."""
        liquid_entries: list[tuple[str, float | None, float | None]] = []

        for variant in offer.variants:
            if not variant.in_stock:
                continue
            norm = variant.normalized_size or self._size_normalizer.normalize(
                variant.raw_size, category
            )
            variant.normalized_size = norm
            if norm and self._size_normalizer.is_liquid(norm, category):
                v_price = variant.price if (variant.price is not None and variant.price > 0) else None
                v_cmp = (
                    variant.compare_at_price
                    if (v_price is not None and variant.compare_at_price is not None and variant.compare_at_price > v_price)
                    else None
                )
                liquid_entries.append((norm, v_price, v_cmp))

        priced_entries = [e for e in liquid_entries if e[1] is not None]
        if priced_entries:
            effective_price = min(e[1] for e in priced_entries if e[1] is not None)
            # Zwracaj wyłącznie rozmiary faktycznie dostępne w cenie okazji (+15% tolerancji),
            # żeby rozmiar za 322 zł (+67%) nie był pokazywany na karcie z ceną 193 zł.
            matching = [e for e in priced_entries if e[1] is not None and e[1] <= effective_price * 1.15]
            liquid = [e[0] for e in matching]
            liquid_compares = [e[2] for e in matching if e[2] is not None]
        else:
            effective_price = offer.price
            liquid = [e[0] for e in liquid_entries]
            liquid_compares = []

        if liquid_compares:
            effective_orig: float | None = max(liquid_compares)
        elif offer.original_price is not None and offer.original_price > effective_price:
            effective_orig = offer.original_price
        else:
            effective_orig = None

        return self._size_normalizer.sort_sizes(liquid), effective_price, effective_orig

    def extract_liquid_sizes(self, offer: ProductOffer, category: str) -> list[str]:
        """Normalizuje i filtruje dostępne chodliwe rozmiary (EU 38-46 / S-XL)."""
        liquid, _, _ = self.extract_liquid_offer_data(offer, category)
        return liquid

    def evaluate_offer(
        self,
        *,
        store: StoreConfig,
        offer: ProductOffer,
        canonical_brand: str,
        extracted_sku: str | None,
        product_key: str,
        history: PriceHistoryStats,
        market_median_pln: float | None = None,
        market_stores_count: int = 0,
    ) -> CandidateDeal | None:
        """Przepuszcza pojedynczą zgrupowaną ofertę przez Etap A i zwraca kandydata lub None."""
        blacklisted, _reason = self.is_blacklisted(offer.title, offer.raw_category)
        if blacklisted:
            return None

        category = (
            offer.category
            if offer.category and offer.category != "other"
            else infer_category(offer.title, offer.raw_category)
        )

        # Filtracja rozmiarów i wyliczenie ceny dokładnie z dostępnych chodliwych wariantów
        liquid_sizes, effective_price, effective_original_price = self.extract_liquid_offer_data(
            offer, category
        )
        has_any_size_info = any(v.raw_size.strip() for v in offer.variants)
        allow_missing = bool(
            store.extra.get("allow_missing_sizes", self._rules.sizes.allow_missing_sizes)
        )
        if not liquid_sizes:
            if has_any_size_info or not allow_missing:
                return None

        if offer.currency not in self._currency.rates:
            logger.warning(
                "Pomijam ofertę %s/%s: brak kursu dla waluty %s.",
                store.id,
                offer.product_id,
                offer.currency,
            )
            return None

        if store.currency not in self._currency.rates:
            logger.warning(
                "Pomijam ofertę %s/%s: brak kursu dla waluty wysyłki sklepu %s.",
                store.id,
                offer.product_id,
                store.currency,
            )
            return None

        # Przeliczenie ceny i kosztu całkowitego w PLN (z ceny chodliwego wariantu)
        price_pln, shipping_pln, total_cost_pln = self._currency.calculate_total_cost_pln(
            price=effective_price,
            currency=offer.currency,
            shipping_to_pl=store.shipping_to_pl,
            free_shipping_from=store.free_shipping_from,
            shipping_currency=store.currency,
        )

        max_total = self._rules.detection.max_total_cost_pln
        if max_total is not None and total_cost_pln > max_total:
            return None

        # Limit maksymalnej ceny po promocji (np. buty <= 200 PLN, ciuchy <= 150 PLN)
        max_price_limit = self._resolve_max_price_pln(category)
        if max_price_limit is not None and price_pln > max_price_limit:
            return None

        original_price_pln = (
            self._currency.to_pln(effective_original_price, offer.currency)
            if effective_original_price is not None and effective_original_price > effective_price
            else None
        )

        # Ochrona przed sztucznymi przecenami wymaga historii z min. N różnych dni (nie 2 skanów co 15 min)
        min_samples = self._rules.scanner.min_history_samples_for_fake_discount_guard
        tolerance = self._rules.scanner.fake_discount_tolerance_ratio
        has_reliable_history = (
            history.sample_count >= min_samples
            and history.distinct_days >= min_samples
            and history.median_30d_pln is not None
            and history.median_30d_pln > 0
        )

        drop_vs_history_pct = 0.0
        if history.median_30d_pln and history.median_30d_pln > 0 and price_pln < history.median_30d_pln:
            drop_vs_history_pct = round(
                ((history.median_30d_pln - price_pln) / history.median_30d_pln) * 100.0, 2
            )

        drop_vs_catalog_pct = 0.0
        if original_price_pln and original_price_pln > price_pln:
            drop_vs_catalog_pct = round(
                ((original_price_pln - price_pln) / original_price_pln) * 100.0, 2
            )

        fake_discount_suspected = (
            has_reliable_history
            and history.median_30d_pln is not None
            and price_pln >= history.median_30d_pln * tolerance
        )

        if has_reliable_history and history.median_30d_pln is not None:
            reference_price_pln = history.median_30d_pln
            effective_discount_pct = drop_vs_history_pct
        elif original_price_pln is not None:
            reference_price_pln = original_price_pln
            effective_discount_pct = drop_vs_catalog_pct
        else:
            reference_price_pln = history.median_30d_pln
            effective_discount_pct = drop_vs_history_pct

        # Porównanie między sklepami (własne "mini-Ceneo" na bazie SKU w innych sklepach)
        drop_vs_market_pct = 0.0
        if market_median_pln and market_median_pln > price_pln and market_stores_count >= 1:
            drop_vs_market_pct = round(((market_median_pln - price_pln) / market_median_pln) * 100.0, 2)
            if reference_price_pln is None or market_median_pln > reference_price_pln:
                reference_price_pln = market_median_pln
            if drop_vs_market_pct > effective_discount_pct:
                effective_discount_pct = drop_vs_market_pct

        # Lokalna wycena wstępna pod Vinted
        local_val = self._valuator.estimate(
            brand=canonical_brand,
            title=offer.title,
            category=category,
            reference_price_pln=reference_price_pln,
            description=offer.description,
        )
        vinted_mid_pln = (local_val.estimated_vinted_min_pln + local_val.estimated_vinted_max_pln) / 2.0
        prelim_multiplier = round(vinted_mid_pln / total_cost_pln, 2) if total_cost_pln > 0 else 0.0
        prelim_profit_pln = round(vinted_mid_pln - total_cost_pln, 2)

        # Klasyfikacja Etapu A (priorytet: PRICE_ERROR > MEGA_DEAL > RESALE_CANDIDATE)
        det = self._rules.detection
        hard_threshold = det.hard_price_thresholds_pln.get(category)
        reasons: list[str] = []
        deal_type: DealType | None = None

        is_history_crash = (
            history.sample_count >= 1
            and drop_vs_history_pct >= det.price_error_history_drop_pct
        )
        is_market_crash = (
            market_stores_count >= 1
            and drop_vs_market_pct >= det.price_error_history_drop_pct
        )
        is_below_hard_threshold = hard_threshold is not None and price_pln < hard_threshold

        if is_history_crash or is_market_crash or is_below_hard_threshold:
            deal_type = DealType.PRICE_ERROR
            if is_history_crash:
                reasons.append(f"Spadek względem 30-dniowej historii o {drop_vs_history_pct:.1f}%")
            if is_market_crash:
                reasons.append(
                    f"Cena o {drop_vs_market_pct:.1f}% niższa niż mediana w innych sklepach ({market_median_pln:.0f} PLN, {market_stores_count} skl.)"
                )
            if is_below_hard_threshold:
                reasons.append(
                    f"Cena {price_pln:.2f} PLN poniżej twardego progu kategorii ({hard_threshold:.0f} PLN)"
                )
        elif not fake_discount_suspected and effective_discount_pct >= det.mega_deal_discount_pct:
            deal_type = DealType.MEGA_DEAL
            src = "historii 30d" if has_reliable_history else "ceny katalogowej"
            reasons.append(f"Rabat {effective_discount_pct:.1f}% względem {src}")
        elif (
            not fake_discount_suspected
            and prelim_multiplier >= det.min_resale_multiplier
            and prelim_profit_pln >= det.min_profit_pln
        ):
            deal_type = DealType.RESALE_CANDIDATE
            reasons.append(
                f"Wstępny zwrot ~{prelim_multiplier:.2f}x (szac. zysk ~{prelim_profit_pln:.0f} PLN)"
            )
        elif (
            fake_discount_suspected
            and prelim_multiplier >= max(det.min_resale_multiplier, 1.8)
            and prelim_profit_pln >= det.min_profit_pln
        ):
            # Nawet jeśli przekreślona cena katalogowa jest zawyżona, realny zwrot >= 1.8x nadal może być okazją
            deal_type = DealType.RESALE_CANDIDATE
            reasons.append(
                f"Wysoki potencjał odsprzedaży ~{prelim_multiplier:.2f}x mimo stałej ceny w sklepie"
            )

        if deal_type is None:
            return None

        candidate_id = hashlib.sha1(
            f"{store.id}:{product_key}:{price_pln:.2f}".encode("utf-8")
        ).hexdigest()[:12]

        return CandidateDeal(
            candidate_id=candidate_id,
            store=store,
            offer=offer.model_copy(
                update={
                    "price": effective_price,
                    "original_price": effective_original_price,
                }
            ),
            product_key=product_key,
            canonical_brand=canonical_brand,
            extracted_sku=extracted_sku,
            category=category,
            deal_type=deal_type,
            available_sizes=liquid_sizes,
            price_pln=price_pln,
            original_price_pln=original_price_pln,
            shipping_pln=shipping_pln,
            total_cost_pln=total_cost_pln,
            reference_price_pln=reference_price_pln,
            discount_pct=effective_discount_pct,
            history_stats=history,
            market_median_pln=market_median_pln,
            market_stores_count=market_stores_count,
            local_valuation=local_val,
            prelim_multiplier=prelim_multiplier,
            stage_a_reasons=reasons,
        )

    def process_store_offers(
        self,
        *,
        store: StoreConfig,
        offers: list[ProductOffer],
        db: ScannerDatabase,
        record_history: bool = True,
        seed_only: bool = False,
    ) -> list[CandidateDeal]:
        """Grupuje oferty ze sklepu, zapisuje historię cen i zwraca kandydatów Etapu A."""
        grouped = self.group_store_offers(offers)
        candidates: list[CandidateDeal] = []

        for offer, canonical_brand, extracted_sku, product_key in grouped:
            history = db.get_price_history_stats(
                store.id,
                product_key,
                days=30,
                currency=offer.currency,
            )
            market_median_pln, market_stores_count = db.get_cross_store_market_stats(
                extracted_sku,
                exclude_store_id=store.id,
                days=30,
            )

            if not seed_only:
                candidate = self.evaluate_offer(
                    store=store,
                    offer=offer,
                    canonical_brand=canonical_brand,
                    extracted_sku=extracted_sku,
                    product_key=product_key,
                    history=history,
                    market_median_pln=market_median_pln,
                    market_stores_count=market_stores_count,
                )
                if candidate is not None:
                    candidates.append(candidate)

            if record_history and offer.currency in self._currency.rates:
                _, hist_price, hist_orig = self.extract_liquid_offer_data(offer, offer.category)
                price_pln = self._currency.to_pln(hist_price, offer.currency)
                orig_pln = (
                    self._currency.to_pln(hist_orig, offer.currency)
                    if hist_orig is not None
                    else None
                )
                db.record_price_observation(
                    store_id=store.id,
                    product_key=product_key,
                    sku=extracted_sku,
                    brand=canonical_brand,
                    title=offer.title,
                    price_pln=price_pln,
                    original_price_pln=orig_pln,
                    currency=offer.currency,
                    raw_price=hist_price,
                    commit=False,
                )

        if record_history:
            db.commit()

        # Sortuj kandydatów wg priorytetu: PRICE_ERROR > MEGA_DEAL > RESALE_CANDIDATE, potem mnożnik malejąco
        priority = {
            DealType.PRICE_ERROR: 0,
            DealType.MEGA_DEAL: 1,
            DealType.RESALE_CANDIDATE: 2,
        }
        candidates.sort(key=lambda c: (priority[c.deal_type], -c.prelim_multiplier, -c.discount_pct))
        return candidates

    def collect_showcase_items(
        self,
        *,
        store: StoreConfig,
        offers: list[ProductOffer],
        max_price_pln: float = 680.0,
        min_discount_pct: float = 25.0,
    ) -> list[dict[str, object]]:
        """Zbiera realne wyprzedaże ze wszystkich marek z białej listy pod publiczny katalog WWW.

        Nie wpływa na alerty Telegrama (te nadal podlegają ostrym limitom Etapu A i wycenie Vinted).
        """
        grouped = self.group_store_offers(offers)
        showcase: list[dict[str, object]] = []
        if store.currency == "PLN":
            region = "PL"
        elif store.currency == "GBP":
            region = "UK"
        else:
            region = "UE"

        for offer, canonical_brand, extracted_sku, product_key in grouped:
            if not offer.image_url:
                continue
            blacklisted, _ = self.is_blacklisted(offer.title, offer.raw_category)
            if blacklisted:
                continue

            category = (
                offer.category
                if offer.category and offer.category != "other"
                else infer_category(offer.title, offer.raw_category)
            )
            liquid_sizes, eff_price, eff_orig = self.extract_liquid_offer_data(offer, category)
            if not liquid_sizes:
                continue
            if eff_orig is None or eff_orig <= eff_price * 1.05:
                continue

            if offer.currency not in self._currency.rates or store.currency not in self._currency.rates:
                continue

            price_pln, shipping_pln, total_cost_pln = self._currency.calculate_total_cost_pln(
                price=eff_price,
                currency=offer.currency,
                shipping_to_pl=store.shipping_to_pl,
                free_shipping_from=store.free_shipping_from,
                shipping_currency=store.currency,
            )
            if price_pln <= 35.0 or price_pln > max_price_pln:
                continue

            old_price_pln = self._currency.to_pln(eff_orig, offer.currency)
            if old_price_pln <= price_pln * 1.05 or old_price_pln > price_pln * 5.0:
                continue

            discount_pct = round(((old_price_pln - price_pln) / old_price_pln) * 100.0, 0)
            if discount_pct < min_discount_pct or discount_pct > 80.0:
                continue

            group = "footwear" if self._size_normalizer.is_footwear(category) else "apparel"
            showcase.append(
                {
                    "id": f"{store.id}:{product_key}",
                    "badge": "Głęboka wyprzedaż" if discount_pct >= 45.0 else "Wyprzedaż sezonowa",
                    "is_hot": discount_pct >= 45.0,
                    "group": group,
                    "category": category,
                    "brand": canonical_brand,
                    "title": offer.title,
                    "sku": extracted_sku,
                    "store_name": store.name,
                    "region": region,
                    "price_pln": round(price_pln, 2),
                    "old_price_pln": round(old_price_pln, 2),
                    "discount_pct": discount_pct,
                    "shipping_pln": round(shipping_pln, 2),
                    "total_cost_pln": round(total_cost_pln, 2),
                    "currency": offer.currency,
                    "raw_price": round(eff_price, 2),
                    "sizes": liquid_sizes,
                    "url": offer.url,
                    "image_url": offer.image_url,
                }
            )

        return showcase
