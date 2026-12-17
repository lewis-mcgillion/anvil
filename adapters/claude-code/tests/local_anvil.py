"""A local Anvil capture endpoint for tests, bound to 127.0.0.1 only.

It serves the three capture routes the recorder uses: run creation, event
batches and seal. Storage is in memory, but every decision is the real
server's: events are parsed by ``anvil_server.events.Event``, size-checked by
``validate_batch``, scrubbed by the mandatory capture policy
(``apply_policy``) and sealed by ``anvil_server.sealing.seal`` over the same
per-event summary ``seal_run`` builds. The seal runs synchronously, where
the real server queues a job, so a test can read the manifest at once.

Because the stored events have already been scrubbed by the server's policy,
tests that check what the plugin redacts read ``bodies``: the raw request
bodies as they arrived, before any server-side policy.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from pydantic import ValidationError

from anvil_server.bundles import sealed_summary
from anvil_server.events import Conflict, Event, PayloadTooLarge, apply_policy, event_hash, validate_batch
from anvil_server.identifiers import new_uuid7
from anvil_server.sealing import IncompleteCapture, seal

PROJECT = "0199b167-0000-7000-8000-0000000000c1"


class LocalAnvil:
    def __init__(self, api_key: str, project_id: str = PROJECT) -> None:
        self.api_key = api_key
        self.project_id = project_id
        self.runs: dict[str, dict] = {}
        self.requests: list[tuple[str, str]] = []
        # Every request body exactly as the client sent it, before the server's
        # policy runs: what a wire capture would show.
        self.bodies: list[bytes] = []
        self.lock = threading.Lock()
        handler = type("Handler", (_Handler,), {"anvil": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def __enter__(self) -> "LocalAnvil":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def events(self, run_id: str) -> list[dict]:
        run = self.runs[run_id]
        return [run["events"][seq].model_dump(mode="json") for seq in sorted(run["events"])]

    # --- routes -------------------------------------------------------------

    def create_run(self, body: dict) -> tuple[int, dict]:
        if set(body) - {"agent_name", "adapter", "adapter_version", "trace_id", "started_at"}:
            return 400, {"code": "invalid_request"}
        run_id, stream_id = str(new_uuid7()), str(new_uuid7())
        self.runs[run_id] = {"stream_id": stream_id, "created": body, "events": {},
                             "hashes": {}, "status": "open", "manifest": None}
        return 201, {"id": run_id, "stream_id": stream_id, "capture_status": "open"}

    def ingest(self, run_id: str, body: dict) -> tuple[int, dict]:
        run = self.runs.get(run_id)
        if run is None:
            return 404, {"code": "not_found"}
        try:
            events = [Event.model_validate(item) for item in body["events"]]
            stream = UUID(run["stream_id"])
            validate_batch(UUID(run_id), stream, events)
            events = apply_policy(events)
            validate_batch(UUID(run_id), stream, events)
        except PayloadTooLarge:
            return 413, {"code": "payload_too_large"}
        except Conflict:
            return 409, {"code": "conflict"}
        except (ValidationError, ValueError, KeyError, TypeError):
            return 400, {"code": "invalid_request"}
        if run["status"] != "open":
            return 409, {"code": "conflict"}
        accepted = duplicates = 0
        fresh = []
        for event in events:
            digest = event_hash(event)
            known = run["hashes"].get(str(event.event_id))
            if known is not None:
                if known != digest:
                    return 409, {"code": "conflict"}
                duplicates += 1
            else:
                fresh.append((event, digest))
        expected = len(run["events"])
        for offset, (event, _) in enumerate(sorted(fresh, key=lambda pair: pair[0].sequence)):
            if event.sequence != expected + offset:
                return 409, {"code": "conflict"}
        for event, digest in fresh:
            run["events"][event.sequence] = event
            run["hashes"][str(event.event_id)] = digest
            accepted += 1
        return 200, {"accepted": accepted, "duplicates": duplicates}

    def seal(self, run_id: str, acknowledge: bool) -> tuple[int, dict]:
        run = self.runs.get(run_id)
        if run is None:
            return 404, {"code": "not_found"}
        if run["status"] != "open":
            return 409, {"code": "conflict"}
        events = sealed_summary([run["events"][seq] for seq in sorted(run["events"])], "2")
        streams = [{"stream_id": run["stream_id"], "terminal": any(
            event["type"] in ("run.completed", "run.failed") for event in events)}]
        try:
            run["manifest"] = seal(run_id, self.project_id, events, streams, [], acknowledge,
                                   schema_version="2")
            run["status"] = run["manifest"]["capture_completeness"]
        except IncompleteCapture as issue:
            run["status"] = "seal_failed"
            run["seal_error"] = str(issue)
        return 202, {"status": "queued"}


class _Handler(BaseHTTPRequestHandler):
    anvil: LocalAnvil

    def log_message(self, *args) -> None:
        pass

    def _reply(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.anvil.requests.append(("GET", self.path))
        self._reply(404, {"code": "not_found"})

    def do_POST(self) -> None:
        anvil = self.anvil
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        with anvil.lock:
            anvil.requests.append(("POST", self.path))
            anvil.bodies.append(raw)
            if self.headers.get("authorization") != "Bearer " + anvil.api_key:
                return self._reply(401, {"code": "unauthorized"})
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", self.headers.get("idempotency-key") or ""):
                return self._reply(400, {"code": "invalid_request"})
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                return self._reply(400, {"code": "invalid_request"})
            if url.path == f"/v1/projects/{anvil.project_id}/runs":
                return self._reply(*anvil.create_run(body))
            if query.get("project_id") != [anvil.project_id]:
                return self._reply(400, {"code": "invalid_request"})
            if match := re.fullmatch(r"/v1/runs/([0-9a-f-]{36})/events:batch", url.path):
                return self._reply(*anvil.ingest(match.group(1), body))
            if match := re.fullmatch(r"/v1/runs/([0-9a-f-]{36}):seal", url.path):
                acknowledge = query.get("acknowledge_incomplete") == ["true"]
                return self._reply(*anvil.seal(match.group(1), acknowledge))
            return self._reply(404, {"code": "not_found"})
