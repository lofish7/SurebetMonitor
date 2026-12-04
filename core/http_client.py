"""Client HTTP convencional compartit.

Transports suportats:
- `fetch_text`: llibreria `requests` amb capçaleres de navegador estàndard,
  timeout i sessió reutilitzable (`trust_env = False`).
- `fetch_text_curl`: binari `curl` del sistema via subprocess, amb lectura real
  de codi HTTP (`-w`) i detecció de `Retry-After` / bloquejos explícits.
- `new_httpx_client`: client `httpx.Client` amb `trust_env = False` i pool
  de connexions reutilitzables per a APIs JSON ràpides (Kambi, Betfair, Betway, MoviOdds).

Política del projecte: cap elusió de controls ni proxies de pagament. Un 403/405
es classifica com a `blocked` perquè el scraper aturi les consultes.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping, Optional

import httpx
import requests

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
}


@dataclass
class FetchResult:
    """Resultat d'una descàrrega, amb mètriques de latència i volum."""

    url: str
    status: Optional[int] = None
    text: str = ""
    bytes_transferred: Optional[int] = None   # volum observat (Content-Length o mida)
    elapsed_ms: Optional[int] = None
    retry_after: Optional[float] = None
    transport: str = "requests"
    error: Optional[str] = None               # "blocked"|"rate_limited"|"timeout"|"network"|"http_error"|"parse"
    headers: Optional[Mapping[str, str]] = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.status == 200 and bool(self.text)


def _classify_status(status: int) -> Optional[str]:
    if status in (401, 403, 405, 451):
        return "blocked"
    if status == 429:
        return "rate_limited"
    if status >= 400:
        return "http_error"
    return None


def _retry_after(headers: Mapping[str, str]) -> Optional[float]:
    if not headers:
        return None
    raw = None
    for k, v in headers.items():
        if k.lower() == "retry-after":
            raw = v
            break
    if raw is None:
        return None
    try:
        seconds = float(raw)
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    except ValueError:
        try:
            retry_time = parsedate_to_datetime(raw)
            return max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def new_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False   # ignorar proxies d'entorn: accés directe sempre
    session.headers.update(DEFAULT_HEADERS)
    return session


def new_httpx_client(
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 15.0,
    max_connections: int = 16,
    follow_redirects: bool = True,
) -> httpx.Client:
    merged = dict(DEFAULT_HEADERS)
    if headers:
        merged.update(headers)
    return httpx.Client(
        headers=merged,
        timeout=timeout,
        follow_redirects=follow_redirects,
        trust_env=False,
        limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections),
    )


