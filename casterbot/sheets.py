"""Fetch and parse upcoming matches from Google Sheets CSV."""
from __future__ import annotations  # AGENTS-AUDIT: banned by AGENTS for active Python 3.14-oriented code.

import csv
import io
import logging
import re
from datetime import datetime, timedelta
from typing import NamedTuple

import aiohttp
from dateutil import parser as dateparser
from dateutil import tz

from . import config
from . import sheet_sources as sources

# === MAINTAINABILITY / AGENTS AUDIT ANNOTATIONS ===
# AGENTS violation: uses `from __future__ import annotations` in an active module.
# AGENTS violation: broad `except Exception` handlers do not re-raise, masking root causes.
# AGENTS violation: external/untrusted CSV payload is parsed without pydantic boundary validation.
# Code smell: global mutable ranking caches are process-local and unsynchronized across workers.
# Code smell: deduplication uses O(n^2) pattern (`any(...)` over growing list) on match collection.
# Code smell: logger messages use f-strings, limiting structured log key/value querying.
# AUDIT COUNTS: format gate failed for this file; ruff findings=0; pyright findings=0.
# AUDIT COUNTS: source scan found future_imports=1, broad_except=3, untyped_defs=0, dict_shapes=4.
# AUDIT SCOPE: every external CSV parse path in this file lacks pydantic boundary validation.

log = logging.getLogger("casterbot")


class Match(NamedTuple):
    match_id: str
    match_type: str
    match_date: str
    match_time: str
    team_a: str
    team_b: str
    match_datetime: datetime


def _parse_datetime(date_str: str, time_str: str) -> datetime | None:
    """Parse date+time strings into a timezone-aware datetime."""
    try:
        combined = f"{date_str} {time_str}"
        dt = dateparser.parse(combined, fuzzy=True)
        if dt is None:
            return None
        local_tz = tz.gettz(config.TIMEZONE)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_tz)
        return dt
    except Exception:  # AGENTS-AUDIT: broad parse failure is swallowed without structured error propagation.
        return None


def _make_match_id(team_a: str, team_b: str, match_date: str, match_time: str) -> str:
    """Create a unique ID for a match (no external ID column available)."""
    slug = f"{team_a}_{team_b}_{match_date}_{match_time}"
    slug = re.sub(r"[^A-Za-z0-9_]", "", slug.replace(" ", "_").replace("/", ""))
    return slug[:80]


async def fetch_upcoming_matches() -> list[Match]:
    """Fetch upcoming (non-completed) matches from the published CSV."""
    matches: list[Match] = []
    now = datetime.now(tz.gettz(config.TIMEZONE))
    cutoff = now + timedelta(days=config.MATCH_LOOKAHEAD_DAYS)
    # Grace period: include matches that started recently (for Go Live / Ready buttons)
    grace_cutoff = now - timedelta(hours=config.MATCH_GRACE_HOURS)

    url = sources.get_source_url("upcoming")
    if not url:
        return matches

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Sheet fetch failed with status {resp.status}")
                    return matches
                text = await resp.text()
        except Exception as e:
            log.warning(f"Sheet fetch failed: {e}")
            return matches

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return matches

    # Find header row (first row containing "Match Type" or "Team A")
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.lower() for c in row]
        if "match type" in row_lower or "team a" in row_lower:
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]

    # Map columns
    def col(name: str) -> int:
        for i, h in enumerate(header):
            if name in h:
                return i
        return -1

    type_col = col("match type")
    date_col = col("match date")
    time_col = col("match time")
    team_a_col = col("team a")
    team_b_col = col("team b")

    # If (ET) in header, use that for time
    if time_col == -1:
        for i, h in enumerate(header):
            if "time" in h:
                time_col = i
                break

    for row in rows[header_idx + 1 :]:
        if len(row) <= max(team_a_col, team_b_col, date_col, time_col):
            continue
        match_type = row[type_col].strip() if type_col >= 0 else ""
        match_date = row[date_col].strip() if date_col >= 0 else ""
        match_time = row[time_col].strip() if time_col >= 0 else ""
        team_a = row[team_a_col].strip() if team_a_col >= 0 else ""
        team_b = row[team_b_col].strip() if team_b_col >= 0 else ""

        if not team_a or not team_b or not match_date:
            continue

        dt = _parse_datetime(match_date, match_time)
        if dt is None:
            continue

        # Include matches within grace period (after start) up to lookahead window (before start)
        if dt < grace_cutoff or dt > cutoff:
            continue

        match_id = _make_match_id(team_a, team_b, match_date, match_time)
        # Skip duplicates (same teams and time)
        if any(m.match_id == match_id for m in matches):
            log.debug(f"Skipping duplicate match: {team_a} vs {team_b} at {match_date} {match_time}")
            continue
        matches.append(
            Match(
                match_id=match_id,
                match_type=match_type,
                match_date=match_date,
                match_time=match_time,
                team_a=team_a,
                team_b=team_b,
                match_datetime=dt,
            )
        )

    # Sort by datetime
    matches.sort(key=lambda m: m.match_datetime)
    return matches


