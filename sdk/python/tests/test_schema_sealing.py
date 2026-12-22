"""The seal (``anvil_schema.sealing``): completeness and replay eligibility.

The server seals runs with this function, through ``anvil_server.sealing``,
and a recorder without a server seals with it too. The first cases are the
server's ``server/tests/test_sealing.py``, run here against the package; the
rest pin each issue and each field of the manifest.
"""

import hashlib
import json

import pytest

from anvil_schema.sealing import IncompleteCapture, seal


def test_complete_capture_is_eligible_only_when_replay_safe():
    events = [{"event_id": "one", "stream_id": "main", "sequence": 0, "type": "run.completed", "replay_safe": True}]
    result = seal("run", "project", events, [{"stream_id": "main", "terminal": True}], [])
    assert result["replay_eligibility"] == "eligible"
    assert seal("run", "project", [{**events[0], "replay_safe": False}], [{"stream_id": "main", "terminal": True}], [])["replay_eligibility"] == "ineligible"


def test_missing_terminal_and_cycle_fail_closed():
    events = [{"event_id": "one", "stream_id": "main", "sequence": 0,
               "type": "run.completed", "parent_event_ids": ["one"], "replay_safe": True}]
    with pytest.raises(IncompleteCapture):
        seal("run", "project", events, [{"stream_id": "main", "terminal": False}], [])
    assert seal("run", "project", events, [{"stream_id": "main", "terminal": True}], [], True)["capture_completeness"] == "sealed_incomplete"


def test_missing_evidence_requires_acknowledgement():
    with pytest.raises(IncompleteCapture):
        seal("run", "project", [], [], [])


def test_sequence_must_begin_at_zero_and_gap_event_is_incomplete():
    terminal = [{"stream_id": "main", "terminal": True}]
    late = [{"event_id": "late", "stream_id": "main", "sequence": 1,
             "type": "run.completed", "replay_safe": True}]
    with pytest.raises(IncompleteCapture):
        seal("run", "project", late, terminal, [])
    assert seal("run", "project", late, terminal, [], True)["replay_eligibility"] == "ineligible"
    gap = [{"event_id": "gap", "stream_id": "main", "sequence": 0,
            "type": "capture.gap", "replay_safe": True}]
    with pytest.raises(IncompleteCapture):
        seal("run", "project", gap, terminal, [])


def test_schema_two_requires_event_content_hashes():
    event = {"event_id": "one", "stream_id": "main", "sequence": 0,
             "type": "run.completed", "replay_safe": True}
    with pytest.raises(ValueError, match="content hash"):
        seal("run", "project", [event], [{"stream_id": "main", "terminal": True}], [],
             schema_version="2")


def _run(*middle):
    """A one-stream run: run.started, the given (type, invocation) events, run.completed."""
    kinds = [("run.started", None), *middle, ("run.completed", None)]
    return [{"event_id": f"e{index}", "stream_id": "main", "sequence": index, "type": kind,
             "invocation_id": invocation, "replay_safe": True}
            for index, (kind, invocation) in enumerate(kinds)]


TERMINAL = [{"stream_id": "main", "terminal": True}]


@pytest.mark.parametrize("middle", [
    [("tool.requested", "x"), ("model.completed", "x")],
    [("model.requested", "x"), ("tool.failed", "x")],
    [("tool.completed", "x"), ("tool.requested", "x")],
    [("model.failed", "x"), ("model.requested", "x")],
    [("tool.requested", "x"), ("tool.completed", "x"), ("tool.completed", "x"), ("tool.requested", "x")],
    [("tool.requested", "x")],
    [("model.completed", "x")],
    [("tool.requested", None), ("tool.completed", None)],
])
def test_each_request_needs_a_later_resolution_of_its_own_kind(middle):
    events = _run(*middle)
    with pytest.raises(IncompleteCapture, match="unmatched or ambiguous invocation"):
        seal("run", "project", events, TERMINAL, [])
    acknowledged = seal("run", "project", events, TERMINAL, [], True)
    assert acknowledged["capture_completeness"] == "sealed_incomplete"
    assert acknowledged["replay_eligibility"] == "ineligible"


