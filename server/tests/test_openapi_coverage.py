"""Compare published REST operations to the running Python service."""

import re
from pathlib import Path

import pytest
import yaml

from anvil_server.app import app

from test_postgres_integration import engine  # noqa: F401  (fixture)



def contract():
    return yaml.safe_load((Path(__file__).parents[2] / "api/openapi.yaml").read_text())


def test_every_contract_operation_is_served():
    published = contract()
    runtime = app.openapi()["paths"]
    missing = []
    for path, operations in published["paths"].items():
        for method in operations:
            if method.lower() not in {"get", "post", "patch", "delete", "put"}:
                continue
            if method.lower() not in runtime.get("/v1" + path, {}):
                missing.append(f"{method.upper()} {path}")
    assert missing == [], "Published operations the service does not serve: " + repr(missing)


def test_export_redaction_profile_is_reserved():
    profile = contract()["components"]["schemas"]["ExportRequest"]["properties"]["redaction_profile"]
    assert profile["deprecated"] is True
    assert "unsupported" in profile["description"]
    assert "400 invalid_request" in profile["description"]


def test_readiness_failure_is_a_not_ready_problem():
    published = contract()
    response = published["paths"]["/health/ready"]["get"]["responses"]["503"]
    assert set(response["content"]) == {"application/problem+json"}
    problem = response["content"]["application/problem+json"]
    assert problem["schema"] == {"$ref": "#/components/schemas/Problem"}
    assert problem["example"]["code"] == "not_ready"
    assert "not_ready" in published["components"]["schemas"]["Problem"]["properties"]["code"]["enum"]


def schema_validator(name):
    """A JSON Schema validator for one OpenAPI 3.0 component schema."""
    import copy

    from jsonschema import Draft202012Validator

    def convert(node):
        if isinstance(node, list):
            return [convert(item) for item in node]
        if not isinstance(node, dict):
            return node
        node = {key: convert(value) for key, value in node.items()}
        if "$ref" in node:
            node["$ref"] = node["$ref"].replace("#/components/schemas/", "#/$defs/")
        if node.pop("nullable", False):
            node = {"anyOf": [node, {"type": "null"}]}
        return node

    schemas = copy.deepcopy(contract()["components"]["schemas"])
    definitions = {key: convert(value) for key, value in schemas.items()}
    return Draft202012Validator({"$defs": definitions, "$ref": f"#/$defs/{name}"})


def schema_errors(name, document):
    return [f"{list(error.absolute_path)}: {error.message}"
            for error in schema_validator(name).iter_errors(document)]


@pytest.mark.asyncio
async def test_run_responses_match_the_published_run_schema(engine):
    from httpx import ASGITransport, AsyncClient

    from test_postgres_integration import PROJECT, _key, new_uuid7

    writer = {"Authorization": f"Bearer {await _key(engine, ['capture:write'])}"}
    reader = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(f"/v1/projects/{PROJECT}/runs",
                                    headers={**writer, "Idempotency-Key": str(new_uuid7())},
                                    json={"agent_name": "a", "adapter": "manual", "adapter_version": "1"})
        assert created.status_code == 201, created.text
        fetched = await client.get(f"/v1/runs/{created.json()['id']}",
                                   params={"project_id": str(PROJECT)}, headers=reader)
    assert fetched.status_code == 200, fetched.text
    assert schema_errors("Run", created.json()) == []
    assert schema_errors("Run", fetched.json()) == []
    assert fetched.json()["started_at"] == created.json()["started_at"]
    assert "trace_id" not in created.json() and "trace_id" not in fetched.json()


