"""Normalització de noms, mercats, seleccions i proteccions anti-col·lisió.

Compatible amb Linux ARM64 sense dependències obligatòries en C (fa servir
`rapidfuzz` si està instal·lat, amb fallback pur Python via `difflib`).
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Dict, Optional, Tuple

try:
    from rapidfuzz import fuzz as _rapidfuzz_fuzz  # type: ignore
except ImportError:  # pragma: no cover - fallback pur Python per ARM64 / minimal env
    _rapidfuzz_fuzz = None


def fuzz_ratio(a: str, b: str) -> float:
    """Similitud [0..100] tipus fuzz.ratio."""
    if _rapidfuzz_fuzz is not None:
        return float(_rapidfuzz_fuzz.ratio(a, b))
    if a == b:
        return 100.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio() * 100.0


def token_sort_ratio(a: str, b: str) -> float:
    """Similitud [0..100] tolerant a ordre de tokens."""
    if _rapidfuzz_fuzz is not None:
        return float(_rapidfuzz_fuzz.token_sort_ratio(a, b))
    sa = " ".join(sorted(a.split()))
    sb = " ".join(sorted(b.split()))
    return fuzz_ratio(sa, sb)


# ---------------------------------------------------------------- noms d'equips

_WS = re.compile(r"\s+")

_EXTRA_CHAR_MAP = str.maketrans({
    "ł": "l", "Ł": "L",
    "ø": "o", "Ø": "O",
    "đ": "d", "Đ": "D",
    "ı": "i", "İ": "I",
})

_TEAM_CLEANUPS = (
    (" (w)", " (f)"),
    (" (fem)", " (f)"),
    (" (fem.)", " (f)"),
    (" women", " (f)"),
    (" cat. femenina", " (f)"),
    (" femenino", " (f)"),
    (" femenina", " (f)"),
    (" fem.", " (f)"),
    (" ladies", " (f)"),
    (" fc", ""),
    (" cf", ""),
    (" cd", ""),
    (" ud", ""),
    (" balompie", ""),
    (" basket", ""),
    (" basketball", ""),
    (" bc", ""),
    (" athletic", "ath"),
    ("atletico", "atl"),
    (" de ", " "),
)

_WOMEN_RE = re.compile(
    r"\(f\)|\(w\)|\(fem\.?\)|\bwomen\b|\bfemenin[oa]\b|\bfem\.?(?=\s|\)|$)|\bladies\b",
    re.IGNORECASE,
)
_YOUTH_RE = re.compile(
    r"\b(?:u[\s-]?(?:17|18|19|20|21|23)|sub[\s-]?(?:17|18|19|20|21|23)|juvenil|reserves|reservas|res\.?|castilla)\b",
    re.IGNORECASE,
)
_TRAILING_RESERVE_RE = re.compile(r"\s(?:b|ii)$", re.IGNORECASE)
_ESPORTS_RE = re.compile(
    r"\b(?:esports|e-sports|ebasketball|e-basketball|esoccer|e-soccer|efootball|e-football|e-battles|ebattles|cyber|virtual|2x\d+\s*mins?|srl|simulated)\b",
    re.IGNORECASE,
)
_GEN_SUFFIX_RE = re.compile(r"\b(?:jr|sr|ii|iii|iv)\b", re.IGNORECASE)

_STRIP_CATEGORY_RE = re.compile(
    r"\((?:f|w|fem\.?)\)|\b(?:women|femenin[oa]|fem|ladies|reserves|reservas|juvenil|u[\s-]?(?:17|18|19|20|21|23)|sub[\s-]?(?:17|18|19|20|21|23))\b",
    re.IGNORECASE,
)
_TRAILING_RES_STRIP_RE = re.compile(r"\s+(?:b|ii|res)$", re.IGNORECASE)
_PAREN_TAG_RE = re.compile(r"\(([^)]+)\)")

# Noms canònics de seleccions nacionals en forma neta (minúscules, sense accents ni " de ").
_COUNTRY_ALIASES: Dict[str, str] = {
    "ireland": "ireland",
    "irlanda": "ireland",
    "republica irlanda": "ireland",
    "rep irlanda": "ireland",
    "republic of ireland": "ireland",
    "rep of ireland": "ireland",
    "eire": "ireland",
    "northern ireland": "northern ireland",
    "irlanda del norte": "northern ireland",
    "irlanda norte": "northern ireland",
    "n ireland": "northern ireland",
    "netherlands": "netherlands",
    "holanda": "netherlands",
    "holland": "netherlands",
    "paises bajos": "netherlands",
    "poland": "poland",
    "polonia": "poland",
    "slovenia": "slovenia",
    "eslovenia": "slovenia",
    "slovakia": "slovakia",
    "eslovaquia": "slovakia",
    "denmark": "denmark",
    "dinamarca": "denmark",
    "iceland": "iceland",
    "islandia": "iceland",
    "switzerland": "switzerland",
    "suiza": "switzerland",
    "sweden": "sweden",
    "suecia": "sweden",
    "austria": "austria",
    "australia": "australia",
    "germany": "germany",
    "alemania": "germany",
    "spain": "spain",
    "espana": "spain",
    "france": "france",
    "francia": "france",
    "italy": "italy",
    "italia": "italy",
    "england": "england",
    "inglaterra": "england",
    "scotland": "scotland",
    "escocia": "scotland",
    "wales": "wales",
    "gales": "wales",
    "belgium": "belgium",
    "belgica": "belgium",
    "norway": "norway",
    "noruega": "norway",
    "finland": "finland",
    "finlandia": "finland",
    "greece": "greece",
    "grecia": "greece",
    "turkey": "turkey",
    "turquia": "turkey",
    "turkiye": "turkey",
    "croatia": "croatia",
    "croacia": "croatia",
    "hungary": "hungary",
    "hungria": "hungary",
    "romania": "romania",
    "rumania": "romania",
    "ukraine": "ukraine",
    "ucrania": "ukraine",
    "russia": "russia",
    "rusia": "russia",
    "czech republic": "czech republic",
    "republica checa": "czech republic",
    "chequia": "czech republic",
    "czechia": "czech republic",
    "south korea": "south korea",
    "corea del sur": "south korea",
    "corea sur": "south korea",
    "korea republic": "south korea",
    "republic of korea": "south korea",
    "north korea": "north korea",
    "corea del norte": "north korea",
    "corea norte": "north korea",
    "korea dpr": "north korea",
    "congo": "congo",
    "republic of congo": "congo",
    "dr congo": "dr congo",
    "congo dr": "dr congo",
    "rd congo": "dr congo",
    "republica democratica del congo": "dr congo",
    "republica democratica congo": "dr congo",
    "democratic republic of congo": "dr congo",
    "guinea": "guinea",
    "guinea bissau": "guinea bissau",
    "guinea bisau": "guinea bissau",
    "equatorial guinea": "equatorial guinea",
    "guinea ecuatorial": "equatorial guinea",
    "niger": "niger",
    "nigeria": "nigeria",
    "iran": "iran",
    "iraq": "iraq",
    "irak": "iraq",
    "mali": "mali",
    "malawi": "malawi",
    "malaui": "malawi",
    "georgia": "georgia",
    "serbia": "serbia",
    "armenia": "armenia",
    "albania": "albania",
    "algeria": "algeria",
    "argelia": "algeria",
    "morocco": "morocco",
    "marruecos": "morocco",
    "egypt": "egypt",
    "egipto": "egypt",
    "tunisia": "tunisia",
    "tunez": "tunisia",
    "cameroon": "cameroon",
    "camerun": "cameroon",
    "brazil": "brazil",
    "brasil": "brazil",
    "japan": "japan",
    "japon": "japan",
    "saudi arabia": "saudi arabia",
    "arabia saudi": "saudi arabia",
    "arabia saudita": "saudi arabia",
    "usa": "usa",
    "u s a": "usa",
    "estados unidos": "usa",
    "eeuu": "usa",
    "ee uu": "usa",
    "united states": "usa",
    "south africa": "south africa",
    "sudafrica": "south africa",
    "new zealand": "new zealand",
    "nueva zelanda": "new zealand",
    "ivory coast": "ivory coast",
    "costa marfil": "ivory coast",
    "cote d ivoire": "ivory coast",
    "azerbaijan": "azerbaijan",
    "azerbaiyan": "azerbaijan",
    "cyprus": "cyprus",
    "chipre": "cyprus",
    "lithuania": "lithuania",
    "lituania": "lithuania",
    "latvia": "latvia",
    "letonia": "latvia",
    "belarus": "belarus",
    "bielorrusia": "belarus",
    "north macedonia": "north macedonia",
    "macedonia del norte": "north macedonia",
    "macedonia norte": "north macedonia",
    "fyr macedonia": "north macedonia",
    "bosnia": "bosnia",
    "bosnia y herzegovina": "bosnia",
    "bosnia herzegovina": "bosnia",
    "bosnia and herzegovina": "bosnia",
    "bosnia & herzegovina": "bosnia",
    "dominica": "dominica",
    "dominican republic": "dominican republic",
    "republica dominicana": "dominican republic",
    "trinidad tobago": "trinidad tobago",
    "trinidad y tobago": "trinidad tobago",
    "trinidad and tobago": "trinidad tobago",
    "trinidad & tobago": "trinidad tobago",
    "moldova": "moldova",
    "moldavia": "moldova",
    "estonia": "estonia",
    "malta": "malta",
    "andorra": "andorra",
    "luxembourg": "luxembourg",
    "luxemburgo": "luxembourg",
    "liechtenstein": "liechtenstein",
    "san marino": "san marino",
    "gibraltar": "gibraltar",
    "faroe islands": "faroe islands",
    "islas feroe": "faroe islands",
    "montenegro": "montenegro",
    "kosovo": "kosovo",
    "bulgaria": "bulgaria",
    "portugal": "portugal",
    "israel": "israel",
    "kazakhstan": "kazakhstan",
    "kazajistan": "kazakhstan",
    "uzbekistan": "uzbekistan",
    "thailand": "thailand",
    "tailandia": "thailand",
    "philippines": "philippines",
    "filipinas": "philippines",
    "singapore": "singapore",
    "singapur": "singapore",
    "malaysia": "malaysia",
    "malasia": "malaysia",
    "qatar": "qatar",
    "catar": "qatar",
    "bahrain": "bahrain",
    "barein": "bahrain",
    "jordan": "jordan",
    "jordania": "jordan",
    "lebanon": "lebanon",
    "libano": "lebanon",
    "syria": "syria",
    "siria": "syria",
    "uae": "uae",
    "emiratos arabes unidos": "uae",
    "united arab emirates": "uae",
    "canada": "canada",
    "mexico": "mexico",
    "colombia": "colombia",
    "argentina": "argentina",
    "chile": "chile",
    "peru": "peru",
    "ecuador": "ecuador",
    "uruguay": "uruguay",
    "paraguay": "paraguay",
    "bolivia": "bolivia",
    "venezuela": "venezuela",
    "zambia": "zambia",
    "china": "china",
    "india": "india",
    "vietnam": "vietnam",
    "indonesia": "indonesia",
    "ghana": "ghana",
    "senegal": "senegal",
    "jamaica": "jamaica",
    "costa rica": "costa rica",
    "panama": "panama",
    "honduras": "honduras",
    "el salvador": "el salvador",
    "guatemala": "guatemala",
    "nicaragua": "nicaragua",
    "haiti": "haiti",
    "cuba": "cuba",
    "angola": "angola",
    "kenya": "kenya",
    "kenia": "kenya",
    "tanzania": "tanzania",
    "uganda": "uganda",
    "zimbabwe": "zimbabwe",
    "zimbabue": "zimbabwe",
    "sudan": "sudan",
    "south sudan": "south sudan",
    "sudan del sur": "south sudan",
    "sudan sur": "south sudan",
    "ethiopia": "ethiopia",
    "etiopia": "ethiopia",
    "libya": "libya",
    "libia": "libya",
    "oman": "oman",
    "kuwait": "kuwait",
    "yemen": "yemen",
    "palestine": "palestine",
    "palestina": "palestine",
    "pakistan": "pakistan",
    "bangladesh": "bangladesh",
    "sri lanka": "sri lanka",
    "nepal": "nepal",
    "myanmar": "myanmar",
    "cambodia": "cambodia",
    "camboya": "cambodia",
    "laos": "laos",
    "mongolia": "mongolia",
    "taiwan": "taiwan",
    "chinese taipei": "chinese taipei",
    "hong kong": "hong kong",
    "cape verde": "cape verde",
    "cabo verde": "cape verde",
    "burkina faso": "burkina faso",
    "gabon": "gabon",
    "benin": "benin",
    "togo": "togo",
    "gambia": "gambia",
    "sierra leone": "sierra leone",
    "sierra leona": "sierra leone",
    "liberia": "liberia",
    "mauritania": "mauritania",
    "mozambique": "mozambique",
    "namibia": "namibia",
    "botswana": "botswana",
    "botsuana": "botswana",
    "madagascar": "madagascar",
    "mauritius": "mauritius",
    "mauricio": "mauritius",
    "rwanda": "rwanda",
    "ruanda": "rwanda",
    "burundi": "burundi",
    "chad": "chad",
    "somalia": "somalia",
    "eritrea": "eritrea",
    "djibouti": "djibouti",
    "yibuti": "djibouti",
    "comoros": "comoros",
    "comoras": "comoros",
    "eswatini": "eswatini",
    "lesotho": "lesotho",
    "lesoto": "lesoto",
    "fiji": "fiji",
    "fiyi": "fiji",
}
_CANONICAL_COUNTRIES = frozenset(_COUNTRY_ALIASES.values())


def normalize_team_name(name: Optional[str]) -> str:
    """Minúscules, sense diacrítics, sense puntuació, espais col·lapsats."""
    if not name:
        return ""
    text = str(name).translate(_EXTRA_CHAR_MAP).strip().lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return _WS.sub(" ", text).strip()


def clean_team_name(name: Optional[str]) -> str:
    """Neteja canònica per matching creuat preservant indicadors de categoria."""
    if not name:
        return ""
    n = unicodedata.normalize("NFKD", str(name).translate(_EXTRA_CHAR_MAP))
    n = "".join(ch for ch in n if not unicodedata.combining(ch))
    n = n.lower().strip()
    for pattern, rep in _TEAM_CLEANUPS:
        n = n.replace(pattern, rep)
    n = re.sub(r"-(?:sp|rj|mg|rs|pr|ba|ce|go|sc|pe|pa|df|mt|al|rn)\b", "", n)
    n = re.sub(r"[,./\-]+", " ", n)
    return _WS.sub(" ", n).strip()


def strip_category_tags(clean_name: Optional[str]) -> str:
    """Elimina etiquetes de categoria (`(f)`, `reserves`, `u21`) ja validades per `flags`."""
    raw = str(clean_name or "").strip()
    if not raw:
        return ""
    stripped = _STRIP_CATEGORY_RE.sub(" ", raw)
    stripped = _WS.sub(" ", stripped).strip()
    stripped = _TRAILING_RES_STRIP_RE.sub("", stripped)
    stripped = _WS.sub(" ", stripped).strip()
    return stripped or raw


def canonical_country(stripped_name: Optional[str]) -> Optional[str]:
    """Retorna la clau canònica anglesa si `stripped_name` és una selecció nacional coneguda."""
    if not stripped_name:
        return None
    s = _WS.sub(" ", str(stripped_name).strip().lower())
    if s in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[s]
    if s in _CANONICAL_COUNTRIES:
        return s
    return None


def extract_category_flags(teams_raw: str, competition: Optional[str]) -> Tuple[bool, bool, bool]:
    """Detecta (is_women, is_youth_or_reserve, is_esports)."""
    combined = f"{teams_raw} {competition or ''}"
    is_women = bool(_WOMEN_RE.search(combined))
    is_youth = bool(_YOUTH_RE.search(combined)) or any(
        bool(_TRAILING_RESERVE_RE.search(part.strip()))
        for part in teams_raw.split("||")
        if part.strip()
    )
    is_esports = bool(_ESPORTS_RE.search(combined))
    return is_women, is_youth, is_esports


def has_category_mismatch(
    t1_raw: str, t2_raw: str, comp1: Optional[str], comp2: Optional[str]
) -> bool:
    return extract_category_flags(t1_raw, comp1) != extract_category_flags(t2_raw, comp2)


def teams_similar(c1: str, c2: str, sport: str, threshold: float = 75.0) -> bool:
    """Comparació difusa amb protecció contra col·lisions `(f)`/`reserves`/seleccions/handles/germans."""
    if not c1 or not c2:
        return False
    s1 = strip_category_tags(c1)
    s2 = strip_category_tags(c2)
    if not s1 or not s2:
        return False

    # Seleccions nacionals: evita col·lisions tipus Irlanda/Holanda, Irlanda/Islandia, Austria/Australia, Corea Sur/Norte.
    k1 = canonical_country(s1)
    k2 = canonical_country(s2)
    if k1 is not None and k2 is not None:
        return k1 == k2

    # Handles/gamertags entre parèntesis (eSports): han de coincidir i no han d'inflar el nom del club.
    tags1 = [t.strip() for t in _PAREN_TAG_RE.findall(s1) if t.strip()]
    tags2 = [t.strip() for t in _PAREN_TAG_RE.findall(s2) if t.strip()]
    if tags1 and tags2:
        if tags1 != tags2:
            return False
        s1_no_tag = _WS.sub(" ", _PAREN_TAG_RE.sub(" ", s1)).strip()
        s2_no_tag = _WS.sub(" ", _PAREN_TAG_RE.sub(" ", s2)).strip()
        if s1_no_tag and s2_no_tag:
            s1, s2 = s1_no_tag, s2_no_tag

    # Esports individuals/raqueta: si el cognom coincideix exactament en "Nom Cognom", exigeix primer nom compatible.
    if sport in ("tennis", "padel", "table_tennis", "badminton"):
        toks1 = s1.split()
        toks2 = s2.split()
        if len(toks1) == 2 and len(toks2) == 2 and toks1[1] == toks2[1]:
            f1, f2 = toks1[0], toks2[0]
            first_ok = (
                (f1 == f2)
                or f1.startswith(f2)
                or f2.startswith(f1)
                or (min(len(f1), len(f2)) >= 3 and fuzz_ratio(f1, f2) >= 80.0)
            )
            if not first_ok:
                return False

    if token_sort_ratio(s1, s2) >= threshold:
        return True
    if sport in ("tennis", "padel", "table_tennis", "badminton"):
        toks1 = s1.split()
        toks2 = s2.split()
        set1 = {t for t in toks1 if len(t) >= 3}
        set2 = {t for t in toks2 if len(t) >= 3}
        if not set1 or not set2:
            return False
        if len(set1) <= len(set2):
            smaller_surnames, larger_surnames = set1, set2
            shorter_toks, longer_toks = toks1, toks2
        else:
            smaller_surnames, larger_surnames = set2, set1
            shorter_toks, longer_toks = toks2, toks1
        if not smaller_surnames.issubset(larger_surnames):
            return False
        initials = [t for t in shorter_toks if len(t) == 1]
        for ini in initials:
            if not any(t.startswith(ini) and t not in smaller_surnames for t in longer_toks) and not any(
                t.startswith(ini) for t in longer_toks
            ):
                return False
        return True
    return False


def normalize_player_name(name: Optional[str]) -> str:
    if not name:
        return ""
    n = unicodedata.normalize("NFKD", str(name))
    n = "".join(ch for ch in n if not unicodedata.combining(ch))
    n = n.lower()
    n = re.sub(r"[.,'\-]+", " ", n)
    n = _GEN_SUFFIX_RE.sub(" ", n)
    return _WS.sub(" ", n).strip()


def players_similar(p1_raw: str, p2_raw: str) -> bool:
    """Emparellament estricte de jugadors amb protecció contra col·lisió de germans."""
    n1 = normalize_player_name(p1_raw)
    n2 = normalize_player_name(p2_raw)
    if not n1 or not n2:
        return False
    if n1 == n2:
        return True
    t1 = n1.split()
    t2 = n2.split()
    if len(t1) < 2 or len(t2) < 2:
        return False
    f1 = "".join(t1[:-1])
    f2 = "".join(t2[:-1])
    l1 = t1[-1]
    l2 = t2[-1]
    if l1 == l2:
        if f1 == f2:
            return True
        if min(len(f1), len(f2)) >= 1 and (f1.startswith(f2) or f2.startswith(f1)):
            return True
        if min(len(f1), len(f2)) >= 3 and fuzz_ratio(f1, f2) >= 85:
            return True
        return False
    if t1[0] == t2[0] and "".join(t1[1:]) == "".join(t2[1:]):
        return True
    first_ok = (f1 == f2) or (min(len(f1), len(f2)) >= 3 and (f1.startswith(f2) or f2.startswith(f1)))
    if first_ok and fuzz_ratio(l1, l2) >= 88:
        return True
    return False


# ------------------------------------------------------------- mercats i seleccions

MARKET_1X2 = "1X2"                       # 3 resultats (futbol)
MARKET_MONEYLINE = "MONEYLINE"           # guanyador a 2 vies (tennis, basquet...)
MARKET_DOUBLE_CHANCE = "DOUBLE_CHANCE"
MARKET_OVER_UNDER = "OVER_UNDER"         # totals amb línia
MARKET_BTTS = "BTTS"                     # ambdós equips marquen
MARKET_HANDICAP = "HANDICAP"             # handicap asiàtic/europeu amb línia
MARKET_ODD_EVEN = "ODD_EVEN"             # par/impar totals
MARKET_PLAYER_PROP = "PLAYER_PROP"       # props individuals de jugador (ex. NBA)
MARKET_OTHER = "OTHER"                   # qualsevol mercat encara no classificat

SEL_HOME = "HOME"
SEL_DRAW = "DRAW"
SEL_AWAY = "AWAY"
SEL_OVER = "OVER"
SEL_UNDER = "UNDER"
SEL_YES = "YES"
SEL_NO = "NO"

_DOUBLE_CHANCE = {
    "1x": "HOME_OR_DRAW", "12": "HOME_OR_AWAY", "x2": "DRAW_OR_AWAY",
    "1n": "HOME_OR_DRAW", "n2": "DRAW_OR_AWAY", "12n": None,
}

_LABEL_MARKET = {
    # futbol — resultat
    "resultado": MARKET_1X2, "1x2": MARKET_1X2, "match result": MARKET_1X2,
    "resultat": MARKET_1X2,
    # totals / over-under
    "mas de": MARKET_OVER_UNDER, "menos de": MARKET_OVER_UNDER,
    "mes de": MARKET_OVER_UNDER, "over": MARKET_OVER_UNDER, "under": MARKET_OVER_UNDER,
    "total goals": MARKET_OVER_UNDER, "goles": MARKET_OVER_UNDER,
    # btts
    "ambos equipos marcan": MARKET_BTTS, "ambdos equips marquen": MARKET_BTTS,
    "both teams to score": MARKET_BTTS, "btts": MARKET_BTTS,
    "ambos marcan": MARKET_BTTS,
    # doble oportunitat
    "doble oportunidad": MARKET_DOUBLE_CHANCE, "doble oportunitat": MARKET_DOUBLE_CHANCE,
    "double chance": MARKET_DOUBLE_CHANCE,
    # handicap
    "handicap": MARKET_HANDICAP, "handicap asiatico": MARKET_HANDICAP,
}


def _clean_label(label: Optional[str]) -> str:
    if not label:
        return ""
    text = unicodedata.normalize("NFKD", str(label).strip().lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return _WS.sub(" ", text)


def canonical_market_type(label: Optional[str]) -> str:
    """Tradueix una etiqueta nativa de mercat a clau canònica."""
    clean = _clean_label(label)
    if not clean:
        return MARKET_OTHER
    if clean in _LABEL_MARKET:
        return _LABEL_MARKET[clean]
    if " y " in clean or " & " in clean:
        return MARKET_OTHER
    if "par/impar" in clean or ("par" in clean and "impar" in clean) or "odd/even" in clean:
        return MARKET_ODD_EVEN
    if "total" in clean and any(w in clean for w in ("gol", "corner", "tarjeta")):
        return MARKET_OVER_UNDER
    if clean.startswith(("mas/menos", "mas de", "mes de", "over")):
        return MARKET_OVER_UNDER
    if clean.startswith(("menos de", "under")):
        return MARKET_OVER_UNDER
    if "ambos" in clean or clean.startswith("both teams"):
        return MARKET_BTTS
    if clean.startswith(("doble", "double")):
        return MARKET_DOUBLE_CHANCE
    if "handicap" in clean:
        return MARKET_HANDICAP
    return MARKET_OTHER


def extract_line(label: Optional[str]) -> Optional[str]:
    """Extreu la línia numèrica d'una etiqueta ('Over 2.5' -> '2.5')."""
    clean = _clean_label(label)
    match = re.search(r"(-?\d+(?:[.,]\d+)?)", clean)
    if not match:
        return None
    return match.group(1).replace(",", ".")


