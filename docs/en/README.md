# MCPStat Python SDK

A minimal, synchronous client for manual MCP tool-call telemetry. Install with `pip install mcpstat-sdk`
and import `Client` from `mcpstat_sdk`. Python 3.10+ is required; the package has no runtime dependencies.

## Configuration

```python
import os

from mcpstat_sdk import Client

client = Client(
    os.environ["MCPSTAT_COUNTER_KEY"],
    environment="production",
    server_version="1.0.0",
)
```

The default endpoint is `https://metrix.mcpstat.com/v1/events`. The counter key identifies the counter;
no `server_id` or `counter_id` is supplied. Metrix must support `schema_version = 2`.
Invalid configuration raises `ValueError` during initialization. Do not log keys or configuration contents.
HTTPS verifies certificates and hostnames. Local tests can explicitly opt into HTTP using `allow_http=True`.
Endpoint credentials, query strings, and fragments are rejected. Environment proxy settings are not used.

## Observing calls

```python
with client.tool_call("search", transport="streamable_http") as call:
    results = search(query)
    call.success(result_count=len(results), content_count=1)

result = client.flush()
```

The application implements `search` and supplies `query`. A successful context exit completes the call
with `success` unless already completed manually. An application exception records `execution_error`
and propagates unchanged; exception contents are never collected. Repeated completion does nothing.
Manual completion is also available:

```python
call = client.tool_call("search")
call.success(result_count=0)
# Alternatively: call.error("tool_error")
# Or: call.error("jsonrpc_error", jsonrpc_error_code=-32602)
# Or: call.unknown("cancelled")
```

Outcomes: `success`, `error`, or `unknown`. Duration uses a monotonic clock; timestamps use UTC with milliseconds.
An `unknown` outcome has no duration. Result and content counts are optional non-negative integers
on successful calls; zero differs from an omitted count. Counts are supplied by the application, not inferred.
Error categories: `tool_error`, `execution_error`, `jsonrpc_error`, `other`.
Unknown reasons: `observation_timeout`, `connection_lost`, `cancelled`, `shutdown`, `other`.

Optional metadata: `transport` (`stdio`, `streamable_http`, `sse`, `other`), `client_name`, `client_version`,
`server_version`, `server_build`, `environment`, `mcp_protocol_version`, `session_id`, and `mcp_user_id`.
Configured environment/server version override per-call values. Invalid metadata discards that event.
Supply a hash of the session identifier and an opaque user ID or HMAC after authorization.
Never use access tokens, raw session secrets, IP addresses, email addresses, or names as identifiers.
Arguments, result contents, headers, and error text are not accepted or collected by this version.
There are no framework adapters or automatic discovery of MCP events, clients, or sessions.

## Delivery and limits

`flush()` blocks the calling thread. Call it at an explicit application boundary after responding to the client,
or schedule it through infrastructure you already control. This SDK does not manage background jobs.
Use one Client per request or execution context; do not share it across threads or mutate it concurrently.

Defaults: 100 events and a 256 KiB serialized batch including its envelope. Limits can be configured
with `max_events` (1–500) and `max_buffer_bytes` (1024–1048576). Overflow discards new events.
The buffer is cleared before delivery; repeated flushes do not resend it. There are no retries,
redirects, disk queues, automatic shutdown hooks, or process-crash recovery.

`timeout` defaults to 5 seconds and may be reduced (greater than 0, at most 5). It is a socket-operation timeout,
not a strict wall-clock deadline covering DNS or an entire slow response. Response bodies are capped at 16 KiB.
A valid acknowledgement requires HTTP 202, a non-empty `batch_id`, and an `accepted` count matching the batch.
`flush()` returns a `FlushResult` with `accepted`, `dropped`, and `reason` rather than raising network errors.
Reasons include `accepted`, `empty`, `unauthorized`, `forbidden`, `rate_limited`, `unavailable`,
`redirect_rejected`, `rejected`, `network_error`, `response_too_large`, `invalid_acknowledgement`, and `reentrant_flush`.
Dropped events lack confirmation; the receiver might still have accepted them when an acknowledgement is lost.
`client.stats()` exposes queue size, bytes, accepted count, and discard counters without event contents or keys.

## Development

```sh
python -m pip install -e . build twine ruff
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
python -m build
python -m twine check dist/*
```

Tests use a local fake receiver and synthetic keys. No production telemetry is sent.
Releases are published only by manually running the `publish.yml` GitHub Actions workflow from `main`,
using a PyPI Trusted Publisher,
scoped to `mcpstattech/python-sdk` and the `pypi` environment. No permanent PyPI token is stored in the repository.
Package metadata and the SDK version must match; pushing a tag does not publish a release. The package uses the [MIT license](../../LICENSE).
