"""Motor de matching creuat sobre OddsRecord amb prevenció estricta de falses surebets.

Evita falses surebets causades per:
- Quotes caducades / memòria cau antiga (`max_odds_age_seconds`) o decalatge entre cases (`max_skew_seconds`).
- Quotes suspeses, eliminades o desconegudes (només `OddsStatus.ACTIVE`).
- Equips masculins vs femenins, juvenils/reserves (`B`/`II`/`U19`) vs absoluts, eSports vs reals.
- Jugadors diferents amb cognoms iguals (germans NBA via `players_similar`).
- Períodes diferents (`ft` vs `1h` vs `2h` vs `set_1`), variants diferents (`goals` vs `corners` vs `cards` vs `shots`) o línies diferents.
- Normes de liquidació incompatibles (`settlement_rule` diferent, ex: `1up`/`2up` vs `no_2up`, o pròrroga inclosa vs exclosa).
- Finestres temporals abusives: 30 minuts per defecte en futbol/bàsquet i 2h màxim en tennis/padel.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from core import normalizer as N
from core.schemas import OddsRecord, OddsStatus, Phase, utcnow
from engine.calculator import SurebetOpportunity, calculate_surebet

_DEFAULT_TIME_TOLERANCE_SECONDS: Dict[str, float] = {
    "soccer": 1800.0,             # 30 minuts
    "basketball": 1800.0,         # 30 minuts
    "ice_hockey": 1800.0,
    "handball": 1800.0,
    "volleyball": 1800.0,
    "american_football": 1800.0,
    "tennis": 7200.0,             # 2 hores per retards de pista
    "padel": 7200.0,
    "table_tennis": 3600.0,
}

_EXPECTED_SELECTIONS: Dict[str, Tuple[str, ...]] = {
    N.MARKET_1X2: (N.SEL_HOME, N.SEL_DRAW, N.SEL_AWAY),
    N.MARKET_MONEYLINE: (N.SEL_HOME, N.SEL_AWAY),
    N.MARKET_OVER_UNDER: (N.SEL_OVER, N.SEL_UNDER),
    N.MARKET_BTTS: (N.SEL_YES, N.SEL_NO),
    N.MARKET_HANDICAP: (N.SEL_HOME, N.SEL_AWAY),
    N.MARKET_ODD_EVEN: ("ODD", "EVEN"),
}


_SPORT_ALIASES: Dict[str, str] = {
    "football": "soccer",
    "futbol": "soccer",
    "ice_hockey": "ice_hockey",
    "hockey": "ice_hockey",
    "american_football": "american_football",
    "table_tennis": "table_tennis",
}


def _canonical_sport(sport: str) -> str:
    s = str(sport or "unknown").strip().lower().replace("-", "_").replace(" ", "_")
    return _SPORT_ALIASES.get(s, s)


def _operator_key(bookmaker: str) -> str:
    b = bookmaker.lower().strip()
    if "betfair" in b:
        return "betfair"
    return b


def _team_tokens(clean_name: str) -> List[str]:
    return [t for t in clean_name.split() if len(t) >= 3]


def _clusters_for_bucket(
    buckets: List[Dict[str, Any]],
    sport: str,
    similarity_threshold: float,
    max_diff_sec: float,
    max_skew_seconds: float,
    allow_inversion: bool,
    allow_boosted_cross: bool,
) -> List[List[Dict[str, Any]]]:
    """Agrupa esdeveniments equivalents amb índex invertit per tokens per evitar O(N^2)."""
    clusters: List[List[Dict[str, Any]]] = []
    token_index: Dict[str, List[int]] = defaultdict(list)
    short_clusters: List[int] = []

    for b in buckets:
        t1 = _team_tokens(b["c1"])
        t2 = _team_tokens(b["c2"])
        cand_ids: Set[int] = set(short_clusters)
        for tok in t1:
            cand_ids.update(token_index.get(tok, ()))
        for tok in t2:
            cand_ids.update(token_index.get(tok, ()))

        placed_idx: Optional[int] = None
        inverted_flag = False
        for cid in sorted(cand_ids):
            rep = clusters[cid][0]
            if abs(b["ts"] - rep["ts"]) > max_diff_sec:
                continue
            if abs(b["captured_ts"] - rep["captured_ts"]) > max_skew_seconds:
                continue
            if b["flags"] != rep["flags"]:
                continue
            if b["player"] or rep["player"]:
                if not (b["player"] and rep["player"] and N.players_similar(b["player"], rep["player"])):
                    continue
            if not _are_rules_compatible(b["settlement_rule"], rep["settlement_rule"], allow_boosted_cross=allow_boosted_cross):
                continue
            direct = N.teams_similar(b["c1"], rep["c1"], sport, similarity_threshold) and N.teams_similar(
                b["c2"], rep["c2"], sport, similarity_threshold
            )
            inv = allow_inversion and N.teams_similar(b["c1"], rep["c2"], sport, similarity_threshold) and N.teams_similar(
                b["c2"], rep["c1"], sport, similarity_threshold
            )
            if direct or inv:
                placed_idx = cid
                inverted_flag = inv and not direct
                break

        if placed_idx is not None:
            clusters[placed_idx].append({**b, "_inverted": inverted_flag})
        else:
            cid = len(clusters)
            clusters.append([{**b, "_inverted": False}])
            if not t1 or not t2:
                short_clusters.append(cid)
            else:
                for tok in set(t1 + t2):
                    token_index[tok].append(cid)
    return clusters


def _parse_player_selection(rec: OddsRecord) -> Tuple[Optional[str], str]:
    if rec.market_type == N.MARKET_PLAYER_PROP and "|" in rec.selection:
        p, s = rec.selection.split("|", 1)
        return p.strip(), s.strip()
    return None, rec.selection


def _flip_selection(sel: str) -> str:
    if sel == N.SEL_HOME:
        return N.SEL_AWAY
    if sel == N.SEL_AWAY:
        return N.SEL_HOME
    if sel == "HOME_OR_DRAW":
        return "DRAW_OR_AWAY"
    if sel == "DRAW_OR_AWAY":
        return "HOME_OR_DRAW"
    return sel


def _format_signed_handicap(raw_line: Optional[str], sel: str) -> Optional[str]:
    if raw_line is None or sel not in (N.SEL_HOME, N.SEL_AWAY):
        return None
    try:
        val = float(raw_line)
    except (TypeError, ValueError):
        return None
    leg_val = val if sel == N.SEL_HOME else -val
    if abs(leg_val) < 1e-9:
        return "0.0"
    return f"{leg_val:+.2f}".rstrip("0").rstrip(".")


def _are_rules_compatible(r1: Optional[str], r2: Optional[str], *, allow_boosted_cross: bool) -> bool:
    if r1 == r2:
        return True
    # Mai barregem variants amb pagament anticipat incompatible (ex. betway_win-draw-win-1up)
    # amb un mercat estàndard sense que siguin boosts explícits d'1 sol resultat o 0% marge.
    promos_safe = {"winamax_supercuota", "betway_super_cuota", "jokerbet_boost", "bet365_no_2up", "bet365_2up"}
    if allow_boosted_cross and (r1 in promos_safe or r1 is None) and (r2 in promos_safe or r2 is None):
        return True
    return False


_DOUBLE_CHANCE_CROSS_PAIRS: Tuple[Tuple[str, str, str, str], ...] = (
    ("DOUBLE_CHANCE_1X_VS_2", "HOME_OR_DRAW", N.SEL_AWAY, "1X"),
    ("DOUBLE_CHANCE_X2_VS_1", "DRAW_OR_AWAY", N.SEL_HOME, "X2"),
    ("DOUBLE_CHANCE_12_VS_X", "HOME_OR_AWAY", N.SEL_DRAW, "12"),
)


def _find_double_chance_cross_opportunities(
    dc_phase_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]],
    *,
    similarity_threshold: float,
    max_skew_seconds: float,
    max_live_skew_seconds: float,
    allow_boosted_cross: bool,
    total_stake: float,
    round_step: float,
    min_roi: float,
    seen_opps: set,
) -> List[SurebetOpportunity]:
    """Emparella Doble Oportunitat (1X/X2/12) contra la cama oposada de 1X2 (2/1/X)."""
    out: List[SurebetOpportunity] = []
    max_diff_sec = _DEFAULT_TIME_TOLERANCE_SECONDS.get("soccer", 1800.0)

    for (phase, period), buckets in dc_phase_buckets.items():
        has_dc = any(b["market_type"] == N.MARKET_DOUBLE_CHANCE for b in buckets)
        has_1x2 = any(b["market_type"] == N.MARKET_1X2 for b in buckets)
        if not (has_dc and has_1x2):
            continue
        buckets.sort(key=lambda x: x["ts"])
        eff_skew = max_live_skew_seconds if phase == Phase.LIVE.value else max_skew_seconds
        clusters = _clusters_for_bucket(
            buckets,
            "soccer",
            similarity_threshold,
            max_diff_sec,
            eff_skew,
            True,
            allow_boosted_cross,
        )
        for cl in clusters:
            if len({m["op_key"] for m in cl}) < 2:
                continue
            rep = next((m for m in cl if not m["is_single_boost"]), cl[0])
            for prefix, dc_sel, opp_sel, dc_tag in _DOUBLE_CHANCE_CROSS_PAIRS:
                best_dc_by_op: Dict[str, Tuple[float, Dict[str, Any]]] = {}
                best_opp_by_op: Dict[str, Tuple[float, Dict[str, Any]]] = {}
                for m in cl:
                    aligned_odds = (
                        {_flip_selection(k): v for k, v in m["odds"].items()}
                        if m["_inverted"]
                        else m["odds"]
                    )
                    opk = m["op_key"]
                    if m["market_type"] == N.MARKET_DOUBLE_CHANCE and dc_sel in aligned_odds:
                        val = aligned_odds[dc_sel]
                        cur = best_dc_by_op.get(opk)
                        if cur is None or val > cur[0] or (
                            val == cur[0] and cur[1]["max_stake"] is not None and m["max_stake"] is None
                        ):
                            best_dc_by_op[opk] = (val, m)
                    elif m["market_type"] == N.MARKET_1X2 and opp_sel in aligned_odds:
                        val = aligned_odds[opp_sel]
                        cur = best_opp_by_op.get(opk)
                        if cur is None or val > cur[0] or (
                            val == cur[0] and cur[1]["max_stake"] is not None and m["max_stake"] is None
                        ):
                            best_opp_by_op[opk] = (val, m)

                best_pair: Optional[Tuple[Tuple[float, Dict[str, Any]], Tuple[float, Dict[str, Any]]]] = None
                best_prod = -1.0
                for op_dc, dc_item in best_dc_by_op.items():
                    for op_opp, opp_item in best_opp_by_op.items():
                        if op_dc == op_opp:
                            continue
                        if not _are_rules_compatible(
                            dc_item[1]["settlement_rule"],
                            opp_item[1]["settlement_rule"],
                            allow_boosted_cross=allow_boosted_cross,
                        ):
                            continue
                        prod = dc_item[0] * opp_item[0]
                        if prod > best_prod:
                            best_prod = prod
                            best_pair = (dc_item, opp_item)

                if not best_pair:
                    continue
                (odd_dc, src_dc), (odd_opp, src_opp) = best_pair

                dc_labels = {
                    "HOME_OR_DRAW": f"1X ({rep['team1']} o Empate)",
                    "DRAW_OR_AWAY": f"X2 (Empate o {rep['team2']})",
                    "HOME_OR_AWAY": f"12 ({rep['team1']} o {rep['team2']})",
                }
                opp_labels = {
                    N.SEL_HOME: f"1 ({rep['team1']})",
                    N.SEL_AWAY: f"2 ({rep['team2']})",
                    N.SEL_DRAW: "X (Empate)",
                }
                legs = []
                cap_ts = []
                for sel_key, lbl, oval, src in (
                    (dc_sel, dc_labels[dc_sel], odd_dc, src_dc),
                    (opp_sel, opp_labels[opp_sel], odd_opp, src_opp),
                ):
                    orig_sel = _flip_selection(sel_key) if src["_inverted"] else sel_key
                    if src.get("captured_ts") is not None:
                        cap_ts.append(src["captured_ts"])
                    legs.append(
                        {
                            "bookmaker": src["bookmaker"],
                            "selection": sel_key,
                            "outcome_label": lbl,
                            "odd": oval,
                            "url": src["url"],
                            "max_stake": src["max_stake"],
                            "commission_rate": src["commission_rate"],
                            "is_boosted": src["is_boosted"],
                            "boost_label": src["boost_label"],
                            "settlement_rule": src["settlement_rule"],
                            "event_id": src.get("event_id"),
                            "market_id": (src.get("market_ids") or {}).get(orig_sel),
                            "captured_at": (src.get("captured_iso_by_sel") or {}).get(orig_sel),
                        }
                    )

                title = f"{rep['team1']} vs {rep['team2']}"
                eff_key = f"{prefix}|{period}" if period else prefix
                opp = calculate_surebet(
                    event_title=title,
                    sport="soccer",
                    market_key=eff_key,
                    phase=phase,
                    start_time_utc=rep["start_iso"],
                    best_odds=legs,
                    total_stake=total_stake,
                    round_step=round_step,
                    market_period=period or "ft",
                    market_line=None,
                )
                if opp and opp.roi_percent >= min_roi:
                    if phase == Phase.LIVE.value and len(cap_ts) >= 2:
                        skew_s = max(cap_ts) - min(cap_ts)
                        if skew_s > 8.0:
                            opp.warnings.append(
                                f"Directe: diferència de captura de {skew_s:.0f}s entre cases; verificar quotes en viu abans d'operar."
                            )
                    dedup = (opp.sport, opp.event_title, opp.market_key, opp.phase)
                    if dedup not in seen_opps:
                        seen_opps.add(dedup)
                        out.append(opp)
    return out


def find_arbitrage_opportunities(
    records: List[OddsRecord],
    *,
    total_stake: float = 100.0,
    round_step: float = 5.0,
    min_roi: float = 0.0,
    similarity_threshold: float = 75.0,
    max_odds_age_seconds: float = 480.0,
    max_live_age_seconds: float = 15.0,
    max_skew_seconds: float = 300.0,
    max_live_skew_seconds: float = 8.0,
    allow_boosted_cross: bool = True,
    now_utc: Optional[datetime] = None,
) -> List[SurebetOpportunity]:
    """Cerca oportunitats d'arbitratge reals sobre un conjunt homogeni d'OddsRecord."""
    now = now_utc or utcnow()

    # 1. Filtre estricte d'estat, frescor i agrupació en mercats complets per (bookmaker, event, mercat)
    grouped_events: Dict[Tuple[str, str, str, str, str, Optional[str], Optional[str]], Dict[str, Any]] = {}

    for r in records:
        if r.odds_status is not OddsStatus.ACTIVE or r.decimal_odds is None or r.decimal_odds <= 1.01:
            continue
        if r.market_type not in _EXPECTED_SELECTIONS and r.market_type not in (
            N.MARKET_PLAYER_PROP,
            N.MARKET_DOUBLE_CHANCE,
        ):
            continue
        if r.start_time_utc is None or not r.participants or len(r.participants) < 2:
            continue

        # Control estricte de frescor (mai quotes velles de memòria cau)
        age_cap = (now - r.captured_at).total_seconds()
        eff_max_age = max_live_age_seconds if r.phase is Phase.LIVE else max_odds_age_seconds
        if age_cap < -300.0 or age_cap > eff_max_age:
            continue
        if r.source_updated_at is not None:
            age_src = (now - r.source_updated_at).total_seconds()
            if age_src < -300.0:
                continue

        player_name, clean_sel = _parse_player_selection(r)
        canon_sport = _canonical_sport(r.sport)
        group_id = (
            r.bookmaker,
            str(r.event_id or ""),
            canon_sport,
            r.phase.value,
            r.market_key,
            r.settlement_rule,
            r.is_boosted,
            player_name,
        )
        ev_bucket = grouped_events.get(group_id)
        if ev_bucket is None:
            c1 = N.clean_team_name(r.participants[0])
            c2 = N.clean_team_name(r.participants[1])
            if not c1 or not c2:
                continue
            ev_bucket = {
                "bookmaker": r.bookmaker,
                "op_key": _operator_key(r.bookmaker),
                "event_id": str(r.event_id or ""),
                "sport": canon_sport,
                "phase": r.phase.value,
                "market_type": r.market_type,
                "market_key": r.market_key,
                "settlement_rule": r.settlement_rule,
                "period": r.market_period or "ft",
                "line": r.market_line,
                "player": player_name,
                "team1": r.participants[0],
                "team2": r.participants[1],
                "c1": c1,
                "c2": c2,
                "flags": N.extract_category_flags(f"{r.participants[0]} || {r.participants[1]}", r.competition),
                "ts": r.start_time_utc.timestamp(),
                "start_iso": r.start_time_utc.isoformat(),
                "captured_ts": r.captured_at.timestamp(),
                "url": r.event_url,
                "commission_rate": float(r.commission_rate or 0.0),
                "is_boosted": r.is_boosted,
                "max_stake": r.max_stake,
                "boost_label": r.boost_label,
                "odds": {},
                "market_ids": {},
                "captured_iso_by_sel": {},
            }
            grouped_events[group_id] = ev_bucket

        # Guardem la millor quota activa per selecció dins del mateix mercat/esdeveniment
        prev = ev_bucket["odds"].get(clean_sel)
        if prev is None or r.decimal_odds > prev:
            ev_bucket["odds"][clean_sel] = r.decimal_odds
            ev_bucket["market_ids"][clean_sel] = str(r.market_id or "")
            ev_bucket["captured_iso_by_sel"][clean_sel] = r.captured_at.isoformat()
            if r.max_stake is not None:
                ev_bucket["max_stake"] = r.max_stake
            if r.boost_label is not None:
                ev_bucket["boost_label"] = r.boost_label

    # 2. Només conservem mercats complets (o single-leg promocionals / milestones Player Prop OVER)
    by_market_bucket: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    dc_phase_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for b in grouped_events.values():
        if b["market_type"] == N.MARKET_PLAYER_PROP:
            expected: Tuple[str, ...] = (N.SEL_OVER, N.SEL_UNDER)
        elif b["market_type"] == N.MARKET_DOUBLE_CHANCE:
            expected = ("HOME_OR_DRAW", "HOME_OR_AWAY", "DRAW_OR_AWAY")
        else:
            expected = _EXPECTED_SELECTIONS[b["market_type"]]

        has_all = set(expected).issubset(b["odds"].keys())
        is_single_boost = b["is_boosted"] and len(b["odds"]) == 1
        is_milestone_over = (
            b["market_type"] == N.MARKET_PLAYER_PROP
            and N.SEL_OVER in b["odds"]
            and len(b["odds"]) == 1
        )
        if not has_all and not is_single_boost and not is_milestone_over:
            continue
        b["expected"] = expected
        b["is_single_boost"] = is_single_boost

        if b["sport"] == "soccer" and b["period"] in ("ft", "1h", "2h") and b["market_type"] in (
            N.MARKET_1X2,
            N.MARKET_DOUBLE_CHANCE,
        ):
            dc_phase_buckets[(b["phase"], b["period"])].append(b)
        if b["market_type"] == N.MARKET_DOUBLE_CHANCE:
            continue
        by_market_bucket[(b["sport"], b["phase"], b["market_key"])].append(b)

    opportunities: List[SurebetOpportunity] = []
    seen_opps: set = set()

    for (sport, phase, market_key), buckets in by_market_bucket.items():
        buckets.sort(key=lambda x: x["ts"])
        max_diff_sec = _DEFAULT_TIME_TOLERANCE_SECONDS.get(sport, 1800.0)
        allow_inversion = not (
            market_key.startswith(N.MARKET_HANDICAP) or "_home" in market_key or "_away" in market_key
        )

        eff_skew = max_live_skew_seconds if phase == Phase.LIVE.value else max_skew_seconds

        # Clústers d'esdeveniments equivalents entre cases diferents (índex invertit per tokens)
        clusters = _clusters_for_bucket(
            buckets,
            sport,
            similarity_threshold,
            max_diff_sec,
            eff_skew,
            allow_inversion,
            allow_boosted_cross,
        )

        for cl in clusters:
            if len({m["op_key"] for m in cl}) < 2:
                continue
            rep = next((m for m in cl if not m["is_single_boost"]), cl[0])
            expected = rep["expected"]

            best_for_sel: Dict[str, Tuple[float, Dict[str, Any]]] = {}
            for m in cl:
                aligned_odds = (
                    {_flip_selection(k): v for k, v in m["odds"].items()}
                    if m["_inverted"]
                    else m["odds"]
                )
                for sel in expected:
                    if sel not in aligned_odds:
                        continue
                    val = aligned_odds[sel]
                    cur = best_for_sel.get(sel)
                    if cur is None or val > cur[0] or (
                        val == cur[0] and cur[1]["max_stake"] is not None and m["max_stake"] is None
                    ):
                        best_for_sel[sel] = (val, m)

            if not set(expected).issubset(best_for_sel.keys()):
                continue
            if len({best_for_sel[s][1]["op_key"] for s in expected}) < 2:
                continue

            legs = []
            cap_ts = []
            for sel in expected:
                odd_val, src = best_for_sel[sel]
                orig_sel = _flip_selection(sel) if src["_inverted"] else sel
                label = (
                    f"{sel} ({src['player']})" if src["player"]
                    else (f"1 ({rep['team1']})" if sel == N.SEL_HOME else (f"2 ({rep['team2']})" if sel == N.SEL_AWAY else sel))
                )
                if rep["market_type"] == N.MARKET_HANDICAP:
                    h_signed = _format_signed_handicap(rep["line"], sel)
                    if h_signed is not None:
                        label = f"{label} {h_signed}"
                if src.get("captured_ts") is not None:
                    cap_ts.append(src["captured_ts"])
                legs.append(
                    {
                        "bookmaker": src["bookmaker"],
                        "selection": sel,
                        "outcome_label": label,
                        "odd": odd_val,
                        "url": src["url"],
                        "max_stake": src["max_stake"],
                        "commission_rate": src["commission_rate"],
                        "is_boosted": src["is_boosted"],
                        "boost_label": src["boost_label"],
                        "settlement_rule": src["settlement_rule"],
                        "event_id": src.get("event_id"),
                        "market_id": (src.get("market_ids") or {}).get(orig_sel),
                        "captured_at": (src.get("captured_iso_by_sel") or {}).get(orig_sel),
                    }
                )

            title = f"{rep['team1']} vs {rep['team2']}"
            eff_key = f"{market_key}|{rep['player']}" if rep["player"] else market_key
            opp = calculate_surebet(
                event_title=title,
                sport=sport,
                market_key=eff_key,
                phase=phase,
                start_time_utc=rep["start_iso"],
                best_odds=legs,
                total_stake=total_stake,
                round_step=round_step,
                market_period=rep["period"],
                market_line=rep["line"],
            )
            if opp and opp.roi_percent >= min_roi:
                if phase == Phase.LIVE.value and len(cap_ts) >= 2:
                    skew_s = max(cap_ts) - min(cap_ts)
                    if skew_s > 8.0:
                        opp.warnings.append(
                            f"Directe: diferència de captura de {skew_s:.0f}s entre cases; verificar quotes en viu abans d'operar."
                        )
                dedup = (opp.sport, opp.event_title, opp.market_key, opp.phase)
                if dedup not in seen_opps:
                    seen_opps.add(dedup)
                    opportunities.append(opp)

    if dc_phase_buckets:
        opportunities.extend(
            _find_double_chance_cross_opportunities(
                dc_phase_buckets,
                similarity_threshold=similarity_threshold,
                max_skew_seconds=max_skew_seconds,
                max_live_skew_seconds=max_live_skew_seconds,
                allow_boosted_cross=allow_boosted_cross,
                total_stake=total_stake,
                round_step=round_step,
                min_roi=min_roi,
                seen_opps=seen_opps,
            )
        )

    opportunities.sort(key=lambda o: o.roi_percent, reverse=True)
    return opportunities