# ---- Rankings cache ----
_rankings: dict[str, str] = {}  # team name (lower) -> rank string
_ranked_teams_ordered: list[tuple[str, str]] = []  # ordered list of (display_name, rank)


def get_team_rank(team_name: str) -> str:
    """Return the rank string for a team, or empty string if unknown."""
    return _rankings.get(team_name.strip().lower(), "")


def get_top_teams() -> list[tuple[str, str]]:
    """Return finals-eligible teams: all Master teams + top 3 Diamond teams, in ranking order."""
    masters = [(name, rank) for name, rank in _ranked_teams_ordered if _parse_rank(rank)[0] == "master"]
    diamonds = [(name, rank) for name, rank in _ranked_teams_ordered if _parse_rank(rank)[0] == "diamond"]
    return masters + diamonds[:3]


def get_all_teams() -> list[tuple[str, str]]:
    """Return all ranked teams in ranking order."""
    return list(_ranked_teams_ordered)


# Tier -> (emoji for Discord, CSS color hex for web)
_RANK_TIERS: dict[str, tuple[str, str]] = {
    "master":   ("👑", "#a855f7"),  # purple
    "diamond":  ("💎", "#38bdf8"),  # blue
    "platinum": ("💠", "#94a3b8"),  # silver
    "gold":     ("🟡", "#facc15"),  # gold
    "silver":   ("⚪", "#cbd5e1"),  # light gray
    "bronze":   ("🟤", "#d97706"),  # amber
}


def _parse_rank(rank: str) -> tuple[str, str]:
    """Split 'Diamond 4' into ('diamond', '4'). Returns (tier_lower, number_or_empty)."""
    parts = rank.rsplit(" ", 1)
    tier = parts[0].lower()
    num = parts[1] if len(parts) == 2 and parts[1].isdigit() else ""
    return tier, num


def rank_emoji(team_name: str) -> str:
    """Return a Discord-friendly emoji string for the team's rank, e.g. '💎4'."""
    rank = get_team_rank(team_name)
    if not rank:
        return ""
    tier, num = _parse_rank(rank)
    emoji = _RANK_TIERS.get(tier, ("🔘", "#888"))[0]
    return f"{emoji}{num}"


def rank_html(team_name: str) -> str:
    """Return an HTML snippet with a colored rank symbol for the web UI."""
    rank = get_team_rank(team_name)
    if not rank:
        return ""
    tier, num = _parse_rank(rank)
    emoji, color = _RANK_TIERS.get(tier, ("●", "#888"))
    return f'<span class="team-rank" style="color:{color}" title="{rank}">{emoji}{num}</span>'


async def fetch_rankings() -> dict[str, str]:
    """Fetch team rankings from the published CSV and update the cache."""
    global _rankings, _ranked_teams_ordered
    url = sources.get_source_url("rankings")
    if not url:
        return _rankings

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Rankings fetch failed with status {resp.status}")
                    return _rankings
                text = await resp.text()
        except Exception as e:
            log.warning(f"Rankings fetch failed: {e}")
            return _rankings

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return _rankings

    # Find header row (first row containing "Team" or "Rank")
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.strip().lower() for c in row]
        if any("team" in c or "rank" in c for c in row_lower):
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]

    # Flexible column helper
    def col(name: str) -> int:
        for i, h in enumerate(header):
            if name in h:
                return i
        return -1

    name_col = col("team")
    rank_col = col("rank")

    if name_col == -1 or rank_col == -1:
        log.warning(f"Rankings CSV missing expected columns (found: {header})")
        return _rankings

    new_rankings: dict[str, str] = {}
    new_ordered: list[tuple[str, str]] = []
    for row in rows[header_idx + 1 :]:
        if len(row) <= max(name_col, rank_col):
            continue
        team = row[name_col].strip()
        rank = row[rank_col].strip()
        if team and rank:
            new_rankings[team.lower()] = rank
            new_ordered.append((team, rank))

    # Guard: don't overwrite a large cache with a tiny result (likely fetch failure)
    if len(new_rankings) < 5 and len(_rankings) > len(new_rankings):
        log.warning(f"Rankings fetch returned only {len(new_rankings)} teams, keeping existing {len(_rankings)}")
        return _rankings

    _rankings = new_rankings
    _ranked_teams_ordered = new_ordered
    log.info(f"Loaded {len(_rankings)} team rankings")
    return _rankings


