"""Contract tests for POST /v1/projects/{id}/policy-replays against real Postgres."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.capture import create_run, ingest
from anvil_server.database import project_connection
from anvil_server.events import Event
from anvil_server.policy_replay import evaluate, report_hash
from anvil_server.policy_rules import parse_policy

from openapi_schema import published_validator
from test_postgres_capture import LiveServer, _project, api  # noqa: F401  (fixture)
from test_postgres_integration import engine, new_uuid7  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[2]
BASELINE = {"schema_version": "1", "default": "allow", "rules": []}
PROPOSED = {"schema_version": "1", "default": "allow",
            "rules": [{"id": "no-shell", "effect": "deny", "match": {"tool": "Bash"}}]}


def _payload(**fields):
    return {**fields, "redactions": [], "replay_safe": True}


async def _sealed_run(engine, project, tool, outcome="succeeded", capture="sealed_complete", terminal=True):
    run_id, stream_id = await create_run(engine, project)
    invocation = new_uuid7()
    now = datetime.now(timezone.utc)
    events = [
        Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id, sequence=0,
              type="tool.requested", occurred_at=now, invocation_id=invocation,
              payload=_payload(tool_name=tool, arguments={"command": "ls"})),
        Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id, sequence=1,
              type="tool.completed", occurred_at=now, invocation_id=invocation,
              payload=_payload(tool_name=tool, arguments={"command": "ls"}, result="ok")),
    ]
    if terminal:
        events.append(Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
                            sequence=2, type="run.completed", occurred_at=now, payload=_payload()))
    await ingest(engine, project, run_id, stream_id, events)
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE runs SET capture_status = :capture, execution_outcome = :outcome
            WHERE project_id = :project AND id = :run
        """), {"capture": capture, "outcome": outcome, "project": project, "run": run_id})
    return str(run_id)


async def _job_count(engine, project):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text("SELECT count(*) FROM jobs WHERE project_id = :project"),
                                         {"project": project})).scalar_one()


def _replay(api, project, headers, **body):
    return api.post(f"/v1/projects/{project}/policy-replays", headers=headers,
                    json={"baseline": BASELINE, "proposed": PROPOSED, **body})


