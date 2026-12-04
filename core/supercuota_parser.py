"""Parser compartit de Supercuotas i Quotes Millorades (Winamax Supercuotas / Betway Boosts).

Converteix promocions netes d'un sol resultat o player prop en mercats canònics
compatibles amb `engine.matcher` tot rebutjant combinades multi-cama no cobribles.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, Optional, Tuple

from core import normalizer as N

_TARGET_SPORTS = {"soccer", "basketball", "tennis"}

_WINAMAX_CAT_SPORT: Dict[str, str] = {
    "futbol": "soccer",
    "baloncesto": "basketball",
    "tenis": "tennis",
}

_EXCLUDED_SPORT_HINTS = (
    "rugby",
    "hockey",
    "nhl",
    "nfl",
    "mlb",
    "futbol americano",
    "balonmano",
    "handball",
    "baseball",
    "beisbol",
    "cricket",
    "dardos",
    "darts",
    "snooker",
    "mma",
    "boxeo",
    "touchdown",
    "fg insurance",
    "14up",
    "esports",
    "e-sports",
)

_BASKETBALL_HINTS = (
    "nba",
    "euroliga",
    "euroleague",
    "acb",
    "baloncesto",
    "basketball",
    "rebotes",
    "asistencias",
    "triples",
    "robos",
    "tapones",
)

_TENNIS_HINTS = (
    "atp",
    "wta",
    "tenis",
    "tennis",
    "challenger",
    "itf",
    "davis cup",
    "juegos",
    "sets",
)

_SUPERCUOTA_PREFIX_RE = re.compile(r"^la\s+(?:gran\s+)?supercuota:\s*", re.IGNORECASE)
_PAREN_RE = re.compile(r"\(([^()]+)\)")
_IGNORE_PARENS_PREFIX_RE = re.compile(r"^(?:antes|aplica|cuota|solo|max|m[aá]x)\b", re.IGNORECASE)
_HARMLESS_NOTES_RE = re.compile(
    r"\(\s*(?:sin\s+pr[oó]rroga(?:\s+ni\s+penaltis)?|tiempo\s+reglamentario|pr[oó]rroga\s+incluida|incl\.?\s*pr[oó]rroga|antes\s+[\d.,]+)\s*\)",
    re.IGNORECASE,
)

_COMBO_REJECT_PHRASES = (
    "todos/as",
    "cada uno",
    "cada equipo",
    "ambos ganan",
    "ambas ganan",
    "ambas partes",
    "ambas mitades",
    "ambos jugadores",
    "ambos consiguen",
    "porteria a cero",
    "cualquier mitad",
    "al descanso",
    "1a mitad",
    "2a mitad",
    "1er cuarto",
    "2o cuarto",
    "marcador exacto",
    "primero en",
    "en cada uno de los partidos",
    "doble oportunidad",
    "ambos marcan y",
    "ambos equipos marcan y",
    "primero en marcar",
    "hat trick",
    "bienvenida",
    "megacuota",
)

_MARGIN_WIN_RE = re.compile(
    r"^(.+?)\s+gana\s+por\s+(?:al\s+menos\s+|m[aá]s\s+de\s+)?(\d+(?:[.,]\d+)?)(?:\+|\s+o\s+m[aá]s)?\s*(goles?|puntos?)\s*(?:de\s+diferencia|o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_TEAM_OVER_RE = re.compile(
    r"^(.+?)\s+(?:marca|anota)\s+(?:al\s+menos\s+|m[aá]s\s+de\s+)?(\d+(?:[.,]\d+)?)(?:\s+o\s+m[aá]s)?\s*(goles?|puntos?)(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_MATCH_OU_RE = re.compile(
    r"^(m[aá]s|menos)\s+de\s+(\d+(?:[.,]\d+)?)\s+(goles?|puntos?|c[oó]rneres?|corneres?|tarjetas?|juegos?)(?:\s+en\s+el\s+partido)?$",
    re.IGNORECASE,
)
_SIMPLE_WIN_RE = re.compile(r"^(.+?)\s+gana(?:\s+el\s+partido)?$", re.IGNORECASE)

# Player props - Futbol
_PP_FOULS_WON_1_RE = re.compile(
    r"^(.+?)\s+(?:recibe|sufre)\s+(?:al\s+menos\s+)?(\d+)\+?(?:\s+o\s+m[aá]s)?\s+faltas?(?:\s+recibidas)?(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_PP_FOULS_WON_2_RE = re.compile(
    r"^(.+?)\s+(\d+)\+?\s+faltas?\s+recibidas(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_PP_FOULS_COM_1_RE = re.compile(
    r"^(.+?)\s+comete\s+(?:al\s+menos\s+)?(\d+)\+?(?:\s+o\s+m[aá]s)?\s+faltas?(?:\s+cometidas)?(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_PP_FOULS_COM_2_RE = re.compile(
    r"^(.+?)\s+(\d+)\+?\s+faltas?\s+cometidas(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_PP_SOT_RE = re.compile(
    r"^(.+?)\s+(?:(?:realiza|hace|dispara|consigue)\s+)?(?:al\s+menos\s+)?(\d+)\+?(?:\s+o\s+m[aá]s)?\s+(?:tiros?|remates?)\s+a\s+puerta(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_PP_SHOTS_RE = re.compile(
    r"^(.+?)\s+(?:(?:realiza|hace|dispara|consigue)\s+)?(?:al\s+menos\s+)?(\d+)\+?(?:\s+o\s+m[aá]s)?\s+(?:tiros?|remates?)(?:\s+totales)?(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)
_PP_GOAL_ANY_RE = re.compile(r"^(.+?)\s+marca\s+(?:un\s+)?gol$", re.IGNORECASE)
_PP_GOAL_MULTI_RE = re.compile(
    r"^(.+?)\s+marca\s+(?:al\s+menos\s+)?(\d+)\+?(?:\s+o\s+m[aá]s)?\s+goles?(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)

# Player props - Basquet
_BK_STAT_MAP: Tuple[Tuple[str, str], ...] = (
    ("puntos, rebotes y asistencias", "pra"),
    ("puntos y asistencias", "pa"),
    ("puntos y rebotes", "pr"),
    ("rebotes y asistencias", "ra"),
    ("robos y tapones", "stocks"),
    ("triples", "threes"),
    ("puntos", "points"),
    ("rebotes", "rebounds"),
    ("asistencias", "assists"),
    ("robos", "steals"),
    ("tapones", "blocks"),
)
_BK_PP_RE = re.compile(
    r"^(.+?)\s+(?:(?:anota|consigue|recoge|reparte|hace|logra|suma)\s+)?(?:al\s+menos\s+)?(\d+)\+?(?:\s+o\s+m[aá]s)?\s+"
    r"(puntos,\s*rebotes\s+y\s+asistencias|puntos\s+y\s+asistencias|puntos\s+y\s+rebotes|rebotes\s+y\s+asistencias|robos\s+y\s+tapones|triples|puntos|rebotes|asistencias|robos|tapones)"
    r"(?:\s+(?:anotados|en\s+total))?(?:\s+o\s+m[aá]s)?$",
    re.IGNORECASE,
)


def _strip_accents_low(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text.replace("\xa0", " ").strip().lower())
    return re.sub(r"\s+", " ", "".join(c for c in norm if not unicodedata.combining(c))).strip()


def _resolve_team_side(raw_team: str, home: str, away: str) -> Optional[str]:
    ct = N.clean_team_name(raw_team)
    c1 = N.clean_team_name(home)
    c2 = N.clean_team_name(away)
    if not ct or not c1 or not c2:
        return None
    if ct == c1 and c1 != c2:
        return N.SEL_HOME
    if ct == c2 and c1 != c2:
        return N.SEL_AWAY
    s1 = N.token_sort_ratio(ct, c1)
    s2 = N.token_sort_ratio(ct, c2)
    if max(s1, s2) >= 75.0 and abs(s1 - s2) >= 10.0:
        return N.SEL_HOME if s1 > s2 else N.SEL_AWAY
    return None


def _line_from_plus_threshold(raw_num: str, *, integer_is_plus: bool = True) -> Optional[str]:
    try:
        val = float(raw_num.replace(",", "."))
    except ValueError:
        return None
    if val <= 0:
        return None
    if integer_is_plus and abs(val - round(val)) < 1e-6:
        val = round(val) - 0.5
    return N.canonical_line(val)


def parse_supercuota_event_and_sport(
    raw_title: str,
    category_name: Optional[str],
    outcome_text: str,
    *,
    is_betway: bool = False,
) -> Optional[Tuple[str, Tuple[str, str], str]]:
    """Extreu `(sport, (home, away), prop_text)` o retorna `None` si no és operable."""
    title = (raw_title or "").replace("\xa0", " ").strip()
    prop = (outcome_text or "").replace("\xa0", " ").strip()
    combined_low = _strip_accents_low(f"{category_name or ''} {title} {prop}")

    if any(h in combined_low for h in _EXCLUDED_SPORT_HINTS):
        return None
    if "bienvenida" in combined_low or "megacuota" in combined_low:
        return None

    if not is_betway:
        cat_clean = _strip_accents_low(category_name or "")
        sport = _WINAMAX_CAT_SPORT.get(cat_clean)
        if sport not in _TARGET_SPORTS:
            return None
        clean_title = _SUPERCUOTA_PREFIX_RE.sub("", title).strip()
        if " - " not in clean_title:
            return None
        parts = [p.strip() for p in clean_title.split(" - ") if p.strip()]
        if len(parts) != 2:
            return None
        if not prop:
            return None
        return sport, (parts[0], parts[1]), prop

    # Betway Super Cuotas: "(Team1 - Team2)" dins ev_name, separant-ho de notes "(Antes ...)"
    teams: Optional[Tuple[str, str]] = None
    chosen_span: Optional[Tuple[int, int]] = None
    for m in _PAREN_RE.finditer(title):
        inner = m.group(1).strip()
        if " - " not in inner or _IGNORE_PARENS_PREFIX_RE.match(inner):
            continue
        parts = [p.strip() for p in inner.split(" - ") if p.strip()]
        if len(parts) == 2:
            teams = (parts[0], parts[1])
            chosen_span = m.span()
            break
    if not teams or chosen_span is None:
        return None

    clean_prop = (title[: chosen_span[0]] + title[chosen_span[1] :]).strip()
    clean_prop = re.sub(r"\s+", " ", clean_prop).strip(" :-")
    if not clean_prop:
        return None

    if any(h in combined_low for h in _BASKETBALL_HINTS):
        sport = "basketball"
    elif any(h in combined_low for h in _TENNIS_HINTS):
        sport = "tennis"
    elif any(h in combined_low for h in ("futbol", "soccer", "gol", "liga de campeones")):
        sport = "soccer"
    else:
        return None
    return sport, teams, clean_prop


def parse_supercuota_market(
    prop_text: str,
    sport: str,
    home: str,
    away: str,
) -> Optional[Tuple[str, str, Optional[str], Optional[str], Optional[str]]]:
    """Classifica el text d'una Supercuota a `(market_type, selection, period, line, variant)`."""
    if sport not in _TARGET_SPORTS or not prop_text or not home or not away:
        return None

    text_clean = _HARMLESS_NOTES_RE.sub(" ", prop_text.replace("\xa0", " ")).strip()
    text_clean = re.sub(r"\s+", " ", text_clean).strip()
    low_orig = _strip_accents_low(prop_text)
    if sport == "basketball" and ("sin prorroga" in low_orig or "tiempo reglamentario" in low_orig):
        return None  # Les variants estàndard de punts inclouen la pròrroga.
    low = _strip_accents_low(text_clean)

    if any(bad in low for bad in _COMBO_REJECT_PHRASES):
        return None
    if re.search(r"\s+o\s+(?!mas\b)", f" {low} "):
        return None

    # Emmascarem noms compostos oficials de props NBA abans de rebutjar " y " / "," de combinades
    combo_probe = low
    for compound_stat, _ in _BK_STAT_MAP[:5]:
        combo_probe = combo_probe.replace(compound_stat, "statcombo")
    if " y " in combo_probe or " e " in combo_probe or "," in combo_probe or " + " in combo_probe:
        return None

    # 1. Guanya per N+ gols/punts de diferència -> Hándicap
    m_mar = _MARGIN_WIN_RE.match(text_clean)
    if m_mar:
        side = _resolve_team_side(m_mar.group(1), home, away)
        if side in (N.SEL_HOME, N.SEL_AWAY):
            h_val_str = _line_from_plus_threshold(m_mar.group(2), integer_is_plus=True)
            if h_val_str is not None:
                h_abs = float(h_val_str)
                h_home = -h_abs if side == N.SEL_HOME else +h_abs
                unit = "goals" if "gol" in m_mar.group(3).lower() else "points"
                return N.MARKET_HANDICAP, side, "ft", N.canonical_line(h_home), unit

    # 2. Equip marca/anota almenys N gols/punts -> Team Over/Under
    m_tov = _TEAM_OVER_RE.match(text_clean)
    if m_tov:
        side = _resolve_team_side(m_tov.group(1), home, away)
        if side in (N.SEL_HOME, N.SEL_AWAY):
            line_str = _line_from_plus_threshold(m_tov.group(2), integer_is_plus=True)
            if line_str is not None:
                base_v = "goals" if "gol" in m_tov.group(3).lower() else "points"
                var = f"{base_v}_{'home' if side == N.SEL_HOME else 'away'}"
                return N.MARKET_OVER_UNDER, N.SEL_OVER, "ft", line_str, var

    # 3. Totals de partit (Más/Menos de X.5 gols/punts/córners/tarjetas/juegos)
    m_mou = _MATCH_OU_RE.match(text_clean)
    if m_mou:
        dir_tok = _strip_accents_low(m_mou.group(1))
        sel = N.SEL_OVER if dir_tok.startswith("mas") else N.SEL_UNDER
        line_str = _line_from_plus_threshold(m_mou.group(2), integer_is_plus=False)
        u_tok = _strip_accents_low(m_mou.group(3))
        var_map = {"gol": "goals", "punto": "points", "corner": "corners", "tarjeta": "cards", "juego": "games"}
        variant = next((v for k, v in var_map.items() if k in u_tok), None)
        if line_str and variant:
            return N.MARKET_OVER_UNDER, sel, "ft", line_str, variant

    # 4. Ambos marcan (BTTS)
    if low in ("ambos equipos marcan", "ambos marcan", "ambos equipos anotan"):
        return N.MARKET_BTTS, N.SEL_YES, "ft", None, None

    # 5. Player Props (Futbol i Bàsquet)
    if sport == "soccer":
        for rx, stat_var in (
            (_PP_FOULS_WON_1_RE, "fouls_won"),
            (_PP_FOULS_WON_2_RE, "fouls_won"),
            (_PP_FOULS_COM_1_RE, "fouls_committed"),
            (_PP_FOULS_COM_2_RE, "fouls_committed"),
            (_PP_SOT_RE, "shots_on_target"),
            (_PP_SHOTS_RE, "shots"),
            (_PP_GOAL_MULTI_RE, "goals"),
        ):
            m_pp = rx.match(text_clean)
            if m_pp:
                player = m_pp.group(1).strip()
                line_str = _line_from_plus_threshold(m_pp.group(2), integer_is_plus=True)
                if player and line_str and _resolve_team_side(player, home, away) is None:
                    return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", line_str, stat_var
        m_g1 = _PP_GOAL_ANY_RE.match(text_clean)
        if m_g1:
            player = m_g1.group(1).strip()
            if player and _resolve_team_side(player, home, away) is None:
                return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", "0.5", "goals"

    if sport == "basketball":
        m_bk = _BK_PP_RE.match(text_clean)
        if m_bk:
            player = m_bk.group(1).strip()
            line_str = _line_from_plus_threshold(m_bk.group(2), integer_is_plus=True)
            stat_low = _strip_accents_low(m_bk.group(3))
            stat_var = next((v for k, v in _BK_STAT_MAP if stat_low == k), None)
            if player and line_str and stat_var and _resolve_team_side(player, home, away) is None:
                return N.MARKET_PLAYER_PROP, f"{player}|{N.SEL_OVER}", "ft", line_str, stat_var

    # 6. Guanyador simple del partit
    m_win = _SIMPLE_WIN_RE.match(text_clean)
    if m_win:
        side = _resolve_team_side(m_win.group(1), home, away)
        if side in (N.SEL_HOME, N.SEL_AWAY):
            if sport == "soccer":
                return N.MARKET_1X2, side, "ft", None, None
            if sport == "basketball":
                variant = None if "sin prorroga" in low_orig else "incl_ot"
                return N.MARKET_MONEYLINE, side, "ft", None, variant
            if sport == "tennis":
                return N.MARKET_MONEYLINE, side, "ft", None, None

    return None