def test_resolution_order_follows_sequence_not_list_order():
    events = _run(("tool.requested", "x"), ("tool.completed", "x"))
    # Listed request-first, but stored with the completion at the earlier sequence.
    events[1]["sequence"], events[2]["sequence"] = 2, 1
    with pytest.raises(IncompleteCapture, match="unmatched or ambiguous invocation"):
        seal("run", "project", events, TERMINAL, [])
    # Listed completion-first, but stored request-first: complete.
    events = _run(("tool.requested", "x"), ("tool.completed", "x"))
    result = seal("run", "project", [events[0], events[2], events[1], events[3]], TERMINAL, [])
    assert result["capture_completeness"] == "sealed_complete"


@pytest.mark.parametrize("middle", [
    [("tool.requested", "x"), ("tool.completed", "x")],
    [("tool.requested", "x"), ("tool.failed", "x")],
    [("model.requested", "x"), ("model.completed", "x")],
    [("model.requested", "x"), ("model.failed", "x")],
    [("model.requested", "x"), ("tool.requested", "x"), ("tool.completed", "x"),
     ("model.completed", "x")],
    [("tool.requested", "x"), ("tool.completed", "x"), ("tool.requested", "x"),
     ("tool.completed", "x")],
    [("tool.requested", "x"), ("tool.requested", "y"), ("tool.completed", "y"),
     ("tool.completed", "x")],
])
def test_requests_resolved_by_their_own_later_completion_seal_complete(middle):
    result = seal("run", "project", _run(*middle), TERMINAL, [])
    assert result["capture_completeness"] == "sealed_complete"
    assert result["replay_eligibility"] == "eligible"


def _event(event_id, sequence, kind="message.created", stream="main", **fields):
    return {"event_id": event_id, "stream_id": stream, "sequence": sequence, "type": kind,
            "replay_safe": True, **fields}


def _issue(events, streams=TERMINAL, gaps=()):
    """The first issue the seal finds, or None for a complete run."""
    try:
        seal("run", "project", events, streams, list(gaps))
    except IncompleteCapture as error:
        return str(error)
    return None


