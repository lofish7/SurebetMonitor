"""Càlcul matemàtic de surebets (2-way / 3-way), comissions d'exchange i topes promocionals."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class BetLeg:
    bookmaker: str
    selection: str
    outcome_label: str
    odd: float
    exact_stake: float
    rounded_stake: float
    expected_payout: float
    url: Optional[str] = None
    max_stake: Optional[float] = None
    commission_rate: float = 0.0
    is_boosted: bool = False
    boost_label: Optional[str] = None
    settlement_rule: Optional[str] = None
    event_id: Optional[str] = None
    market_id: Optional[str] = None
    captured_at: Optional[str] = None
    selection_id: Optional[str] = None
    original_selection: Optional[str] = None
    selection_line: Optional[str] = None
    source_updated_at: Optional[str] = None


@dataclass
class SurebetOpportunity:
    id: str
    sport: str
    event_title: str
    market_key: str
    phase: str
    start_time_utc: Optional[str]
    inverse_sum: float
    roi_percent: float
    total_stake: float
    profit_exact: float
    profit_rounded_min: float
    profit_rounded_max: float
    legs: List[BetLeg]
    warnings: List[str] = field(default_factory=list)
    competition: Optional[str] = None
    market_period: Optional[str] = None
    market_line: Optional[str] = None


def _effective_odd(odd: float, commission_rate: float) -> float:
    """Quota neta efectiva descomptant comissió sobre guanys nets (ex: Betfair Exchange 2%)."""
    if commission_rate <= 0.0:
        return odd
    return 1.0 + (odd - 1.0) * (1.0 - commission_rate)


def calculate_surebet(
    *,
    event_title: str,
    sport: str,
    market_key: str,
    phase: str,
    start_time_utc: Optional[str],
    best_odds: List[Dict[str, Any]],
    total_stake: float = 100.0,
    round_step: float = 5.0,
) -> Optional[SurebetOpportunity]:
    """Calcula stakes òptims, ROI net (amb comissions) i topes max_stake."""
    if not best_odds or len(best_odds) < 2:
        return None

    eff_odds: List[float] = []
    for leg in best_odds:
        o = float(leg["odd"])
        c = float(leg.get("commission_rate") or 0.0)
        eff = _effective_odd(o, c)
        if eff <= 1.0:
            return None
        eff_odds.append(eff)

    inverse_sum = sum(1.0 / eo for eo in eff_odds)
    roi_percent = ((1.0 / inverse_sum) - 1.0) * 100.0

    # Respectar topes promocionals max_stake reescalant el stake total
    raw_stakes = [(total_stake * (1.0 / eo)) / inverse_sum for eo in eff_odds]
    effective_total = float(total_stake)
    capped = [
        i for i, leg in enumerate(best_odds)
        if leg.get("max_stake") is not None and float(leg["max_stake"]) > 0 and raw_stakes[i] > float(leg["max_stake"])
    ]
    if capped:
        scale = min(float(best_odds[i]["max_stake"]) / raw_stakes[i] for i in capped)
        effective_total = round(max(0.01, float(total_stake) * scale), 2)

    exact_stakes = [(effective_total * (1.0 / eo)) / inverse_sum for eo in eff_odds]
    exact_payouts = [exact_stakes[i] * eff_odds[i] for i in range(len(best_odds))]
    profit_exact = exact_payouts[0] - effective_total

    rounded_stakes: List[float] = []
    has_cap: List[bool] = []
    for i, s in enumerate(exact_stakes):
        cap = best_odds[i].get("max_stake")
        is_capped = cap is not None and float(cap) > 0
        has_cap.append(is_capped)
        if round_step >= 1.0:
            val = round(s / round_step) * round_step
            r_val = max(1.0 if is_capped else float(round_step), float(val))
            if is_capped and r_val > float(cap):
                r_val = float(cap)
            rounded_stakes.append(round(r_val, 2))
        else:
            r_val = round(s, 2)
            if is_capped and r_val > float(cap):
                r_val = float(cap)
            rounded_stakes.append(round(r_val, 2))

    rounded_total = sum(rounded_stakes)
    rounded_payouts = [rounded_stakes[i] * eff_odds[i] for i in range(len(best_odds))]
    profits_rounded = [round(p - rounded_total, 2) for p in rounded_payouts]

    warnings: List[str] = []
    if roi_percent > 18.0:
        warnings.append("ROI > 18%: possible error palpable de la casa; verificar abans d'operar.")
    if sport == "tennis":
        warnings.append("Tennis: verificar regla de retirada per lesió entre cases (1 set vs partit complet).")
    variants_used = {leg.get("settlement_rule") for leg in best_odds if leg.get("settlement_rule")}
    if len(variants_used) > 1 or variants_used:
        warnings.append(f"Regles especials presents: {', '.join(sorted(str(v) for v in variants_used))}.")
    for leg in best_odds:
        if leg.get("is_boosted"):
            cap = leg.get("max_stake")
            if cap is not None and float(cap) > 0:
                warnings.append(f"Promoció {leg['bookmaker']}: tope màx. {float(cap):.0f}€.")
            else:
                warnings.append(f"Promoció {leg['bookmaker']}: verificar tope màxim a la casa.")

    legs = [
        BetLeg(
            bookmaker=leg["bookmaker"],
            selection=leg["selection"],
            outcome_label=leg["outcome_label"],
            odd=round(float(leg["odd"]), 4),
            exact_stake=round(exact_stakes[i], 2),
            rounded_stake=round(rounded_stakes[i], 2),
            expected_payout=round(exact_payouts[i], 2),
            url=leg.get("url"),
            max_stake=leg.get("max_stake"),
            commission_rate=float(leg.get("commission_rate") or 0.0),
            is_boosted=bool(leg.get("is_boosted", False)),
            boost_label=leg.get("boost_label"),
            settlement_rule=leg.get("settlement_rule"),
            event_id=leg.get("event_id"),
            market_id=leg.get("market_id"),
            captured_at=leg.get("captured_at"),
            selection_id=leg.get("selection_id"),
            original_selection=leg.get("original_selection"),
            selection_line=leg.get("selection_line"),
            source_updated_at=leg.get("source_updated_at"),
        )
        for i, leg in enumerate(best_odds)
    ]
    opp_id = hashlib.sha1(f"{sport}|{event_title}|{market_key}|{phase}|{start_time_utc}".encode()).hexdigest()[:16]
    return SurebetOpportunity(
        id=opp_id,
        sport=sport,
        event_title=event_title,
        market_key=market_key,
        phase=phase,
        start_time_utc=start_time_utc,
        inverse_sum=round(inverse_sum, 4),
        roi_percent=round(roi_percent, 2),
        total_stake=effective_total,
        profit_exact=round(profit_exact, 2),
        profit_rounded_min=min(profits_rounded),
        profit_rounded_max=max(profits_rounded),
        legs=legs,
        warnings=warnings,
    )
