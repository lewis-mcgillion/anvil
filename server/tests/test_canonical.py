"""RFC 8785 conformance and fail-closed behaviour for canonical normalization."""

from __future__ import annotations

import dataclasses

import pytest

from anvil_server.canonical import (
    CanonicalizationError,
    NormalizationPolicy,
    canonical_bytes,
    canonical_hash,
    canonicalize,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "null"),
        (True, "true"),
        (False, "false"),
        (0, "0"),
        (-0.0, "0"),
        (1, "1"),
        (1.0, "1"),
        (-1.5, "-1.5"),
        (1e21, "1e+21"),
        (1e-7, "1e-7"),
        (0.000001, "0.000001"),
        (1e20, "100000000000000000000"),
        (333333333.33333329, "333333333.3333333"),
        ("", '""'),
        ("\u20ac", '"\u20ac"'),
        ("\n", '"\\n"'),
        ("\u0001", '"\\u0001"'),
        ([], "[]"),
        ({}, "{}"),
        ([1, [2, 3]], "[1,[2,3]]"),
    ],
)
def test_scalar_and_container_forms(value, expected):
    assert canonicalize(value) == expected


def test_object_keys_sort_by_utf16_code_unit():
    # "\U0001f600" is a surrogate pair in UTF-16, so it sorts after "\uffff".
    document = {"\u00e4": 1, "a": 2, "\uffff": 3, "\U0001f600": 4, "A": 5}
    assert canonicalize(document) == (
        '{"A":5,"a":2,"\u00e4":1,"\U0001f600":4,"\uffff":3}'
    )


def test_rfc8785_reference_object():
    document = {
        "numbers": [333333333.33333329, 1e30, 4.5, 2e-3, 0.000000000000000000000000001],
        "string": "\u20ac$\u000f\nA'\u0042\u0022\u005c\\\"/",
        "literals": [None, True, False],
    }
    assert canonicalize(document) == (
        '{"literals":[null,true,false],'
        '"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
        '"string":"\u20ac$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}'
    )


def test_canonical_form_is_independent_of_insertion_order():
    first = {"b": {"d": 1, "c": 2}, "a": [1, 2]}
    second = {"a": [1, 2], "b": {"c": 2, "d": 1}}
    assert canonicalize(first) == canonicalize(second)
    assert canonical_hash(first) == canonical_hash(second)


def test_canonical_bytes_are_utf8():
    assert canonical_bytes("\u20ac") == b'"\xe2\x82\xac"'


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        2**53,
        -(2**53),
        {1: "int key"},
        {(1, 2): "tuple key"},
        object(),
        b"bytes",
        "\ud800",
    ],
)
def test_ambiguous_values_fail_closed(value):
    with pytest.raises(CanonicalizationError):
        canonicalize(value)


def test_exact_integer_boundary_is_accepted():
    assert canonicalize(2**53 - 1) == "9007199254740991"


def test_cycles_are_rejected_rather_than_recursing():
    document: dict = {}
    document["self"] = document
    with pytest.raises(CanonicalizationError, match="Cycle"):
        canonicalize(document)

    array: list = []
    array.append(array)
    with pytest.raises(CanonicalizationError, match="Cycle"):
        canonicalize(array)


def test_repeated_structures_are_not_mistaken_for_cycles():
    shared = {"a": 1}
    assert canonicalize([shared, shared]) == '[{"a":1},{"a":1}]'


