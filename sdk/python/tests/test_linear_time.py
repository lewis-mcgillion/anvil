"""The linear-time guard the redaction tests share (#551): it fails quadratic work and passes
linear work."""

import pytest

from linear_time import assert_linear_time, repeated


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


def test_quadratic_work_under_a_third_of_the_linear_work_at_64k_characters_fails():
    """Copying the text before each credential name, instead of the 3 characters the redaction
    reads, adds quadratic work about this small (#559 review)."""
    with pytest.raises(AssertionError, match="times the CPU time"):
        assert_linear_time(linear_work_and_quadratic_work(0.3), repeated("", "a"))


def test_inputs_repeat_the_unit_to_about_the_length():
    assert repeated("<", "ab", ">")(7) == "<ababab>"
