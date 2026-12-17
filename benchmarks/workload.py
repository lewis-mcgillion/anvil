"""Sealed agent recordings for the seek and comparison benchmarks.

A recording is captured through the public SDK against the API, so its events
are exactly what an instrumented agent would store. Each turn is ten events: a
model request, six streamed chunks and its completion, then one tool call. The
`candidate` variant returns a different tool result on every tenth turn, so a
comparison of a baseline with a candidate has real divergences to report.

Sealing is queued through the API and the queue is worked with the worker's own
`work_once`, so no separate worker process has to run for the project.
"""

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from anvil import AnvilClient, RedactionPolicy
from anvil_server import worker

TURN_EVENTS = 10
# Tool arguments and results, model requests and responses, and messages are
# captured rather than redacted, so a comparison has values to compare.
CAPTURE_POLICY = RedactionPolicy(allow=("/arguments", "/result", "/request", "/response", "/content"))
VARIANTS = ("baseline", "candidate")
# Words, not one repeated character: redaction scans every string.
PROSE = ("the agent asked the search tool for recent results and the model returned "
         "a summary of each source with a brief quote and a link ")


def _turn(run, turn: int, variant: str) -> list[str]:
    ids = []
    with run.span():
        ids.append(run.model_requested("benchmark-model", {"messages": [
            {"role": "user", "content": f"step {turn}: {PROSE}"}]}, provider="benchmark"))
        for index in range(6):
            ids.append(run.model_chunk(index, {"text": PROSE[index * 20:(index + 1) * 20]}))
        ids.append(run.model_completed("benchmark-model", {"text": PROSE, "tool": "search"}))
    with run.span():
        arguments = {"query": f"recent results {turn}"}
        ids.append(run.tool_requested("search", arguments))
        changed = variant == "candidate" and turn % 10 == 0
        result = {"hits": [{"rank": rank, "title": f"source {turn}-{rank}",
                            "summary": PROSE[:80] if not changed else PROSE[80:160]}
                           for rank in range(3)]}
        ids.append(run.tool_completed("search", arguments, result))
    return ids


def record_agent_run(client: AnvilClient, events: int, variant: str, *,
                     run_id: str | None = None, stream_id: str | None = None) -> tuple[str, list[str]]:
    """Capture one run of exactly ``events`` events and return its id and cursors.

    The cursors are the ids of every event between `run.started` and
    `run.completed`, in order, so cursor ``i`` ends the prefix of ``i + 2``
    events. The SDK does not return the ids of those two events.
    """
    if variant not in VARIANTS or events < 3:
        raise ValueError("unknown variant or too few events")
    if client.redaction != CAPTURE_POLICY:
        raise ValueError("record with CAPTURE_POLICY, or the values compared are all redacted")
    cursors: list[str] = []
    with client.run("seek-comparison-benchmark", run_id=run_id, stream_id=stream_id,
                    adapter="benchmark", adapter_version="1") as run:
        cursors.append(run.message("user", PROSE))
        turn = 0
        # run.started, the cursors so far and run.completed are all events.
        while 1 + len(cursors) + TURN_EVENTS + 1 <= events:
            cursors.extend(_turn(run, turn, variant))
            turn += 1
            # The exporter buffers 2,000 events, so drain it between turns.
            if turn % 50 == 0:
                client.flush(60)
        while 1 + len(cursors) + 1 < events:
            cursors.append(run.message("assistant", PROSE))
        run_id = run.run_id
    client.flush(60)
    status = client.status
    if status.dropped_events or status.failed_batches:
        raise RuntimeError(f"capture lost events: {status}")
    return run_id, cursors


async def seal(api: httpx.AsyncClient, engine: AsyncEngine, project_id: str, run_id: str) -> None:
    """Seal a run through the API and work the queue until the seal job is done."""
    from uuid import UUID

    response = await api.post(f"/projects/{project_id}/runs/{run_id}:seal")
    response.raise_for_status()
    job_url = response.json()["job_url"].removeprefix("/v1")
    while await worker.work_once(engine, UUID(project_id), sweep=False):
        pass
    job = (await api.get(job_url)).json()
    if job.get("status") != "succeeded":
        raise RuntimeError(f"seal job did not succeed: {job}")