class TestNormalizationPolicy:
    def test_default_policy_removes_nothing(self):
        policy = NormalizationPolicy()
        value, evidence = policy.apply({"a": 1})
        assert value == {"a": 1}
        assert evidence.removed == ()
        assert evidence.unmatched == ()

    def test_ignored_pointers_are_removed_and_reported(self):
        policy = NormalizationPolicy(("/timing/latency_ms", "/trace_id"))
        value, evidence = policy.apply(
            {"timing": {"latency_ms": 12, "kept": 1}, "trace_id": "abc", "output": "x"}
        )
        assert value == {"timing": {"kept": 1}, "output": "x"}
        assert evidence.removed == ("/timing/latency_ms", "/trace_id")
        assert evidence.unmatched == ()

    def test_apply_does_not_mutate_the_input(self):
        original = {"trace_id": "abc", "nested": {"keep": [1, 2]}}
        policy = NormalizationPolicy(("/trace_id",))
        policy.apply(original)
        assert original == {"trace_id": "abc", "nested": {"keep": [1, 2]}}

    def test_absent_pointer_is_reported_as_unmatched_not_removed(self):
        """A misdirected ignore must not look like a field that was dropped."""
        policy = NormalizationPolicy(("/missing",))
        value, evidence = policy.apply({"a": 1})
        assert value == {"a": 1}
        assert evidence.removed == ()
        assert evidence.unmatched == ("/missing",)

    def test_evidence_serializes_for_reports(self):
        policy = NormalizationPolicy(("/trace_id", "/absent"))
        _, evidence = policy.apply({"trace_id": "x"})
        assert evidence.as_dict() == {
            "removed": ["/trace_id"],
            "unmatched": ["/absent"],
        }

    def test_evidence_is_immutable(self):
        policy = NormalizationPolicy(("/trace_id",))
        _, evidence = policy.apply({"trace_id": "x"})
        with pytest.raises(dataclasses.FrozenInstanceError):
            evidence.removed = ()

    def test_evidence_does_not_change_the_hash(self):
        """Evidence is for reporting; only policy identity and data hash."""
        policy = NormalizationPolicy(("/trace_id", "/absent"))
        assert policy.canonical_hash({"trace_id": "x", "v": 1}) == policy.canonical_hash(
            {"v": 1}
        )

    def test_hidden_field_removal_is_impossible(self):
        """A field not named by the policy always survives normalization."""
        policy = NormalizationPolicy(("/trace_id",))
        value, _ = policy.apply({"trace_id": "x", "secret_divergence": "present"})
        assert value == {"secret_divergence": "present"}

    def test_policy_identity_is_part_of_the_hash(self):
        lenient = NormalizationPolicy(("/trace_id",))
        strict = NormalizationPolicy()
        payload = {"trace_id": "a", "value": 1}
        assert lenient.canonical_hash(payload) != strict.canonical_hash(payload)

    def test_descriptor_is_versioned_and_sorted(self):
        policy = NormalizationPolicy(("/b", "/a", "/a"))
        assert policy.descriptor() == {
            "version": "1",
            "ignore_pointers": ["/a", "/b"],
            "normalize_whitespace": False,
            "casefold_strings": False,
        }

    def test_text_normalization_is_opt_in(self):
        policy = NormalizationPolicy(normalize_whitespace=True, casefold_strings=True)
        value, _ = policy.apply({"text": "  Hello   World \n"})
        assert value == {"text": "hello world"}

    def test_pointer_must_be_rooted(self):
        with pytest.raises(ValueError, match="must start with"):
            NormalizationPolicy(("timing",))

    def test_document_root_cannot_be_ignored(self):
        policy = NormalizationPolicy()
        policy.ignore_pointers = ("/",)
        # "/" addresses the empty-string member, not the root; the root itself
        # is unreachable because every pointer must contain at least one token.
        value, evidence = policy.apply({"": 1, "a": 2})
        assert value == {"a": 2}
        assert evidence.removed == ("/",)

    def test_array_elements_can_be_ignored_by_index(self):
        policy = NormalizationPolicy(("/items/1",))
        value, evidence = policy.apply({"items": [1, 2, 3]})
        assert value == {"items": [1, 3]}
        assert evidence.removed == ("/items/1",)

    def test_escaped_pointer_tokens_are_decoded(self):
        policy = NormalizationPolicy(("/a~1b", "/c~0d"))
        value, evidence = policy.apply({"a/b": 1, "c~d": 2, "keep": 3})
        assert value == {"keep": 3}
        assert sorted(evidence.removed) == ["/a~1b", "/c~0d"]


