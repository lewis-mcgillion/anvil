"""Large pagination, filters and SSE resume against real PostgreSQL."""

import asyncio
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from starlette.requests import Request

from anvil_server.app import app
from anvil_server.auth import key_hash
from anvil_server.capture import create_run, ingest, seal_run
from anvil_server.database import project_connection
from anvil_server.events import Event

from test_postgres_integration import PROJECT, _key, engine, new_uuid7  # noqa: F401

CURSOR_SECRET = b"0123456789abcdef0123456789abcdef"


def _events(run_id, stream_id, start, count, final_type=None):
    events = [Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
                    sequence=sequence, type="message.created",
                    occurred_at=datetime.now(timezone.utc), payload={"n": sequence}, replay_safe=True)
              for sequence in range(start, start + count)]
    if final_type:
        events[-1] = events[-1].model_copy(update={"type": final_type})
    return events


async def _add_stream(engine, run_id):
    stream_id = new_uuid7()
    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            INSERT INTO run_streams(id, run_id, project_id, name)
            VALUES (:stream, :run, :project, :name)
        """), {"stream": stream_id, "run": run_id, "project": PROJECT, "name": str(stream_id)})
    return stream_id


def _client():
    app.state.cursor_secret = CURSOR_SECRET
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _all_pages(client, url, headers, params):
    ids, cursor, pages = [], None, 0
    while True:
        response = await client.get(url, params={**params, **({"cursor": cursor} if cursor else {})},
                                    headers=headers)
        assert response.status_code == 200, response.text
        pages += 1
        ids += [item["event_id"] for item in response.json()["items"]]
        cursor = response.json()["next_cursor"]
        if cursor is None:
            return ids, pages


@pytest.mark.asyncio
async def test_large_multi_stream_pagination_returns_every_event_once_in_order(engine):
    run_id, first_stream = await create_run(engine, PROJECT)
    second_stream = await _add_stream(engine, run_id)
    inserted = []
    for start in (0, 500, 1000):
        for stream_id in (first_stream, second_stream):
            batch = _events(run_id, stream_id, start, 500 if start < 1000 else 250)
            await ingest(engine, PROJECT, run_id, stream_id, batch)
            inserted += batch
    assert len(inserted) == 2500
    expected = [str(event.event_id) for event in
                sorted(inserted, key=lambda event: (event.stream_id, event.sequence, event.event_id))]
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}
    async with _client() as client:
        ids, pages = await _all_pages(client, f"/v1/projects/{PROJECT}/runs/{run_id}/events",
                                      headers, {"limit": 500})
    assert pages == 5
    assert ids == expected


@pytest.mark.asyncio
async def test_event_filters_and_cursor_bound_to_its_filters(engine):
    run_id, first_stream = await create_run(engine, PROJECT)
    second_stream = await _add_stream(engine, run_id)
    first = _events(run_id, first_stream, 0, 3, final_type="run.completed")
    second = _events(run_id, second_stream, 0, 2, final_type="run.completed")
    await ingest(engine, PROJECT, run_id, first_stream, first)
    await ingest(engine, PROJECT, run_id, second_stream, second)
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}
    url = f"/v1/projects/{PROJECT}/runs/{run_id}/events"
    async with _client() as client:
        by_stream = await client.get(url, params={"stream_id": str(second_stream)}, headers=headers)
        assert [item["event_id"] for item in by_stream.json()["items"]] == [
            str(event.event_id) for event in second]
        by_type = await client.get(url, params={"type": "run.completed"}, headers=headers)
        assert {item["event_id"] for item in by_type.json()["items"]} == {
            str(first[-1].event_id), str(second[-1].event_id)}
        page = await client.get(url, params={"type": "message.created", "limit": 1}, headers=headers)
        cursor = page.json()["next_cursor"]
        assert cursor
        changed = await client.get(url, params={"type": "run.completed", "limit": 1, "cursor": cursor},
                                   headers=headers)
        assert changed.status_code == 400
        assert changed.json()["code"] == "invalid_cursor"
        unknown = await client.get(url, params={"type": "not.a.real.event"}, headers=headers)
        assert unknown.status_code == 400
        assert unknown.json()["code"] == "invalid_request"
        omitted = await client.get(url, params={"limit": 1}, headers=headers)
        empty = await client.get(url, params={"type": "", "limit": 1}, headers=headers)
        assert omitted.status_code == empty.status_code == 200
        assert empty.json()["items"] == []
        assert (await client.get(url, params={"type": "", "cursor": omitted.json()["next_cursor"]},
                                 headers=headers)).status_code == 400
        empty_cursor = await client.get(url, params={"cursor": ""}, headers=headers)
        assert empty_cursor.status_code == 400
        assert empty_cursor.json()["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_run_filters_and_cursor_bound_to_its_filters(engine):
    sealed_run, sealed_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, sealed_run, sealed_stream,
                 _events(sealed_run, sealed_stream, 0, 1, final_type="run.completed"))
    await seal_run(engine, PROJECT, sealed_run)
    open_run, _ = await create_run(engine, PROJECT)
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}
    url = f"/v1/projects/{PROJECT}/runs"
    async with _client() as client:
        succeeded = (await client.get(url, params={"execution_state": "succeeded", "limit": 500},
                                      headers=headers)).json()["items"]
        assert str(sealed_run) in {item["id"] for item in succeeded}
        assert {item["execution_state"] for item in succeeded} == {"succeeded"}
        still_open = (await client.get(url, params={"capture_state": "open", "limit": 500},
                                       headers=headers)).json()["items"]
        assert str(open_run) in {item["id"] for item in still_open}
        assert {item["capture_state"] for item in still_open} == {"open"}
        page = await client.get(url, params={"limit": 1}, headers=headers)
        cursor = page.json()["next_cursor"]
        assert cursor
        changed = await client.get(url, params={"limit": 1, "cursor": cursor, "capture_state": "open"},
                                   headers=headers)
        assert changed.status_code == 400
        assert changed.json()["code"] == "invalid_request"
        empty = await client.get(url, params={"cursor": ""}, headers=headers)
        assert empty.status_code == 400
        assert empty.json()["code"] == "invalid_request"


def _checkpoint(run_id, stream_id, sequence, label):
    return Event(schema_version="1", event_id=new_uuid7(), run_id=run_id, stream_id=stream_id,
                 sequence=sequence, type="state.checkpoint", occurred_at=datetime.now(timezone.utc),
                 payload={"label": label, "state": {"reason": "broke the migration"},
                          "redactions": [], "replay_safe": False})


@pytest.mark.asyncio
async def test_checkpoint_label_filter_lists_runs_with_that_checkpoint_and_only_those(engine):
    flagged = []
    for flags in (1, 2):
        run_id, stream_id = await create_run(engine, PROJECT)
        await ingest(engine, PROJECT, run_id, stream_id,
                     _events(run_id, stream_id, 0, 1)
                     + [_checkpoint(run_id, stream_id, 1 + n, "claude_code.flag") for n in range(flags)])
        flagged.append(str(run_id))
    other_label, other_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, other_label, other_stream,
                 [_checkpoint(other_label, other_stream, 0, "claude_code.working_tree.start")])
    # The label must be the checkpoint's own label, not a string elsewhere in a payload.
    elsewhere, elsewhere_stream = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, elsewhere, elsewhere_stream, [Event(
        schema_version="1", event_id=new_uuid7(), run_id=elsewhere, stream_id=elsewhere_stream, sequence=0,
        type="message.created", occurred_at=datetime.now(timezone.utc),
        payload={"label": "claude_code.flag", "role": "user", "content": "claude_code.flag"})])
    plain, _ = await create_run(engine, PROJECT)
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}
    flag = {"checkpoint_label": "claude_code.flag"}
    async with _client() as client:
        for url, scope in ((f"/v1/projects/{PROJECT}/runs", {}), ("/v1/runs", {"project_id": str(PROJECT)})):
            listed = await client.get(url, params={**scope, **flag, "limit": 500}, headers=headers)
            assert listed.status_code == 200, listed.text
            ids = [item["id"] for item in listed.json()["items"]]
            # Every run listed has the label, so the ones made here are exactly the flagged two.
            assert set(flagged) <= set(ids)
            assert not {str(other_label), str(elsewhere), str(plain)} & set(ids)
            assert len(ids) == len(set(ids))
            everything = await client.get(url, params={**scope, "limit": 500}, headers=headers)
            assert {str(other_label), str(elsewhere), str(plain), *flagged} <= {
                item["id"] for item in everything.json()["items"]}
        # Pages under the filter stay filtered, and a cursor is bound to the label.
        url = f"/v1/projects/{PROJECT}/runs"
        first = await client.get(url, params={**flag, "limit": 1}, headers=headers)
        assert first.status_code == 200 and first.json()["items"][0]["id"] in flagged
        cursor = first.json()["next_cursor"]
        assert cursor
        second = await client.get(url, params={**flag, "limit": 1, "cursor": cursor}, headers=headers)
        assert second.status_code == 200, second.text
        assert second.json()["items"][0]["id"] in flagged
        assert second.json()["items"][0]["id"] != first.json()["items"][0]["id"]
        unfiltered = await client.get(url, params={"limit": 1, "cursor": cursor}, headers=headers)
        assert unfiltered.status_code == 400
        assert unfiltered.json()["code"] == "invalid_request"
        # A NUL byte passes a length check but Postgres rejects it in text, which was a 500.
        for bad in ("", "x" * 257, "claude_code\x00flag"):
            refused = await client.get(url, params={"checkpoint_label": bad}, headers=headers)
            assert refused.status_code == 400
            assert refused.json()["code"] == "invalid_request"


class _SSEConnection:
    """Drives the ASGI app directly so frames can be read before the response ends."""

    def __init__(self, path, headers):
        self.chunks = asyncio.Queue()
        self.disconnected = asyncio.Event()
        self.buffer = ""
        self.requested = False
        path, _, query = path.partition("?")
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
                 "root_path": "", "server": ("test", 80), "client": ("127.0.0.1", 1),
                 "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()]}
        self.task = asyncio.create_task(app(scope, self._receive, self._send))

    async def _receive(self):
        if not self.requested:
            self.requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.disconnected.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message):
        if message["type"] == "http.response.body":
            await self.chunks.put(message.get("body", b"").decode())
            if not message.get("more_body", False):
                await self.chunks.put(None)

    async def frame_ids(self, count=None):
        ids = []
        while count is None or len(ids) < count:
            while "\n\n" not in self.buffer:
                chunk = await asyncio.wait_for(self.chunks.get(), timeout=10)
                if chunk is None:
                    return ids
                self.buffer += chunk
            frame, self.buffer = self.buffer.split("\n\n", 1)
            ids += [line[4:] for line in frame.splitlines() if line.startswith("id: ")]
        return ids

    async def close(self):
        self.disconnected.set()
        await asyncio.wait_for(self.task, timeout=10)


@pytest.mark.asyncio
async def test_sse_resume_from_last_event_id_joins_without_loss_or_duplicates(engine):
    run_id, stream_id = await create_run(engine, PROJECT)
    head = _events(run_id, stream_id, 0, 6)
    await ingest(engine, PROJECT, run_id, stream_id, head)
    app.state.engine = engine
    app.state.cursor_secret = CURSOR_SECRET
    headers = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}
    path = f"/v1/projects/{PROJECT}/runs/{run_id}/watch"

    first = _SSEConnection(path, headers)
    received = await first.frame_ids(3)
    await first.close()

    tail = _events(run_id, stream_id, 6, 4, final_type="run.completed")
    await ingest(engine, PROJECT, run_id, stream_id, tail)
    await seal_run(engine, PROJECT, run_id)

    second = _SSEConnection(path, {**headers, "Last-Event-ID": received[-1]})
    resumed = await second.frame_ids()
    await second.close()

    assert received + resumed == [str(event.event_id) for event in head + tail]

    async with _client() as client:
        unknown = await client.get(path, headers={**headers, "Last-Event-ID": str(new_uuid7())})
    assert unknown.status_code == 409
    assert unknown.json()["code"] == "resume_unavailable"


@pytest.mark.asyncio
async def test_sse_ends_without_new_events_once_the_key_is_revoked(engine):
    run_id, stream_id = await create_run(engine, PROJECT)
    app.state.engine = engine
    token = await _key(engine, ["runs:read"])
    watch = _SSEConnection(f"/v1/projects/{PROJECT}/runs/{run_id}/watch",
                           {"Authorization": f"Bearer {token}"})
    assert await asyncio.wait_for(watch.chunks.get(), timeout=10) == ": keepalive\n\n"

    async with project_connection(engine, PROJECT) as connection:
        await connection.execute(text("""
            UPDATE api_keys SET revoked_at = clock_timestamp()
            WHERE project_id = :project AND key_hash = :hash
        """), {"project": PROJECT, "hash": key_hash(token)})
    await ingest(engine, PROJECT, run_id, stream_id, _events(run_id, stream_id, 0, 1))

    assert await watch.frame_ids() == []
    await watch.close()


@pytest.mark.asyncio
async def test_sse_rejects_an_empty_last_event_id(engine):
    run_id, _ = await create_run(engine, PROJECT)
    app.state.engine = engine
    headers = {"Authorization": f"{'Bearer'} {await _key(engine, ['runs:read'])}",
               "Last-Event-ID": ""}
    async with _client() as client:
        response = await client.get(f"/v1/projects/{PROJECT}/runs/{run_id}/watch",
                                    headers=headers)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_sse_generator_ends_when_client_disconnects(engine, monkeypatch):
    run_id, stream_id = await create_run(engine, PROJECT)
    await ingest(engine, PROJECT, run_id, stream_id, _events(run_id, stream_id, 0, 2))
    app.state.engine = engine
    headers = {"Authorization": f"Bearer {await _key(engine, ['runs:read'])}"}

    async def disconnected(self):
        return True

    monkeypatch.setattr(Request, "is_disconnected", disconnected)
    async with _client() as client:
        response = await asyncio.wait_for(client.get(
            f"/v1/projects/{PROJECT}/runs/{run_id}/watch", headers=headers), timeout=10)
    assert response.status_code == 200
    assert response.text == ""
