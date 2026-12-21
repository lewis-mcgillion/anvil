"""POST /v1/projects/{id}/policy-replays: evaluate a policy change over sealed runs.

The request carries both policies and a run selector; the response evaluates one page
of the selected runs synchronously and offers a cursor for the next. Evaluation is
recorded playback only (anvil_server.policy_replay): no job is created, the broker is
never called, and nothing executes. Policies are parsed strictly from the raw body, so
duplicate keys are refused rather than silently collapsed. Recordings are folded in a
worker thread, so a long one does not hold up the event loop. Each evaluated page is
audited as replay, in the transaction that read its events.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text

from . import audit
from .database import project_connection
from .events import stored_event
from .pagination import CursorCodec
from .policy_replay import EVALUATOR_VERSION, policy_hash, run_item
from .policy_rules import MAX_POLICY_BYTES, Policy, PolicyError, _non_finite, parse_policy
from .routes import failure, scoped

router = APIRouter(prefix="/v1")

MAX_REPLAY_BODY = 2 * MAX_POLICY_BYTES + 64 * 1024
SEALED = ("sealed_complete", "sealed_incomplete")


class _ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    baseline: dict[str, Any]
    proposed: dict[str, Any]
    run_ids: Annotated[list[UUID], Field(min_length=1, max_length=100)] | None = None
    execution_state: Literal["running", "succeeded", "failed", "cancelled", "unknown"] | None = None
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)


def _explained(request: Request, error: Exception):
    from .app import problem
    return problem(request, 400, "invalid_request", str(error)[:1000])


def _strict_json(body: bytes) -> Any:
    """Parse a request body, refusing anything ambiguous; every refusal is a PolicyError.

    Duplicate keys are found in linear time (the policy parser's check), and the
    refusal names the top-level member that holds them (``baseline: duplicate key
    ...``), so a caller can tell which policy to fix. The failures json.loads reports
    other than as JSONDecodeError (nesting past the recursion limit, integer literals
    past the digit limit, undecodable bytes) are refused like malformed JSON rather
    than escaping as a server error.
    """
    duplicated: list[tuple[str, dict]] = []

    def pairs(items: list[tuple[str, Any]]) -> dict:
        result: dict = {}
        for key, value in items:
            if key in result:
                duplicated.append((key, result))
            result[key] = value
        return result

    try:
        document = json.loads(body, object_pairs_hook=pairs, parse_constant=_non_finite)
    except RecursionError as error:
        raise PolicyError("request nests JSON too deeply") from error
    except PolicyError:
        raise
    except UnicodeError as error:
        raise PolicyError("request is not UTF-8") from error
    except ValueError as error:
        raise PolicyError(f"invalid JSON: {error}") from error
    if duplicated:
        key, holder = next(((key, holder) for key, holder in duplicated if holder is document), duplicated[0])
        raise PolicyError(f"{_member_holding(document, holder)}duplicate key {key!r} in a JSON object")
    return document


def _member_holding(document: Any, holder: dict) -> str:
    """``name: `` for the top-level member that contains ``holder``, else nothing."""
    if not isinstance(document, dict) or holder is document:
        return ""
    for name, value in document.items():
        pending = [value]
        while pending:
            node = pending.pop()
            if node is holder:
                return f"{name}: "
            if isinstance(node, dict):
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
    return ""


def _policy(name: str, document: dict[str, Any]) -> Policy:
    try:
        return parse_policy(json.dumps(document))
    except PolicyError as error:
        raise PolicyError(f"{name}: {error}") from error


def _evaluate_run(run: Any, rows: list[Any], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    return run_item(str(run["id"]), run["execution_outcome"], run["capture_status"],
                    [stored_event(row) for row in rows], baseline, proposed)


@router.post("/projects/{project_id}/policy-replays")
async def replay_policy(request: Request, project_id: UUID):
    engine, error = await scoped(request, project_id, "runs:read")
    if error is not None:
        return error
    body = await request.body()
    if len(body) > MAX_REPLAY_BODY:
        return failure(request, 413, "payload_too_large")
    try:
        payload = _ReplayRequest.model_validate_json(json.dumps(_strict_json(body)))
        baseline, proposed = _policy("baseline", payload.baseline), _policy("proposed", payload.proposed)
    except PolicyError as problem:
        return _explained(request, problem)
    except (ValidationError, ValueError, UnicodeError):
        return failure(request, 400, "invalid_request")
    secret = getattr(request.app.state, "cursor_secret", None)
    if not secret:
        return failure(request, 503, "not_ready")
    codec = CursorCodec(secret)
    run_ids = sorted({str(run_id) for run_id in payload.run_ids or ()}, reverse=True) or None
    query = json.dumps([policy_hash(baseline), policy_hash(proposed), run_ids, payload.execution_state])
    filters = {"query": hashlib.sha256(query.encode()).hexdigest()}
    try:
        after = UUID(codec.decode(payload.cursor, "policy-replays", str(project_id), filters)) \
            if payload.cursor is not None else None
    except ValueError:
        return failure(request, 400, "invalid_cursor")
    async with project_connection(engine, project_id) as connection:
        if run_ids is not None:
            found = set((await connection.execute(text("""
                SELECT CAST(id AS text) FROM runs
                WHERE project_id = :project AND CAST(id AS text) = ANY(:ids) AND capture_status = ANY(:sealed)
            """), {"project": project_id, "ids": run_ids, "sealed": list(SEALED)})).scalars())
            if found != set(run_ids):
                return failure(request, 404, "not_found")
        runs = (await connection.execute(text("""
            SELECT id, execution_outcome, capture_status FROM runs
            WHERE project_id = :project AND capture_status = ANY(:sealed)
              AND (CAST(:ids AS text[]) IS NULL OR CAST(id AS text) = ANY(CAST(:ids AS text[])))
              AND (CAST(:execution AS text) IS NULL OR execution_outcome = :execution)
              AND (CAST(:after AS uuid) IS NULL OR id < CAST(:after AS uuid))
            ORDER BY id DESC LIMIT :limit
        """), {"project": project_id, "sealed": list(SEALED), "ids": run_ids,
               "execution": payload.execution_state, "after": str(after) if after else None,
               "limit": payload.limit + 1})).mappings().all()
        items = []
        for run in runs[:payload.limit]:
            rows = (await connection.execute(text("""
                SELECT event_id, run_id, stream_id, sequence, schema_version, event_type, occurred_at,
                       trace_id, span_id, parent_event_ids, invocation_id, payload, replay_safe
                FROM events WHERE project_id = :project AND run_id = :run
            """), {"project": project_id, "run": run["id"]})).mappings().all()
            items.append(await asyncio.to_thread(_evaluate_run, run, rows, baseline, proposed))
        await audit.record(connection, project_id, kind="replay", reason="policy_replayed",
                           root_ids=[run["id"] for run in runs[:payload.limit]])
    next_cursor = codec.encode("policy-replays", str(project_id), str(runs[payload.limit - 1]["id"]),
                               filters) if len(runs) > payload.limit else None
    return {"evaluator_version": EVALUATOR_VERSION,
            "baseline_policy_hash": policy_hash(baseline), "proposed_policy_hash": policy_hash(proposed),
            "items": items, "next_cursor": next_cursor}
