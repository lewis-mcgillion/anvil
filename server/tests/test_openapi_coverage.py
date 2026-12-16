"""Compare published REST operations to the running Python service."""

from pathlib import Path

import yaml

from anvil_server.app import app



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
