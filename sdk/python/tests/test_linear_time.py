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


def test_linear_work_passes():
    assert_linear_time(read_each_window, repeated("", "a"))


def test_quadratic_work_fails():
    with pytest.raises(AssertionError, match="times the CPU time"):
        assert_linear_time(read_to_the_end_from_each_window, repeated("", "a"))


def test_inputs_repeat_the_unit_to_about_the_length():
    assert repeated("<", "ab", ">")(7) == "<ababab>"
