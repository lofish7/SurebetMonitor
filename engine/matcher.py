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
from datetime import datetime
from decimal import Decimal
from math import isfinite
import re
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
    "esports": 300.0,             # 5 minuts: partits curts i seqüencials
    "efootball": 300.0,
    "ebasketball": 300.0,
    "tennis": 7200.0,             # 2 hores per retards de pista
    "padel": 7200.0,
    "table_tennis": 3600.0,
}

_COMPLEMENTARY_MARKETS = {
    "DOUBLE_CHANCE_1X_VS_2": ("HOME_OR_DRAW", N.SEL_AWAY),
    "DOUBLE_CHANCE_X2_VS_1": ("DRAW_OR_AWAY", N.SEL_HOME),
    "DOUBLE_CHANCE_12_VS_X": ("HOME_OR_AWAY", N.SEL_DRAW),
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
    base = N.strip_category_tags(clean_name)
    country = N.canonical_country(base)
    if country:
        base = country
    base = re.sub(r"\([^)]*\)", " ", base)
    return [t for t in base.split() if len(t) >= 3]


def _clusters_for_bucket(
    buckets: List[Dict[str, Any]],
    sport: str,
    similarity_threshold: float,
    max_diff_sec: float,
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
            eff_max_diff = min(max_diff_sec, 300.0) if b["flags"][2] else max_diff_sec
            if abs(b["ts"] - rep["ts"]) > eff_max_diff:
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
            if b["handicap_line"] is not None:
                direct = direct and b["handicap_line"] == rep["handicap_line"]
                inv = inv and b["handicap_line"] == N.canonical_line(rep["handicap_line"], negate=True)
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
        p, s = rec.selection.rsplit("|", 1)
        return p.strip(), s.strip()
    return None, rec.selection


def _flip_selection(sel: str) -> str:
    if sel == N.SEL_HOME:
        return N.SEL_AWAY
    if sel == N.SEL_AWAY:
        return N.SEL_HOME
    return {"HOME_OR_DRAW": "DRAW_OR_AWAY", "DRAW_OR_AWAY": "HOME_OR_DRAW"}.get(sel, sel)


def _are_rules_compatible(r1: Optional[str], r2: Optional[str], *, allow_boosted_cross: bool) -> bool:
    if r1 == r2:
        return True
    # Un avantatge de dos gols pot liquidar un guany abans del final i depèn de
    # l'elegibilitat. Només els canvis de quota sense pagament anticipat són compatibles.
    promos_safe = {"winamax_supercuota", "betway_super_cuota", "jokerbet_boost", "bet365_no_2up"}
    if allow_boosted_cross and (r1 in promos_safe or r1 is None) and (r2 in promos_safe or r2 is None):
        return True
    return False


def _settlement_group(record: OddsRecord, sport: str) -> Optional[str]:
    if sport in ("tennis", "padel"):
        if record.settlement_rule and record.settlement_rule.startswith("tennis_retirement_"):
            return record.settlement_rule
        if (
            sport == "tennis" and record.bookmaker in ("betfair_sportsbook", "jokerbet")
            and record.market_type == N.MARKET_MONEYLINE and record.market_period in ("set_1", "set_2")
            and not record.is_boosted and record.settlement_rule is None
        ):
            # Ambdues cases liquiden el set decidit i anul·len el set pendent per retirada.
            return "tennis_retirement_set_completed"
        return f"{sport}_retirement:{record.bookmaker}:{record.settlement_rule or ''}"
    if (sport == "basketball" and record.market_type == N.MARKET_MONEYLINE
            and record.market_period == "ft" and record.market_variant is None):
        return f"basketball_overtime:{record.bookmaker}"
    return record.settlement_rule


def _best_legs(cluster, expected, max_skew):
    by_selection = defaultdict(list)
    for bucket in cluster:
        for original, record in bucket["quotes"].items():
            selection = _flip_selection(original) if bucket["_inverted"] else original
            if selection in expected:
                by_selection[selection].append((record, bucket))
    if not all(by_selection[sel] for sel in expected):
        return None

    def choose(earliest=None):
        chosen = []
        for selection in expected:
            candidates = by_selection[selection]
            if earliest is not None:
                candidates = [
                    pair for pair in candidates
                    if 0 <= (pair[0].captured_at - earliest).total_seconds() <= max_skew
                ]
                if not candidates:
                    return None
            chosen.append(max(candidates, key=lambda pair: (
                1 + (pair[0].decimal_odds - 1) * (1 - (pair[0].commission_rate or 0)),
                pair[0].max_stake is None,
                pair[0].captured_at,
            )))
        return chosen if len({b["op_key"] for _, b in chosen}) >= 2 else None

    best = choose()
    if best:
        times = [r.captured_at for r, _ in best]
        if (max(times) - min(times)).total_seconds() <= max_skew:
            return best
    # Si la millor combinació té massa desfasament, prova les captures dins de cada finestra.
    starts = {r.captured_at for candidates in by_selection.values() for r, _ in candidates}
    options = (choose(start) for start in sorted(starts, reverse=True))
    return min(
        (legs for legs in options if legs),
        key=lambda legs: sum(1 / (1 + (r.decimal_odds - 1) * (1 - (r.commission_rate or 0))) for r, _ in legs),
        default=None,
    )


def find_arbitrage_opportunities(
    records: List[OddsRecord],
    *,
    total_stake: float = 100.0,
    round_step: float = 5.0,
    min_roi: float = 0.0,
    similarity_threshold: float = 75.0,
    max_odds_age_seconds: float = 480.0,
    max_skew_seconds: float = 300.0,
    max_live_age_seconds: float = 15.0,
    max_live_skew_seconds: float = 8.0,
    allow_boosted_cross: bool = True,
    now_utc: Optional[datetime] = None,
) -> List[SurebetOpportunity]:
    """Cerca oportunitats d'arbitratge reals sobre un conjunt homogeni d'OddsRecord."""
    now = now_utc or utcnow()

    # 1. Filtre estricte d'estat, frescor i agrupació en mercats complets per (bookmaker, event, mercat)
    grouped_events: Dict[tuple, Dict[str, Any]] = {}

    for r in records:
        if (r.odds_status is not OddsStatus.ACTIVE or r.decimal_odds is None
                or not isfinite(r.decimal_odds) or r.decimal_odds <= 1.01):
            continue
        if r.market_type not in _EXPECTED_SELECTIONS and r.market_type not in (N.MARKET_PLAYER_PROP, N.MARKET_DOUBLE_CHANCE):
            continue
        if r.start_time_utc is None or not r.participants or len(r.participants) < 2:
            continue

        # Control estricte de frescor (mai quotes velles de memòria cau)
        age_cap = (now - r.captured_at).total_seconds()
        age_limit = max_live_age_seconds if r.phase == Phase.LIVE else max_odds_age_seconds
        if age_cap < (-1.0 if r.phase == Phase.LIVE else -5.0) or age_cap > age_limit:
            continue
        if r.source_updated_at is not None:
            age_src = (now - r.source_updated_at).total_seconds()
            if age_src < -300.0:
                continue

        if r.phase == Phase.UNKNOWN or not r.market_period:
            continue
        market_key = r.market_key
        line = N.canonical_line(r.market_line)
        if r.market_type in (N.MARKET_HANDICAP, N.MARKET_OVER_UNDER, N.MARKET_PLAYER_PROP):
            # L'arrodoniment a quotes equitatives no modela la liquidació dividida de quarts de punt.
            if line is None or Decimal(line) % Decimal("0.5") != 0:
                continue
            market_key = f"{market_key.rsplit(':', 1)[0]}:{line}"
        if r.market_type == N.MARKET_HANDICAP and not r.market_variant:
            continue
        handicap_line = line if r.market_type == N.MARKET_HANDICAP else None
        player_name, clean_sel = _parse_player_selection(r)
        canon_sport = _canonical_sport(r.sport)
        settlement_group = _settlement_group(r, canon_sport)
        group_id = (
            r.bookmaker, r.event_id, r.market_id, canon_sport, r.phase.value,
            market_key, settlement_group, r.is_boosted, player_name,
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
                "sport": canon_sport,
                "phase": r.phase.value,
                "competition": r.competition,
                "market_type": r.market_type,
                "market_key": market_key,
                "handicap_line": handicap_line,
                "period": r.market_period,
                "settlement_rule": settlement_group,
                "event_id": r.event_id,
                "player": player_name,
                "team1": r.participants[0],
                "team2": r.participants[1],
                "c1": c1,
                "c2": c2,
                "flags": N.extract_category_flags(f"{r.participants[0]} || {r.participants[1]}", r.competition),
                "ts": r.start_time_utc.timestamp(),
                "start_iso": r.start_time_utc.isoformat(),
                "is_boosted": r.is_boosted,
                "quotes": {},
            }
            grouped_events[group_id] = ev_bucket

        if not ev_bucket["competition"] and r.competition:
            ev_bucket["competition"] = r.competition
        prev = ev_bucket["quotes"].get(clean_sel)
        if prev is None or (r.decimal_odds, r.captured_at) > (prev.decimal_odds, prev.captured_at):
            ev_bucket["quotes"][clean_sel] = r

    # 2. Només conservem mercats complets (o single-leg promocionals explícits)
    by_market_bucket: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for b in grouped_events.values():
        # Cada parella cobreix exactament 1, X i 2, dins del mateix període.
        if (b["sport"] == "soccer" and b["market_type"] in (N.MARKET_DOUBLE_CHANCE, N.MARKET_1X2)
                and b["market_key"] in (f"1X2:{b['period']}", f"DOUBLE_CHANCE:{b['period']}")):
            for market, pair in _COMPLEMENTARY_MARKETS.items():
                selection = pair[0] if b["market_type"] == N.MARKET_DOUBLE_CHANCE else pair[1]
                if selection in b["quotes"]:
                    key = f"{market}|{b['period']}"
                    by_market_bucket[(b["sport"], b["phase"], key)].append({
                        **b, "market_key": key, "expected": pair, "is_single_boost": b["is_boosted"],
                        "quotes": {selection: b["quotes"][selection]},
                    })
        if b["market_type"] == N.MARKET_DOUBLE_CHANCE:
            continue
        expected = (
            (N.SEL_OVER, N.SEL_UNDER)
            if b["market_type"] == N.MARKET_PLAYER_PROP
            else _EXPECTED_SELECTIONS[b["market_type"]]
        )
        has_all = set(expected).issubset(b["quotes"].keys())
        is_single_boost = b["is_boosted"] and len(b["quotes"]) == 1
        is_milestone_over = (
            b["market_type"] == N.MARKET_PLAYER_PROP
            and N.SEL_OVER in b["quotes"]
            and len(b["quotes"]) == 1
        )
        if not has_all and not is_single_boost and not is_milestone_over:
            continue
        b["expected"] = expected
        b["is_single_boost"] = is_single_boost or is_milestone_over
        key = b["market_key"]
        if b["handicap_line"] is not None:
            key = f"{key.rsplit(':', 1)[0]}:{b['handicap_line'].lstrip('-')}"
        by_market_bucket[(b["sport"], b["phase"], key)].append(b)

    opportunities: List[SurebetOpportunity] = []
    seen_opps: set = set()

    for (sport, phase, market_key), buckets in by_market_bucket.items():
        buckets.sort(key=lambda x: x["ts"])
        max_diff_sec = _DEFAULT_TIME_TOLERANCE_SECONDS.get(sport, 1800.0)
        allow_inversion = "_home" not in market_key and "_away" not in market_key and not market_key.startswith("DOUBLE_CHANCE_")
        max_skew = max_live_skew_seconds if phase == Phase.LIVE.value else max_skew_seconds

        # Clústers d'esdeveniments equivalents entre cases diferents (índex invertit per tokens)
        clusters = _clusters_for_bucket(
            buckets,
            sport,
            similarity_threshold,
            max_diff_sec,
            allow_inversion,
            allow_boosted_cross,
        )

        for cl in clusters:
            if len({m["op_key"] for m in cl}) < 2:
                continue
            rep = cl[0]
            expected = rep["expected"]

            chosen = _best_legs(cl, expected, max_skew)
            if chosen is None:
                continue

            legs = []
            for sel, (record, src) in zip(expected, chosen):
                orig_sel = _flip_selection(sel) if src["_inverted"] else sel
                label = sel
                if src["player"]:
                    label = f"{sel} ({src['player']})"
                elif sel == N.SEL_HOME:
                    label = f"1 ({rep['team1']})"
                elif sel == N.SEL_AWAY:
                    label = f"2 ({rep['team2']})"
                selection_line = N.canonical_line(record.market_line)
                if record.market_type == N.MARKET_HANDICAP:
                    selection_line = N.canonical_line(selection_line, negate=orig_sel == N.SEL_AWAY)
                    if selection_line is not None:
                        label += f" {float(selection_line):+g}"
                legs.append({
                    "bookmaker": record.bookmaker, "selection": sel, "outcome_label": label,
                    "odd": record.decimal_odds, "url": record.event_url, "max_stake": record.max_stake,
                    "commission_rate": record.commission_rate, "is_boosted": record.is_boosted,
                    "boost_label": record.boost_label,
                    "settlement_rule": record.settlement_rule or (
                        src["settlement_rule"] if src["settlement_rule"] == "tennis_retirement_set_completed" else None
                    ),
                    "event_id": src["event_id"], "market_id": record.market_id,
                    "captured_at": record.captured_at.isoformat(), "selection_id": record.selection_id,
                    "source_updated_at": record.source_updated_at.isoformat() if record.source_updated_at else None,
                    "original_selection": record.selection, "selection_line": selection_line,
                })

            title = f"{rep['team1']} vs {rep['team2']}"
            eff_key = rep["market_key"]
            if rep["player"]:
                eff_key = f"{eff_key}|{rep['player']}"
            opp = calculate_surebet(
                event_title=title,
                sport=sport,
                market_key=eff_key,
                phase=phase,
                start_time_utc=rep["start_iso"],
                best_odds=legs,
                total_stake=total_stake,
                round_step=round_step,
            )
            if opp and opp.roi_percent >= min_roi:
                opp.market_period = rep["period"]
                opp.market_line = rep["market_key"].rsplit(":", 1)[1] if rep["market_type"] in (N.MARKET_HANDICAP, N.MARKET_OVER_UNDER, N.MARKET_PLAYER_PROP) else None
                opp.competition = rep["competition"] or next(
                    (m["competition"] for m in cl if m["competition"]), None
                )
                if rep["market_key"].startswith(f"{N.MARKET_MONEYLINE}:dnb:") or (
                    rep["market_type"] in (N.MARKET_HANDICAP, N.MARKET_OVER_UNDER, N.MARKET_PLAYER_PROP)
                    and Decimal(rep["market_key"].rsplit(":", 1)[1]) % 1 == 0
                ):
                    opp.warnings.append("Una liquidació nul·la pot retornar les apostes sense benefici.")
                dedup = (opp.sport, opp.event_title, opp.market_key, opp.phase)
                if dedup not in seen_opps:
                    seen_opps.add(dedup)
                    opportunities.append(opp)

    opportunities.sort(key=lambda o: o.roi_percent, reverse=True)
    return opportunities
