"""Unit tests for the pure-function protobuf decoder.

These do not hit the network — they build a synthetic ``FeedMessage``
in memory, decode it through ``split_feed_message``, and assert that
the dict structure is what the MCP tool layer expects.
"""

from __future__ import annotations

import time

import pytest
from google.transit import gtfs_realtime_pb2 as gtfsrt

from transport_gzm.client import split_feed_message


def _build_feed(entities: list[gtfsrt.FeedEntity]) -> gtfsrt.FeedMessage:
    msg = gtfsrt.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.incrementality = gtfsrt.FeedHeader.FULL_DATASET
    msg.header.timestamp = int(time.time())
    msg.entity.extend(entities)
    return msg


def _make_vehicle_entity(
    entity_id: str = "veh-1",
    *,
    vehicle_label: str | None = "BR-1234",
    route_id: str | None = "6",
    trip_id: str | None = "trip-99",
    lat: float = 50.27,
    lon: float = 19.03,
    bearing: float = 90.0,
    speed: float = 5.5,
    current_status: int = gtfsrt.VehiclePosition.IN_TRANSIT_TO,
    stop_id: str | None = "s_100",
    occupancy: int = gtfsrt.VehiclePosition.MANY_SEATS_AVAILABLE,
) -> gtfsrt.FeedEntity:
    e = gtfsrt.FeedEntity()
    e.id = entity_id
    v = e.vehicle
    if trip_id or route_id:
        v.trip.trip_id = trip_id or ""
        v.trip.route_id = route_id or ""
    if vehicle_label is not None:
        v.vehicle.label = vehicle_label
    v.position.latitude = lat
    v.position.longitude = lon
    v.position.bearing = bearing
    v.position.speed = speed
    v.current_status = current_status
    v.stop_id = stop_id or ""
    v.occupancy_status = occupancy
    v.timestamp = int(time.time())
    return e


def _make_trip_update_entity(
    entity_id: str = "tu-1",
    *,
    route_id: str = "T2",
    trip_id: str = "trip-22",
    stop_updates: list[tuple[str, int, int, int]] | None = None,
) -> gtfsrt.FeedEntity:
    """``stop_updates`` is a list of (stop_id, sequence, arrival_delay, departure_delay)."""
    e = gtfsrt.FeedEntity()
    e.id = entity_id
    tu = e.trip_update
    tu.trip.trip_id = trip_id
    tu.trip.route_id = route_id
    now = int(time.time())
    for stop_id, sequence, arr_delay, dep_delay in stop_updates or [("s_200", 3, 30, 35)]:
        stu = tu.stop_time_update.add()
        stu.stop_sequence = sequence
        stu.stop_id = stop_id
        stu.arrival.time = now + 180
        stu.arrival.delay = arr_delay
        stu.departure.time = now + 200
        stu.departure.delay = dep_delay
    return e


def _make_alert_entity(
    entity_id: str = "alrt-1",
    *,
    cause: int = gtfsrt.Alert.MAINTENANCE,
    effect: int = gtfsrt.Alert.REDUCED_SERVICE,
    header: str = "Track works on line T2",
    description: str = "Trams will run on a diverted route between X and Y until 2026-08-01.",
    route_id: str | None = "T2",
) -> gtfsrt.FeedEntity:
    e = gtfsrt.FeedEntity()
    e.id = entity_id
    a = e.alert
    a.cause = cause
    a.effect = effect
    a.header_text.translation.add().text = header
    a.description_text.translation.add().text = description
    if route_id:
        a.informed_entity.add().route_id = route_id
    a.active_period.add().start = int(time.time())
    a.active_period[0].end = int(time.time()) + 86400 * 7
    return e


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


def test_empty_feed_decodes_to_empty_lists() -> None:
    msg = _build_feed([])
    bundle = split_feed_message(msg)
    assert bundle.vehicle == []
    assert bundle.trip_update == []
    assert bundle.alert == []
    assert bundle.feed_timestamp == int(bundle.fetched_at) or bundle.feed_timestamp > 0


