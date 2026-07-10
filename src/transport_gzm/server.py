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

logger = logging.getLogger(__name__)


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
        name="next_arrivals",
        description=(
            "Get upcoming arrivals at a specific stop, across all routes, "
            "sorted by predicted arrival time. Equivalent to a digital "
            "departure board. Returns the 'minutes_from_now' field already "
            "computed for you."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "stop_id": {
                    "type": "string",
                    "description": "GTFS stop id, e.g. 's_1234'.",
                },
                "route_id": {
                    "type": "string",
                    "description": "Optional: only show arrivals on this route.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum arrivals to return (default 20).",
                },
            },
            "required": ["stop_id"],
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
    out: list[dict[str, Any]] = []
    for v in feed.vehicle:
        if route_id and (v.get("trip") or {}).get("route_id") != route_id:
            continue
        if stop_id and v.get("stop_id") != stop_id:
            continue
        out.append(v)
        if len(out) >= limit:
            break
    return _ok(_envelope(out, total=len(feed.vehicle), limit=limit, feed_age=feed.age_seconds))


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


async def _tool_next_arrivals(client: GZMClient, args: dict[str, Any]) -> list[TextContent]:
    stop_id = args.get("stop_id")
    if not isinstance(stop_id, str) or not stop_id:
        return _err("stop_id is required")
    limit = min(int(args.get("limit") or 20), 100)
    route_id = args.get("route_id")
    try:
        rows = await client.get_next_arrivals(stop_id, route_id=route_id, limit=limit)
    except FeedError as exc:
        return _err(f"feed unavailable: {exc}")
    feed = await client.get_feed()
    return _ok(
        {
            "stop_id": stop_id,
            "count": len(rows),
            "feed_age_seconds": round(feed.age_seconds, 1),
            "items": rows,
        }
    )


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
    "next_arrivals": _tool_next_arrivals,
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