def canonical_selection(label: Optional[str], market_type: str) -> str:
    """Tradueix l'etiqueta d'una selecció a clau canònica dins del seu mercat."""
    clean = _clean_label(label)
    if market_type == MARKET_OVER_UNDER:
        if clean.startswith(("mas", "mes", "over")):
            return SEL_OVER
        if clean.startswith(("menos", "under")):
            return SEL_UNDER
    if market_type == MARKET_BTTS:
        if clean in ("si", "sí", "yes", "y"):
            return SEL_YES
        if clean in ("no", "n"):
            return SEL_NO
    if market_type == MARKET_ODD_EVEN:
        if clean in ("par", "pares", "even"):
            return "EVEN"
        if clean in ("impar", "impares", "odd"):
            return "ODD"
    if market_type == MARKET_DOUBLE_CHANCE:
        dc = _DOUBLE_CHANCE.get(clean.replace(" ", ""))
        if dc:
            return dc
    if market_type == MARKET_1X2:
        mapping = {"1": SEL_HOME, "x": SEL_DRAW, "n": SEL_DRAW, "2": SEL_AWAY,
                   "empate": SEL_DRAW, "empat": SEL_DRAW, "draw": SEL_DRAW}
        if clean in mapping:
            return mapping[clean]
    if clean in ("1", "home", "local", "casa"):
        return SEL_HOME
    if clean in ("2", "away", "visitante", "fora"):
        return SEL_AWAY
    return _clean_label(label) or "unknown"


