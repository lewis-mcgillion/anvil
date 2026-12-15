import pytest

from anvil_server.quota import CaptureLimits, capture_limits


def test_defaults_are_conservative_and_documented():
    assert capture_limits() == CaptureLimits(max_open_bytes=1024 ** 3, max_in_flight=8)


def test_operator_overrides_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("ANVIL_CAPTURE_MAX_OPEN_BYTES", "1048576")
    monkeypatch.setenv("ANVIL_CAPTURE_MAX_IN_FLIGHT", "2")
    assert capture_limits() == CaptureLimits(max_open_bytes=1048576, max_in_flight=2)


@pytest.mark.parametrize("name,value", [
    ("ANVIL_CAPTURE_MAX_OPEN_BYTES", "0"), ("ANVIL_CAPTURE_MAX_OPEN_BYTES", "lots"),
    ("ANVIL_CAPTURE_MAX_IN_FLIGHT", "-1"), ("ANVIL_CAPTURE_MAX_IN_FLIGHT", "1.5"),
])
def test_invalid_limits_fail_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="positive integers"):
        capture_limits()
