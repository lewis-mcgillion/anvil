"""OIDC bearer JWTs authenticate API requests through project grants on PostgreSQL."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import text

from anvil_server.app import app
from anvil_server.database import project_connection
from anvil_server.jobs import JobQueue

from conftest import plant
from test_oidc_jwks import jwk, signed_token
from test_postgres_admin_contract import ORGANIZATION, OTHER_PROJECT, client, project_key
from test_postgres_integration import PROJECT, engine, new_uuid7  # noqa: F401

ISSUER = "https://identity.example"
AUDIENCE = "anvil-api"


@pytest.fixture(scope="module")
def keys():
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


@pytest.fixture
def jwks_file(tmp_path, monkeypatch, keys):
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps({"keys": [jwk(keys[0], "current")]}))
    monkeypatch.setattr(app.state, "oidc", (ISSUER, AUDIENCE, path), raising=False)
    return path


def bearer(key, *, kid="current", project=PROJECT, subject="user-a", **overrides):
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": subject, "project_id": str(project),
              "exp": int(datetime.now(timezone.utc).timestamp()) + 120, **overrides}
    return {"Authorization": "Bearer " + plant(signed_token(key, kid=kid, claims=claims))}


async def grant(engine, role):
    subject, principal = f"user-{new_uuid7()}", new_uuid7()
    async with engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO principals(id, organization_id, subject, kind)
            VALUES (:id, :organization, :subject, 'user')
        """), {"id": principal, "organization": ORGANIZATION, "subject": subject})
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO project_grants(project_id, organization_id, principal_id, role)
            VALUES (:project, :organization, :principal, :role)
        """), {"project": PROJECT, "organization": ORGANIZATION, "principal": principal,
               "role": role})
    return subject


def list_projects(http, headers):
    return http.get("/v1/projects", params={"project_id": str(PROJECT)}, headers=headers)


def without_request_id(response):
    return {key: value for key, value in response.json().items() if key != "request_id"}


@pytest.mark.asyncio
async def test_a_granted_subject_authenticates_and_an_api_key_still_works(engine, jwks_file, keys):
    app.state.engine = engine
    viewer = await grant(engine, "viewer")
    async with client() as http:
        assert (await list_projects(http, bearer(keys[0], subject=viewer))).status_code == 200
        api_key = await project_key(engine, PROJECT, ["runs:read"])
        assert (await list_projects(http, api_key)).status_code == 200


@pytest.mark.asyncio
async def test_every_rejected_token_gets_the_api_key_401(engine, jwks_file, keys, monkeypatch):
    app.state.engine = engine
    viewer = await grant(engine, "viewer")
    now = int(datetime.now(timezone.utc).timestamp())
    valid = bearer(keys[0], subject=viewer)["Authorization"]
    header, payload, signature = valid.removeprefix("Bearer ").split(".")
    tampered = signature[:10] + ("B" if signature[10] == "A" else "A") + signature[11:]
    rejected = {
        "expired": bearer(keys[0], subject=viewer, exp=now - 1),
        "wrong audience": bearer(keys[0], subject=viewer, aud="other-api"),
        "wrong issuer": bearer(keys[0], subject=viewer, iss="https://other.example"),
        "tampered signature": {"Authorization": f"Bearer {header}.{payload}.{tampered}"},
        "unknown kid": bearer(keys[1], kid="unknown", subject=viewer),
        "other project": bearer(keys[0], subject=viewer, project=OTHER_PROJECT),
        "no grant": bearer(keys[0], subject=f"user-{new_uuid7()}"),
    }
    async with client() as http:
        expected = await list_projects(http, {"Authorization": "Bearer anv_not-a-real-key"})
        assert expected.status_code == 401
        for case, headers in rejected.items():
            response = await list_projects(http, headers)
            assert response.status_code == 401, case
            assert response.headers["WWW-Authenticate"] == "Bearer", case
            assert without_request_id(response) == without_request_id(expected), case
        monkeypatch.setattr(app.state, "oidc", None)
        unconfigured = await list_projects(http, {"Authorization": valid})
        assert unconfigured.status_code == 401
        assert without_request_id(unconfigured) == without_request_id(expected)


@pytest.mark.asyncio
async def test_a_rewritten_jwks_file_rotates_keys_without_a_restart(engine, jwks_file, keys):
    app.state.engine = engine
    viewer = await grant(engine, "viewer")
    async with client() as http:
        assert (await list_projects(http, bearer(keys[0], subject=viewer))).status_code == 200
        jwks_file.write_text(json.dumps({"keys": [jwk(keys[1], "next")]}))
        assert (await list_projects(http, bearer(keys[1], kid="next", subject=viewer))).status_code == 200
        assert (await list_projects(http, bearer(keys[0], subject=viewer))).status_code == 401


@pytest.mark.asyncio
async def test_a_viewer_cannot_administer_or_capture(engine, jwks_file, keys):
    app.state.engine = engine
    viewer = bearer(keys[0], subject=await grant(engine, "viewer"))
    async with client() as http:
        admin = await http.patch(f"/v1/projects/{PROJECT}", json={"retention_days": 30},
                                 headers=viewer)
        assert admin.status_code == 403
        assert admin.json()["code"] == "forbidden"
        capture = await http.post(f"/v1/projects/{PROJECT}/runs",
                                  json={"agent_name": "agent", "adapter": "adk",
                                        "adapter_version": "1"},
                                  headers={**viewer, "Idempotency-Key": str(new_uuid7())})
        assert capture.status_code == 403
        assert capture.json()["code"] == "forbidden"


@pytest.mark.asyncio
async def test_job_status_honors_the_grant_and_fails_closed(engine, jwks_file, keys):
    app.state.engine = engine
    viewer = bearer(keys[0], subject=await grant(engine, "viewer"))
    queue = JobQueue(engine, timedelta(seconds=30))
    export_job, seal_job = new_uuid7(), new_uuid7()
    await queue.create(PROJECT, export_job, "export")
    await queue.create(PROJECT, seal_job, "seal")
    try:
        async with client() as http:
            export = await http.get(f"/v1/projects/{PROJECT}/jobs/{export_job}", headers=viewer)
            assert export.status_code == 200, export.text
            assert (await http.get(f"/v1/projects/{PROJECT}/jobs/{seal_job}",
                                   headers=viewer)).status_code == 403
            expired = bearer(keys[0], subject="user-a", exp=0)
            assert (await http.get(f"/v1/projects/{PROJECT}/jobs/{export_job}",
                                   headers=expired)).status_code == 401
    finally:
        # Leave no queued jobs behind for tests that claim the next job by kind.
        for job in (export_job, seal_job):
            await queue.cancel(PROJECT, job)