def test_a_complete_run_manifest_field_by_field():
    events = [_event("a", 0, "run.started"), _event("b", 1, parent_event_ids=["a"]),
              _event("c", 2, "run.completed", parent_event_ids=["b"])]
    manifest = seal("run-1", "project-1", events, TERMINAL, [])
    payload = json.dumps(events, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert manifest == {
        "schema_version": "1", "run_id": "run-1", "project_id": "project-1",
        "capture_completeness": "sealed_complete", "execution_outcome": "succeeded",
        "replay_eligibility": "eligible", "event_count": 3, "stream_count": 1, "capture_gaps": [],
        "payload_sha256": hashlib.sha256(payload).hexdigest()}


def test_the_payload_digest_keeps_non_ascii_text_as_utf8():
    events = [_event("a", 0, "run.completed", note="caf\u00e9 \u2603")]
    manifest = seal("run", "project", events, TERMINAL, [])
    expected = json.dumps(events, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert manifest["payload_sha256"] == hashlib.sha256(expected.encode()).hexdigest()
    assert manifest["payload_sha256"] != hashlib.sha256(json.dumps(
        events, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_the_payload_digest_changes_with_any_event_field():
    events = [_event("a", 0, "run.completed")]
    first = seal("run", "project", events, TERMINAL, [])["payload_sha256"]
    assert seal("run", "project", [{**events[0], "extra": 1}], TERMINAL, [])["payload_sha256"] != first


@pytest.mark.parametrize("types, outcome", [
    (["run.started", "run.completed"], "succeeded"),
    (["run.started", "run.failed"], "failed"),
    (["run.completed", "run.failed"], "failed"),
    (["run.started", "message.created"], "unknown"),
])
def test_execution_outcome(types, outcome):
    events = [_event(f"e{i}", i, kind) for i, kind in enumerate(types)]
    assert seal("run", "project", events, TERMINAL, [])["execution_outcome"] == outcome


def test_counts_cover_every_event_and_stream():
    streams = [{"stream_id": "main", "terminal": True}, {"stream_id": "side", "terminal": True}]
    events = [_event("a", 0), _event("b", 1, "run.completed"), _event("c", 0, stream="side")]
    manifest = seal("run", "project", events, streams, [])
    assert manifest["event_count"] == 3 and manifest["stream_count"] == 2
    assert manifest["capture_completeness"] == "sealed_complete"


@pytest.mark.parametrize("events, streams, issue", [
    ([_event("a", 0)], [], "stream missing terminal"),
    ([_event("a", 0)], [{"stream_id": "main", "terminal": True},
                        {"stream_id": "side", "terminal": False}], "stream missing terminal"),
    ([_event("a", 0), _event("a", 1)], TERMINAL, "duplicate event identity"),
    ([_event("a", 0, stream="other")], TERMINAL, "event belongs to unknown or incomplete stream"),
    ([_event("a", 0, parent_event_ids=["missing"])], TERMINAL, "missing causal parent"),
    ([_event("a", 0), _event("b", 2)], TERMINAL, "sequence gap or duplicate"),
    ([_event("a", 0), _event("b", 0)], TERMINAL, "sequence gap or duplicate"),
    ([_event("a", 1)], TERMINAL, "sequence gap or duplicate"),
    ([_event("a", 0, parent_event_ids=["b"]), _event("b", 1, parent_event_ids=["a"])], TERMINAL,
     "causal cycle"),
    ([_event("a", 0), _event("b", 1, parent_event_ids=["c"]), _event("c", 2, parent_event_ids=["b"])],
     TERMINAL, "causal cycle"),
    ([_event("a", 0, "tool.requested", invocation_id="x")], TERMINAL,
     "unmatched or ambiguous invocation"),
    ([_event("a", 0, "capture.gap")], TERMINAL, "capture gap"),
])
def test_each_issue_is_named(events, streams, issue):
    assert _issue(events, streams) == issue
    acknowledged = seal("run", "project", events, streams, [], True)
    assert acknowledged["capture_completeness"] == "sealed_incomplete"
    assert acknowledged["replay_eligibility"] == "ineligible"


def test_a_reported_gap_is_an_issue_and_is_kept_in_the_manifest():
    events = [_event("a", 0, "run.completed")]
    gaps = [{"stream_id": "main", "from": 1, "to": 2}]
    assert _issue(events, gaps=gaps) == "capture gap"
    manifest = seal("run", "project", events, TERMINAL, gaps, True)
    assert manifest["capture_gaps"] == gaps
    assert manifest["capture_completeness"] == "sealed_incomplete"


def test_the_first_issue_found_is_the_one_raised():
    events = [_event("a", 0, stream="other"), _event("a", 2, stream="other")]
    assert _issue(events, [{"stream_id": "main", "terminal": False}]) == "stream missing terminal"
    assert _issue([_event("a", 0), _event("a", 2)]) == "duplicate event identity"


def test_a_parent_chain_without_a_cycle_is_complete():
    events = [_event("a", 0), _event("b", 1, parent_event_ids=["a"]),
              _event("c", 2, parent_event_ids=["a", "b"]), _event("d", 3, "run.completed",
                                                                 parent_event_ids=["c", "a"])]
    assert _issue(events) is None


def test_a_cycle_is_found_from_whichever_event_is_visited_first():
    events = [_event("a", 0, parent_event_ids=["b"]), _event("b", 1, parent_event_ids=["c"]),
              _event("c", 2, parent_event_ids=["b"])]
    assert _issue(events) == "causal cycle"


@pytest.mark.parametrize("flags, eligibility", [
    ([True, True], "eligible"), ([True, False], "ineligible"), ([True, None], "ineligible"),
    ([True, 1], "ineligible"),
])
def test_eligibility_needs_every_event_replay_safe_exactly_true(flags, eligibility):
    events = [{**_event(f"e{i}", i, "run.completed" if i else "run.started"), "replay_safe": flag}
              for i, flag in enumerate(flags)]
    assert seal("run", "project", events, TERMINAL, [])["replay_eligibility"] == eligibility


def test_an_event_without_a_replay_safe_field_is_ineligible():
    event = {"event_id": "a", "stream_id": "main", "sequence": 0, "type": "run.completed"}
    assert seal("run", "project", [event], TERMINAL, [])["replay_eligibility"] == "ineligible"


@pytest.mark.parametrize("version", ["0", "3", 1, None, ""])
def test_an_unknown_schema_version_is_refused(version):
    with pytest.raises(ValueError, match="^Unsupported manifest schema version$"):
        seal("run", "project", [_event("a", 0, "run.completed")], TERMINAL, [],
             schema_version=version)


def test_schema_two_with_content_hashes_seals_as_version_two():
    events = [_event("a", 0, "run.completed", content_hash="00" * 32)]
    manifest = seal("run", "project", events, TERMINAL, [], schema_version="2")
    assert manifest["schema_version"] == "2"
    assert manifest["capture_completeness"] == "sealed_complete"
    with pytest.raises(ValueError, match="^Manifest schema version 2 requires every event content hash$"):
        seal("run", "project", [*events, _event("b", 1)], TERMINAL, [], schema_version="2")


def test_incomplete_capture_is_a_value_error():
    assert issubclass(IncompleteCapture, ValueError)


def test_requests_on_separate_streams_resolve_in_their_own_stream_order():
    streams = [{"stream_id": "a", "terminal": True}, {"stream_id": "b", "terminal": True}]
    events = [_event("r", 0, "tool.requested", stream="b", invocation_id="x"),
              _event("c", 1, "tool.completed", stream="b", invocation_id="x"),
              _event("t", 0, "run.completed", stream="a")]
    assert _issue(events, streams) is None


def test_an_unrelated_event_with_a_null_invocation_does_not_matter():
    events = [_event("a", 0, invocation_id=None),
              _event("r", 1, "tool.requested", invocation_id="x"),
              _event("c", 2, "tool.completed", invocation_id="x"),
              _event("z", 3, "run.completed")]
    assert _issue(events) is None


def test_two_open_requests_need_two_resolutions():
    events = _run(("tool.requested", "x"), ("tool.requested", "x"), ("tool.completed", "x"),
                  ("tool.completed", "x"))
    assert _issue(events) is None
    one_short = _run(("tool.requested", "x"), ("tool.requested", "x"), ("tool.completed", "x"))
    assert _issue(one_short) == "unmatched or ambiguous invocation"


def test_invocations_are_ordered_by_stream_then_sequence():
    # Stream `a` sorts first, so its completion comes before stream `b`'s
    # request although the request is listed first and both are sequence 0.
    streams = [{"stream_id": "a", "terminal": True}, {"stream_id": "b", "terminal": True}]
    events = [_event("r", 0, "tool.requested", stream="b", invocation_id="x"),
              _event("t1", 1, "run.completed", stream="b"),
              _event("c", 0, "tool.completed", stream="a", invocation_id="x"),
              _event("t2", 1, "run.completed", stream="a")]
    assert _issue(events, streams) == "unmatched or ambiguous invocation"


def _long_chain(count, close_cycle=False):
    """One stream where each event names the next event as its parent."""
    events = []
    for index in range(count):
        kind = "run.started" if index == 0 else "run.completed" if index == count - 1 else "message.created"
        parent = 0 if index == count - 1 else index + 1
        events.append(_event(f"e{index}", index, kind,
                             parent_event_ids=[f"e{parent}"] if close_cycle or index < count - 1 else []))
    return events


def test_a_long_parent_chain_seals_complete_without_recursing():
    manifest = seal("run", "project", _long_chain(5000), TERMINAL, [])
    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["event_count"] == 5000


def test_a_long_cycle_fails_closed_without_recursing():
    events = _long_chain(5000, close_cycle=True)
    with pytest.raises(IncompleteCapture, match="^causal cycle$"):
        seal("run", "project", events, TERMINAL, [])
    acknowledged = seal("run", "project", events, TERMINAL, [], acknowledge_incomplete=True)
    assert acknowledged["capture_completeness"] == "sealed_incomplete"


def test_a_three_event_cycle_across_two_streams_fails_closed():
    streams = [{"stream_id": "main", "terminal": True}, {"stream_id": "side", "terminal": True}]
    events = [_event("a", 0, "run.completed", parent_event_ids=["c"]),
              _event("b", 0, stream="side", parent_event_ids=["a"]),
              _event("c", 1, stream="side", parent_event_ids=["b"])]
    assert _issue(events, streams) == "causal cycle"
