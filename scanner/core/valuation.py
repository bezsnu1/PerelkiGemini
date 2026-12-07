"""Lokalny kalkulator wyceny na polski Vinted (Etap A + fallback przy niedostępnym AI)."""

from __future__ import annotations

import re

from scanner.config import ValuationConfig
from scanner.models import AIEvaluation, CandidateDeal, DealType, LocalValuation


def _keyword_matches(keyword: str, text: str) -> bool:
    pattern = rf"(?<![A-Za-z0-9]){re.escape(keyword.strip())}(?![A-Za-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


class LocalValuator:
    """Szacuje widełki odsprzedaży na polskim Vinted na podstawie config/valuation.yaml."""

    def __init__(self, config: ValuationConfig) -> None:
        self._config = config

    def estimate(
        self,
        *,
        brand: str,
        title: str,
        category: str,
        reference_price_pln: float | None = None,
        description: str | None = None,
    ) -> LocalValuation:
        """Zwraca lokalne widełki Vinted PLN i tempo sprzedaży."""
        brand_lower = brand.strip().lower()
        title_clean = title.strip()
        match_text = f"{title_clean} {(description or '').strip()}".strip()

        # 1. Priorytet: konkretna reguła modelu/linii (dopasowanie na granicach słów, np. Jordan 4 != Jordan 40)
        for rule in self._config.model_rules:
            if rule.brand.strip().lower() != brand_lower:
                continue
            if rule.categories and category not in rule.categories:
                continue
            if any(_keyword_matches(kw, match_text) for kw in rule.keywords):
                return LocalValuation(
                    estimated_vinted_min_pln=rule.min_pln,
                    estimated_vinted_max_pln=rule.max_pln,
                    sell_speed=self._normalize_speed(rule.sell_speed),
                    confidence=68,
                    reason_pl=rule.note
                    or f"Rozpoznany popularny model {brand} z dobrym popytem na Vinted PL.",
                    matched_rule=f"model:{rule.brand}:{rule.keywords[0]}",
                )

        # 2. Baza marka + kategoria
        brand_map = None
        for cfg_brand, categories in self._config.brand_category_baselines.items():
            if cfg_brand.strip().lower() == brand_lower:
                brand_map = categories
                break

        if brand_map and category in brand_map:
            rng = brand_map[category]
            min_pln, max_pln = rng.min_pln, rng.max_pln
            if reference_price_pln and reference_price_pln > max_pln * 1.35:
                # Umiarkowane doskalowanie dla droższych linii premium tej samej marki
                boost_min = round(min(reference_price_pln * 0.50, max_pln * 1.25), 0)
                boost_max = round(min(reference_price_pln * 0.68, max_pln * 1.45), 0)
                min_pln = max(min_pln, boost_min)
                max_pln = max(max_pln, boost_max)
            return LocalValuation(
                estimated_vinted_min_pln=min_pln,
                estimated_vinted_max_pln=max_pln,
                sell_speed=self._normalize_speed(rng.sell_speed),
                confidence=55,
                reason_pl=f"Szacunek lokalny dla marki {brand} ({category}) w chodliwym rozmiarze na Vinted PL.",
                matched_rule=f"brand_category:{brand}:{category}",
            )

        # 3. Domyślny fallback kategorii
        default_rng = self._config.default_category_baselines.get(
            category
        ) or self._config.default_category_baselines.get("other")
        if default_rng:
            return LocalValuation(
                estimated_vinted_min_pln=default_rng.min_pln,
                estimated_vinted_max_pln=default_rng.max_pln,
                sell_speed=self._normalize_speed(default_rng.sell_speed),
                confidence=42,
                reason_pl=f"Bazowa wycena lokalna kategorii {category} — sprawdź realne ogłoszenia na Vinted.",
                matched_rule=f"category:{category}",
            )

        return LocalValuation(
            estimated_vinted_min_pln=150.0,
            estimated_vinted_max_pln=230.0,
            sell_speed="slow",
            confidence=35,
            reason_pl="Brak dedykowanej reguły wyceny — zweryfikuj ceny ręcznie na Vinted.",
            matched_rule="fallback",
        )

    def to_ai_evaluation(
        self,
        candidate: CandidateDeal,
        *,
        min_resale_multiplier: float = 1.5,
        min_profit_pln: float = 50.0,
    ) -> AIEvaluation:
        """Buduje ocenę AIEvaluation z lokalnego kalkulatora jako awaryjny fallback."""
        lv = candidate.local_valuation
        mid = (lv.estimated_vinted_min_pln + lv.estimated_vinted_max_pln) / 2.0
        profit = mid - candidate.total_cost_pln
        mult = mid / candidate.total_cost_pln if candidate.total_cost_pln > 0 else 0.0

        if candidate.deal_type == DealType.PRICE_ERROR:
            verdict = "BUY"
        elif (mult >= 2.0 and profit >= max(min_profit_pln, 80.0)) or (
            mult >= 1.85 and profit >= max(min_profit_pln, 100.0)
        ):
            verdict = "BUY"
        elif mult >= min_resale_multiplier and profit >= min_profit_pln:
            verdict = "MAYBE"
        elif candidate.deal_type == DealType.MEGA_DEAL and mult >= 1.35:
            verdict = "MAYBE"
        else:
            verdict = "SKIP"

        return AIEvaluation(
            verdict=verdict,
            estimated_vinted_min_pln=lv.estimated_vinted_min_pln,
            estimated_vinted_max_pln=lv.estimated_vinted_max_pln,
            sell_speed=lv.sell_speed,
            confidence=lv.confidence,
            reason_pl=f"{lv.reason_pl} (wycena lokalna, mnożnik ~{mult:.2f}x).",
            provider="local_fallback",
            cached=False,
        )

    @staticmethod
    def _normalize_speed(raw: str) -> str:
        val = (raw or "medium").strip().lower()
        return val if val in {"fast", "medium", "slow"} else "medium"
