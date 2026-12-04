#!/usr/bin/env python3
"""Congela una mostra real de Betway per als tests offline.

Ús:
    python scripts/freeze_betway_fixture.py <captura.html> <sortida.html>

D'una captura d'una pàgina de grup de betway.es extreu, literalment (sense
reescriure cap caràcter), l'única línia del flux RSC que conté `matchEmos` i la
desa amb la crida `self.__next_f.push(...)` que l'embolcallava. La resta del
flux (interfície, configuració del lloc) queda fora de la mostra.

La captura es passa per argument i mai s'executa res des del seu directori.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

PUSH = "self.__next_f.push("


def _find_data_script(html: str) -> str:
    for match in re.finditer(r"<script([^>]*)>(.*?)</script>", html, re.DOTALL):
        if "matchEmos" in match.group(2):
            return match.group(2)
    raise SystemExit("la captura no conté cap <script> amb matchEmos")


def _line_spans(escaped: str) -> list[tuple[int, int]]:
    """Inici i fi de cada línia dins de la cadena escapada (regles d'escapada JSON)."""
    spans, start, i, size = [], 0, 0, len(escaped)
    while i < size:
        if escaped[i] == "\\":
            if escaped[i + 1] == "n":
                spans.append((start, i))
                start = i + 2
            i += 6 if escaped[i + 1] == "u" else 2
        else:
            i += 1
    spans.append((start, size))
    return spans


def freeze(source: Path, target: Path, url: str) -> dict:
    html = source.read_text(encoding="utf-8")
    body = _find_data_script(html)

    push_start = body.find(PUSH)
    quote_start = body.index('"', push_start)
    decoded, push_end = json.JSONDecoder().raw_decode(body, push_start + len(PUSH))
    if not (isinstance(decoded, list) and len(decoded) == 2 and isinstance(decoded[1], str)):
        raise SystemExit("el push RSC no té el format [n, \"...\"] esperat")
    # push_end apunta just després de la llista: la cadena acaba dos caràcters abans.
    if not (body[quote_start - 1] == "," and body[push_end - 2:push_end + 1] == '"])'):
        raise SystemExit("no s'ha pogut delimitar la cadena escapada del push RSC")

    escaped = body[quote_start + 1:push_end - 2]
    lines = decoded[1].split("\n")
    spans = _line_spans(escaped)
    if len(spans) != len(lines):
        raise SystemExit(f"incoherència d'escaneig: {len(spans)} talls vs {len(lines)} línies")

    hits = [n for n, line in enumerate(lines) if "matchEmos" in line]
    if len(hits) != 1:
        raise SystemExit(f"cal una única línia amb matchEmos, trobades: {len(hits)}")
    begin, end = spans[hits[0]]
    if json.loads('"' + escaped[begin:end] + '"') != lines[hits[0]]:
        raise SystemExit("el retall literal no coincideix amb la línia desescapada")

    captured = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    header = (f"<!-- Mostra real de {url} (congelada el {captured}).\n"
              f"     Retall literal de la línia del flux RSC amb matchEmos; sha256 de la captura\n"
              f"     d'origen: {hashlib.sha256(html.encode('utf-8')).hexdigest()}.\n"
              f"     Generada amb scripts/freeze_betway_fixture.py -->\n")
    target.write_text(
        header + "<script>\n" + body[push_start:quote_start + 1]
        + escaped[begin:end] + body[push_end - 2:push_end + 1] + "\n</script>\n",
        encoding="utf-8", newline="\n")

    emos = json.loads(lines[hits[0]][lines[hits[0]].find(":") + 1:])
    return {"bytes": target.stat().st_size, "linies_flux": len(lines),
            "linia": hits[0], "json": emos}


def _first_match_emos(obj):
    if isinstance(obj, dict):
        if isinstance(obj.get("matchEmos"), list) and obj["matchEmos"]:
            return obj["matchEmos"][0]
        for value in obj.values():
            found = _first_match_emos(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _first_match_emos(item)
            if found is not None:
                return found
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    url = "https://betway.es/es/es/sports/grp/soccer/spain/la-liga"
    info = freeze(Path(argv[1]), Path(argv[2]), url)
    emos = _first_match_emos(info.pop("json")) or {}
    print(f"desat: {argv[2]} | {info}")
    print(f"events={len(emos.get('events', {}))} markets={len(emos.get('markets', {}))} "
          f"outcomes={len(emos.get('outcomes', {}))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