def test_member_order_is_worked_out_once_per_object_shape(monkeypatch):
    """A projection holds thousands of objects with the same members; sort them once (#477)."""
    import anvil_schema.canonical as shared

    calls = []
    sort_key = shared._sort_key

    def counting_sort_key(key):
        calls.append(key)
        return sort_key(key)

    monkeypatch.setattr(shared, "_sort_key", counting_sort_key)
    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {}, raising=False)
    records = [{"status": "completed", "kind": "tool", "name": f"call {index}", "chunks": []}
               for index in range(1000)]
    text = canonicalize(records)
    assert text.startswith('[{"chunks":[],"kind":"tool","name":"call 0","status":"completed"},')
    assert len(calls) <= 4


def test_long_keys_are_not_kept_in_the_member_order_cache(monkeypatch):
    """Recorded payload keys reach the cache; long ones must not pin memory per process (#478 review)."""
    import anvil_schema.canonical as shared

    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {}, raising=False)
    canonicalize({"k" * 100_000: 1})
    canonicalize({("k%d" % index) * 2000: index for index in range(10)})
    assert shared._MEMBER_ORDERS == {}
    canonicalize({"short": 1})
    assert list(shared._MEMBER_ORDERS) == [("short",)]


def test_a_full_member_order_cache_keeps_caching_new_shapes(monkeypatch):
    """A long-running API process keeps its speed-up after its first few thousand shapes."""
    import anvil_schema.canonical as shared

    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {}, raising=False)
    for index in range(shared._MAX_MEMBER_ORDERS + 10):
        canonicalize({f"key{index}": index})
    assert len(shared._MEMBER_ORDERS) <= shared._MAX_MEMBER_ORDERS
    assert (f"key{shared._MAX_MEMBER_ORDERS + 9}",) in shared._MEMBER_ORDERS


def test_a_known_object_shape_still_rejects_what_it_rejected(monkeypatch):
    import anvil_schema.canonical as shared

    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {}, raising=False)
    assert canonicalize([{"a": 1}, {"a": 2}]) == '[{"a":1},{"a":2}]'
    for value in ({1: "a"}, {True: "a"}, [{"a": 1}, {1: "a"}], [{"a": 2**53}],
                  [{"a": "\ud800"}], [{"a": float("nan")}]):
        with pytest.raises(CanonicalizationError):
            canonicalize(value)
    document: dict = {"a": 1}
    document["self"] = document
    with pytest.raises(CanonicalizationError, match="Cycle"):
        canonicalize([{"a": 1, "self": None}, document])


def test_canonical_form_matches_an_independent_rfc8785_implementation():
    import random
    from collections import OrderedDict

    import rfc8785

    rng = random.Random(477)
    keys = ["a", "b", "A", "\u00e4", "\uffff", "\U0001f600", "event_id", "chunks", "x\ny", 'q"', ""]

    def value(depth):
        roll = rng.random()
        if depth > 3 or roll < 0.35:
            return rng.choice([None, True, False, 0, -1, 7, 2**53 - 1, 0.5, -2.25, 1e21, 1e-7,
                               "", "plain", "esc\\aped \"\t\u0001", "\u20ac\U0001f600"])
        if roll < 0.65:
            return [value(depth + 1) for _ in range(rng.randrange(4))]
        members = {rng.choice(keys): value(depth + 1) for _ in range(rng.randrange(5))}
        return OrderedDict(members) if roll < 0.7 else members

    for _ in range(500):
        document = value(0)
        assert canonical_bytes(document) == rfc8785.dumps(document)
    as_tuple = {"b": (1, 2), "a": [3]}
    assert canonicalize(as_tuple) == '{"a":[3],"b":[1,2]}'


def _member_order_cache_bytes(cache: dict) -> int:
    """What a member-order cache holds: its table, tuples, keys and rendered ``"key":``s.

    Each object is counted once, so a key shared by the cache key and its pair
    is not counted twice.
    """
    import sys

    seen: set[int] = set()
    total = 0

    def add(obj) -> None:
        nonlocal total
        if id(obj) not in seen:
            seen.add(id(obj))
            total += sys.getsizeof(obj)

    add(cache)
    for keys, order in cache.items():
        add(keys)
        add(order)
        for key in keys:
            add(key)
        for pair in order:
            add(pair)
            add(pair[0])
            add(pair[1])
    return total


