"""The member-order cache of ``anvil_schema.canonical``: what it keeps and when (#477, #489).

A shape is cached only when its entry, measured with ``sys.getsizeof`` over both
tuples, each ``(key, '"key":')`` pair, each key and each rendered key, fits in
``_MAX_CACHED_ENTRY_BYTES``. These tests compute that size independently and
check the boundary byte for byte, so a miscounted entry shows up as a shape
cached or dropped on the wrong side of the bound.
"""

from __future__ import annotations

import json
import sys
import types

import pytest

import anvil_schema.canonical as shared
from anvil_schema.canonical import CanonicalizationError, canonicalize


@pytest.fixture(autouse=True)
def empty_cache(monkeypatch):
    monkeypatch.setattr(shared, "_MEMBER_ORDERS", {})
    monkeypatch.setattr(shared, "_UNCACHEABLE_SHAPES", set())


def rendered(key: str) -> str:
    """``"key":`` as RFC 8785 renders it, for the ASCII keys these tests use."""
    return json.dumps(key) + ":"


def entry_size(keys: list[str]) -> int:
    """What a cache entry for ``keys`` holds, counted without the module's code."""
    count = len(keys)
    size = sys.getsizeof(tuple(keys)) + sys.getsizeof(tuple(range(count)))
    for key in keys:
        size += sys.getsizeof((key, rendered(key))) + sys.getsizeof(key) + sys.getsizeof(rendered(key))
    return size


