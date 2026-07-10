# Tool reference

All tools return a single `TextContent` with a JSON payload. Errors come back
as `{"error": "..."}` (not as exceptions) so the agent can act on them.

## Conventions

- All list-returning tools cap results with a `limit` parameter (default in
  the table below; max 1000 unless otherwise noted).
- All timestamps are Unix epoch **seconds** (not milliseconds).
- All coordinates are in the WGS-84 / EPSG:4326 reference system.
- Latitudes/longitudes are `float | null` — when null, the field was not
  provided in the upstream feed.
- `entity_id` is the GZM-internal string from the protobuf; `vehicle_id` is
  the public fleet label (e.g. the number painted on the bus).

---

## `health`

| Field           | Type   | Description                                      |
|-----------------|--------|--------------------------------------------------|
| —               | —      | takes no arguments                               |

**Returns**

```jsonc
{
  "ok": true,
  "feed_timestamp": 1783662632,    // upstream-reported timestamp
  "fetched_at": 1783662635.07,     // wall clock when we fetched
  "age_seconds": 0.0,              // max(0, now - fetched_at)
  "raw_size_bytes": {"/all": 15},  // raw protobuf size
  "counts": {
    "vehicles": 0,
    "trip_updates": 0,
    "alerts": 0
  }
}
```

When the upstream is unreachable, returns `{"error": "feed unavailable: ..."}`.

---

## `feed_summary`

Same as `health` minus the `raw_size_bytes` and the wall-clock timestamp.
Cheap; use it to check whether there's *anything* in the feed before
listing it.

---

## `vehicles`

Live vehicle positions.

| Param      | Type   | Required | Default | Notes                                  |
|------------|--------|----------|---------|----------------------------------------|
| `route_id` | string | no       | —       | exact match (case sensitive)           |
| `stop_id`  | string | no       | —       | exact match                            |
| `limit`    | int    | no       | 200     | max items                              |

**Returns**

```jsonc
{
  "count": 2,
  "total_available": 2,
  "truncated": false,
  "limit": 200,
  "feed_age_seconds": 0.0,
  "items": [
    {
      "entity_id": "v1",
      "vehicle_id": "BUS-100",
      "trip": {
        "trip_id": "trip-A",
        "route_id": "6",
        "direction_id": 0,
        "start_time": null,
        "start_date": "20260710",
        "schedule_relationship": "SCHEDULED"
      },
      "position": {"latitude": 50.27, "longitude": 19.03, "bearing": 90.0, "speed_mps": 8.0},
      "current_stop_sequence": 3,
      "stop_id": "s_200",
      "current_status": "IN_TRANSIT_TO",   // INCOMING_AT | STOPPED_AT | IN_TRANSIT_TO
      "timestamp": 1783662700,
      "congestion_level": "RUNNING_SMOOTHLY",
      "occupancy_status": "MANY_SEATS_AVAILABLE"
    }
  ]
}
```

---

## `vehicle_by_id`

| Param        | Type   | Required | Description                                |
|--------------|--------|----------|--------------------------------------------|
| `vehicle_id` | string | yes      | vehicle label, internal id, or entity id   |

Returns the same dict as one item in `vehicles()`. `{"error": "..."}` if not found.

---

## `trip_updates`

Live trip updates (arrival predictions, delays, stop-skips).

| Param      | Type   | Required | Default |
|------------|--------|----------|---------|
| `route_id` | string | no       | —       |
| `stop_id`  | string | no       | —       |
| `trip_id`  | string | no       | —       |
| `limit`    | int    | no       | 200     |

**Returns**

```jsonc
{
  "count": 1,
  "total_available": 1,
  "truncated": false,
  "limit": 200,
  "items": [
    {
      "entity_id": "tu1",
      "trip": {"trip_id": "trip-A", "route_id": "6", ...},
      "vehicle": {"id": null, "label": "BUS-100"},
      "timestamp": 1783662700,
      "delay": 45,
      "stop_time_updates": [
        {
          "stop_sequence": 3,
          "stop_id": "s_200",
          "arrival":   {"time": 1783662760, "delay": 30, "uncertainty": null},
          "departure": {"time": 1783662780, "delay": 35, "uncertainty": null},
          "schedule_relationship": "SCHEDULED"   // SCHEDULED | SKIPPED | NO_DATA | UNSCHEDULED
        }
      ]
    }
  ]
}
```

---

## `next_arrivals`

Upcoming arrivals at a specific stop, sorted by predicted time.

| Param      | Type   | Required | Default |
|------------|--------|----------|---------|
| `stop_id`  | string | yes      | —       |
| `route_id` | string | no       | —       |
| `limit`    | int    | no       | 20      |

**Returns**

```jsonc
{
  "stop_id": "s_200",
  "count": 1,
  "feed_age_seconds": 0.0,
  "items": [
    {
      "stop_id": "s_200",
      "stop_sequence": 3,
      "trip_id": "trip-A",
      "route_id": "6",
      "direction_id": 0,
      "schedule_relationship": "SCHEDULED",
      "arrival_time": 1783662760,
      "arrival_delay": 30,
      "arrival_uncertainty": null,
      "minutes_from_now": 1.0
    }
  ]
}
```

`minutes_from_now` is already computed and rounded to one decimal — that's
the field to show a human ("Bus in 1 min").

---

## `alerts`

Active service alerts.

| Param      | Type   | Required | Default |
|------------|--------|----------|---------|
| `route_id` | string | no       | —       |
| `stop_id`  | string | no       | —       |
| `limit`    | int    | no       | 100     |

**Returns**

```jsonc
{
  "count": 1,
  "items": [
    {
      "entity_id": "a1",
      "active_period": [
        {"start": 1783662700, "end": 1783749100}
      ],
      "informed": [
        {"agency_id": null, "route_id": "T2", "route_type": null, "stop_id": null, "trip_id": null}
      ],
      "cause": "MAINTENANCE",
      "effect": "REDUCED_SERVICE",
      "url": null,
      "header": "Track works on T2",
      "description": "Trams will be diverted until next week."
    }
  ]
}
```

`cause` and `effect` are GTFS-RT enum names — see the
[spec](https://gtfs.org/realtime/reference/#enum-cause) for full lists.

---

## `alert_by_id`

| Param      | Type   | Required | Description              |
|------------|--------|----------|--------------------------|
| `alert_id` | string | yes      | entity id of the alert   |

Returns the same dict as one item in `alerts()`. `{"error": "..."}` if not found.