def fetch_httpx(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    params: Optional[Mapping[str, Any]] = None,
    json_body: Any = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> FetchResult:
    """Executa una petició amb `httpx.Client` traduint errors a `FetchResult`."""
    started = time.monotonic()
    elapsed = lambda: int((time.monotonic() - started) * 1000)
    kwargs: dict[str, Any] = {}
    if params is not None:
        kwargs["params"] = params
    if json_body is not None:
        kwargs["json"] = json_body
    if headers is not None:
        kwargs["headers"] = dict(headers)
    if timeout is not None:
        kwargs["timeout"] = timeout

    try:
        resp = client.request(method, url, **kwargs)
    except httpx.TimeoutException:
        return FetchResult(url, transport="httpx", error="timeout", elapsed_ms=elapsed())
    except httpx.HTTPError:
        return FetchResult(url, transport="httpx", error="network", elapsed_ms=elapsed())

    error = _classify_status(resp.status_code)
    try:
        text = resp.text
    except Exception:
        return FetchResult(
            url, status=resp.status_code, transport="httpx", error="parse", elapsed_ms=elapsed()
        )
    content_len = len(resp.content or b"")
    length_hdr = resp.headers.get("Content-Length")
    transferred = int(length_hdr) if length_hdr and length_hdr.isdigit() else content_len
    return FetchResult(
        url,
        status=resp.status_code,
        text=text,
        bytes_transferred=transferred,
        elapsed_ms=elapsed(),
        retry_after=_retry_after(resp.headers),
        transport="httpx",
        error=error,
        headers=dict(resp.headers),
    )


def fetch_text(
    session: requests.Session,
    url: str,
    *,
    timeout: float = 15.0,
    headers: Optional[Mapping[str, str]] = None,
) -> FetchResult:
    """GET convencional amb `requests`. Mai llença excepcions de xarxa: les
    tradueix a FetchResult.error perquè el scraper decideixi com reaccionar."""
    started = time.monotonic()
    elapsed = lambda: int((time.monotonic() - started) * 1000)
    try:
        resp = session.get(url, timeout=timeout, headers=dict(headers or {}))
    except requests.Timeout:
        return FetchResult(url, transport="requests", error="timeout", elapsed_ms=elapsed())
    except requests.RequestException:
        return FetchResult(url, transport="requests", error="network", elapsed_ms=elapsed())

    error = _classify_status(resp.status_code)
    try:
        text = resp.text
    except Exception:
        return FetchResult(url, status=resp.status_code, transport="requests",
                           error="parse", elapsed_ms=elapsed())
    length = resp.headers.get("Content-Length")
    transferred = int(length) if length and length.isdigit() else len(text.encode("utf-8"))
    return FetchResult(url, status=resp.status_code, text=text,
                       bytes_transferred=transferred,
                       elapsed_ms=elapsed(),
                       retry_after=_retry_after(resp.headers),
                       transport="requests", error=error,
                       headers=dict(resp.headers))


# ------------------------------------------------------------------ curl sistema

_CURL_BIN = "curl.exe" if os.name == "nt" else "curl"
_CURL_STATUS_MARKER = "__SBM_HTTP_STATUS__:"
_RETRY_AFTER_LINE_RE = re.compile(r"^retry-after\s*:\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE | re.MULTILINE)

# Marcadors de bloqueig explícits dins del cos (WAF/CDN), quan curl retorna 200.
_BLOCK_MARKERS = (
    "error 1015",           # Cloudflare rate limit ban
    "access denied",
    "captcha",
    "request blocked",
)


def fetch_text_curl(
    url: str,
    *,
    timeout: float = 20.0,
    user_agent: str = DEFAULT_UA,
    extra_headers: Optional[Mapping[str, str]] = None,
) -> FetchResult:
    """Descàrrega amb el binari `curl` del sistema llegint codi HTTP real.

    Retorna status HTTP, error classificat (`blocked`/`rate_limited`/`http_error`)
    i `Retry-After` quan n'hi ha. Compatible amb mocks de test que retornen
    `stdout` pla sense marcador d'estat.
    """
    started = time.monotonic()
    cmd = [
        _CURL_BIN, "-s", "--max-time", str(int(timeout)),
        "-A", user_agent, "--compressed", "-D", "-",
        "-w", f"\n{_CURL_STATUS_MARKER}%{{http_code}}",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
    cmd.append(url)

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout + 5,
        )
    except subprocess.TimeoutExpired:
        return FetchResult(url, transport="curl", error="timeout",
                           elapsed_ms=int((time.monotonic() - started) * 1000))
    except OSError:
        return FetchResult(url, transport="curl", error="network",
                           elapsed_ms=int((time.monotonic() - started) * 1000))
    elapsed = int((time.monotonic() - started) * 1000)
    if proc.returncode == 28:   # curl: timeout
        return FetchResult(url, transport="curl", error="timeout", elapsed_ms=elapsed)
    if proc.returncode != 0:
        return FetchResult(url, transport="curl", error="network", elapsed_ms=elapsed)

    raw_out = proc.stdout or ""
    status = 200
    text = raw_out
    marker_idx = raw_out.rfind(f"\n{_CURL_STATUS_MARKER}")
    if marker_idx != -1:
        status_part = raw_out[marker_idx + len(f"\n{_CURL_STATUS_MARKER}"):].strip()
        text = raw_out[:marker_idx]
        if status_part.isdigit():
            parsed_status = int(status_part)
            if parsed_status > 0:
                status = parsed_status

    response_headers = {}
    while re.match(r"^HTTP/\S+ \d{3}\b", text):
        separator = re.search(r"\r?\n\r?\n", text)
        if not separator:
            break
        headers, body = text[:separator.start()], text[separator.end():]
        response_headers = {}
        for line in headers.splitlines()[1:]:
            name, separator, value = line.partition(":")
            if separator:
                response_headers[name.strip().lower()] = value.strip()
        text = body
    status_err = _classify_status(status)
    if status_err == "rate_limited":
        m_ra = _RETRY_AFTER_LINE_RE.search(text[:2000])
        ra = _retry_after(response_headers)
        if ra is None and m_ra:
            ra = float(m_ra.group(1))
        return FetchResult(url, status=status, text=text, retry_after=ra,
                           bytes_transferred=len(text.encode("utf-8")),
                           transport="curl", error="rate_limited", elapsed_ms=elapsed)
    if status_err is not None:
        return FetchResult(url, status=status, text=text,
                           bytes_transferred=len(text.encode("utf-8")),
                           transport="curl", error=status_err, elapsed_ms=elapsed)

    lower = text[:4000].lower()
    if any(marker in lower for marker in _BLOCK_MARKERS):
        return FetchResult(url, status=status, text=text, transport="curl",
                           error="blocked", elapsed_ms=elapsed)
    if not text:
        return FetchResult(url, status=status, transport="curl", error="network", elapsed_ms=elapsed)
    return FetchResult(url, status=status, text=text,
                       bytes_transferred=len(text.encode("utf-8")),
                       elapsed_ms=elapsed, transport="curl")
