"""Async GTFS-RT client for the GZM (Silesian Metropolis) public feed.

Fetches protobuf feeds, decodes them with Google's official
``gtfs-realtime-bindings`` library, and exposes them as plain dicts.

This module is HTTP-/transport-only — it knows nothing about MCP.
The tool layer (``server.py``) decides which fields the agent sees.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from google.transit import gtfs_realtime_pb2 as gtfsrt

from .config import Config

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class FeedError(RuntimeError):
    """Raised when the upstream feed cannot be fetched or decoded."""


# --------------------------------------------------------------------------- #
# Cached feed bundle
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class FeedBundle:
    """A single, consistent snapshot of the upstream feed."""

    fetched_at: float  # wall-clock seconds
    feed_timestamp: int  # upstream-reported timestamp (epoch seconds)
    raw_size_bytes: dict[str, int] = field(default_factory=dict)
    vehicle: list[dict[str, Any]] = field(default_factory=list)
    trip_update: list[dict[str, Any]] = field(default_factory=list)
    alert: list[dict[str, Any]] = field(default_factory=list)

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.fetched_at)


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


class GZMClient:
    """Async client for the GZM GTFS-RT feed with a small in-process cache.

    The cache is per-instance and intentionally simple: we never share state
    between MCP tool calls in a way that could violate MCP's expectations
    (the cache lives only on the long-lived server object).
    """

    def __init__(self, config: Config | None = None) -> None:
        self._config = config or Config.from_env()
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(self._config.http_timeout),
            headers={"User-Agent": self._config.user_agent},
            http2=False,
        )
        self._lock = asyncio.Lock()
        self._bundle: FeedBundle | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "GZMClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ fetch

    async def get_feed(self, *, force: bool = False) -> FeedBundle:
        """Return a (cached) feed bundle.

        On cache miss / expiry the call is serialized through an asyncio
        lock so concurrent tool calls in the same agent turn share one
        upstream request.
        """
        async with self._lock:
            if (
                not force
                and self._bundle is not None
                and self._bundle.age_seconds < self._config.cache_ttl
            ):
                return self._bundle

            bundle = await self._fetch_all()
            self._bundle = bundle
            logger.debug(
                "fetched GZM feed: %d vehicles, %d trip_updates, %d alerts "
                "(upstream_ts=%d, age=%ds)",
                len(bundle.vehicle),
                len(bundle.trip_update),
                len(bundle.alert),
                bundle.feed_timestamp,
                int(bundle.age_seconds),
            )
            return bundle

    async def _fetch_all(self) -> FeedBundle:
        """Fetch ``/all`` once and split into per-kind lists."""
        url = f"{self._config.feed_base_url}/all"
        try:
            resp = await self._http.get(url)
        except httpx.HTTPError as exc:
            raise FeedError(f"upstream fetch failed: {exc!s}") from exc

        if resp.status_code != 200:
            raise FeedError(
                f"upstream returned HTTP {resp.status_code} for /all "
                f"({len(resp.content)} bytes)"
            )

        msg = gtfsrt.FeedMessage()
        try:
            msg.ParseFromString(resp.content)
        except Exception as exc:  # noqa: BLE001
            raise FeedError(f"failed to decode /all protobuf: {exc!s}") from exc

        return split_feed_message(msg, raw_size={"/all": len(resp.content)})

    # ----------------------------------------------------------------- vehicle

    async def get_vehicles(
        self, *, route_id: str | None = None, stop_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Convenience filter over the live vehicle list."""
        feed = await self.get_feed()
        out: list[dict[str, Any]] = []
        for v in feed.vehicle:
            if route_id and (v.get("trip") or {}).get("route_id") != route_id:
                continue
            if stop_id and v.get("stop_id") != stop_id:
                continue
            out.append(v)
            if len(out) >= limit:
                break
        return out

    async def get_vehicle(self, vehicle_id: str) -> dict[str, Any] | None:
        """Return one vehicle entity by id (label or internal id)."""
        feed = await self.get_feed()
        for v in feed.vehicle:
            if v.get("vehicle_id") == vehicle_id or v.get("entity_id") == vehicle_id:
                return v
        return None

    # ------------------------------------------------------------------ trips

    async def get_trip_updates(
        self,
        *,
        route_id: str | None = None,
        stop_id: str | None = None,
        trip_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        feed = await self.get_feed()
        out: list[dict[str, Any]] = []
        for tu in feed.trip_update:
            if route_id and (tu.get("trip") or {}).get("route_id") != route_id:
                continue
            if trip_id and (tu.get("trip") or {}).get("trip_id") != trip_id:
                continue
            if stop_id:
                if not any(s.get("stop_id") == stop_id for s in tu.get("stop_time_updates", [])):
                    continue
            out.append(tu)
            if len(out) >= limit:
                break
        return out

    async def get_next_arrivals(
        self,
        stop_id: str,
        *,
        route_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return upcoming arrivals at ``stop_id`` (across all trips touching it)."""
        feed = await self.get_feed()
        rows: list[dict[str, Any]] = []
        now = int(time.time())
        for tu in feed.trip_update:
            trip = tu.get("trip") or {}
            if route_id and trip.get("route_id") != route_id:
                continue
            for stu in tu.get("stop_time_updates", []):
                if stu.get("stop_id") != stop_id:
                    continue
                arr = stu.get("arrival") or {}
                dep = stu.get("departure") or {}
                t = arr.get("time") or dep.get("time")
                delay = arr.get("delay")
                if delay is None:
                    delay = dep.get("delay")
                rows.append(
                    {
                        "stop_id": stop_id,
                        "stop_sequence": stu.get("stop_sequence"),
                        "trip_id": trip.get("trip_id"),
                        "route_id": trip.get("route_id"),
                        "direction_id": trip.get("direction_id"),
                        "schedule_relationship": stu.get("schedule_relationship"),
                        "arrival_time": t,
                        "arrival_delay": delay,
                        "arrival_uncertainty": arr.get("uncertainty") or dep.get("uncertainty"),
                        "minutes_from_now": (
                            round((t - now) / 60, 1) if isinstance(t, int) else None
                        ),
                    }
                )
        rows.sort(key=lambda r: r["arrival_time"] if isinstance(r["arrival_time"], int) else 0)
        return rows[:limit]

    # ----------------------------------------------------------------- alerts

    async def get_alerts(
        self, *, route_id: str | None = None, stop_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        feed = await self.get_feed()
        out: list[dict[str, Any]] = []
        for a in feed.alert:
            if route_id or stop_id:
                informed = a.get("informed") or []
                if not _alert_informs(informed, route_id=route_id, stop_id=stop_id):
                    continue
            out.append(a)
            if len(out) >= limit:
                break
        return out

    async def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        feed = await self.get_feed()
        for a in feed.alert:
            if a.get("entity_id") == alert_id:
                return a
        return None


# --------------------------------------------------------------------------- #
# Pure-function decoder
# --------------------------------------------------------------------------- #


def _enum_name(enum_type: Any, enum_value: Any) -> str:
    """Return the symbolic name of a protobuf enum value (or '<UNKNOWN:3>').

    In ``gtfs-realtime-bindings`` 1.x the enum value is a plain ``int`` and
    ``.Name()`` must be called on the descriptor type, not the value itself.
    """
    try:
        return enum_type.Name(int(enum_value))
    except (ValueError, AttributeError, TypeError):
        return f"<UNKNOWN:{int(enum_value)}>"


def _position_to_dict(pos: Any) -> dict[str, Any] | None:
    if not pos.HasField("latitude") and not pos.HasField("longitude"):
        return None
    return {
        "latitude": pos.latitude if pos.HasField("latitude") else None,
        "longitude": pos.longitude if pos.HasField("longitude") else None,
        "bearing": pos.bearing if pos.HasField("bearing") else None,
        "speed_mps": pos.speed if pos.HasField("speed") else None,
    }


def _trip_descriptor_to_dict(td: Any) -> dict[str, Any]:
    return {
        "trip_id": td.trip_id or None,
        "route_id": td.route_id or None,
        "direction_id": td.direction_id if td.HasField("direction_id") else None,
        "start_time": td.start_time or None,
        "start_date": td.start_date or None,
        "schedule_relationship": _enum_name(gtfsrt.TripDescriptor.ScheduleRelationship, td.schedule_relationship),
    }


def _vehicle_descriptor_to_dict(vd: Any) -> dict[str, Any]:
    if not vd.HasField("id") and not vd.HasField("label"):
        return {"id": None, "label": None}
    return {
        "id": vd.id or None,
        "label": vd.label or None,
    }


def _stop_time_event_to_dict(ev: Any) -> dict[str, Any] | None:
    if ev is None or (not ev.HasField("time") and not ev.HasField("delay")):
        return None
    return {
        "time": ev.time if ev.HasField("time") else None,
        "delay": ev.delay if ev.HasField("delay") else None,
        "uncertainty": ev.uncertainty if ev.HasField("uncertainty") else None,
    }


def _stop_time_update_to_dict(stu: Any) -> dict[str, Any]:
    return {
        "stop_sequence": stu.stop_sequence if stu.HasField("stop_sequence") else None,
        "stop_id": stu.stop_id or None,
        "arrival": _stop_time_event_to_dict(stu.arrival) if stu.HasField("arrival") else None,
        "departure": _stop_time_event_to_dict(stu.departure) if stu.HasField("departure") else None,
        "schedule_relationship": _enum_name(
            gtfsrt.TripUpdate.StopTimeUpdate.ScheduleRelationship, stu.schedule_relationship
        ),
    }


def _translated_string_to_dict(ts: Any) -> str | None:
    """Flatten a TranslatedString to a single human-readable string."""
    if not ts.translation:
        return None
    # Pick the first translation; GTFS-RT allows multiple locales
    t = ts.translation[0]
    return t.text or None


def _entity_selector_to_dict(es: Any) -> dict[str, Any]:
    return {
        "agency_id": es.agency_id or None,
        "route_id": es.route_id or None,
        "route_type": es.route_type if es.HasField("route_type") else None,
        "stop_id": es.stop_id or None,
        "trip_id": es.trip.trip_id or None if es.HasField("trip") else None,
    }


def _alert_informs(
    informed: list[dict[str, Any]],
    *,
    route_id: str | None = None,
    stop_id: str | None = None,
) -> bool:
    if not informed:
        # An alert with no informed_entity affects the whole network → match
        return True
    for sel in informed:
        if route_id and sel.get("route_id") == route_id:
            return True
        if stop_id and sel.get("stop_id") == stop_id:
            return True
    return False


# --------------------------------------------------------------------------- #
# Top-level decoder
# --------------------------------------------------------------------------- #


_ENTITY_KINDS = ("trip_update", "vehicle", "alert", "shape", "stop", "trip_modifications")


def _entity_kind(entity: Any) -> str | None:
    """Return which oneof branch of a FeedEntity is set, or None.

    Works across gtfs-realtime-bindings 1.x where the oneof is unnamed
    (so ``WhichOneof('data')`` would fail). We just probe each field.
    """
    for k in _ENTITY_KINDS:
        try:
            if entity.HasField(k):
                return k
        except ValueError:
            continue
    return None


def split_feed_message(
    msg: gtfsrt.FeedMessage, *, raw_size: dict[str, int] | None = None
) -> FeedBundle:
    """Convert a protobuf ``FeedMessage`` into a ``FeedBundle`` of plain dicts.

    Pure function — no I/O. Useful for tests with a known protobuf blob.
    """
    vehicles: list[dict[str, Any]] = []
    trip_updates: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []

    for entity in msg.entity:
        kind = _entity_kind(entity)
        if kind == "vehicle":
            v = entity.vehicle
            vehicles.append(
                {
                    "entity_id": entity.id,
                    "vehicle_id": (v.vehicle.label or v.vehicle.id) if v.HasField("vehicle") else None,
                    "trip": _trip_descriptor_to_dict(v.trip) if v.HasField("trip") else None,
                    "position": _position_to_dict(v.position),
                    "current_stop_sequence": (
                        v.current_stop_sequence if v.HasField("current_stop_sequence") else None
                    ),
                    "stop_id": v.stop_id or None,
                    "current_status": _enum_name(gtfsrt.VehiclePosition.VehicleStopStatus, v.current_status),
                    "timestamp": v.timestamp if v.HasField("timestamp") else None,
                    "congestion_level": _enum_name(gtfsrt.VehiclePosition.CongestionLevel, v.congestion_level),
                    "occupancy_status": _enum_name(gtfsrt.VehiclePosition.OccupancyStatus, v.occupancy_status),
                }
            )
        elif kind == "trip_update":
            tu = entity.trip_update
            trip_updates.append(
                {
                    "entity_id": entity.id,
                    "trip": _trip_descriptor_to_dict(tu.trip) if tu.HasField("trip") else None,
                    "vehicle": _vehicle_descriptor_to_dict(tu.vehicle) if tu.HasField("vehicle") else None,
                    "timestamp": tu.timestamp if tu.HasField("timestamp") else None,
                    "delay": tu.delay if tu.HasField("delay") else None,
                    "stop_time_updates": [_stop_time_update_to_dict(s) for s in tu.stop_time_update],
                }
            )
        elif kind == "alert":
            a = entity.alert
            alerts.append(
                {
                    "entity_id": entity.id,
                    "active_period": [
                        {
                            "start": p.start if p.HasField("start") else None,
                            "end": p.end if p.HasField("end") else None,
                        }
                        for p in a.active_period
                    ],
                    "informed": [_entity_selector_to_dict(e) for e in a.informed_entity],
                    "cause": _enum_name(gtfsrt.Alert.Cause, a.cause),
                    "effect": _enum_name(gtfsrt.Alert.Effect, a.effect),
                    "url": _translated_string_to_dict(a.url),
                    "header": _translated_string_to_dict(a.header_text),
                    "description": _translated_string_to_dict(a.description_text),
                }
            )

    return FeedBundle(
        fetched_at=time.time(),
        feed_timestamp=msg.header.timestamp if msg.header.HasField("timestamp") else 0,
        raw_size_bytes=raw_size or {},
        vehicle=vehicles,
        trip_update=trip_updates,
        alert=alerts,
    )
