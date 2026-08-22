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
    # static GTFS / SDIP
    static_dataset_url: str
    stop_directory_url: str
    sdip_base_url: str
    static_ttl_hours: float
    coord_match_tolerance_m: float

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
            static_dataset_url=_env_str(
                "GZM_STATIC_DATASET_URL",
                # Daily-refreshed mirror of the official extended GTFS; this
                # variant shares the RT feed's trip-id space (verified 2026-08),
                # unlike the CKAN 'tymczasowa' dataset.
                "https://github.com/TransportGZM-GTFS-mirror/"
                "TransportGZM-GTFS-extended-ver/releases/latest/download/"
                "TransportGZM-GTFS.zip",
            ),
            stop_directory_url=_env_str(
                "GZM_STOP_DIRECTORY_URL",
                "https://rj.transportgzm.pl/api/v2/stops/data/",
            ),
            sdip_base_url=_env_str(
                "GZM_SDIP_BASE_URL",
                "https://rj.transportgzm.pl/api/-",
            ),
            static_ttl_hours=float(_env_int("GZM_STATIC_TTL_HOURS", 24)),
            coord_match_tolerance_m=float(_env_int("GZM_COORD_MATCH_TOLERANCE_M", 20)),
        )
