"""Tests for reading manually entered match times as league time."""

import pytest

from casterbot import config, web


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("2027-01-31T17:38", 1801435080),  # winter, UTC-5
        ("2026-07-01T12:00", 1782921600),  # summer, UTC-4
        ("2027-01-31T22:38+00:00", 1801435080),
    ],
)
def test_parse_league_datetime(
    raw: str, want: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TIMEZONE", "US/Eastern")
    parsed = web._parse_league_datetime(raw)
    assert int(parsed.timestamp()) == want


def test_offset_input_is_displayed_in_league_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TIMEZONE", "US/Eastern")
    assert (
        web._parse_league_datetime("2027-01-31T22:38+00:00").strftime("%H:%M")
        == "17:38"
    )