def _adversarial_shape(index: int, members: int, chars_per_key: int) -> dict:
    """Keys of control characters, each rendered as six characters, plus one
    astral character, which makes CPython store the whole key and its rendering
    at 4 bytes per character. Raw key length stays within the old 1024 bound."""
    keys = []
    for member in range(members):
        tag = f"{index}.{member}"
        keys.append("\U0001f600" + tag + "\x01" * (chars_per_key - 1 - len(tag)))
    return dict.fromkeys(keys, 0)


@pytest.mark.parametrize(
    ("members", "chars_per_key"),
    [(1, 1024), (1, 300), (1, 200), (4, 64), (16, 16), (32, 16), (64, 16)],
)
def test_a_full_member_order_cache_of_adversarial_keys_stays_within_32_mib(
    monkeypatch, members, chars_per_key
):
    """Bound the cache by what it holds, not by raw key length (#489).

    Before #489 the worst of these shapes filled the 4096-entry cache to about
    126 MiB; the bound is now about 32 MiB. The cache is largest just before it
    is emptied, so it is measured then as well as at the end (#546).
    """
    import anvil_schema.canonical as shared

    peaks: list[int] = []

    class Cache(dict):
        def clear(self) -> None:
            peaks.append(_member_order_cache_bytes(self))
            super().clear()

    monkeypatch.setattr(shared, "_MEMBER_ORDERS", Cache(), raising=False)
    for index in range(shared._MAX_MEMBER_ORDERS):
        canonicalize(_adversarial_shape(index, members, chars_per_key))
    assert len(shared._MEMBER_ORDERS) <= shared._MAX_MEMBER_ORDERS
    assert max([*peaks, _member_order_cache_bytes(shared._MEMBER_ORDERS)]) <= 32 * 2**20


def test_a_shape_over_the_rendered_bound_is_not_cached_but_still_canonical(monkeypatch):
    """1000 raw characters are within the old key-length bound, but render to
    about 6000 characters at 4 bytes each (#489)."""
    import anvil_schema.canonical as shared
    import rfc8785

    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {}, raising=False)
    key = "\U0001f600" + "\x01\x1f" * 500
    document = {key: [1, "x"], "b": {key: None}}
    expected = rfc8785.dumps(document)
    assert canonical_bytes(document) == expected
    assert canonical_bytes(document) == expected
    assert (key,) not in shared._MEMBER_ORDERS
    assert (key, "b") not in shared._MEMBER_ORDERS
    assert canonical_bytes({"\U0001f600\x01": 1}) == rfc8785.dumps({"\U0001f600\x01": 1})
    assert ("\U0001f600\x01",) in shared._MEMBER_ORDERS


def test_every_object_shape_of_a_recorded_projection_is_still_cached(monkeypatch):
    """The cold-seek path keeps its caching for ordinary recorded shapes (#477, #489)."""
    import json
    import pathlib

    import anvil_schema.canonical as shared
    from anvil_server.playback import PROJECTION_VERSION, PlaybackError, ProjectionIndex

    corpus = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "conformance" / "v1"
    shapes: set[tuple[str, ...]] = set()

    def collect(value) -> None:
        if isinstance(value, dict):
            shapes.add(tuple(value))
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {}, raising=False)
    projected = 0
    for entry in json.loads((corpus / "manifest.json").read_text())["fixtures"]:
        recording = json.loads((corpus / entry["file"]).read_text())
        try:
            index = ProjectionIndex(
                recording["events"], version=PROJECTION_VERSION, run_id=recording["run"]["run_id"]
            )
        except PlaybackError:
            continue
        projection = index.full()
        canonical_hash(projection)
        canonicalize(recording["events"])
        collect(projection)
        collect(recording["events"])
        projected += 1
    assert projected
    assert len(shapes) < shared._MAX_MEMBER_ORDERS
    missing = {shape for shape in shapes if shape not in shared._MEMBER_ORDERS}
    assert missing == set()
