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
