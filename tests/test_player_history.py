"""Tests for matching sheet names to Discord IDs and de-duplicating rosters."""

import pytest

from casterbot import sheets

ROWS = [
    [
        "discord_id",
        "player_name",
        "region",
        "",
        "discord_id",
        "player_name",
        "",
        "Discord ID",
        "Original Player Name",
        "Alt(s)",
        "",
    ],
    ["1", "Ann", "NA", "", "2", "Bob", "", "3", "Cat", "Kitty", "Tom"],
    ["9", "Cat", "EU", "", "4", "Dan", "", "", "", "", ""],
]


def test_names_only_use_the_id_from_their_own_table() -> None:
    assert sheets._parse_player_history(ROWS) == {
        "ann": 1,
        "bob": 2,
        "dan": 4,
        "cat": 3,
        "kitty": 3,
        "tom": 3,
    }


def test_single_table_keeps_alias_columns() -> None:
    rows = [["Discord ID", "Player Name", ""], ["1", "@Ann", "Annie"]]
    assert sheets._parse_player_history(rows) == {"ann": 1, "annie": 1}


def test_missing_columns_returns_none() -> None:
    assert sheets._parse_player_history([["foo"], ["1"]]) is None


def test_roster_lists_aliases_once_with_highest_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sheets, "_player_history", {"cat": 3, "kitty": 3})
    entries = [
        {"name": name, "role": role, "region": ""}
        for name, role in [
            ("Cat", "Player"),
            ("Kitty", "Captain"),
            ("X", "Player"),
            ("Y", "Player"),
        ]
    ]
    monkeypatch.setattr(sheets, "_team_roles", {"t": entries})
    players = sheets.get_team_players("T")
    assert [(p["name"], p["role"]) for p in players] == [
        ("Cat", "Captain"),
        ("X", "Player"),
        ("Y", "Player"),
    ]
    assert entries[0]["role"] == "Player"
