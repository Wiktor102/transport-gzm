"""MCP server: tools, prompts, and stdio entry point.

This is the public surface for LLM agents. The contract:

* Tools take JSON-friendly arguments (snake_case, primitive types)
* Every list-returning tool accepts a ``limit`` parameter
* Every list-returning tool returns a structured object:
    ``{"count": int, "truncated": bool, "items": [...], "feed_age_seconds": float}``
  …so the agent can tell when it's been clipped and ask for more if it cares
* Errors come back as ``ToolError`` with a short, actionable message —
  never a 10-line stack trace
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    TextContent,
    Tool,
)

from .client import FeedError, GZMClient
from .config import Config
from .static_data import (
    StaticDataError,
    StaticDataProvider,
    fetch_sdip_departures,
)

logger = logging.getLogger(__name__)

# Long-lived static-data provider (lazily downloads + caches the GTFS zip
# and stop directory for GZM_STATIC_TTL_HOURS).
_static_provider: StaticDataProvider | None = None


def _get_static_provider() -> StaticDataProvider:
    global _static_provider
    if _static_provider is None:
        _static_provider = StaticDataProvider()
    return _static_provider


async def _resolve_trip_static(trip_id: str | None) -> dict[str, Any] | None:
    if not trip_id:
        return None
    try:
        return await _get_static_provider().resolve_trip(trip_id)
    except StaticDataError:
        return None


# --------------------------------------------------------------------------- #
# Tool metadata
# --------------------------------------------------------------------------- #


TOOLS: list[Tool] = [
    Tool(
        name="health",
        description=(
            "Check whether the GZM live transit feed is reachable and report "
            "how old it is. Call this first if a query seems to return empty "
            "results — it can distinguish 'no vehicles right now' from "
            "'upstream is down'."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="feed_summary",
        description=(
            "Get the current counts of vehicles, trip updates and alerts in "
            "the live feed. Cheap; does not return full payloads."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="vehicles",
        description=(
            "List live vehicle positions (buses, trams, trains) currently "
            "running. Use this when the user asks 'what's running', "
            "'where is line X', or 'find a bus to Y'. "
            "Returns up to `limit` vehicles, newest first by timestamp."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "route_id": {
                    "type": "string",
                    "description": (
                        "Filter by GTFS route id (e.g. '6', 'T2', 'M104'). "
                        "Exact match — case sensitive."
                    ),
                },
                "stop_id": {
                    "type": "string",
                    "description": (
                        "Filter by the stop the vehicle is currently at, "
                        "incoming to, or in transit to. Exact match."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Maximum number of vehicles to return (default 200).",
                },
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="vehicle_by_id",
        description=(
            "Get a single vehicle's current position by its vehicle id "
            "or label (e.g. fleet number painted on the bus, or the "
            "entity id from a previous vehicles() call)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "vehicle_id": {
                    "type": "string",
                    "description": "Vehicle label, internal id, or entity id.",
                },
            },
            "required": ["vehicle_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="trip_updates",
        description=(
            "List live trip updates: scheduled vs predicted arrival times "
            "and any stop-skips. Use this for 'is line 6 delayed', "
            "'what time does the next bus arrive', or 'is stop X skipped'."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "route_id": {"type": "string", "description": "Filter by GTFS route id."},
                "stop_id": {
                    "type": "string",
                    "description": "Filter to trips that touch this stop.",
                },
                "trip_id": {"type": "string", "description": "Filter to one specific trip."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Maximum number of trips to return (default 200).",
                },
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="next_departures",
        description=(
            "Get the LIVE departure board for a stop — real predicted "
            "departures in minutes from GZM's official passenger information "
            "system (SDIP), exactly what the stop displays show. Use "
            "search_stops first to get the stop's rj_stop_id. Optionally "
            "filter by line."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "stop_id": {
                    "type": "string",
                    "description": (
                        "Stop id: preferably rj_stop_id from search_stops; a "
                        "GTFS stop_id is also accepted and mapped to the "
                        "nearest pole."
                    ),
                },
                "line": {
                    "type": "string",
                    "description": "Optional: only departures of this line (e.g. 'T15').",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum departures to return (default 20).",
                },
            },
            "required": ["stop_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="search_stops",
        description=(
            "Find transit stops by name, e.g. 'Sosnowiec Dworzec' or 'Katowice "
            "Rynek'. Returns stop ids (rj_stop_id for next_departures and "
            "gtfs_stop_id for schedule lookups) with coordinates. Match is "
            "case-insensitive substring."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Part of the stop name (min 2 characters).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum stops to return (default 20).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="alerts",
        description=(
            "List active service alerts (planned works, delays, detours, "
            "stop closures). Use this for 'is the tram line broken?', "
            "'any works today?', 'why is my bus late?'."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "route_id": {"type": "string", "description": "Only alerts affecting this route."},
                "stop_id": {"type": "string", "description": "Only alerts affecting this stop."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "description": "Maximum alerts to return (default 100).",
                },
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="alert_by_id",
        description=(
            "Get a single alert by entity id (e.g. from a previous alerts() "
            "result)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "alert_id": {"type": "string", "description": "Entity id of the alert."},
            },
            "required": ["alert_id"],
            "additionalProperties": False,
        },
    ),
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _ok(payload: dict[str, Any]) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))]


def _err(message: str) -> list[TextContent]:
    """Return a structured error response (NOT an exception, which the
    MCP SDK turns into a generic 'tool execution failed')."""
    return [TextContent(type="text", text=json.dumps({"error": message}, ensure_ascii=False))]


def _envelope(items: list[Any], total: int, limit: int, feed_age: float) -> dict[str, Any]:
    return {
        "count": len(items),
        "total_available": total,
        "truncated": len(items) < total,
        "limit": limit,
        "feed_age_seconds": round(feed_age, 1),
        "items": items,
    }


# --------------------------------------------------------------------------- #
# Tool handlers
# --------------------------------------------------------------------------- #


async def _tool_health(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    try:
        bundle = await client.get_feed(force=True)
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    return _ok(
        {
            "ok": True,
            "feed_timestamp": bundle.feed_timestamp,
            "fetched_at": bundle.fetched_at,
            "age_seconds": round(bundle.age_seconds, 1),
            "raw_size_bytes": bundle.raw_size_bytes,
            "counts": {
                "vehicles": len(bundle.vehicle),
                "trip_updates": len(bundle.trip_update),
                "alerts": len(bundle.alert),
            },
        }
    )


async def _tool_feed_summary(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    try:
        bundle = await client.get_feed()
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    return _ok(
        {
            "vehicles": len(bundle.vehicle),
            "trip_updates": len(bundle.trip_update),
            "alerts": len(bundle.alert),
            "feed_age_seconds": round(bundle.age_seconds, 1),
        }
    )


async def _tool_vehicles(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    cfg = Config.from_env()
    try:
        feed = await client.get_feed()
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    limit = min(int(args.get("limit") or cfg.max_vehicles), 1000)
    route_id = args.get("route_id")
    stop_id = args.get("stop_id")

    # The RT feed carries no route_id on trip descriptors; resolve each
    # vehicle's line number from static GTFS via trip_id.
    provider = _get_static_provider()
    try:
        index = await provider.get_index()
    except StaticDataError as exc:
        return _err(f"static GTFS unavailable: {exc}")

    def _route_of(v: dict[str, Any]) -> tuple[str | None, str | None]:
        """Return (gtfs_route_id, route_short_name) for a vehicle."""
        trip = v.get("trip") or {}
        t = index.trips.get(trip.get("trip_id") or "")
        if not t:
            return None, None
        r = index.routes.get(t["route_id"], {})
        return t["route_id"], r.get("short_name")

    out: list[dict[str, Any]] = []
    total = 0
    for v in feed.vehicle:
        gtfs_route, short = _route_of(v)
        total += 1
        if route_id and short != route_id and gtfs_route != route_id:
            continue
        if stop_id and v.get("stop_id") != stop_id:
            continue
        enriched = dict(v)
        enriched["route_id"] = gtfs_route
        enriched["route_short_name"] = short
        out.append(enriched)
        if len(out) >= limit:
            break
    env = _envelope(out, total=total, limit=limit, feed_age=feed.age_seconds)
    env["static_feed_version"] = index.feed_version
    return _ok(env)


async def _tool_vehicle_by_id(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    vid = args.get("vehicle_id")
    if not isinstance(vid, str) or not vid:
        return _err("vehicle_id is required")
    try:
        v = await client.get_vehicle(vid)
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    if v is None:
        return _err(f"vehicle {vid!r} not found in current feed")
    static = await _resolve_trip_static((v.get("trip") or {}).get("trip_id"))
    if static:
        v = dict(v)
        v["static_trip"] = static
    return _ok(v)


async def _tool_trip_updates(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    cfg = Config.from_env()
    try:
        feed = await client.get_feed()
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    limit = min(int(args.get("limit") or cfg.max_trips), 1000)
    route_id = args.get("route_id")
    stop_id = args.get("stop_id")
    trip_id = args.get("trip_id")
    out: list[dict[str, Any]] = []
    for tu in feed.trip_update:
        trip = tu.get("trip") or {}
        if route_id and trip.get("route_id") != route_id:
            continue
        if trip_id and trip.get("trip_id") != trip_id:
            continue
        if stop_id and not any(s.get("stop_id") == stop_id for s in tu.get("stop_time_updates", [])):
            continue
        out.append(tu)
        if len(out) >= limit:
            break
    return _ok(_envelope(out, total=len(feed.trip_update), limit=limit, feed_age=feed.age_seconds))


async def _tool_next_departures(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    """Live departure board from GZM's own SDIP (real-time passenger info).

    Accepts either an rj/SDIP stop id (from search_stops) or a GTFS stop_id
    (mapped to the nearest directory pole).
    """
    stop_id = args.get("stop_id")
    if not isinstance(stop_id, str) or not stop_id:
        return _err("stop_id is required")
    limit = min(int(args.get("limit") or 20), 100)
    provider = _get_static_provider()
    try:
        index = await provider.get_index()
    except StaticDataError as exc:
        return _err(f"static data unavailable: {exc}")

    entry = index.directory.get(stop_id)
    if entry is None:
        # maybe a GTFS stop id was passed — find the closest directory pole
        gtfs_stop = index.stops.get(stop_id)
        if gtfs_stop is None:
            return _err(
                f"stop {stop_id!r} unknown. Use the search_stops tool to find "
                "stop ids by name."
            )
        best = None
        for e in index.directory.values():
            d = (e.lat - gtfs_stop["lat"]) ** 2 + (e.lon - gtfs_stop["lon"]) ** 2
            if best is None or d < best[0]:
                best = (d, e)
        if best is None:
            return _err("no SDIP stops available for mapping")
        entry = best[1]

    cfg = Config.from_env()
    try:
        board = await fetch_sdip_departures(provider._http, cfg.sdip_base_url, entry.rj_stop_id)
    except StaticDataError as exc:
        return _err(str(exc))

    deps = board["departures"]
    if args.get("line"):
        deps = [d for d in deps if d["line"] == args["line"]]
    return _ok(
        {
            "stop": {
                "rj_stop_id": entry.rj_stop_id,
                "name": entry.name,
                "lat": entry.lat,
                "lon": entry.lon,
                "gtfs_stop_id": entry.gtfs_stop_id,
            },
            "data_updated": board["updated"],
            "count": len(deps[:limit]),
            "items": deps[:limit],
        }
    )


async def _tool_search_stops(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    query = args.get("query")
    if not isinstance(query, str) or len(query.strip()) < 2:
        return _err("query is required (min 2 characters)")
    limit = min(int(args.get("limit") or 20), 100)
    provider = _get_static_provider()
    try:
        hits = await provider.search_stops(query.strip(), limit=limit)
    except StaticDataError as exc:
        return _err(f"static data unavailable: {exc}")
    items = [
        {
            "rj_stop_id": h.rj_stop_id,
            "gtfs_stop_id": h.gtfs_stop_id,
            "name": h.name,
            "lat": h.lat,
            "lon": h.lon,
        }
        for h in hits
    ]
    return _ok({"count": len(items), "query": query.strip(), "items": items})


async def _tool_alerts(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    cfg = Config.from_env()
    try:
        feed = await client.get_feed()
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    limit = min(int(args.get("limit") or cfg.max_alerts), 500)
    route_id = args.get("route_id")
    stop_id = args.get("stop_id")
    out: list[dict[str, Any]] = []
    for a in feed.alert:
        informed = a.get("informed") or []
        if route_id or stop_id:
            if informed:
                match = False
                for sel in informed:
                    if route_id and sel.get("route_id") == route_id:
                        match = True
                    if stop_id and sel.get("stop_id") == stop_id:
                        match = True
                if not match:
                    continue
        out.append(a)
        if len(out) >= limit:
            break
    return _ok(_envelope(out, total=len(feed.alert), limit=limit, feed_age=feed.age_seconds))


async def _tool_alert_by_id(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    aid = args.get("alert_id")
    if not isinstance(aid, str) or not aid:
        return _err("alert_id is required")
    try:
        a = await client.get_alert(aid)
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    if a is None:
        return _err(f"alert {aid!r} not found in current feed")
    return _ok(a)


TOOL_HANDLERS = {
    "health": _tool_health,
    "feed_summary": _tool_feed_summary,
    "vehicles": _tool_vehicles,
    "vehicle_by_id": _tool_vehicle_by_id,
    "trip_updates": _tool_trip_updates,
    "next_departures": _tool_next_departures,
    "search_stops": _tool_search_stops,
    "alerts": _tool_alerts,
    "alert_by_id": _tool_alert_by_id,
}


# --------------------------------------------------------------------------- #
# Server wiring
# --------------------------------------------------------------------------- #


def build_server(config: Config | None = None) -> Server:
    """Create an MCP ``Server`` wired to a long-lived GZMClient.

    Tests can call this directly and dispatch tool calls in-process.
    """
    server = Server("transport-gzm")
    config = config or Config.from_env()
    client = GZMClient(config)

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return TOOLS

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            return _err(f"unknown tool: {name!r}")
        try:
            return await handler(client, arguments or {})
        except Exception as exc:  # noqa: BLE001
            logger.exception("tool %s failed", name)
            return _err(f"internal error in {name}: {exc!s}")

    return server


# --------------------------------------------------------------------------- #
# stdio entry point
# --------------------------------------------------------------------------- #


def _setup_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,  # NEVER stdout — that's the JSON-RPC channel
    )


async def _run() -> None:
    _setup_logging()
    server = build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    """Synchronous entry point: ``transport-gzm`` or ``python -m transport_gzm.server``."""
    import asyncio

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