@pytest.mark.asyncio
async def test_a_policy_change_is_evaluated_over_sealed_runs_without_jobs(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    shell = await _sealed_run(engine, project, "Bash")
    failed_shell = await _sealed_run(engine, project, "Bash", outcome="failed", capture="sealed_incomplete")
    reads = await _sealed_run(engine, project, "Read")
    await _sealed_run(engine, project, "Bash", capture="open")
    jobs = await _job_count(engine, project)

    response = await _replay(api, project, headers)

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["next_cursor"] is None
    assert page["evaluator_version"] == "2"
    items = {item["run_id"]: item for item in page["items"]}
    assert list(items) == sorted(items, reverse=True)
    assert set(items) == {shell, failed_shell, reads}
    assert items[shell]["blocks_successful_run"] is True
    assert items[failed_shell]["blocks_successful_run"] is False
    assert items[reads]["blocks_successful_run"] is False
    assert items[shell]["report"]["summary"]["newly_blocked"] == 1
    assert items[reads]["report"]["summary"]["unchanged"] == 1
    assert items[failed_shell]["capture_state"] == "sealed_incomplete"
    assert await _job_count(engine, project) == jobs

    async with project_connection(engine, project) as connection:
        rows = (await connection.execute(text("""
            SELECT event_id, run_id, stream_id, sequence, schema_version, event_type AS type, payload,
                   parent_event_ids, invocation_id FROM events WHERE project_id = :project AND run_id = :run
        """), {"project": project, "run": shell})).mappings().all()
    events = [{key: str(value) if key in ("event_id", "run_id", "stream_id", "invocation_id") else value
               for key, value in row.items()} for row in rows]
    local = evaluate(events, parse_policy(json.dumps(BASELINE)), parse_policy(json.dumps(PROPOSED)))
    assert items[shell]["report_hash"] == report_hash(local)


@pytest.mark.asyncio
async def test_a_run_whose_capture_lost_its_tail_is_incomplete(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    lost = await _sealed_run(engine, project, "Read", outcome="unknown", capture="sealed_incomplete", terminal=False)
    ended = await _sealed_run(engine, project, "Read")
    items = {item["run_id"]: item for item in (await _replay(api, project, headers)).json()["items"]}
    assert items[lost]["capture_state"] == "sealed_incomplete"
    assert items[lost]["report"]["complete"] is False
    assert items[ended]["report"]["complete"] is True


async def _audit_rows(engine, project):
    async with project_connection(engine, project) as connection:
        return (await connection.execute(text("""
            SELECT kind, reason, root_ids, resource_ids FROM audit_events WHERE project_id = :project ORDER BY id
        """), {"project": project})).mappings().all()


@pytest.mark.asyncio
async def test_each_request_audits_the_runs_it_evaluated(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    runs = sorted([await _sealed_run(engine, project, "Bash") for _ in range(3)], reverse=True)
    before = len(await _audit_rows(engine, project))
    first = (await _replay(api, project, headers, limit=2)).json()
    await _replay(api, project, headers, limit=2, cursor=first["next_cursor"])
    rows = (await _audit_rows(engine, project))[before:]
    assert [dict(row) for row in rows] == [
        {"kind": "replay", "reason": "policy_replayed", "root_ids": runs[:2], "resource_ids": []},
        {"kind": "replay", "reason": "policy_replayed", "root_ids": runs[2:], "resource_ids": []}]
    refused = await _replay(api, project, headers, run_ids=[str(new_uuid7())])
    assert refused.status_code == 404
    assert len(await _audit_rows(engine, project)) == before + 2


@pytest.mark.asyncio
async def test_pages_follow_a_cursor_bound_to_the_query(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    runs = {await _sealed_run(engine, project, "Bash") for _ in range(3)}
    first = (await _replay(api, project, headers, limit=2)).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = (await _replay(api, project, headers, limit=2, cursor=first["next_cursor"])).json()
    assert second["next_cursor"] is None
    assert {item["run_id"] for item in first["items"] + second["items"]} == runs

    changed = await api.post(f"/v1/projects/{project}/policy-replays", headers=headers, json={
        "baseline": BASELINE, "proposed": BASELINE, "limit": 2, "cursor": first["next_cursor"]})
    assert changed.status_code == 400 and changed.json()["code"] == "invalid_cursor"


@pytest.mark.asyncio
async def test_selectors_filter_by_id_and_state(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    succeeded = await _sealed_run(engine, project, "Bash")
    failed = await _sealed_run(engine, project, "Bash", outcome="failed")
    by_id = (await _replay(api, project, headers, run_ids=[failed])).json()
    assert [item["run_id"] for item in by_id["items"]] == [failed]
    by_state = (await _replay(api, project, headers, execution_state="succeeded")).json()
    assert [item["run_id"] for item in by_state["items"]] == [succeeded]


@pytest.mark.asyncio
async def test_runs_outside_the_project_or_unsealed_are_not_found(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    other, _ = await _project(engine, ("runs:read",))
    mine = await _sealed_run(engine, project, "Bash")
    theirs = await _sealed_run(engine, other, "Bash")
    open_run = await _sealed_run(engine, project, "Bash", capture="open")
    for run_ids in ([theirs], [mine, theirs], [open_run], [str(new_uuid7())]):
        response = await _replay(api, project, headers, run_ids=run_ids)
        assert response.status_code == 404, (run_ids, response.text)


@pytest.mark.asyncio
async def test_another_projects_key_and_a_missing_scope_are_refused(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    other, other_headers = await _project(engine, ("runs:read",))
    _, capture_only = await _project(engine, ("capture:write",))
    await _sealed_run(engine, project, "Bash")
    denied = await _replay(api, project, other_headers)
    assert denied.status_code == 401 and denied.headers["WWW-Authenticate"] == "Bearer"
    missing = await _replay(api, project, {})
    assert missing.status_code == 401
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE api_keys SET scopes = ARRAY['capture:write'] WHERE project_id = :project
        """), {"project": project})
    forbidden = await _replay(api, project, headers)
    assert forbidden.status_code == 403 and forbidden.json()["code"] == "forbidden"


@pytest.mark.asyncio
async def test_invalid_requests_say_what_is_wrong(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    url = f"/v1/projects/{project}/policy-replays"
    ambiguous = {**PROPOSED, "rules": PROPOSED["rules"] * 2}
    response = await api.post(url, headers=headers, json={"baseline": BASELINE, "proposed": ambiguous})
    assert response.status_code == 400
    assert response.json()["detail"] == "proposed: rules[1].id: duplicate rule id 'no-shell' (first at rules[0])"
    response = await api.post(url, headers=headers, json={"baseline": {**BASELINE, "mode": 1}, "proposed": PROPOSED})
    assert response.status_code == 400
    assert response.json()["detail"] == "baseline: mode: Extra inputs are not permitted"
    empty = '{"schema_version": "1", "default": "allow", "rules": []}'
    for body, detail in (
            ('{"baseline": {"schema_version": "1", "default": "allow", "default": "deny", "rules": []}, '
             '"proposed": ' + empty + '}', "baseline: duplicate key 'default' in a JSON object"),
            ('{"baseline": ' + empty + ', "proposed": {"schema_version": "1", "default": "allow", '
             '"rules": [{"id": "a", "id": "b"}]}}', "proposed: duplicate key 'id' in a JSON object"),
            ('{"baseline": ' + empty + ', "proposed": ' + empty + ', "limit": 1, "limit": 2}',
             "duplicate key 'limit' in a JSON object")):
        response = await api.post(url, headers={**headers, "Content-Type": "application/json"}, content=body)
        assert response.status_code == 400, body
        assert response.json()["detail"] == detail, body
    for body in ({"baseline": BASELINE}, {"baseline": BASELINE, "proposed": PROPOSED, "limit": 51},
                 {"baseline": BASELINE, "proposed": PROPOSED, "run_ids": []},
                 {"baseline": BASELINE, "proposed": PROPOSED, "execution_state": "done"},
                 {"baseline": BASELINE, "proposed": PROPOSED, "extra": 1}):
        response = await api.post(url, headers=headers, json=body)
        assert response.status_code == 400 and response.json()["code"] == "invalid_request", body
    response = await api.post(url, headers=headers, json={"baseline": BASELINE, "proposed": PROPOSED,
                                                          "cursor": "not-a-cursor"})
    assert response.status_code == 400 and response.json()["code"] == "invalid_cursor"


@pytest.mark.asyncio
async def test_hostile_bodies_are_400_not_500(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    url = f"/v1/projects/{project}/policy-replays"
    headers = {**headers, "Content-Type": "application/json"}
    policies = f'"baseline": {json.dumps(BASELINE)}, "proposed": {json.dumps(PROPOSED)}'
    for body in ('{"baseline": ' + "[" * 200_000 + "]" * 200_000 + "}",
                 "{" + policies + ', "limit": ' + "9" * 5000 + "}",
                 '{"baseline": {"schema_version": "1", "default": "allow", "rules": [], "x": '
                 + "9" * 5000 + "}}",
                 '{"baseline": ',
                 "{" + ",".join(f'"k{index}":0' for index in range(50_000)) + "}"):
        response = await api.post(url, headers=headers, content=body)
        assert response.status_code == 400, body[:80]
        assert response.json()["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_recordings_are_folded_off_the_event_loop(engine, api, monkeypatch):
    import threading

    import anvil_server.policy_replay_routes as routes

    project, headers = await _project(engine, ("runs:read",))
    await _sealed_run(engine, project, "Bash")
    folded_on = []
    original = routes.run_item

    def recording_thread(*args, **kwargs):
        folded_on.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(routes, "run_item", recording_thread)
    response = await _replay(api, project, headers)
    assert response.status_code == 200
    assert folded_on and threading.get_ident() not in folded_on


@pytest.mark.asyncio
async def test_an_unprojectable_run_is_reported_not_fatal(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    run_id, stream_id = await create_run(engine, project)
    await ingest(engine, project, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id, sequence=0,
        type="message.created", occurred_at=datetime.now(timezone.utc), parent_event_ids=[new_uuid7()],
        payload=_payload(role="user", content="hi"))])
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE runs SET capture_status = 'sealed_incomplete', execution_outcome = 'succeeded'
            WHERE project_id = :project AND id = :run
        """), {"project": project, "run": run_id})
    [item] = (await _replay(api, project, headers)).json()["items"]
    assert item["report"] is None and item["blocks_successful_run"] is False
    assert item["error"].startswith("recording cannot be projected: ")


@pytest.mark.asyncio
async def test_a_run_with_no_canonical_form_is_unprojectable_not_a_500(engine, api):
    from anvil_server.canonical import NO_CANONICAL_FORM

    project, headers = await _project(engine, ("runs:read",))
    shell = await _sealed_run(engine, project, "Bash")
    run_id, stream_id = await create_run(engine, project)
    invocation = new_uuid7()
    now = datetime.now(timezone.utc)
    huge = {"count": 2**60}  # ingests and seals, but has no canonical hash
    await ingest(engine, project, run_id, stream_id, [
        Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id, sequence=0,
              type="tool.requested", occurred_at=now, invocation_id=invocation,
              payload=_payload(tool_name="Bash", arguments=huge)),
        Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id, sequence=1,
              type="tool.completed", occurred_at=now, invocation_id=invocation,
              payload=_payload(tool_name="Bash", arguments=huge, result="ok")),
    ])
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE runs SET capture_status = 'sealed_complete', execution_outcome = 'succeeded'
            WHERE project_id = :project AND id = :run
        """), {"project": project, "run": run_id})

    response = await _replay(api, project, headers)

    assert response.status_code == 200, response.text
    assert str(2**60) not in response.text
    items = {item["run_id"]: item for item in response.json()["items"]}
    assert set(items) == {shell, str(run_id)}
    assert items[str(run_id)]["report"] is None and items[str(run_id)]["report_hash"] is None
    assert items[str(run_id)]["blocks_successful_run"] is False
    assert items[str(run_id)]["error"] == "recording cannot be projected: " + NO_CANONICAL_FORM
    assert items[shell]["blocks_successful_run"] is True


@pytest.mark.asyncio
async def test_the_cli_pages_through_the_api_and_gates(engine, tmp_path, monkeypatch):
    project, headers = await _project(engine, ("runs:read",))
    for _ in range(3):
        await _sealed_run(engine, project, "Bash")
    baseline, proposed = tmp_path / "baseline.json", tmp_path / "proposed.json"
    baseline.write_text(json.dumps(BASELINE))
    proposed.write_text(json.dumps(PROPOSED))
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", "0123456789abcdef0123456789abcdef")
    token = headers["Authorization"].split()[1]
    with LiveServer(app) as base:
        root = base.removesuffix("/v1")
        command = [sys.executable, "-m", "anvil_server.cli", "policy", "replay", "--baseline", str(baseline),
                   "--proposed", str(proposed), "--api", root, "--project", str(project), "--runs", "all"]
        result = await _run(command, {"ANVIL_TOKEN": token})
        assert result.returncode == 4, result.stderr
        output = json.loads(result.stdout)
        assert len(output["runs"]) == 3 and len(output["blocked_successful_runs"]) == 3
        never = await _run(command + ["--fail-on", "never"], {"ANVIL_TOKEN": token})
        assert never.returncode == 0, never.stderr
        missing = await _run(command[:-1] + [str(new_uuid7())], {"ANVIL_TOKEN": token})
        assert missing.returncode == 1 and "404" in missing.stderr
        unauthorized = await _run(command, {"ANVIL_TOKEN": "anv_wrong"})
        assert unauthorized.returncode == 3 and "401" in unauthorized.stderr


async def _run(command, env):
    import asyncio

    environment = {**os.environ, **env,
                   "PYTHONPATH": os.pathsep.join([str(ROOT / "server"), str(ROOT / "sdk/python")])}
    return await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True,
                                   env=environment, timeout=60)


@pytest.mark.asyncio
async def test_responses_match_the_published_schema(engine, api):
    project, headers = await _project(engine, ("runs:read",))
    for _ in range(2):
        await _sealed_run(engine, project, "Bash")
    run_id, stream_id = await create_run(engine, project)
    await ingest(engine, project, run_id, stream_id, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id, sequence=0,
        type="message.created", occurred_at=datetime.now(timezone.utc), parent_event_ids=[new_uuid7()],
        payload=_payload(role="user", content="hi"))])
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            UPDATE runs SET capture_status = 'sealed_complete' WHERE project_id = :project AND id = :run
        """), {"project": project, "run": run_id})
    validator = published_validator("PolicyReplayPage")
    first = (await _replay(api, project, headers, limit=2)).json()
    second = (await _replay(api, project, headers, limit=2, cursor=first["next_cursor"])).json()
    for page in (first, second):
        assert [error.message for error in validator.iter_errors(page)] == []
    assert any(item["error"] for item in first["items"] + second["items"])
