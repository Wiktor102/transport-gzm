"""Unit tests for the static GTFS / SDIP layer (no network)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from transport_gzm.config import Config
from transport_gzm.static_data import (
    StaticDataProvider,
    parse_sdip_board,
)


def _cfg() -> Config:
    return Config(
        feed_base_url="http://stub",
        http_timeout=1,
        cache_ttl=0,
        max_vehicles=200,
        max_trips=200,
        max_alerts=100,
        user_agent="test",
        log_level="ERROR",
        static_dataset_url="http://static/gtfs.zip",
        stop_directory_url="http://static/stops/data/",
        sdip_base_url="http://sdip",
        static_ttl_hours=24,
        coord_match_tolerance_m=20,
    )


_MINI_ZIP = None  # built in fixture


@pytest.fixture
def mini_zip_bytes() -> bytes:
    """A minimal but valid static GTFS zip."""
    import csv
    import io as _io
    import zipfile

    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        def add(name: str, rows: list[dict]) -> None:
            out = _io.StringIO()
            w = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
            zf.writestr(name, out.getvalue())

        zf.writestr("feed_info.txt", "feed_version\nmini-1\n")
        add(
            "stops.txt",
            [
                {"stop_id": "100", "stop_name": "Katowice Dworzec", "stop_lat": "50.2584",
                 "stop_lon": "19.0275"},
                {"stop_id": "200", "stop_name": "Sosnowiec Glowny", "stop_lat": "50.2780",
                 "stop_lon": "19.1268"},
            ],
        )
        add(
            "routes.txt",
            [{"route_id": "r1", "route_short_name": "T15", "route_long_name": "Tram 15",
              "route_type": "0"}],
        )
        add(
            "trips.txt",
            [{"trip_id": "5_999", "route_id": "r1", "trip_headsign": "Zagorze",
              "trip_short_name": "15/01", "direction_id": "0"}],
        )
        add(
            "stop_times.txt",
            [
                {"trip_id": "5_999", "arrival_time": "08:00:00", "departure_time": "08:00:00",
                 "stop_id": "200", "stop_sequence": "0"},
                {"trip_id": "5_999", "arrival_time": "08:10:00", "departure_time": "08:10:00",
                 "stop_id": "100", "stop_sequence": "1"},
            ],
        )
    return buf.getvalue()


_DIR_JSON = json.dumps(
    [
        [50.25840, 19.02750, "Katowice Dworzec \nStanowisko: 1", "700"],
        [50.27800, 19.12680, "Sosnowiec Glowny \nStanowisko: 1", "11278"],
        # a pole far from any GTFS stop:
        [49.0000, 19.5000, "Middle of Nowhere", "99999"],
    ]
)

_BOARD_HTML = """
<div>Aktualizacja danych: 22.08.2026 16:59</div>
<table>
<tr><td class="pl3"><strong>T21</strong></td><td>Tworzen</td><td>3 min</td></tr>
<tr><td class="pl3"><strong>T15</strong></td><td>Zagorze</td><td>17:25</td></tr>
</table>
"""


@respx.mock
def test_build_index_and_coordinate_match(mini_zip_bytes: bytes) -> None:
    respx.get("http://static/gtfs.zip").respond(200, content=mini_zip_bytes)
    respx.get("http://static/stops/data/").respond(200, content=_DIR_JSON.encode())

    provider = StaticDataProvider(_cfg())
    try:
        idx = asyncio.run(provider.get_index())
        assert idx.feed_version == "mini-1"
        assert set(idx.trips) == {"5_999"}
        assert idx.routes["r1"]["short_name"] == "T15"
        assert idx.stop_times["5_999"][0][2] == 8 * 3600

        d = idx.directory["11278"]
        assert d.gtfs_stop_id == "200"  # exact coords match
        assert idx.directory["99999"].gtfs_stop_id is None  # too far

        trip = asyncio.run(provider.resolve_trip("5_999"))
        assert trip["route_short_name"] == "T15"

        hits = asyncio.run(provider.search_stops("sosnowiec"))
        assert [h.rj_stop_id for h in hits] == ["11278"]
    finally:
        asyncio.run(provider.aclose())


def test_parse_sdip_board() -> None:
    board = parse_sdip_board(_BOARD_HTML)
    assert board["updated"] == "22.08.2026 16:59"
    assert len(board["departures"]) == 2
    first, second = board["departures"]
    assert first["line"] == "T21" and first["minutes"] == 3
    assert second["line"] == "T15" and second["minutes"] is None
    assert second["raw"] == "17:25"


@respx.mock
def test_fetch_sdip_departures_error() -> None:
    from transport_gzm.static_data import StaticDataError, fetch_sdip_departures

    respx.get("http://sdip/sdip/table/X/v2/").respond(404)
    async def go():
        async with httpx.AsyncClient() as client:
            await fetch_sdip_departures(client, "http://sdip", "X")

    try:
        asyncio.run(go())
        raised = False
    except StaticDataError:
        raised = True
    assert raised