@pytest.mark.asyncio
async def test_every_route_returning_runs_matches_the_published_run_schema(engine):
    """createRun, getRun (both paths) and listRuns (both paths) for runs with and without a trace.

    A fresh project holds only runs created through the API, so every list item is checked.
    """
    from httpx import ASGITransport, AsyncClient

    from test_postgres_capture import CURSOR_SECRET, _project, _project_headers
    from test_postgres_integration import new_uuid7

    PROJECT, writer = await _project(engine)
    reader = await _project_headers(engine, PROJECT, ("runs:read",))
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    bodies = {"untraced": {"agent_name": "a", "adapter": "manual", "adapter_version": "1"},
              "traced": {"agent_name": "a", "adapter": "manual", "adapter_version": "1",
                         "trace_id": "0123456789abcdef0123456789abcdef"}}
    documents, run_ids = [], {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for name, body in bodies.items():
            created = await client.post(f"/v1/projects/{PROJECT}/runs",
                                        headers={**writer, "Idempotency-Key": str(new_uuid7())}, json=body)
            assert created.status_code == 201, created.text
            run_ids[name] = created.json()["id"]
            documents.append((f"createRun {name}", created.json()))
            for path, params in ((f"/v1/runs/{run_ids[name]}", {"project_id": str(PROJECT)}),
                                 (f"/v1/projects/{PROJECT}/runs/{run_ids[name]}", {})):
                fetched = await client.get(path, params=params, headers=reader)
                assert fetched.status_code == 200, fetched.text
                documents.append((f"GET {path}", fetched.json()))
        listed = {}
        for path, params in (("/v1/runs", {"project_id": str(PROJECT), "limit": 500}),
                             (f"/v1/projects/{PROJECT}/runs", {"limit": 500})):
            page = await client.get(path, params=params, headers=reader)
            assert page.status_code == 200, page.text
            assert schema_errors("RunPage", page.json()) == [], path
            assert len(page.json()["items"]) == len(bodies), path
            listed[path] = {item["id"]: item for item in page.json()["items"]}
            documents += [(f"GET {path} item {item['id']}", item) for item in page.json()["items"]]
    failures = {label: errors for label, document in documents if (errors := schema_errors("Run", document))}
    assert failures == {}
    for path, items in listed.items():
        assert "trace_id" not in items[run_ids["untraced"]], path
        assert items[run_ids["traced"]]["trace_id"] == bodies["traced"]["trace_id"], path
        assert items[run_ids["untraced"]]["recording_id"] is None, path


@pytest.mark.asyncio
async def test_captured_events_match_the_published_event_schema(engine, monkeypatch):
    import asyncio
    import os

    from httpx import ASGITransport, AsyncClient

    from anvil import AnvilClient, RedactionPolicy
    from test_postgres_capture import CURSOR_SECRET, LiveServer
    from test_postgres_integration import PROJECT, _key

    capture = await _key(engine, ["capture:write"])
    reader = await _key(engine, ["runs:read"])
    monkeypatch.setenv("ANVIL_DATABASE_URL", os.environ["ANVIL_TEST_DATABASE_URL"])
    monkeypatch.setenv("ANVIL_CURSOR_SECRET", CURSOR_SECRET.decode())

    def upload(endpoint):
        with AnvilClient(endpoint, capture, project_id=str(PROJECT),
                         redaction=RedactionPolicy(allow=("/content", "/arguments", "/result"))) as sdk:
            with sdk.run("schema-agent") as run:
                run.message("user", "hello")
                with run.span():
                    run.tool_requested("lookup", {"sku": "A"})
                    run.tool_completed("lookup", {"sku": "A"}, {"ok": True})
        return run.run_id

    with LiveServer(app) as endpoint:
        run_id = await asyncio.to_thread(upload, endpoint)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/runs/{run_id}/events",
                                    params={"project_id": str(PROJECT)},
                                    headers={"Authorization": f"Bearer {reader}"})
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 5
    assert {item["event_id"]: schema_errors("Event", item) for item in items} == {
        item["event_id"]: [] for item in items}
    for item in items:
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", item["occurred_at"]), item


def test_job_cancellation_publishes_the_cancelled_job_identity():
    schema = contract()["components"]["schemas"]["JobCancellation"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"id", "kind", "status", "outcome", "attempts", "created_at"}
    assert set(schema["properties"]) == set(schema["required"])
    assert schema["properties"]["created_at"]["format"] == "date-time"


#: Operations whose path does not name the project, so the query must.
PROJECT_BY_QUERY = ("listRuns", "getRun", "listRunEvents", "getRecordingProjection",
                    "createReexecution", "getReexecution", "metrics")