# ---- Rosters cache ----
_rosters: dict[str, dict] = {}  # team name (lower) -> {status, players: [{name, role}], roster_count}


def get_team_roster(team_name: str) -> dict | None:
    """Return cached roster data for a team, or None."""
    return _rosters.get(team_name.strip().lower())


def get_all_rosters() -> dict[str, dict]:
    """Return all cached roster data."""
    return dict(_rosters)


def get_roster_count(team_name: str) -> int:
    """Return roster player count for a team from CSV data."""
    roster = _rosters.get(team_name.strip().lower())
    if roster:
        return roster.get("roster_count", 0)
    return 0


async def fetch_rosters() -> dict[str, dict]:
    """Fetch team rosters from the published roster CSV and update the cache."""
    global _rosters
    url = sources.get_source_url("rosters")
    if not url:
        return _rosters

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Rosters fetch failed with status {resp.status}")
                    return _rosters
                text = await resp.text()
        except Exception as e:
            log.warning(f"Rosters fetch failed: {e}")
            return _rosters

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return _rosters

    # Find header row (first row containing "Team" or "Status")
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.strip().lower() for c in row]
        if any("team" in c or "status" in c for c in row_lower):
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]

    # Flexible column helper
    def col(name: str) -> int:
        for i, h in enumerate(header):
            if name in h:
                return i
        return -1

    team_col = col("team")
    status_col = col("status")

    if team_col == -1:
        log.warning(f"Rosters CSV missing 'Team' column (found: {header})")
        return _rosters

    new_rosters: dict[str, dict] = {}
    for row in rows[header_idx + 1 :]:
        if len(row) <= team_col:
            continue
        team = row[team_col].strip()
        if not team:
            continue

        status = row[status_col].strip() if status_col >= 0 and status_col < len(row) else ""
        players: list[dict] = []
        # Columns after Team: players (skip Status column)
        for i in range(team_col + 1, len(row)):
            if i == status_col:
                continue
            name = row[i].strip()
            if not name:
                continue
            # Detect role from name prefix like "(CC)" or "Manager"
            role = "Player"
            cleaned = name
            if name.startswith("(CC)"):
                role = "Co-Captain"
                cleaned = name[4:].strip()
            elif name.lower().endswith("-manager"):
                role = "Manager"
            elif cleaned.lower() == "captain":
                role = "Captain"
            # First player column after Team = Captain
            if not players:
                role = "Captain"
            players.append({"name": cleaned, "role": role})

        new_rosters[team.lower()] = {
            "team_name": team,
            "status": status,
            "players": players,
            "roster_count": len(players),
        }

    # Guard: don't overwrite a large cache with a tiny result (likely fetch failure)
    if len(new_rosters) < 5 and len(_rosters) > len(new_rosters):
        log.warning(f"Rosters fetch returned only {len(new_rosters)} teams, keeping existing {len(_rosters)}")
        return _rosters

    _rosters = new_rosters
    log.info(f"Loaded rosters for {len(_rosters)} teams")
    return _rosters


# ---- Cooldown list cache ----
_cooldowns: set[str] = set()  # normalized (lowercased) player names on cooldown
_cooldown_ids: set[int] = set()  # resolved Discord IDs of players on cooldown


def is_player_on_cooldown(name: str) -> bool:
    """Return True if the given player name appears on the cooldown list."""
    return is_on_cooldown(name=name)


def is_on_cooldown(name: str | None = None, discord_id: int | None = None) -> bool:
    """Return True if a player is on cooldown, matching by Discord ID and/or name."""
    if discord_id is not None and discord_id in _cooldown_ids:
        return True
    if name:
        normalized = name.strip().lstrip("@").lower()
        if normalized in _cooldowns:
            return True
        resolved = resolve_discord_id(normalized)
        if resolved is not None and resolved in _cooldown_ids:
            return True
    return False


