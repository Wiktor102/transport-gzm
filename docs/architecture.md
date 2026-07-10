# Architecture

```
            ┌──────────────────────────────────────────────────────┐
            │             AI agent (opencode, Claude, …)          │
            └────────────────────────┬─────────────────────────────┘
                                     │  JSON-RPC over stdio
                                     ▼
            ┌──────────────────────────────────────────────────────┐
            │   transport-gzm MCP server (this repo)              │
            │   ──────────────────────────────────────────────     │
            │   server.py   –  8 tools, input validation,         │
            │                  structured JSON output              │
            │   client.py   –  async GTFS-RT client, in-proc      │
            │                  cache, protobuf → plain dicts      │
            │   config.py   –  env-driven runtime config          │
            └────────────────────────┬─────────────────────────────┘
                                     │  HTTPS (port 5443)  every ~10s
                                     ▼
            ┌──────────────────────────────────────────────────────┐
            │   GZM Open Data portal (otwartedane.metropoliagzm.pl)│
            │   GTFS-RT feed: /gtfsrt/gzm/{all,vehiclePositions,  │
            │   tripUpdates,…}                                    │
            └──────────────────────────────────────────────────────┘
```

## Key decisions

**One physical fetch per ~10 s, regardless of tool call count.**
The `GZMClient` keeps a single in-memory `FeedBundle` keyed on `fetched_at`
and re-fetches when it expires. Concurrent calls inside the same agent turn
are serialized through an `asyncio.Lock` so the agent can fire 5 tools in
parallel without hammering the upstream.

**Proactive output shaping, not "decode everything and let the agent filter."**
The tool layer applies the `route_id`/`stop_id`/`limit` filters before
serializing. Returning 5000 vehicles and asking the agent to grep through
them is hostile to the context window. Our `_envelope` includes
`total_available` and `truncated` so the agent knows when to re-query with
a tighter filter.

**Structured errors, not stack traces.**
If a tool fails, the agent gets `{"error": "vehicle 'X' not found in current feed"}`,
not a 30-line traceback. The agent can decide to retry, re-list, or give up
without parsing Python frames.

**Logs to stderr, JSON-RPC to stdout.**
Critical MCP rule. We never let the logging module accidentally talk on
the JSON-RPC channel.

**Docker image is multi-stage and runs as non-root (UID 10001).**
The builder stage compiles deps into `/install`, the runtime stage copies
only that prefix and the source. No compilers, no cache, no secrets.