def operations():
    for path, methods in contract()["paths"].items():
        for method, operation in methods.items():
            if isinstance(operation, dict) and "operationId" in operation:
                yield operation["operationId"], path, method, operation


def resolved_parameters(operation):
    components = contract()["components"]["parameters"]
    for parameter in operation.get("parameters", []):
        if "$ref" in parameter:
            parameter = components[parameter["$ref"].rsplit("/", 1)[1]]
        yield parameter


@pytest.mark.parametrize("operation_id", PROJECT_BY_QUERY)
def test_operations_scoped_by_query_require_project_id(operation_id):
    [operation] = [op for name, _, _, op in operations() if name == operation_id]
    [project] = [p for p in resolved_parameters(operation) if p["name"] == "project_id"]
    assert project["in"] == "query"
    assert project["required"] is True


def test_every_operation_names_its_project():
    """An operation outside a project path takes ``project_id`` from the query, unless it is global."""
    global_operations = {"createProject", "listProjects", "liveness", "readiness"}
    unscoped = [
        name for name, path, _, operation in operations()
        if "{project_id}" not in path and name not in global_operations
        and not any(p["name"] == "project_id" and p.get("required") for p in resolved_parameters(operation))
    ]
    assert unscoped == []


def spec_request(operation_id, project):
    """Build the request a client generated from the contract would send."""
    from test_postgres_integration import new_uuid7

    [(path, method, operation)] = [(p, m, op) for name, p, m, op in operations() if name == operation_id]
    path = re.sub(r"\{[a-z_]+\}", lambda _: str(new_uuid7()), path)
    params, headers = {}, {}
    for parameter in resolved_parameters(operation):
        if not parameter.get("required") or parameter["in"] == "path":
            continue
        if parameter["in"] == "query":
            assert parameter["name"] == "project_id", parameter
            params[parameter["name"]] = str(project)
        elif parameter["in"] == "header":
            headers[parameter["name"]] = str(new_uuid7())
    body = None
    if operation.get("requestBody", {}).get("required"):
        assert operation_id == "createReexecution", operation_id
        body = {"recording_id": str(new_uuid7()), "agent_version_id": str(new_uuid7()),
                "model_mode": "recorded", "fixture_matching": "strict", "initial_state": {}}
    return method.upper(), "/v1" + path, params, headers, body