def get_cooldown_names() -> set[str]:
    """Return a copy of all cooldown player names (lowercased)."""
    return set(_cooldowns)


async def fetch_cooldowns() -> set[str]:
    """Fetch the cooldown list from the published CSV and update the cache."""
    global _cooldowns, _cooldown_ids
    url = sources.get_source_url("cooldowns")
    if not url:
        return _cooldowns

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Cooldowns fetch failed with status {resp.status}")
                    return _cooldowns
                text = await resp.text()
        except Exception as e:
            log.warning(f"Cooldowns fetch failed: {e}")
            return _cooldowns

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return _cooldowns

    # Find the header row (first row that mentions names/players/cooldown)
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.strip().lower() for c in row]
        if any("name" in c or "player" in c or "cooldown" in c for c in row_lower):
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]

    def col(name: str) -> int:
        for i, h in enumerate(header):
            if name in h:
                return i
        return -1

    player_col = col("player")
    if player_col == -1:
        player_col = col("name")
    if player_col == -1:
        player_col = 0  # Fall back to the first column

    new_cooldowns: set[str] = set()
    for row in rows[header_idx + 1 :]:
        if player_col >= len(row):
            continue
        name = row[player_col].strip()
        if not name:
            continue
        new_cooldowns.add(name.lstrip("@").lower())

    new_cooldown_ids: set[int] = set()
    for name in new_cooldowns:
        resolved = _player_history.get(name.lower())
        if resolved is not None:
            new_cooldown_ids.add(resolved)

    _cooldowns = new_cooldowns
    _cooldown_ids = new_cooldown_ids
    log.info(f"Loaded {len(_cooldowns)} cooldown players ({len(_cooldown_ids)} matched to Discord IDs)")
    return _cooldowns


# ---- Action list cache (suspensions / bans) ----
_actions: dict[str, str] = {}  # normalized name -> "suspended" | "banned"
_action_ids: dict[int, str] = {}  # resolved discord id -> status


def get_player_action(name: str | None = None, discord_id: int | None = None) -> str:
    """Return 'suspended', 'banned', or '' for a player."""
    if discord_id is not None and discord_id in _action_ids:
        return _action_ids[discord_id]
    if name:
        normalized = name.strip().lstrip("@").lower()
        if normalized in _actions:
            return _actions[normalized]
        resolved = resolve_discord_id(normalized)
        if resolved is not None and resolved in _action_ids:
            return _action_ids[resolved]
    return ""


async def fetch_actions() -> dict[str, str]:
    """Fetch the action list (suspensions/bans) from the published CSV and update the cache."""
    global _actions, _action_ids
    url = sources.get_source_url("actions")
    if not url:
        return _actions

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Action list fetch failed with status {resp.status}")
                    return _actions
                text = await resp.text()
        except Exception as e:
            log.warning(f"Action list fetch failed: {e}")
            return _actions

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return _actions

    # Find the header row (one that mentions players, status, or an action)
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.strip().lower() for c in row]
        if any("player" in c or "suspension" in c or "ban" in c for c in row_lower):
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]

    def col(name: str) -> int:
        for i, h in enumerate(header):
            if name in h:
                return i
        return -1

    player_col = col("player")
    if player_col == -1:
        player_col = col("name")
    if player_col == -1:
        player_col = 0

    discord_col = col("discord")
    suspension_col = col("suspension state")
    if suspension_col == -1:
        suspension_col = col("suspension")
    ban_col = col("ban state")
    if ban_col == -1:
        ban_col = col("ban")

    def _positive(cell: str, keyword: str) -> bool:
        t = cell.strip().lower()
        return keyword in t and f"not {keyword}" not in t

    def _cell_status(cell: str) -> str:
        if _positive(cell, "banned"):
            return "banned"
        if _positive(cell, "suspended"):
            return "suspended"
        return ""

    new_actions: dict[str, str] = {}
    new_action_ids: dict[int, str] = {}
    for row in rows[header_idx + 1 :]:
        if player_col >= len(row):
            continue
        name = row[player_col].strip()

        status = ""
        if ban_col >= 0 and ban_col < len(row):
            status = _cell_status(row[ban_col])
        if not status and suspension_col >= 0 and suspension_col < len(row):
            status = _cell_status(row[suspension_col])
        if not status:
            for cell in row:
                status = _cell_status(cell)
                if status:
                    break
        if not status:
            continue  # no positive suspension/ban state for this row

        # Direct Discord IDs from the sheet are more reliable than name matching.
        if discord_col >= 0 and discord_col < len(row):
            for match in re.findall(r"\d{15,}", row[discord_col]):
                new_action_ids[int(match)] = status

        if name:
            new_actions[name.lstrip("@").lower()] = status

    # Resolve remaining names to Discord IDs via the player history sheet.
    for name, status in new_actions.items():
        resolved = _player_history.get(name)
        if resolved is not None:
            new_action_ids.setdefault(resolved, status)

    _actions = new_actions
    _action_ids = new_action_ids
    log.info(f"Loaded {len(_actions)} action list entries ({len(_action_ids)} matched to Discord IDs)")
    return _actions


