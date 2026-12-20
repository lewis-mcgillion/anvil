"""Bounded capture-only HTTP transport; no redirects, replay, or tool execution."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Mapping, Protocol
from urllib.parse import urlsplit


class CaptureError(Exception):
    """Capture failed. Messages never include request bodies or server error text."""


class CaptureIncomplete(CaptureError):
    """Capture lost evidence or could not drain within the caller's deadline."""


class CaptureRejected(CaptureError):
    """The server permanently rejected a batch: sending it again cannot succeed."""


#: Statuses that can reject the batch itself rather than the request's context.
#: Authentication, size and server failures are absent: a later attempt, with
#: other credentials or smaller batches, can still succeed. 404 is absent too:
#: a wrong base URL or proxy answers it for every request, whatever the batch.
#: The server also answers 400 to a request without ``project_id``, so a
#: caller must only trust these for a request that carried one.
REJECTIONS = frozenset({400, 409, 422})


#: Bytes the server may count per event beyond its SDK encoding. The server
#: measures each event as its own re-serialization, which adds
#: ``"replay_safe":false`` (20 bytes) and microsecond timestamps (3 bytes); it
#: writes text unescaped, so a payload never grows. The rest is headroom.
SERVER_EVENT_OVERHEAD = 64


#: Default seconds of request timeout per MiB of request body. Measured on the
#: in-process server with PostgreSQL (issue #492), ingesting a batch of
#: realistic events with a body of at least 3,500,000 bytes takes up to about
#: 0.46 s per MiB at p95, most of it in the mandatory redaction pass. Two
#: seconds per MiB leaves over four times that for such a batch on a loaded
#: server or with a slower policy. Smaller batches were not measured.
REQUEST_TIMEOUT_PER_MIB = 2.0


def scaled_timeout(floor: float, per_mib: float, body_bytes: int) -> float:
    """The timeout for one event batch request with a body of ``body_bytes``.

    ``max(floor, per_mib * MiB)``: the server's ingest time grows with the
    batch, so the timeout does too, and ``floor`` keeps a small request to an
    unresponsive server failing as fast as the caller asked. The exporter and
    the spool drain both use this rule.
    """
    return max(floor, per_mib * body_bytes / (1024 * 1024))


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes


class Transport(Protocol):
    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        """Perform one bounded request. Implementations must honor timeout."""
        ...


class HTTPTransport:
    def __init__(self, base_url: str, api_key: str) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("capture endpoint must be HTTP(S)")
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path.rstrip("/") != "/v1":
            raise ValueError("capture endpoint must end in /v1 without credentials or query")
        if parsed.scheme == "http":
            try:
                loopback = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                loopback = parsed.hostname == "localhost"
            if not loopback:
                raise ValueError("non-loopback capture requires HTTPS")
        if not api_key or re.search(r"[\r\n]", api_key):
            raise ValueError("a valid capture API key is required")
        self._host = parsed.hostname
        self._port = parsed.port
        self._https = parsed.scheme == "https"
        self._api_key = api_key

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        # The one query a batch may carry besides project_id is batch_path's
        # delivery=spool, always last.
        if not re.fullmatch(r"/(?:projects/[0-9a-f-]+/runs|runs/[0-9a-f-]+/events:batch"
                            r"(?:\?project_id=[0-9a-f-]+(?:&delivery=spool)?|\?delivery=spool)?)", path):
            raise ValueError("transport permits only capture creation and ingestion")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", idempotency_key):
            raise ValueError("invalid idempotency key")
        connection_type = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        connection = connection_type(self._host, self._port, timeout=timeout)
        try:
            connection.request("POST", "/v1" + path, body=body, headers={
                "Authorization": "Bearer " + self._api_key,
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
            })
            response = connection.getresponse()
            payload = response.read(64 * 1024 + 1)
            if len(payload) > 64 * 1024:
                raise CaptureError("capture response exceeds 64 KiB")
            return Response(response.status, {k.lower(): v for k, v in response.getheaders()}, payload)
        except (OSError, socket.timeout, http.client.HTTPException):
            raise CaptureError("capture transport failed") from None
        finally:
            connection.close()


def batch_path(run_id: str, project_id: str | None, *, spooled: bool = False) -> str:
    """The event batch path. ``spooled`` reports the batch as a spool drain (#514).

    The server records that report beside the events it stores, as evidence
    of recovery only: it never changes what is stored, how a run seals or
    whether it is replay-eligible. A server that predates it ignores it.
    """
    query = ([f"project_id={project_id}"] if project_id is not None else []) + \
        (["delivery=spool"] if spooled else [])
    path = f"/runs/{run_id}/events:batch"
    return f"{path}?{'&'.join(query)}" if query else path


def retry_after(headers: Mapping[str, str]) -> float:
    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), "0")
    try:
        seconds = float(value)
        if not math.isfinite(seconds):
            raise ValueError
        return max(0.0, seconds)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            raise CaptureError("invalid Retry-After header") from None


def acknowledged(response: Response, count: int) -> None:
    if response.status in REJECTIONS:
        raise CaptureRejected(f"capture HTTP status {response.status}")
    if response.status != 200:
        raise CaptureError(f"capture HTTP status {response.status}")
    try:
        result = json.loads(response.body)
        accepted, duplicates = result["accepted"], result["duplicates"]
        if type(accepted) is not int or type(duplicates) is not int:
            raise ValueError
        if accepted < 0 or duplicates < 0 or accepted + duplicates != count:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise CaptureError("invalid event batch acknowledgement") from None
