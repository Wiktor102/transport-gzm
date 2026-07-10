"""Runtime configuration sourced from environment variables.

Defaults are tuned for a small, well-behaved LLM agent:

- ~10s HTTP timeout is more than enough for a public protobuf feed
- ~10s in-process cache prevents the agent from hammering the upstream
  when it iterates with several tool calls in a row
- Hard caps on list-returning tools (200/200/100) keep response payloads
  well under typical MCP message-size limits (~1MB) and LLM context budgets
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return default if raw is None or raw.strip() == "" else raw


@dataclass(frozen=True, slots=True)
class Config:
    feed_base_url: str
    http_timeout: float
    cache_ttl: float
    max_vehicles: int
    max_trips: int
    max_alerts: int
    user_agent: str
    log_level: str

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            feed_base_url=_env_str(
                "GZM_FEED_BASE_URL",
                "https://gtfsrt.transportgzm.pl:5443/gtfsrt/gzm",
            ).rstrip("/"),
            http_timeout=float(_env_int("GZM_HTTP_TIMEOUT", 10)),
            cache_ttl=float(_env_int("GZM_CACHE_TTL", 10)),
            max_vehicles=_env_int("GZM_MAX_VEHICLES", 200),
            max_trips=_env_int("GZM_MAX_TRIPS", 200),
            max_alerts=_env_int("GZM_MAX_ALERTS", 100),
            user_agent=_env_str(
                "GZM_USER_AGENT",
                "transport-gzm-mcp/0.1 (+https://github.com/Wiktor102/transport-gzm)",
            ),
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        )