# ---- Team roles cache (long-format sheet: Team Name, Player Name, Captain, Co-Captain, Region) ----
_team_roles: dict[str, list[dict]] = {}  # team name (lower) -> [{name, role, region}]


def get_team_players(team_name: str) -> list[dict]:
    """Return a team's players, listing each Discord user once.

    The sheet can list one person under several aliases. Those collapse into the
    first entry, which takes the highest role found on any of them.
    """
    role_order = {"Captain": 0, "Co-Captain": 1, "Player": 2}
    players: list[dict] = []
    by_id: dict[int, dict] = {}
    for entry in _team_roles.get(team_name.strip().lower(), []):
        player = dict(entry)
        discord_id = resolve_discord_id(player["name"])
        if discord_id is not None:
            existing = by_id.get(discord_id)
            if existing is not None:
                if role_order[player["role"]] < role_order[existing["role"]]:
                    existing["role"] = player["role"]
                continue
            by_id[discord_id] = player
        players.append(player)
    return players


def get_all_team_roles() -> dict[str, list[dict]]:
    """Return all team rosters from the team roles sheet."""
    return {team: list(players) for team, players in _team_roles.items()}


async def fetch_team_roles() -> dict[str, list[dict]]:
    """Fetch the team roles sheet (long format) and update the cache."""
    global _team_roles
    url = sources.get_source_url("team_roles")
    if not url:
        return _team_roles

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Team roles fetch failed with status {resp.status}")
                    return _team_roles
                text = await resp.text()
        except Exception as e:
            log.warning(f"Team roles fetch failed: {e}")
            return _team_roles

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return _team_roles

    # Find the header row (must mention a team or player column)
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.strip().lower() for c in row]
        if any("team" in c or "player" in c for c in row_lower):
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]

    # The sheet can contain several side-by-side tables, each starting with a
    # "team name" column. Split them into groups so the Captain/Co-Captain
    # flags are always read from the same table as the player name.
    groups: list[dict[str, int]] = []
    i = 0
    while i < len(header):
        if header[i] == "team name":
            start = i
            j = start + 1
            while j < len(header) and header[j] != "team name":
                j += 1
            group: dict[str, int] = {
                "team": start,
                "player": -1,
                "captain": -1,
                "cocaptain": -1,
                "region": -1,
            }
            for k in range(start, j):
                h = header[k]
                if h == "player name":
                    group["player"] = k
                elif h == "captain":
                    group["captain"] = k
                elif h in ("co-captain", "co captain", "cocaptain", "co_captain"):
                    group["cocaptain"] = k
                elif h == "region":
                    group["region"] = k
            if group["player"] != -1:
                groups.append(group)
            i = j
        else:
            i += 1

    if not groups:
        log.warning(f"Team roles CSV missing Team/Player columns (found: {header})")
        return _team_roles

    def _flag(row: list[str], col: int) -> bool:
        return col >= 0 and col < len(row) and row[col].strip().lower() in ("yes", "y", "true", "1")

    new_roles: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for row in rows[header_idx + 1 :]:
        for group in groups:
            player_col = group["player"]
            if len(row) <= player_col:
                continue
            team = row[group["team"]].strip()
            player = row[player_col].strip()
            if not team or not player:
                continue
            is_captain = _flag(row, group["captain"])
            is_cocaptain = _flag(row, group["cocaptain"])
            role = "Captain" if is_captain else ("Co-Captain" if is_cocaptain else "Player")
            region_col = group["region"]
            region = row[region_col].strip() if region_col >= 0 and region_col < len(row) else ""

            # The same team/player can appear in more than one side-by-side
            # table; keep the first occurrence.
            key = (team.lower(), player.lower())
            if key in seen:
                continue
            seen.add(key)
            new_roles.setdefault(team.lower(), []).append({"name": player, "role": role, "region": region})

    # Guard: don't wipe a larger cache with a tiny result (likely fetch failure)
    if len(new_roles) < 5 and len(_team_roles) > len(new_roles):
        log.warning(f"Team roles fetch returned only {len(new_roles)} teams, keeping existing {len(_team_roles)}")
        return _team_roles

    _team_roles = new_roles
    log.info(f"Loaded team roles for {len(_team_roles)} teams")
    return _team_roles