def shape_of_size(target: int) -> list[str]:
    """Distinct ASCII keys whose cache entry is exactly ``target`` bytes.

    The last key, ``"~..."``, sorts last and is padded to reach the target: a
    letter adds one byte to the key and one to its rendering, and a ``"`` adds
    one to the key and two (``\\"``) to its rendering.
    """
    keys = [f"k{index:02d}" for index in range(20)]
    base = entry_size([*keys, "~"])
    gap = target - base
    assert gap >= 5, "the target is too small for this shape"
    quotes = 1 if gap % 2 else 0
    pad = "~" + '"' * quotes + "a" * ((gap - 3 * quotes) // 2)
    shape = [*keys, pad]
    assert entry_size(shape) == target
    return shape


def expected_text(keys: list[str]) -> str:
    return json.dumps(dict.fromkeys(keys, 0), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def test_a_shape_exactly_at_the_entry_bound_is_cached():
    keys = shape_of_size(shared._MAX_CACHED_ENTRY_BYTES)
    assert canonicalize(dict.fromkeys(keys, 0)) == expected_text(keys)
    ordered = tuple(sorted(keys))
    assert shared._MEMBER_ORDERS == {tuple(keys): tuple((key, rendered(key)) for key in ordered)}


def test_a_shape_one_byte_over_the_entry_bound_is_not_cached_but_still_canonical():
    keys = shape_of_size(shared._MAX_CACHED_ENTRY_BYTES + 1)
    document = dict.fromkeys(keys, 0)
    assert canonicalize(document) == expected_text(keys)
    assert canonicalize(document) == expected_text(keys)
    assert shared._MEMBER_ORDERS == {}


@pytest.mark.parametrize("over", [1, 2, 3, 40, 200])
def test_the_bound_counts_every_part_of_an_entry(over):
    """Each part of an entry is at least a few dozen bytes, so dropping any one
    of them from the count would let these shapes, just over the bound, in."""
    keys = shape_of_size(shared._MAX_CACHED_ENTRY_BYTES + over)
    canonicalize(dict.fromkeys(keys, 0))
    assert tuple(keys) not in shared._MEMBER_ORDERS


def counting_getsizeof(monkeypatch) -> list:
    calls: list = []

    def count(value):
        calls.append(value)
        return sys.getsizeof(value)

    monkeypatch.setattr(shared, "sys", types.SimpleNamespace(getsizeof=count))
    return calls


def test_a_shape_too_large_to_cache_is_rejected_without_measuring_all_of_it(monkeypatch):
    """Measuring a shape that does not fit stops at the bound (#489 review)."""
    calls = counting_getsizeof(monkeypatch)
    keys = [f"member-{index:02d}-".ljust(100, "x") for index in range(64)]
    assert canonicalize(dict.fromkeys(keys, 0)) == expected_text(keys)
    assert shared._MEMBER_ORDERS == {}
    # A pair, a 100-character key and its rendering take at least 56 + 141 + 144
    # bytes, so the 16 KiB bound is passed within 49 of the 64 members.
    assert 0 < len(calls) <= 2 + 3 * 49


@pytest.mark.parametrize("members", [1, 64, 1000])
def test_a_shape_too_large_to_cache_is_measured_only_once(monkeypatch, members):
    """A shape that never fits is not measured again on every object (#546)."""
    calls = counting_getsizeof(monkeypatch)
    keys = [f"member-{index:04d}-".ljust(20_000 // members, "x") for index in range(members)]
    assert canonicalize(dict.fromkeys(keys, 0)) == expected_text(keys)
    assert calls
    calls.clear()
    for _ in range(2):
        assert canonicalize(dict.fromkeys(keys, 0)) == expected_text(keys)
    assert calls == []
    assert shared._MEMBER_ORDERS == {}


@pytest.mark.parametrize("members", [41, 45, 64])
def test_ordinary_shapes_of_up_to_64_twenty_character_ascii_keys_are_cached(members):
    """Since #490 shapes of 41 or more such keys were sorted again for every object (#546)."""
    keys = [f"key_{index:02d}_abcdefghijklm" for index in range(members)]
    document = dict.fromkeys(keys, 0)
    assert canonicalize(document) == expected_text(keys)
    assert shared._MEMBER_ORDERS[tuple(keys)] == tuple((key, rendered(key)) for key in sorted(keys))


def test_ordinary_and_empty_shapes_are_cached():
    assert canonicalize([{}, {"b": 1, "a": 2}]) == '[{},{"a":2,"b":1}]'
    assert shared._MEMBER_ORDERS == {(): (), ("b", "a"): (("a", '"a":'), ("b", '"b":'))}


def test_a_cached_shape_is_not_sorted_or_rendered_again(monkeypatch):
    document = {"status": "done", "kind": "tool", "name": "x"}
    first = canonicalize(document)

    def refuse(_key):
        raise AssertionError("a cached shape was sorted again")

    monkeypatch.setattr(shared, "_sort_key", refuse)
    monkeypatch.setattr(shared, "_format_string", refuse)
    assert canonicalize({"status": "later", "kind": "tool", "name": "y"}) == first.replace("done", "later").replace(
        '"x"', '"y"'
    )


def test_members_are_ordered_by_utf16_code_unit_not_code_point():
    # U+E000 is above the surrogates U+1F600 encodes to, so it sorts after it in UTF-16.
    document = {"\ue000": 1, "\U0001f600": 2}
    assert canonicalize(document) == '{"\U0001f600":2,"\ue000":1}'
    assert shared._MEMBER_ORDERS[tuple(document)] == (("\U0001f600", '"\U0001f600":'), ("\ue000", '"\ue000":'))


def test_a_full_cache_is_emptied_and_keeps_caching_new_shapes():
    limit = shared._MAX_MEMBER_ORDERS
    for index in range(limit):
        canonicalize({f"key{index}": index})
    assert len(shared._MEMBER_ORDERS) == limit
    assert ("key0",) in shared._MEMBER_ORDERS
    canonicalize({"key0": 0})  # Already cached: a hit does not empty the cache.
    assert len(shared._MEMBER_ORDERS) == limit
    canonicalize({"newcomer": 1})
    assert shared._MEMBER_ORDERS == {("newcomer",): (("newcomer", '"newcomer":'),)}


def test_a_non_string_key_is_refused_by_name():
    with pytest.raises(CanonicalizationError, match="^Object keys must be strings, found int$"):
        canonicalize({"a": 1, 2: "b"})
    assert shared._MEMBER_ORDERS == {}
