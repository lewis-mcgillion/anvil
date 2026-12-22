"""The linear-time guard the redaction tests share (#551): it fails quadratic work and passes
linear work."""

import time

import pytest

from linear_time import LENGTH, assert_linear_time, repeated


def read_each_window(text: str) -> None:
    for start in range(0, len(text), 100):
        text.find("\0", start, start + 100)


def read_to_the_end_from_each_window(text: str) -> None:
    for start in range(0, len(text), 100):
        text.find("\0", start)


def linear_work_and_quadratic_work(share: float):
    """Linear work plus quadratic work worth `share` of it at 64,000 characters, both counted in
    the same fixed-cost unit so the share is the same on any machine."""
    block = "a" * 1_000

    def run(text: str) -> None:
        linear = len(text) // 4
        for _ in range(linear + round(share * linear * len(text) / 64_000)):
            block.find("\0")

    return run


def test_linear_work_passes():
    assert_linear_time(read_each_window, repeated("", "a"))


def test_quadratic_work_fails():
    with pytest.raises(AssertionError, match="times the CPU time"):
        assert_linear_time(read_to_the_end_from_each_window, repeated("", "a"))


def test_quadratic_work_worth_half_the_linear_work_at_64k_characters_fails():
    """Copying the text before each credential name, instead of the 3 characters the redaction
    reads, adds quadratic work about this small (#559 review). Its ratio, about 96, is twice the
    limit, which a busy machine's slower turns do not bring under it."""
    with pytest.raises(AssertionError, match="times the CPU time"):
        assert_linear_time(linear_work_and_quadratic_work(0.5), repeated("", "a"))


def test_quadratic_work_fails_when_a_stall_slows_the_first_runs_of_the_shorter_input():
    """A busy machine stalls a run for about a millisecond now and then. On an input that takes
    about that long, two stalled runs read quadratic work as linear (#559 review)."""
    work = linear_work_and_quadratic_work(0.5)
    stalls = 2

    def run(text: str) -> None:
        nonlocal stalls
        if len(text) == LENGTH and stalls:
            stalls -= 1
            stalled = time.process_time()
            while time.process_time() - stalled < 0.001:
                pass
        work(text)

    with pytest.raises(AssertionError, match="times the CPU time"):
        assert_linear_time(run, repeated("", "a"))


def test_work_that_grows_like_its_reference_passes():
    """Building a dict of 100,000 keys costs two to three times as much per key as one of 6,400 on a
    machine whose cache holds only the smaller (#575 review). A reference that does the same
    work takes that growth out of the guard's ratio."""
    work = linear_work_and_quadratic_work(0.5)
    assert_linear_time(work, repeated("", "a"), reference=work)


def test_quadratic_work_fails_against_a_linear_reference():
    with pytest.raises(AssertionError, match="times the CPU time"):
        assert_linear_time(read_to_the_end_from_each_window, repeated("", "a"), reference=read_each_window)


def test_inputs_repeat_the_unit_to_about_the_length():
    assert repeated("<", "ab", ">")(7) == "<ababab>"