def test_vehicle_decoded_fields() -> None:
    msg = _build_feed([_make_vehicle_entity()])
    bundle = split_feed_message(msg)
    assert len(bundle.vehicle) == 1
    v = bundle.vehicle[0]
    assert v["entity_id"] == "veh-1"
    assert v["vehicle_id"] == "BR-1234"
    assert v["trip"] == {
        "trip_id": "trip-99",
        "route_id": "6",
        "direction_id": None,
        "start_time": None,
        "start_date": None,
        "schedule_relationship": "SCHEDULED",
    }
    assert v["position"] == pytest.approx(
        {"latitude": 50.27, "longitude": 19.03, "bearing": 90.0, "speed_mps": 5.5}
    )
    assert v["stop_id"] == "s_100"
    assert v["current_status"] == "IN_TRANSIT_TO"
    assert v["occupancy_status"] == "MANY_SEATS_AVAILABLE"


def test_vehicle_status_enum_is_named() -> None:
    msg = _build_feed(
        [_make_vehicle_entity(current_status=gtfsrt.VehiclePosition.STOPPED_AT)]
    )
    bundle = split_feed_message(msg)
    assert bundle.vehicle[0]["current_status"] == "STOPPED_AT"


def test_vehicle_without_label_falls_back_to_id() -> None:
    e = _make_vehicle_entity(vehicle_label=None)
    # clear the vehicle descriptor entirely so it has neither id nor label
    e.vehicle.ClearField("vehicle")
    bundle = split_feed_message(_build_feed([e]))
    assert bundle.vehicle[0]["vehicle_id"] is None


def test_trip_update_decoded() -> None:
    msg = _build_feed(
        [
            _make_trip_update_entity(
                stop_updates=[
                    ("s_200", 3, 30, 35),
                    ("s_201", 4, 45, 45),
                ]
            )
        ]
    )
    bundle = split_feed_message(msg)
    tu = bundle.trip_update[0]
    assert tu["trip"]["route_id"] == "T2"
    assert tu["trip"]["trip_id"] == "trip-22"
    assert len(tu["stop_time_updates"]) == 2
    assert tu["stop_time_updates"][0]["stop_id"] == "s_200"
    assert tu["stop_time_updates"][0]["arrival"]["delay"] == 30
    assert tu["stop_time_updates"][0]["arrival"]["time"] is not None


def test_alert_decoded_with_translations() -> None:
    msg = _build_feed([_make_alert_entity()])
    bundle = split_feed_message(msg)
    a = bundle.alert[0]
    assert a["entity_id"] == "alrt-1"
    assert a["cause"] == "MAINTENANCE"
    assert a["effect"] == "REDUCED_SERVICE"
    assert a["header"] == "Track works on line T2"
    assert "diverted route" in (a["description"] or "")
    assert a["informed"][0]["route_id"] == "T2"
    assert a["active_period"][0]["start"] is not None
    assert a["active_period"][0]["end"] is not None


def test_unknown_enum_value_falls_back_to_int_marker() -> None:
    # In gtfs-realtime-bindings 1.x assigning an out-of-range int to an enum
    # field raises ValueError, so we can't construct such a vehicle directly.
    # We can still exercise the fallback path by calling the helper on a raw int.
    from transport_gzm.client import _enum_name
    from google.transit import gtfs_realtime_pb2 as gt
    assert _enum_name(gt.VehiclePosition.VehicleStopStatus, 9999) == "<UNKNOWN:9999>"


def test_mixed_kinds_all_decoded() -> None:
    msg = _build_feed(
        [
            _make_vehicle_entity(entity_id="v1"),
            _make_trip_update_entity(entity_id="tu1"),
            _make_alert_entity(entity_id="a1"),
        ]
    )
    bundle = split_feed_message(msg)
    assert len(bundle.vehicle) == 1
    assert len(bundle.trip_update) == 1
    assert len(bundle.alert) == 1


def test_vehicle_position_without_latlon_is_none() -> None:
    e = gtfsrt.FeedEntity()
    e.id = "no-pos"
    # set vehicle but leave position empty
    e.vehicle.vehicle.label = "X"
    bundle = split_feed_message(_build_feed([e]))
    assert bundle.vehicle[0]["position"] is None
