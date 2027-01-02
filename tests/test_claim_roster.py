"""Tests for the roster section of the Discord claim message."""

import pytest

from casterbot import sheets, views


@pytest.fixture(autouse=True)
def empty_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    for cache in ("_team_roles", "_rosters", "_player_history"):
        monkeypatch.setattr(sheets, cache, {})


def test_players_are_sorted_by_role_and_escaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roles = [("a_b", "Player"), ("@everyone", "Co-Captain"), ("Zed", "Captain")]
    players = [{"name": name, "role": role, "region": ""} for name, role in roles]
    monkeypatch.setattr(sheets, "_team_roles", {"t": players})
    assert (
        views._build_team_roster_text("T")
        == "**T:** Zed (C), @\u200beveryone (CC), a\\_b"
    )


def test_falls_back_to_rosters_sheet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sheets, "_rosters", {"t": {"players": [{"name": "Ann", "role": "Captain"}]}}
    )
    assert views._build_team_roster_text("T") == "**T:** Ann (C)"


def test_missing_roster() -> None:
    assert views._build_team_roster_text("T") == "**T:** *No roster found*"


@pytest.mark.anyio
async def test_claim_message_contains_rosters_within_discord_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    players = [
        {"name": f"{i}" + "_" * 30, "role": "Player", "region": ""} for i in range(100)
    ]
    monkeypatch.setattr(sheets, "_team_roles", {"a": players, "b": players})
    match = {"team_a": "A", "team_b": "B", "match_date": "d", "match_time": "t"}
    view = views.ClaimView("m", match, [])
    assert "**Rosters**" in str(view.to_components())
    assert " more" in str(view.to_components())
    assert view.content_length() < 4000
    assert "Rosters" not in str(views.ClaimView("m").to_components())


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