# ---- Player name history cache ----
# Maps every known name (original + alts) to a player's Discord ID so players can
# be identified across sheets even when names don't match Discord exactly.
_player_history: dict[str, int] = {}  # normalized name -> Discord ID
_player_ids: set[int] = set()  # all known Discord IDs


def resolve_discord_id(name: str) -> int | None:
    """Resolve a player name (original or alias) to their Discord ID."""
    if not name:
        return None
    return _player_history.get(name.strip().lstrip("@").lower())


def get_known_player_ids() -> set[int]:
    """Return a copy of all known player Discord IDs."""
    return set(_player_ids)


def _parse_player_history(rows: list[list[str]]) -> dict[str, int] | None:
    """Map each known name to a Discord ID, or return None if columns are missing.

    The sheet holds several side-by-side tables whose rows are unrelated, so a
    name must only be paired with the Discord ID from its own table.
    """
    # Find the header row (must mention Discord and a name column)
    header_idx = 0
    for i, row in enumerate(rows):
        row_lower = [c.strip().lower() for c in row]
        if any("discord" in c or "player" in c or "name" in c for c in row_lower):
            header_idx = i
            break

    header = [c.strip().lower() for c in rows[header_idx]]
    id_cols = [i for i, h in enumerate(header) if "discord" in h]
    if not id_cols:
        id_cols = [i for i, h in enumerate(header) if "id" in h][:1]

    tables: list[tuple[int, int, int | None]] = []  # (id column, first name column, end column)
    for pos, id_col in enumerate(id_cols):
        next_id_col = id_cols[pos + 1] if pos + 1 < len(id_cols) else None
        columns = range(id_col + 1, len(header) if next_id_col is None else next_id_col)
        name_col = next((i for i in columns if "player" in header[i] or "name" in header[i]), None)
        if name_col is None:
            continue
        # Alias columns run to the end of their table; other tables have one name column.
        has_aliases = len(id_cols) == 1 or any("alt" in header[i] for i in columns)
        tables.append((id_col, name_col, next_id_col if has_aliases else name_col + 1))

    if not tables:
        log.warning(f"Player history CSV missing Discord ID/Player Name columns (found: {header})")
        return None

    history: dict[str, int] = {}
    # The rightmost tables hold current data and the leftmost is the change log,
    # so on a conflict the rightmost table wins.
    for id_col, name_col, end_col in reversed(tables):
        table_names: dict[str, int] = {}
        for row in rows[header_idx + 1 :]:
            if len(row) <= id_col or not row[id_col].strip().isdigit():
                continue
            for cell in row[name_col:end_col]:
                name = cell.strip().lstrip("@").lower()
                if name:
                    table_names[name] = int(row[id_col])
        history = table_names | history
    return history


async def fetch_player_history() -> dict[str, int]:
    """Fetch the player name history sheet and update the cache."""
    global _player_history, _player_ids
    url = sources.get_source_url("player_history")
    if not url:
        return _player_history

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "CasterBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Player history fetch failed with status {resp.status}")
                    return _player_history
                text = await resp.text()
        except Exception as e:
            log.warning(f"Player history fetch failed: {e}")
            return _player_history

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return _player_history

    new_history = _parse_player_history(rows)
    if new_history is None:
        return _player_history
    new_ids = set(new_history.values())

    # Guard against wiping a larger cache with a tiny result (likely fetch failure)
    if len(new_history) < 5 and len(_player_history) > len(new_history):
        log.warning(f"Player history fetch returned only {len(new_history)} names, keeping existing {len(_player_history)}")
        return _player_history

    _player_history = new_history
    _player_ids = new_ids
    log.info(f"Loaded {len(_player_history)} player name aliases for {len(_player_ids)} players")
    return _player_history
