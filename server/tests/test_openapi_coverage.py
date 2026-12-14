"""Compare published REST operations to the running Python service."""

from pathlib import Path

import yaml

from anvil_server.app import app

KNOWN_MISSING = {
    "POST /reexecutions",
    "GET /reexecutions/{reexecution_id}",
    "POST /projects/{project_id}/suites", "POST /suites/{suite_id}/versions",
    "POST /suite-runs", "GET /suite-runs/{suite_run_id}",
    "GET /suite-runs/{suite_run_id}/report",
}


def contract():
    return yaml.safe_load((Path(__file__).parents[2] / "api/openapi.yaml").read_text())


def test_contract_operations_have_explicit_implementation_status():
    published = contract()
    runtime = app.openapi()["paths"]
    missing = []
    for path, operations in published["paths"].items():
        for method in operations:
            if method.lower() not in {"get", "post", "patch", "delete", "put"}:
                continue
            if method.lower() not in runtime.get("/v1" + path, {}):
                missing.append(f"{method.upper()} {path}")
    assert set(missing) == KNOWN_MISSING, "Contract coverage changed; review missing operations: " + repr(missing)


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
