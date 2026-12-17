"""Read and compare runs the recorder sealed to ``ANVIL_RECORDER_DIR``.

A local run is a ``.anvil`` recording archive. It is read here with the
server's own verification (``verify_importable_recording``, what
``POST /imports:verified`` runs), and compared with the same session sealed
by ``local_anvil.LocalAnvil`` (the server's policy and seal) after mapping
the identifiers and timestamps each recording assigns for itself.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from anvil_server.bundles import sealed_summary, verify_importable_recording
from anvil_server.events import Event
from anvil_server.sealing import seal

#: Fields every recording assigns for itself: identifiers and times.
OWN = ("event_id", "run_id", "stream_id", "invocation_id", "trace_id", "span_id")


def read(path: Path) -> tuple[dict, list[dict]]:
    """A verified local run: its recording, and its events as the server model renders them."""
    recording, events, artifacts = verify_importable_recording(path.read_bytes())
    assert artifacts == {}
    return recording, [event.model_dump(mode="json") for event in events]


def private(path: Path) -> bool:
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    return mode == (0o700 if path.is_dir() else 0o600) and os.lstat(path).st_uid == os.getuid()


def as_server(local: list[dict], server: list[dict]) -> list[dict]:
    """The local events with the server run's identifiers and times in place of their own.

    Each identifier must map one to one, so two local events that shared an
    invocation (or did not) still do after mapping.
    """
    assert len(local) == len(server)
    mapping: dict[str, str] = {}
    for mine, theirs in zip(local, server):
        for field in OWN:
            if mine[field] is None or theirs[field] is None:
                assert mine[field] is theirs[field], field
                continue
            assert mapping.setdefault(mine[field], theirs[field]) == theirs[field], field
    assert len(set(mapping.values())) == len(mapping)
    return [{**mine, **{field: mapping.get(mine[field]) for field in OWN},
             "parent_event_ids": [mapping[parent] for parent in mine["parent_event_ids"]],
             "occurred_at": theirs["occurred_at"]}
            for mine, theirs in zip(local, server)]


def assert_same_run(path: Path, server_events: list[dict], server_manifest: dict) -> dict:
    """The local run at ``path`` is the server's run, apart from identifiers and times.

    Every event, payload included, is equal once mapped, so the content
    hashes and the seal over them are too: resealing the mapped events with
    the server's code gives the server's manifest, ``payload_sha256`` included.
    """
    recording, local = read(path)
    mapped = as_server(local, server_events)
    assert mapped == server_events
    manifest = recording["manifest"]
    models = [Event.model_validate(event) for event in mapped]
    resealed = seal(server_manifest["run_id"], manifest["project_id"], sealed_summary(models, "2"),
                    [{"stream_id": str(models[0].stream_id), "terminal": any(
                        model.type in ("run.completed", "run.failed") for model in models)}], [],
                    True, schema_version="2")
    assert resealed == server_manifest | {"project_id": manifest["project_id"]}
    # The local manifest differs from the server's only in what the run's own
    # identities change. The test server's manifest has no artifact list; the
    # real server's, like the local one, lists none for a recorder run.
    assert manifest["artifacts"] == []
    differs = {key for key in manifest if key != "artifacts" and manifest[key] != server_manifest[key]}
    assert differs <= {"run_id", "payload_sha256", "project_id"}
    return recording
