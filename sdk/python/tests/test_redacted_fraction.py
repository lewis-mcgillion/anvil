from anvil._redaction import redacted_fraction


def test_redacted_fraction() -> None:
    redacted_fraction(1, 4)
    redacted_fraction(0, 0)
