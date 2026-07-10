# Development

## Setup

```bash
git clone https://github.com/Wiktor102/transport-gzm
cd transport-gzm
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Run the server

```bash
# Direct
transport-gzm

# or
python -m transport_gzm.server

# With verbose logging
LOG_LEVEL=DEBUG python -m transport_gzm.server
```

## Run the tests

```bash
# Fast unit tests (no network)
pytest tests/ -v

# With coverage
pytest tests/ --cov=transport_gzm --cov-report=term-missing
```

The unit tests build synthetic `FeedMessage` objects in memory and decode
them through the pure `split_feed_message` function, so they don't need
the live feed.

## Live smoke test

```bash
# Spawn the server, list tools, call each one
python3 - <<'PY'
import asyncio, os, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    sp = StdioServerParameters(command=sys.executable, args=["-m", "transport_gzm.server"])
    async with stdio_client(sp) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print(f"listed {len(tools.tools)} tools")
            for t in tools.tools:
                print(f"  {t.name}")
            res = await s.call_tool("health", {})
            print(res.content[0].text)

asyncio.run(main())
PY
```

## Build the Docker image

```bash
docker build -t transport-gzm:dev .

# Smoke-test the image
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' \
  | docker run -i --rm transport-gzm:dev
```

## Project layout

```
transport-gzm/
├── Dockerfile              multi-stage build (builder + runtime)
├── docker-compose.yml      for local development
├── pyproject.toml          project metadata, deps, tool config
├── README.md               user-facing quick start
├── docs/
│   ├── tools.md            full tool reference
│   └── architecture.md     design notes
├── src/transport_gzm/
│   ├── __init__.py
│   ├── config.py           env-driven Config dataclass
│   ├── client.py           GZMClient + pure split_feed_message()
│   └── server.py           MCP Server wiring + 8 tool handlers
└── tests/
    ├── test_client.py      protobuf decoder (in-memory fixtures)
    └── test_server.py      tool handlers (stubbed client)
```
