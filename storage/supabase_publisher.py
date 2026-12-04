"""Publicador resilient de SurebetMonitor cap a Supabase (sense quotes brutes).

Només envia:
- Oportunitats calculades (Surebets / Near-Arbs) amb tots els metadades de frescor,
  regles de liquidació, comissions, límits promocionals i enllaços.
- Estat del monitor local, heartbeat i estat dels 7 scrapers + quota MoviOdds.

Tolerància a fallades:
- Autenticació exclusiva amb compte d'agent (`SUPABASE_AGENT_EMAIL` / `SUPABASE_AGENT_PASSWORD`),
  mai amb `service_role`.
- Si Supabase no està configurat o falla temporalment, registra un avís i retorna False
  sense interrompre mai el monitoratge local ni l'emmagatzematge SQLite.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from core.config import get_env_secret
from core.schemas import utcnow
from engine.calculator import SurebetOpportunity

logger = logging.getLogger(__name__)


def serialize_opportunity(
    opp: SurebetOpportunity,
    *,
    competition: Optional[str] = None,
    leg_captured_at: Optional[Dict[str, str]] = None,
    ttl_seconds: int = 1800,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Serialitza una SurebetOpportunity al format canònic de publish_monitor_cycle."""
    now = now_utc or utcnow()
    cap_map = leg_captured_at or {}
    parts = opp.market_key.split("|", 1)[0].split(":")
    m_line = parts.pop() if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", parts[-1]) else None
    m_period = parts[-1] if len(parts) > 1 else None
    m_period = opp.market_period or m_period
    m_line = opp.market_line if opp.market_line is not None else m_line
    rules = sorted({l.settlement_rule for l in opp.legs if l.settlement_rule})
    comm_pct = round(max((l.commission_rate * 100.0 for l in opp.legs), default=0.0), 2)

    legs_payload = []
    for l in opp.legs:
        legs_payload.append(
            {
                "bookmaker": l.bookmaker,
                "selection": l.selection,
                "original_selection": l.original_selection,
                "selection_id": l.selection_id,
                "event_id": l.event_id,
                "market_id": l.market_id,
                "selection_line": (
                    float(l.selection_line) if l.selection_line is not None else
                    float(m_line) * (-1 if l.selection == "AWAY" else 1)
                    if parts[0] == "HANDICAP" and m_line is not None else None
                ),
                "outcome_label": l.outcome_label,
                "odd": l.odd,
                "url": l.url,
                "max_stake": l.max_stake,
                "commission_rate": l.commission_rate,
                "is_boosted": l.is_boosted,
                "boost_label": l.boost_label,
                "settlement_rule": l.settlement_rule,
                "source_updated_at": l.source_updated_at,
                "captured_at": l.captured_at or cap_map.get(f"{l.bookmaker}|{l.selection}"),
            }
        )

    return {
        "opportunity_key": opp.id,
        "opportunity_type": "SUREBET" if opp.roi_percent > 0.0 else "NEAR_ARB",
        "sport": opp.sport,
        "competition": competition if competition is not None else opp.competition,
        "matchup": opp.event_title,
        "market_key": opp.market_key,
        "phase": opp.phase,
        "start_time_utc": opp.start_time_utc,
        "market_period": m_period,
        "market_line": m_line,
        "net_roi_pct": round(opp.roi_percent, 4),
        "gross_margin_pct": round(opp.inverse_sum * 100.0, 4),
        "commission_deducted_pct": comm_pct,
        "settlement_rules": rules,
        "warnings": list(opp.warnings),
        "calculated_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
        "bookmakers": legs_payload,
        "is_synthetic": False,
    }


class SupabasePublisher:
    """Client HTTP lleuger i resilient per publicar estat i oportunitats a Supabase."""

    def __init__(
        self,
        *,
        url: Optional[str] = None,
        publishable_key: Optional[str] = None,
        agent_email: Optional[str] = None,
        agent_password: Optional[str] = None,
        timeout_seconds: float = 12.0,
    ):
        self.url = (url or get_env_secret("SUPABASE_URL") or "").rstrip("/")
        self.publishable_key = publishable_key or get_env_secret("SUPABASE_PUBLISHABLE_KEY") or get_env_secret("SUPABASE_ANON_KEY") or ""
        self.agent_email = agent_email or get_env_secret("SUPABASE_AGENT_EMAIL") or ""
        self.agent_password = agent_password or get_env_secret("SUPABASE_AGENT_PASSWORD") or ""
        self.timeout_seconds = timeout_seconds
        self._jwt: Optional[str] = None
        self._jwt_expires_at: float = 0.0
        self._client = httpx.Client(timeout=timeout_seconds)

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.publishable_key and self.agent_email and self.agent_password)

    def _authenticate(self) -> bool:
        if not self.is_configured:
            return False
        if self._jwt and time.monotonic() < (self._jwt_expires_at - 60.0):
            return True
        try:
            resp = self._client.post(
                f"{self.url}/auth/v1/token?grant_type=password",
                headers={
                    "apikey": self.publishable_key,
                    "Content-Type": "application/json",
                },
                json={"email": self.agent_email, "password": self.agent_password},
            )
            if resp.status_code != 200:
                logger.warning("Supabase auth fallida (HTTP %s)", resp.status_code)
                self._jwt = None
                return False
            data = resp.json()
            self._jwt = data.get("access_token")
            expires_in = float(data.get("expires_in") or 3600)
            self._jwt_expires_at = time.monotonic() + expires_in
            return bool(self._jwt)
        except Exception as exc:
            logger.warning("Supabase auth error de xarxa: %s", exc)
            self._jwt = None
            return False

    def publish_cycle(
        self,
        *,
        bookmakers_status: Dict[str, Any],
        moviodds_quota: Optional[Dict[str, Any]],
        summary: Dict[str, Any],
        opportunities: List[Dict[str, Any]],
        ttl_seconds: int = 1800,
    ) -> bool:
        """Publica l'estat del monitor i les oportunitats actives via RPC atòmic."""
        if not self.is_configured:
            return False
        if not self._authenticate():
            return False

        payload = {
            "p_bookmakers_status": bookmakers_status,
            "p_moviodds_quota": moviodds_quota or {},
            "p_summary": summary,
            "p_opportunities": opportunities,
            "p_ttl_seconds": ttl_seconds,
        }
        for attempt in range(2):
            try:
                resp = self._client.post(
                    f"{self.url}/rest/v1/rpc/publish_monitor_cycle",
                    headers={
                        "apikey": self.publishable_key,
                        "Authorization": f"Bearer {self._jwt}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                if resp.status_code == 401 and attempt == 0:
                    self._jwt = None
                    if not self._authenticate():
                        return False
                    continue
                if resp.status_code not in (200, 204):
                    logger.warning("Supabase publish_monitor_cycle HTTP %s: %s", resp.status_code, resp.text[:250])
                    return False
                s_cnt = sum(1 for o in opportunities if o.get("opportunity_type") == "SUREBET")
                n_cnt = sum(1 for o in opportunities if o.get("opportunity_type") == "NEAR_ARB")
                logger.info(
                    "publish_monitor_cycle HTTP %d: %d oportunitats enviades (surebets=%d near=%d) resp=%s",
                    resp.status_code,
                    len(opportunities),
                    s_cnt,
                    n_cnt,
                    (resp.text or "")[:300],
                )
                return True
            except Exception as exc:
                logger.warning("Supabase publish_monitor_cycle error temporal: %s", exc)
                return False
        return False

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
