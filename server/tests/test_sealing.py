import pytest

from anvil_server.sealing import IncompleteCapture, seal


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
