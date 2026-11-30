"""Manual MCP tool-call telemetry for Metrix, using only the standard library."""

from __future__ import annotations

import http.client
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

__version__ = "0.1.0"
__all__ = ["Client", "FlushResult", "Observation", "__version__"]

_STRING_LIMITS = {
    "client_name": 128,
    "client_version": 128,
    "server_version": 128,
    "server_build": 128,
    "environment": 64,
    "mcp_protocol_version": 32,
    "session_id": 128,
    "mcp_user_id": 128,
}
_ERROR_CATEGORIES = {"jsonrpc_error", "tool_error", "execution_error", "other"}
_UNKNOWN_REASONS = {"observation_timeout", "connection_lost", "cancelled", "shutdown", "other"}


def _valid_string(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in value)


@dataclass(frozen=True)
class FlushResult:
    """Delivery acknowledgement; dropped events are never retried automatically."""

    accepted: int
    dropped: int
    reason: str


class Client:
    """A bounded, synchronous telemetry buffer for one request or execution context."""

    def __init__(
        self,
        api_key: str,
        *,
        endpoint: str = "https://metrix.mcpstat.com/v1/events",
        environment: str | None = None,
        server_version: str | None = None,
        timeout: float = 5.0,
        max_events: int = 100,
        max_buffer_bytes: int = 262144,
        allow_http: bool = False,
    ) -> None:
        if not isinstance(api_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", api_key):
            raise ValueError("A valid counter key is required.")
        if not isinstance(endpoint, str) or not _valid_string(endpoint, 2048):
            raise ValueError("Invalid Metrix endpoint.")
        url = urlsplit(endpoint)
        try:
            port = url.port
        except ValueError:
            raise ValueError("Invalid Metrix endpoint port.") from None
        if (
            url.scheme not in ({"https", "http"} if allow_http else {"https"})
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or "?" in endpoint
            or "#" in endpoint
        ):
            raise ValueError("Use an absolute HTTPS endpoint without credentials, query, or fragment.")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (float, int))
            or not math.isfinite(timeout)
            or not 0 < timeout <= 5
        ):
            raise ValueError("timeout must be greater than 0 and at most 5 seconds.")
        if type(max_events) is not int or not 1 <= max_events <= 500:
            raise ValueError("max_events must be between 1 and 500.")
        if type(max_buffer_bytes) is not int or not 1024 <= max_buffer_bytes <= 1048576:
            raise ValueError("max_buffer_bytes must be between 1024 and 1048576.")
        self._defaults = {}
        for field, value in (("environment", environment), ("server_version", server_version)):
            if value is not None:
                if not _valid_string(value, _STRING_LIMITS[field]):
                    raise ValueError(f"Invalid {field}.")
                self._defaults[field] = value
        self._api_key = api_key
        self._url = url
        self._port = port
        self._timeout = float(timeout)
        self._max_events = max_events
        self._max_bytes = max_buffer_bytes
        self._prefix = (
            json.dumps(
                {
                    "schema_version": 2,
                    "sender_name": "mcpstat-python",
                    "sender_version": __version__,
                },
                separators=(",", ":"),
            ).encode()[:-1]
            + b',"events":['
        )
        self._events: list[bytes] = []
        self._bytes = len(self._prefix) + 2
        self._accepted = 0
        self._dropped: dict[str, int] = {}
        self._flushing = False

    def tool_call(self, tool_name: str, **metadata: Any) -> Observation:
        """Start manual observation; unsupported metadata discards only this event."""
        valid = _valid_string(tool_name, 256)
        for field, value in metadata.items():
            if field == "transport":
                valid = valid and isinstance(value, str) and value in {"stdio", "streamable_http", "sse", "other"}
            else:
                valid = valid and field in _STRING_LIMITS and _valid_string(value, _STRING_LIMITS[field])
        if not valid:
            self._drop("invalid_metadata")
            return Observation(self, None)
        event = {
            **metadata,
            **self._defaults,
            "event_id": str(uuid4()),
            "started_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "mcp_method": "tools/call",
            "tool_name": tool_name,
        }
        return Observation(self, event)

    def stats(self) -> dict[str, Any]:
        """Return counters without event data or credentials."""
        return {
            "queued": len(self._events),
            "buffer_bytes": self._bytes if self._events else 0,
            "accepted": self._accepted,
            "dropped": dict(self._dropped),
        }

    def flush(self) -> FlushResult:
        """Send the extracted buffer once, returning delivery failures as a result."""
        if self._flushing:
            return FlushResult(0, 0, "reentrant_flush")
        if not self._events:
            return FlushResult(0, 0, "empty")
        events, self._events = self._events, []
        self._bytes = len(self._prefix) + 2
        self._flushing = True
        connection = None
        try:
            connection_type = http.client.HTTPSConnection if self._url.scheme == "https" else http.client.HTTPConnection
            connection = connection_type(self._url.hostname, self._port, timeout=self._timeout)
            connection.request(
                "POST",
                self._url.path or "/",
                body=self._prefix + b",".join(events) + b"]}",
                headers={
                    "Authorization": "Bearer " + self._api_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status != 202:
                reason = {
                    401: "unauthorized",
                    403: "forbidden",
                    429: "rate_limited",
                }.get(response.status, "rejected")
                if 300 <= response.status < 400:
                    reason = "redirect_rejected"
                elif response.status >= 500:
                    reason = "unavailable"
            else:
                body = response.read(16385)
                reason = "invalid_acknowledgement"
                if len(body) > 16384:
                    reason = "response_too_large"
                else:
                    try:
                        ack = json.loads(body)
                    except (ValueError, UnicodeError):
                        ack = None
                    if (
                        isinstance(ack, dict)
                        and type(ack.get("accepted")) is int
                        and ack["accepted"] == len(events)
                        and _valid_string(ack.get("batch_id"), 128)
                    ):
                        reason = "accepted"
            result = (
                FlushResult(len(events), 0, reason) if reason == "accepted" else FlushResult(0, len(events), reason)
            )
        except (OSError, http.client.HTTPException, ValueError):
            result = FlushResult(0, len(events), "network_error")
        finally:
            self._flushing = False
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
        self._accepted += result.accepted
        if result.dropped:
            self._drop(result.reason, result.dropped)
        return result

    def _drop(self, reason: str, count: int = 1) -> None:
        self._dropped[reason] = self._dropped.get(reason, 0) + count

    def _record(self, event: dict[str, Any]) -> None:
        encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        size = len(encoded) + bool(self._events)
        if len(self._events) >= self._max_events or self._bytes + size > self._max_bytes:
            self._drop("buffer_full")
            return
        self._events.append(encoded)
        self._bytes += size


class Observation:
    """Complete a tool call manually or use it as a synchronous context manager."""

    def __init__(self, client: Client, event: dict[str, Any] | None) -> None:
        self._client = client
        self._event = event
        self._started = time.monotonic_ns()

    def __enter__(self) -> Observation:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> bool:
        if exc_type is None:
            self.success()
        else:
            self.error("execution_error")
        return False

    def success(self, *, result_count: int | None = None, content_count: int | None = None) -> None:
        fields = {}
        for name, value in (("result_count", result_count), ("content_count", content_count)):
            if value is not None:
                if type(value) is not int or not 0 <= value < 2**63:
                    self._invalid()
                    return
                fields[name] = value
        self._finish("success", fields)

    def error(self, category: str = "tool_error", *, jsonrpc_error_code: int | None = None) -> None:
        if not isinstance(category, str) or category not in _ERROR_CATEGORIES:
            self._invalid()
            return
        fields: dict[str, Any] = {"error_category": category}
        if jsonrpc_error_code is not None:
            if (
                category != "jsonrpc_error"
                or type(jsonrpc_error_code) is not int
                or not -(2**31) <= jsonrpc_error_code < 2**31
            ):
                self._invalid()
                return
            fields["jsonrpc_error_code"] = jsonrpc_error_code
        self._finish("error", fields)

    def unknown(self, reason: str = "other") -> None:
        if not isinstance(reason, str) or reason not in _UNKNOWN_REASONS:
            self._invalid()
            return
        self._finish("unknown", {"outcome_reason": reason})

    def _invalid(self) -> None:
        if self._event is not None:
            self._event = None
            self._client._drop("invalid_event")

    def _finish(self, outcome: str, fields: dict[str, Any]) -> None:
        if self._event is None:
            return
        event, self._event = self._event, None
        event.update(fields)
        event["outcome"] = outcome
        if outcome != "unknown":
            event["duration_ms"] = max(0, (time.monotonic_ns() - self._started) // 1000000)
        self._client._record(event)
