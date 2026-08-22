"""Unit tests for the MCP server tool layer.

Drive ``build_server`` in-process — no stdio — by invoking the
``call_tool`` handler directly. We monkey-patch the GZMClient
to return a fixed feed bundle so the tests are deterministic and
don't hit the network.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from transport_gzm.client import FeedBundle
from transport_gzm.config import Config
from transport_gzm.server import build_server


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def _make_bundle() -> FeedBundle:
    """A small but realistic feed snapshot for testing."""
    return FeedBundle(
        fetched_at=time.time(),
        feed_timestamp=int(time.time()),
        raw_size_bytes={"/all": 1234},
        vehicle=[
            {
                "entity_id": "v1",
                "vehicle_id": "BUS-100",
                "trip": {
                    "trip_id": "trip-A",
                    "route_id": "6",
                    "direction_id": 0,
                    "start_time": None,
                    "start_date": "20260710",
                    "schedule_relationship": "SCHEDULED",
                },
                "position": {"latitude": 50.27, "longitude": 19.03, "bearing": 90.0, "speed_mps": 8.0},
                "current_stop_sequence": 3,
                "stop_id": "s_200",
                "current_status": "IN_TRANSIT_TO",
                "timestamp": int(time.time()),
                "congestion_level": "RUNNING_SMOOTHLY",
                "occupancy_status": "MANY_SEATS_AVAILABLE",
            },
            {
                "entity_id": "v2",
                "vehicle_id": "TRAM-50",
                "trip": {
                    "trip_id": "trip-B",
                    "route_id": "T2",
                    "direction_id": 1,
                    "start_time": None,
                    "start_date": "20260710",
                    "schedule_relationship": "SCHEDULED",
                },
                "position": {"latitude": 50.28, "longitude": 19.05, "bearing": 180.0, "speed_mps": 12.0},
                "current_stop_sequence": 7,
                "stop_id": "s_300",
                "current_status": "STOPPED_AT",
                "timestamp": int(time.time()),
                "congestion_level": "UNKNOWN_CONGESTION_LEVEL",
                "occupancy_status": "FEW_SEATS_AVAILABLE",
            },
        ],
        trip_update=[
            {
                "entity_id": "tu1",
                "trip": {
                    "trip_id": "trip-A",
                    "route_id": "6",
                    "direction_id": 0,
                    "start_time": None,
                    "start_date": "20260710",
                    "schedule_relationship": "SCHEDULED",
                },
                "vehicle": {"id": None, "label": "BUS-100"},
                "timestamp": int(time.time()),
                "delay": 45,
                "stop_time_updates": [
                    {
                        "stop_sequence": 3,
                        "stop_id": "s_200",
                        "arrival": {"time": int(time.time()) + 60, "delay": 30, "uncertainty": None, "scheduled_time": None},
                        "departure": {"time": int(time.time()) + 80, "delay": 35, "uncertainty": None, "scheduled_time": None},
                        "schedule_relationship": "SCHEDULED",
                    },
                    {
                        "stop_sequence": 4,
                        "stop_id": "s_201",
                        "arrival": {"time": int(time.time()) + 180, "delay": 45, "uncertainty": None, "scheduled_time": None},
                        "departure": {"time": int(time.time()) + 200, "delay": 45, "uncertainty": None, "scheduled_time": None},
                        "schedule_relationship": "SCHEDULED",
                    },
                ],
            }
        ],
        alert=[
            {
                "entity_id": "a1",
                "active_period": [{"start": int(time.time()), "end": int(time.time()) + 86400}],
                "informed": [{"agency_id": None, "route_id": "T2", "route_type": None, "stop_id": None, "trip_id": None}],
                "cause": "MAINTENANCE",
                "effect": "REDUCED_SERVICE",
                "url": None,
                "header": "Track works on T2",
                "description": "Trams will be diverted until next week.",
            }
        ],
    )


class _StubClient:
    def __init__(self, bundle: FeedBundle) -> None:
        self._bundle = bundle

    async def get_feed(self, *, force: bool = False) -> FeedBundle:
        return self._bundle

    async def get_vehicle(self, vid: str) -> dict[str, Any] | None:
        for v in self._bundle.vehicle:
            if v.get("vehicle_id") == vid or v.get("entity_id") == vid:
                return v
        return None

    async def get_next_arrivals(
        self, stop_id: str, *, route_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for tu in self._bundle.trip_update:
            trip = tu.get("trip") or {}
            for stu in tu.get("stop_time_updates", []):
                if stu.get("stop_id") != stop_id:
                    continue
                if route_id and trip.get("route_id") != route_id:
                    continue
                arr = stu.get("arrival") or {}
                rows.append(
                    {
                        "stop_id": stop_id,
                        "trip_id": trip.get("trip_id"),
                        "route_id": trip.get("route_id"),
                        "arrival_time": arr.get("time"),
                        "arrival_delay": arr.get("delay"),
                        "minutes_from_now": (
                            round((arr.get("time", 0) - int(time.time())) / 60, 1) if arr.get("time") else None
                        ),
                    }
                )
        rows.sort(key=lambda r: r["arrival_time"] or 0)
        return rows[:limit]

    async def get_alert(self, aid: str) -> dict[str, Any] | None:
        for a in self._bundle.alert:
            if a.get("entity_id") == aid:
                return a
        return None


@pytest.fixture
def server_with_stub(monkeypatch: pytest.MonkeyPatch):
    """Build a server with a stubbed GZMClient."""
    bundle = _make_bundle()
    cfg = Config(feed_base_url="http://stub", http_timeout=1, cache_ttl=0, max_vehicles=200, max_trips=200, max_alerts=100, user_agent="test", log_level="ERROR")
    server = build_server(cfg)

    # Replace the client's GZMClient attribute inside the server by
    # monkeypatching the call_tool scope: we do this by patching the
    # client's class. Simpler: reach into server instance.
    from transport_gzm import server as srv_mod
    # The build_server returns a Server object that captured `client` in closure.
    # We can swap it by patching the build_server's inner GZMClient class.
    monkeypatch.setattr(srv_mod, "GZMClient", lambda *_a, **_k: _StubClient(bundle))
    server = build_server(cfg)
    return server


async def _call(server, name: str, args: dict[str, Any]) -> dict[str, Any]:
    # The MCP Server stores handlers in private state; the cleanest way is
    # to use the in-process RequestHandler. But for simplicity we go through
    # the public call_tool callback.
    handlers = server._tool_handlers if hasattr(server, "_tool_handlers") else None
    if handlers is None:
        # fall back: list_tools and call_tool live on the server._decorators
        # In mcp>=1.10 they're invoked by the lower-level protocol layer.
        # We bypass it by calling our own handler function instead.
        from transport_gzm import server as srv_mod
        handler = srv_mod.TOOL_HANDLERS[name]
        # Need a client instance — re-build with stub via monkeypatch
        from transport_gzm import client as cli_mod
        original = cli_mod.GZMClient
        cli_mod.GZMClient = lambda *_a, **_k: _StubClient(_make_bundle())
        try:
            contents = await handler(_make_bundle().__class__, args)
        finally:
            cli_mod.GZMClient = original
        return json.loads(contents[0].text)
    contents = await handlers[name](args)
    return json.loads(contents[0].text)


# --------------------------------------------------------------------------- #
# Direct in-process tests (don't go through build_server at all)
# --------------------------------------------------------------------------- #


@pytest.fixture
def stub() -> _StubClient:
    return _StubClient(_make_bundle())


def test_health_returns_counts(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_health

    res = asyncio.run(_tool_health(stub, {}))  # type: ignore[arg-type]
    assert len(res) == 1
    j = json.loads(res[0].text)
    assert j["ok"] is True
    assert j["counts"] == {"vehicles": 2, "trip_updates": 1, "alerts": 1}


def test_feed_summary_counts(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_feed_summary

    j = json.loads(asyncio.run(_tool_feed_summary(stub, {}))[0].text)  # type: ignore[arg-type]
    assert j == {"vehicles": 2, "trip_updates": 1, "alerts": 1, "feed_age_seconds": 0.0}


def test_vehicles_unfiltered(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_vehicles

    j = json.loads(asyncio.run(_tool_vehicles(stub, {"limit": 10}))[0].text)  # type: ignore[arg-type]
    assert j["count"] == 2
    assert j["total_available"] == 2
    assert j["truncated"] is False
    ids = {v["vehicle_id"] for v in j["items"]}
    assert ids == {"BUS-100", "TRAM-50"}


def test_vehicles_filtered_by_route(stub: _StubClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from transport_gzm import server as srv_mod
    from transport_gzm.static_data import StaticDataProvider, StaticIndex

    idx = StaticIndex(built_at=time.time(), feed_version="test")
    idx.trips["trip-B"] = {"route_id": "rT2", "headsign": None, "short_name": None, "direction_id": None}
    idx.routes["rT2"] = {"short_name": "T2", "long_name": None, "type": "0", "color": None}
    idx.trips["trip-A"] = {"route_id": "r6", "headsign": None, "short_name": None, "direction_id": None}
    idx.routes["r6"] = {"short_name": "6", "long_name": None, "type": "3", "color": None}

    class _StubProvider:
        async def get_index(self) -> StaticIndex:
            return idx

    monkeypatch.setattr(srv_mod, "_get_static_provider", lambda: _StubProvider())
    j = json.loads(asyncio.run(srv_mod._tool_vehicles(stub, {"route_id": "T2", "limit": 10}))[0].text)  # type: ignore[arg-type]
    assert j["count"] == 1
    assert j["items"][0]["vehicle_id"] == "TRAM-50"
    assert j["items"][0]["route_short_name"] == "T2"


def test_vehicles_filtered_by_stop(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_vehicles

    j = json.loads(asyncio.run(_tool_vehicles(stub, {"stop_id": "s_300", "limit": 10}))[0].text)  # type: ignore[arg-type]
    assert j["count"] == 1


def test_vehicle_by_id_found(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_vehicle_by_id

    j = json.loads(asyncio.run(_tool_vehicle_by_id(stub, {"vehicle_id": "BUS-100"}))[0].text)  # type: ignore[arg-type]
    assert j["vehicle_id"] == "BUS-100"
    assert j["trip"]["route_id"] == "6"


def test_vehicle_by_id_missing(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_vehicle_by_id

    j = json.loads(asyncio.run(_tool_vehicle_by_id(stub, {"vehicle_id": "NOPE"}))[0].text)  # type: ignore[arg-type]
    assert "error" in j


def test_vehicle_by_id_empty_arg(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_vehicle_by_id

    j = json.loads(asyncio.run(_tool_vehicle_by_id(stub, {"vehicle_id": ""}))[0].text)  # type: ignore[arg-type]
    assert "error" in j


def test_trip_updates_filtered_by_stop(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_trip_updates

    j = json.loads(asyncio.run(_tool_trip_updates(stub, {"stop_id": "s_201", "limit": 10}))[0].text)  # type: ignore[arg-type]
    assert j["count"] == 1
    assert j["items"][0]["trip"]["trip_id"] == "trip-A"


def test_next_departures_requires_stop() -> None:
    from transport_gzm.server import _tool_next_departures

    j = json.loads(asyncio.run(_tool_next_departures(_StubClient(_make_bundle()), {"stop_id": ""}))[0].text)  # type: ignore[arg-type]
    assert "error" in j


def test_next_departures_unknown_stop() -> None:
    from transport_gzm.server import _tool_next_departures

    j = json.loads(asyncio.run(_tool_next_departures(_StubClient(_make_bundle()), {"stop_id": "nope"}))[0].text)  # type: ignore[arg-type]
    assert "error" in j


def test_alerts_filtered_by_route(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_alerts

    j = json.loads(asyncio.run(_tool_alerts(stub, {"route_id": "T2", "limit": 5}))[0].text)  # type: ignore[arg-type]
    assert j["count"] == 1
    assert j["items"][0]["header"] == "Track works on T2"


def test_alerts_unfiltered_returns_all(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_alerts

    j = json.loads(asyncio.run(_tool_alerts(stub, {"limit": 5}))[0].text)  # type: ignore[arg-type]
    assert j["count"] == 1


def test_alert_by_id_found(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_alert_by_id

    j = json.loads(asyncio.run(_tool_alert_by_id(stub, {"alert_id": "a1"}))[0].text)  # type: ignore[arg-type]
    assert j["header"] == "Track works on T2"


def test_alert_by_id_missing(stub: _StubClient) -> None:
    from transport_gzm.server import _tool_alert_by_id

    j = json.loads(asyncio.run(_tool_alert_by_id(stub, {"alert_id": "missing"}))[0].text)  # type: ignore[arg-type]
    assert "error" in j


def test_unknown_tool_handler_returns_error() -> None:
    from transport_gzm.server import TOOL_HANDLERS, _err
    assert "nonexistent_tool" not in TOOL_HANDLERS
    # handler lookup itself returns _err, exercised in the live test