@pytest.mark.asyncio
async def test_a_request_built_from_the_contract_is_not_rejected_as_invalid(engine):
    from httpx import ASGITransport, AsyncClient

    from test_postgres_capture import _project

    project, auth = await _project(engine, ("runs:read", "replay:write", "metrics:read"))
    app.state.engine = engine
    app.state.cursor_secret = b"0123456789abcdef0123456789abcdef"  # listRuns signs its cursors
    statuses = {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for operation_id in PROJECT_BY_QUERY:
            method, path, params, headers, body = spec_request(operation_id, project)
            response = await client.request(method, path, params=params, headers={**auth, **headers},
                                            json=body)
            statuses[operation_id] = response.status_code
    assert {name: status for name, status in statuses.items() if status == 400} == {}
    assert (statuses["listRuns"], statuses["metrics"]) == (200, 200), statuses


def test_run_lists_take_the_published_checkpoint_label_filter():
    published = contract()["paths"]["/runs"]["get"]["parameters"]
    [label] = [p for p in published if p.get("name") == "checkpoint_label"]
    assert label["in"] == "query" and not label.get("required", False)
    assert label["schema"] == {"type": "string", "minLength": 1, "maxLength": 256}
    runtime = app.openapi()["paths"]
    for path in ("/v1/runs", "/v1/projects/{project_id}/runs"):
        names = {p["name"] for p in runtime[path]["get"]["parameters"]}
        assert "checkpoint_label" in names, path


#: Operations served without touching the database, so they never answer the
#: database-timeout 503. ``liveness`` answers from the process alone;
#: ``createProject`` only checks that a bearer credential is present, then
#: answers 401 or 501 without opening a connection.
SERVED_WITHOUT_DATABASE = frozenset({"liveness", "createProject"})

#: Operations that already document their own, more specific 503: readiness
#: answers ``not_ready`` for configuration and migration faults as well.
OWN_NOT_READY = frozenset({"readiness"})


def resolved_response(response):
    if "$ref" in response:
        return contract()["components"]["responses"][response["$ref"].rsplit("/", 1)[1]]
    return response


def test_the_database_timeout_response_is_one_shared_not_ready_problem():
    shared = contract()["components"]["responses"]["DatabaseUnavailable"]
    assert set(shared["content"]) == {"application/problem+json"}
    problem = shared["content"]["application/problem+json"]
    assert problem["schema"] == {"$ref": "#/components/schemas/Problem"}
    assert problem["example"]["status"] == 503
    assert problem["example"]["code"] == "not_ready"
    assert problem["example"]["detail"] == "Database did not answer in time"
    assert schema_errors("Problem", problem["example"]) == []


def test_every_operation_that_reaches_the_database_declares_the_503():
    names = {name for name, _, _, _ in operations()}
    assert SERVED_WITHOUT_DATABASE | OWN_NOT_READY <= names  # the exemptions name real operations
    undeclared = []
    for name, _, method, operation in operations():
        if name in SERVED_WITHOUT_DATABASE:
            assert "503" not in operation["responses"], name
            continue
        declared = operation["responses"].get("503")
        if name not in OWN_NOT_READY:
            if declared != {"$ref": "#/components/responses/DatabaseUnavailable"}:
                undeclared.append(name)
            continue
        content = resolved_response(declared)["content"]
        assert content["application/problem+json"]["schema"] == {"$ref": "#/components/schemas/Problem"}
    assert undeclared == []


def test_the_served_database_timeout_body_matches_the_published_problem(monkeypatch):
    from contextlib import asynccontextmanager

    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError

    class Canceled(Exception):
        sqlstate = "57014"

    def timed_out(*_args, **_kwargs):
        raise OperationalError("SELECT", {}, Canceled("canceling statement due to statement timeout"))

    class Engine:
        @asynccontextmanager
        async def connect(self):
            timed_out()
            yield

        @asynccontextmanager
        async def begin(self):
            timed_out()
            yield

        async def dispose(self):
            pass

    monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
    project = "0199b167-0000-7000-8000-000000000011"
    with TestClient(app, raise_server_exceptions=False) as client:
        monkeypatch.setattr(app.state, "engine", Engine(), raising=False)
        response = client.get("/v1/runs/0199b167-0000-7000-8000-000000000012",
                              params={"project_id": project},
                              headers={"Authorization": "Bearer anv_test_key"})
    assert response.status_code == 503, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert (body["code"], body["detail"]) == ("not_ready", "Database did not answer in time")
    assert schema_errors("Problem", body) == []


def test_event_ingest_publishes_its_required_event_batch_body():
    """The ingest operation keeps the body every SDK sends (review of #528)."""
    operation = contract()["paths"]["/runs/{run_id}/events:batch"]["post"]
    assert operation["operationId"] == "ingestEventBatch"
    body = operation.get("requestBody")
    assert body is not None, "ingestEventBatch lost its requestBody"
    assert body["required"] is True
    assert body["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EventBatch"}


def test_every_component_schema_is_referenced():
    """An orphaned schema means an edit dropped the reference that used it."""
    published = contract()
    text = (Path(__file__).parents[2] / "api/openapi.yaml").read_text()
    referenced = set(re.findall(r"#/components/schemas/([A-Za-z0-9_]+)", text))
    orphans = sorted(set(published["components"]["schemas"]) - referenced)
    assert orphans == [], "Component schemas nothing references: " + repr(orphans)


def test_every_served_request_body_is_published():
    """An operation the service reads a body for must publish that body."""
    published = contract()["paths"]
    runtime = app.openapi()["paths"]
    missing = []
    for path, operations in published.items():
        for method, operation in operations.items():
            if method.lower() not in {"get", "post", "patch", "delete", "put"}:
                continue
            served = runtime.get("/v1" + path, {}).get(method.lower(), {})
            if "requestBody" in served and "requestBody" not in operation:
                missing.append(f"{method.upper()} {path}")
    assert missing == [], "Served bodies missing from the contract: " + repr(missing)