def canonical_period(label: Optional[str]) -> Optional[str]:
    """Període canònic del mercat. None = desconegut (mai assumir)."""
    clean = _clean_label(label or "")
    table = {
        "partido completo": "ft", "partit complet": "ft", "full time": "ft",
        "match": "ft", "partido": "ft", "partit": "ft",
        "1a parte": "1h", "primer tiempo": "1h", "1st half": "1h", "1a part": "1h",
        "2a parte": "2h", "segundo tiempo": "2h", "2nd half": "2h", "2a part": "2h",
    }
    return table.get(clean)

def canonical_line(raw: object, *, negate: bool = False) -> Optional[str]:
    """Representa una línia decimal sense signe positiu ni zeros redundants."""
    from decimal import Decimal

    text = str(raw).strip().replace("−", "-").replace(",", ".")
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        return None
    value = Decimal(text)
    if not value:
        return "0.0"
    if negate:
        value = value.copy_negate()
    return format(value, "f").rstrip("0").rstrip(".") if "." in text else format(value, "f")


def home_handicap_line(selection, raw, *, label=False):
    """Indexa amb la línia HOME, a partir de la línia pròpia de la selecció."""
    if selection not in (SEL_HOME, SEL_AWAY):
        return None
    if label:
        text = str(raw).strip().replace("−", "-").replace(",", ".")
        match = re.search(r"(?<![\w.])([+\-]\d+(?:\.\d+)?|0(?:\.0+)?)\)?$", text)
        raw = match[1] if match else None
    return canonical_line(raw, negate=selection == SEL_AWAY)
