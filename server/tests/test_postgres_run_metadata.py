"""Runs with NULL agent, adapter and adapter version read back as the published `Run` (#515).

Migration 0003 added these columns as nullable. Rows written before it, runs
imported from an archive with no `run.started` metadata, and rows inserted
directly (as tests/tenant-isolation.sql does) carry NULLs. The run list and run
detail endpoints must still return documents that validate against
`api/openapi.yaml`.
"""

import pytest
from sqlalchemy import text

from anvil_server.database import project_connection

from openapi_schema import published_validator
from test_postgres_capture import _project, api  # noqa: F401  (fixture)
from test_postgres_integration import engine, new_uuid7  # noqa: F401  (fixture)


@pytest.mark.asyncio
async def test_a_run_without_metadata_validates_in_the_list_and_detail(engine, api):
    project, headers = await _project(engine, scopes=("runs:read",))
    run_id = new_uuid7()
    async with project_connection(engine, project) as connection:
        await connection.execute(text("""
            INSERT INTO runs (id, project_id, agent_name, adapter, adapter_version)
            VALUES (:run, :project, NULL, NULL, NULL)
        """), {"run": run_id, "project": project})
    validator = published_validator("Run")

    listed = await api.get("/v1/runs", params={"project_id": str(project)}, headers=headers)
    assert listed.status_code == 200, listed.text
    [item] = listed.json()["items"]
    assert item["id"] == str(run_id)
    assert (item["agent_name"], item["adapter"], item["adapter_version"]) == (None, None, None)
    assert [error.message for error in validator.iter_errors(item)] == []

    project_listed = await api.get(f"/v1/projects/{project}/runs", headers=headers)
    assert project_listed.status_code == 200, project_listed.text
    assert project_listed.json()["items"] == [item]

    detail = await api.get(f"/v1/runs/{run_id}", params={"project_id": str(project)}, headers=headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert (body["agent_name"], body["adapter"], body["adapter_version"]) == (None, None, None)
    assert [error.message for error in validator.iter_errors(body)] == []

    project_detail = await api.get(f"/v1/projects/{project}/runs/{run_id}", headers=headers)
    assert project_detail.status_code == 200, project_detail.text
    assert project_detail.json() == body
