"""Static GTFS + stop-directory support for the GZM MCP.

Why this module exists
----------------------
The GZM GTFS-RT feed is live but *minimal*: trip descriptors carry only a
``trip_id`` (no route_id), and ``stop_time_update`` entries carry only relative
``delay`` values — no absolute times, no stop_ids, on any entity. Any tool that
needs "which line is this bus" or "when does the next bus arrive at stop X"
must join the RT feed against static schedule data.

Sources (both CC-BY, from otwartedane.metropoliagzm.pl):

* Static GTFS ("wersja tymczasowa" = the currently-operating schedule).
  Downloaded as a ZIP; we index stops.txt / routes.txt / trips.txt /
  stop_times.txt into memory.
* The rj.transportgzm.pl stop directory (``/api/v2/stops/data/``), which lists
  every physical stop pole with its own id space, name, and coordinates. This
  is the id space the SDIP live-departure board uses.

The two id spaces differ, so we map rj ids -> GTFS stop_ids by nearest
coordinate matching at load time (~99% within 5 m).

Everything is loaded lazily on first use and cached for ``static_ttl_hours``
(default 24 h) — GZM republishes the schedule roughly weekly.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json  # noqa: F401  (kept for parity with tests)
import logging
import math
import re
import time
import zipfile
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Config

logger = logging.getLogger(__name__)


class StaticDataError(RuntimeError):
    """Raised when static GTFS or the stop directory cannot be loaded."""


def _parse_gtfs_time(value: str) -> int | None:
    """Parse 'HH:MM:SS' (hours may exceed 23) into seconds since midnight."""
    if not value:
        return None
    parts = value.split(":")
    if len(parts) != 3:
        return None
    try:
        h, m, s = (int(p) for p in parts)
    except ValueError:
        return None
    return h * 3600 + m * 60 + s


@dataclass(slots=True)
class StopDirectoryEntry:
    rj_stop_id: str
    name: str
    lat: float
    lon: float
    gtfs_stop_id: str | None  # nearest GTFS stop within tolerance, else None


@dataclass(slots=True)
class StaticIndex:
    """In-memory indexes over static GTFS + the SDIP stop directory."""

    built_at: float
    feed_version: str

    # --- from static GTFS ---------------------------------------------------
    stops: dict[str, dict[str, Any]] = field(default_factory=dict)  # stop_id -> {name,lat,lon}
    trips: dict[str, dict[str, Any]] = field(default_factory=dict)  # trip_id -> {route_id,headsign,...}
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)  # route_id -> {short,long,type,color}
    # trip_id -> sorted [(stop_sequence, stop_id, arr_sec, dep_sec)]
    stop_times: dict[str, list[tuple[int, str, int | None, int | None]]] = field(
        default_factory=dict
    )
    # reverse index: stop_id -> set of trip_ids
    stop_trips: dict[str, set[str]] = field(default_factory=dict)

    # --- from rj/SDIP directory ---------------------------------------------
    directory: dict[str, StopDirectoryEntry] = field(default_factory=dict)

    @property
    def age_seconds(self) -> float:
        return time.time() - self.built_at


class StaticDataProvider:
    """Loads and caches static GTFS + SDIP stop directory."""

    def __init__(self, config: Config | None = None) -> None:
        self._config = config or Config.from_env()
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(120.0),
            headers={"User-Agent": self._config.user_agent},
            follow_redirects=True,
        )
        self._index: StaticIndex | None = None
        self._lock = asyncio.Lock()

    async def get_index(self) -> StaticIndex:
        async with self._lock:
            if (
                self._index is not None
                and self._index.age_seconds < self._config.static_ttl_hours * 3600
            ):
                return self._index
            self._index = await self._build()
            return self._index

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ build

    async def _download_static_zip(self) -> bytes:
        url = self._config.static_dataset_url
        logger.info("downloading static GTFS from %s", url)
        try:
            zresp = await self._http.get(url)
        except httpx.HTTPError as exc:
            raise StaticDataError(f"cannot download GTFS zip: {exc}") from exc
        if zresp.status_code != 200:
            raise StaticDataError(f"GTFS zip download returned HTTP {zresp.status_code}")
        return zresp.content

    async def _build(self) -> StaticIndex:
        zip_bytes = await self._download_static_zip()
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))

        def read_csv(name: str) -> csv.DictReader:
            # Read all bytes first: a TextIOWrapper over zf.open() can be
            # GC'd mid-iteration and raise 'I/O operation on closed file'.
            text = zf.read(name).decode("utf-8-sig")
            return csv.DictReader(io.StringIO(text))

        idx = StaticIndex(built_at=time.time(), feed_version="")
        if "feed_info.txt" in zf.namelist():
            with zf.open("feed_info.txt") as fh:
                info = next(csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig")), None)
                if info:
                    idx.feed_version = info.get("feed_version", "")

        for row in read_csv("stops.txt"):
            try:
                idx.stops[row["stop_id"]] = {
                    "name": row["stop_name"],
                    "lat": float(row["stop_lat"]),
                    "lon": float(row["stop_lon"]),
                }
            except (KeyError, ValueError):
                continue

        for row in read_csv("routes.txt"):
            idx.routes[row["route_id"]] = {
                "short_name": row.get("route_short_name") or None,
                "long_name": row.get("route_long_name") or None,
                "type": row.get("route_type"),
                "color": row.get("route_color"),
            }

        for row in read_csv("trips.txt"):
            tid = row["trip_id"]
            idx.trips[tid] = {
                "route_id": row["route_id"],
                "headsign": row.get("trip_headsign") or None,
                "short_name": row.get("trip_short_name") or None,
                "direction_id": row.get("direction_id") or None,
            }

        for row in read_csv("stop_times.txt"):
            tid = row["trip_id"]
            try:
                seq = int(row["stop_sequence"])
            except ValueError:
                continue
            entry = (
                seq,
                row["stop_id"],
                _parse_gtfs_time(row.get("arrival_time", "")),
                _parse_gtfs_time(row.get("departure_time", "")),
            )
            idx.stop_times.setdefault(tid, []).append(entry)
            idx.stop_trips.setdefault(row["stop_id"], set()).add(tid)

        for lst in idx.stop_times.values():
            lst.sort(key=lambda e: e[0])

        # --- rj stop directory + coordinate matching -------------------------
        dir_resp = await self._http.get(self._config.stop_directory_url)
        if dir_resp.status_code != 200:
            raise StaticDataError(
                f"stop directory returned HTTP {dir_resp.status_code}"
            )
        gtfs_items = [(sid, s["lat"], s["lon"]) for sid, s in idx.stops.items()]
        meters_per_deg = 111_320.0
        tol = self._config.coord_match_tolerance_m
        for lat, lon, rawname, sid in dir_resp.json():
            name = rawname.replace("\n", " ").strip()
            best_d, best_sid = math.inf, None
            for gsid, glat, glon in gtfs_items:
                d = (lat - glat) ** 2 + (lon - glon) ** 2
                if d < best_d:
                    best_d = d
                    best_sid = gsid
            meters = math.sqrt(best_d) * meters_per_deg
            idx.directory[sid] = StopDirectoryEntry(
                rj_stop_id=sid,
                name=name,
                lat=lat,
                lon=lon,
                gtfs_stop_id=best_sid if meters <= tol else None,
            )

        matched = sum(1 for e in idx.directory.values() if e.gtfs_stop_id)
        logger.info(
            "static index built: %s | stops=%d trips=%d routes=%d sdip_stops=%d (matched %d)",
            idx.feed_version,
            len(idx.stops),
            len(idx.trips),
            len(idx.routes),
            len(idx.directory),
            matched,
        )
        return idx

    # ----------------------------------------------------------------- lookups

    async def resolve_trip(self, trip_id: str) -> dict[str, Any] | None:
        idx = await self.get_index()
        t = idx.trips.get(trip_id)
        if not t:
            return None
        route = idx.routes.get(t["route_id"], {})
        return {
            **t,
            "route_short_name": route.get("short_name"),
            "route_long_name": route.get("long_name"),
            "route_type": route.get("type"),
        }

    async def search_stops(self, query: str, *, limit: int = 20) -> list[StopDirectoryEntry]:
        idx = await self.get_index()
        q = query.casefold()
        hits = [e for e in idx.directory.values() if q in e.name.casefold()]
        hits.sort(key=lambda e: e.name)
        return hits[:limit]


# --------------------------------------------------------------------------- #
# SDIP live departure board (rj.transportgzm.pl)
# --------------------------------------------------------------------------- #

_SDIP_ROW = re.compile(
    r"<tr>\s*<td[^>]*>\s*(?:<strong>)?([^<]+?)(?:</strong>)?\s*</td>"
    r"\s*<td>([^<]*?)\s*</td>"
    r"\s*<td>\s*(.*?)\s*</td>",
    re.S,
)


def parse_sdip_board(html: str) -> dict[str, Any]:
    """Parse the rj.transportgzm.pl SDIP departures table into plain rows."""
    rows: list[dict[str, Any]] = []
    for line, direction, when in _SDIP_ROW.findall(html):
        minutes = None
        mmin = re.search(r"(\d+)\s*min", when)
        if mmin:
            minutes = int(mmin.group(1))
        rows.append(
            {
                "line": line.strip(),
                "direction": direction.strip(),
                "minutes": minutes,
                "raw": re.sub(r"\s+", " ", when),
            }
        )
    updated = re.search(r"Aktualizacja danych:\s*([^<\n]+)", html)
    return {
        "updated": updated.group(1).strip() if updated else None,
        "departures": rows,
    }


async def fetch_sdip_departures(
    client: httpx.AsyncClient, url_base: str, rj_stop_id: str
) -> dict[str, Any]:
    url = f"{url_base}/sdip/table/{rj_stop_id}/v2/"
    resp = await client.get(url)
    if resp.status_code != 200:
        raise StaticDataError(
            f"SDIP board HTTP {resp.status_code} for stop {rj_stop_id}"
        )
    return parse_sdip_board(resp.text)
