"""Resolve and manage Google Sheets data-source URLs.

This module lets an admin paste a single Google Sheets link and have every
per-tab CSV URL rebuilt automatically. It keeps a runtime overlay (so URLs can
be changed without restarting) and persists the result to the database so the
change survives restarts.
"""

import logging
import re
from typing import NamedTuple

from . import config, db

log = logging.getLogger("casterbot.sheets")

_TOKEN_RE = re.compile(r"/spreadsheets/d/e/([-\w]+)")
_SHEET_ID_RE = re.compile(r"/spreadsheets/d/([-\w]+)")
_GID_RE = re.compile(r"[?&#]gid=(\d+)")


class SourceDef(NamedTuple):
    key: str
    label: str
    config_attr: str
    default_gid: int


SOURCES: tuple[SourceDef, ...] = (
    SourceDef("upcoming", "Upcoming Matches", "UPCOMING_MATCHES_CSV_URL", 881384435),
    SourceDef("rankings", "Rankings", "RANKINGS_CSV_URL", 1604124065),
    SourceDef("rosters", "Rosters", "ROSTERS_CSV_URL", 2063296858),
    SourceDef("cooldowns", "Cooldowns", "COOLDOWN_CSV_URL", 1479764525),
    SourceDef("actions", "Action List", "ACTION_LIST_CSV_URL", 644191212),
    SourceDef("team_roles", "Team Roles", "TEAM_ROLES_CSV_URL", 1965505041),
    SourceDef("player_history", "Player History", "PLAYER_HISTORY_CSV_URL", 1257783026),
)

_BY_KEY: dict[str, SourceDef] = {s.key: s for s in SOURCES}

# Runtime overlay (empty means "use config/env"). Values are populated from the
# database at startup and updated in-memory whenever the admin saves a link.
_runtime_urls: dict[str, str] = {}
_master_url: str = ""
_loaded: bool = False


def extract_publish_token(url: str) -> str | None:
    """Return the 2PACX publish token if the URL is a published doc link."""
    match = _TOKEN_RE.search(url)
    return match.group(1) if match else None


def extract_spreadsheet_id(url: str) -> str | None:
    """Return the plain spreadsheet ID, or None for published / invalid links."""
    match = _SHEET_ID_RE.search(url)
    if not match:
        return None
    candidate = match.group(1)
    return None if candidate == "e" else candidate


def extract_gid(url: str) -> int | None:
    """Return the tab gid from a URL, if present."""
    match = _GID_RE.search(url)
    return int(match.group(1)) if match else None


def get_source_url(key: str) -> str:
    """Return the effective CSV URL for a source (runtime override > env)."""
    if key in _runtime_urls and _runtime_urls[key]:
        return _runtime_urls[key]
    source = _BY_KEY.get(key)
    if source is None:
        return ""
    return getattr(config, source.config_attr) or ""


def get_source_gid(key: str) -> int | None:
    """Return the gid for a source from its current URL, else the default."""
    gid = extract_gid(get_source_url(key))
    if gid:
        return gid
    source = _BY_KEY.get(key)
    return source.default_gid if source and source.default_gid else None


def get_master_url_sync() -> str:
    """Return the last-saved master link (empty if none saved)."""
    return _master_url


def build_csv_url(
    gid: int | None,
    *,
    token: str | None,
    sheet_id: str | None,
) -> str | None:
    """Build a correct per-tab CSV export URL from a gid + doc identity."""
    if gid is None:
        return None
    if token:
        return f"https://docs.google.com/spreadsheets/d/e/{token}/pub?gid={gid}&single=true&output=csv"
    if sheet_id:
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
    return None


def _set_runtime(master_url: str, urls: dict[str, str]) -> None:
    """Update the in-memory overlay."""
    global _master_url, _runtime_urls
    _master_url = master_url
    _runtime_urls = dict(urls)


async def ensure_loaded() -> None:
    """Load persisted URLs from the database into memory (once)."""
    global _loaded
    if _loaded:
        return
    try:
        master = await db.get_setting("sheets_master_url") or ""
        urls: dict[str, str] = {}
        for source in SOURCES:
            value = await db.get_setting(f"sheet_url_{source.key}")
            if value:
                urls[source.key] = value
        _set_runtime(master, urls)
    except Exception as exc:  # noqa: BLE001 - fall back to env config on DB issues
        log.warning(f"Could not load sheet URLs from database: {exc}")
    _loaded = True


async def apply_master_url(master_url: str) -> dict:
    """Derive all per-tab CSV URLs from one master link, persist and apply.

    Raises ValueError if the link is not a recognizable Google Sheets link or
    no tab URLs can be resolved.
    """
    token = extract_publish_token(master_url)
    sheet_id = extract_spreadsheet_id(master_url)
    if not token and not sheet_id:
        raise ValueError(
            "Could not find a spreadsheet ID or published token in that link. "
            "Paste an editor URL (docs.google.com/spreadsheets/d/...) or a published link."
        )

    urls: dict[str, str] = {}
    sources_summary: list[dict] = []
    for source in SOURCES:
        gid = get_source_gid(source.key)
        url = build_csv_url(gid, token=token, sheet_id=sheet_id)
        if url is None:
            sources_summary.append(
                {"key": source.key, "label": source.label, "ok": False, "error": "no tab id"}
            )
            continue
        urls[source.key] = url
        sources_summary.append(
            {"key": source.key, "label": source.label, "ok": True, "gid": gid, "url": url}
        )

    if not urls:
        raise ValueError("No sheet tabs could be resolved from this link.")

    for key, url in urls.items():
        await db.set_setting(f"sheet_url_{key}", url)
    await db.set_setting("sheets_master_url", master_url)

    _set_runtime(master_url, urls)
    log.info(f"Updated {len(urls)} sheet URLs from master link")
    return {"updated": len(urls), "sources": sources_summary}
