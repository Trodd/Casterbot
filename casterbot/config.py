"""Load configuration from environment / .env."""
from __future__ import annotations  # AGENTS-AUDIT: banned by AGENTS for active Python 3.14-oriented code.

import os
from pathlib import Path

from dotenv import load_dotenv

# === MAINTAINABILITY / AGENTS AUDIT ANNOTATIONS ===
# AGENTS violation: uses `from __future__ import annotations` in an active module.
# AGENTS violation: module constants are not declared Final, despite policy requiring Final for constants.
# AGENTS violation: import-time side effects (directory creation and file copy) reduce predictability.
# Code smell: configuration parsing, filesystem bootstrapping, and data seeding are coupled in one module.
# Code smell: broad, shape-less container typing (`STREAM_CHANNELS: dict`) weakens static guarantees.
# Code smell: invalid environment values (e.g. non-int) can raise raw ValueError without domain context.
# AUDIT COUNTS: format gate failed for this file; ruff findings=0; pyright findings=0.
# AUDIT COUNTS: source scan found future_imports=1, print_calls=0, untyped_defs=0, dict_shapes=1.
# AUDIT SCOPE: module-level constants below are part of the missing-Final violation class.

# Load .env from project root
_env_path = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(_env_path)


def _get(key: str, default: str | None = None, required: bool = False) -> str:
    val = os.getenv(key, default)
    if required and not val:
        raise RuntimeError(f"Missing required env var: {key}")
    return val or ""


def _int(key: str, default: int = 0) -> int:
    val = os.getenv(key)
    if val is None or val.strip() == "":
        return default
    return int(val)


def _bool(key: str, default: bool = False) -> bool:
    val = os.getenv(key, "").lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    return default


# Discord
DISCORD_TOKEN: str = _get("DISCORD_TOKEN", required=True)
GUILD_ID: int = _int("GUILD_ID")

# League branding
LEAGUE_NAME: str = _get("LEAGUE_NAME", "Echo Master League")

CLAIM_CHANNEL_ID: int = _int("CLAIM_CHANNEL_ID")
PRIVATE_CATEGORY_ID: int = _int("PRIVATE_CATEGORY_ID")

REQUIRE_CLAIM_ROLE: bool = _bool("REQUIRE_CLAIM_ROLE", False)
CLAIM_ELIGIBLE_ROLE_ID: int = _int("CLAIM_ELIGIBLE_ROLE_ID")

CASTER_ROLE_ID: int = _int("CASTER_ROLE_ID")
CAMOP_ROLE_ID: int = _int("CAMOP_ROLE_ID")
CASTER_TRAINING_ROLE_ID: int = _int("CASTER_TRAINING_ROLE_ID")
CAMOP_TRAINING_ROLE_ID: int = _int("CAMOP_TRAINING_ROLE_ID")
STAFF_ROLE_ID: int = _int("STAFF_ROLE_ID")

# Live announcement
LIVE_ANNOUNCEMENT_CHANNEL_ID: int = _int("LIVE_ANNOUNCEMENT_CHANNEL_ID")
LIVE_PING_ROLE_ID: int = _int("LIVE_PING_ROLE_ID")
TWITCH_URL: str = _get("TWITCH_URL", "https://www.twitch.tv/echomasterleague")
TWITCH_URL_2: str = _get("TWITCH_URL_2", "https://www.twitch.tv/echomasterleague_2")

# Stream channel options: maps channel number to (label, URL)
STREAM_CHANNELS: dict = {  # AGENTS-AUDIT: generic dict shape should be explicit TypedDict/dataclass/alias.
    1: ("Channel 1", TWITCH_URL),
    2: ("Channel 2", TWITCH_URL_2),
}

# Transcript channel (optional - logs deleted private channels)
TRANSCRIPT_CHANNEL_ID: int = _int("TRANSCRIPT_CHANNEL_ID")

# Data sources
UPCOMING_MATCHES_CSV_URL: str = _get(
    "UPCOMING_MATCHES_CSV_URL",
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vTIvdXGBkVZB5ZFdMVUCZqe8e8DbOj6UbSAeqBP0uzYAY5Z1q37c-ZVG7iV96_cOlX-0jsgNLYXfe6B/pub?gid=881384435&single=true&output=csv",
)
RANKINGS_CSV_URL: str = _get("RANKINGS_CSV_URL", "")
ROSTERS_CSV_URL: str = _get("ROSTERS_CSV_URL", "")
COOLDOWN_CSV_URL: str = _get("COOLDOWN_CSV_URL", "")
ACTION_LIST_CSV_URL: str = _get("ACTION_LIST_CSV_URL", "")
TEAM_ROLES_CSV_URL: str = _get("TEAM_ROLES_CSV_URL", "")
PLAYER_HISTORY_CSV_URL: str = _get("PLAYER_HISTORY_CSV_URL", "")

# Behavior
MATCH_LOOKAHEAD_DAYS: int = _int("MATCH_LOOKAHEAD_DAYS", 14)
MATCH_GRACE_HOURS: int = _int("MATCH_GRACE_HOURS", 4)  # Keep matches for X hours after start time
SYNC_INTERVAL_SECONDS: int = _int("SYNC_INTERVAL_SECONDS", 300)
TIMEZONE: str = _get("TIMEZONE", "US/Eastern")

# Web server (optional)
WEB_ENABLED: bool = _bool("WEB_ENABLED", False)
WEB_HOST: str = _get("WEB_HOST", "0.0.0.0")
# Render sets PORT env var; WEB_PORT overrides it; default 8080
WEB_PORT: int = _int("PORT", _int("WEB_PORT", 8080))
WEB_PUBLIC_URL: str = _get("WEB_PUBLIC_URL", "")  # e.g., "http://yourdomain.com:8080"

# SSL/HTTPS (optional - provide paths to cert and key files)
WEB_SSL_CERT: str = _get("WEB_SSL_CERT", "")  # Path to SSL certificate file (.pem or .crt)
WEB_SSL_KEY: str = _get("WEB_SSL_KEY", "")    # Path to SSL private key file (.pem or .key)

# Discord OAuth2 (for web login - optional)
DISCORD_CLIENT_ID: str = _get("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET: str = _get("DISCORD_CLIENT_SECRET", "")

# Web admin role (users with this role can access the admin tab)
WEB_LEAD_ROLE_ID: int = _int("WEB_LEAD_ROLE_ID")

# Team logo submission channel (for logo review feature)
TEAM_LOGO_CHANNEL_ID: int = _int("TEAM_LOGO_CHANNEL_ID")

# RPC API key for remote app access (optional)
RPC_API_KEY: str = _get("RPC_API_KEY", "")

# Local dev/test bypass (never enable in production)
DEV_MODE: bool = _bool("DEV_MODE", False)

# OpenAI (for bot replies in private channels)
OPENAI_API_KEY: str = _get("OPENAI_API_KEY", "")

# Database configuration
# If DATABASE_URL is set (Render PostgreSQL), use PostgreSQL; otherwise fall back to SQLite
DATABASE_URL: str = _get("DATABASE_URL", "")
DB_PATH: Path = Path(__file__).resolve().parent.parent / "casterbot.db"

# Persistent data directory (use /data on Render with disk mount, local otherwise)
_DATA_DIR = Path(os.getenv("RENDER_DISK_PATH", ""))
_REPO_DIR = Path(__file__).resolve().parent.parent

if _DATA_DIR and _DATA_DIR.exists():
    PROFILE_PICS_DIR: Path = _DATA_DIR / "profile_pics"
    TEAM_LOGOS_DIR: Path = _DATA_DIR / "team_logos"
else:
    PROFILE_PICS_DIR: Path = _REPO_DIR / "profile_pics"
    TEAM_LOGOS_DIR: Path = _REPO_DIR / "team_logos"

# Ensure directories exist
PROFILE_PICS_DIR.mkdir(parents=True, exist_ok=True)
TEAM_LOGOS_DIR.mkdir(parents=True, exist_ok=True)

# Seed logos from repo to persistent disk on Render (one-time copy)
if _DATA_DIR and _DATA_DIR.exists():
    import shutil
    _repo_logos = _REPO_DIR / "team_logos"
    if _repo_logos.exists():
        for f in _repo_logos.iterdir():
            dest = TEAM_LOGOS_DIR / f.name
            if not dest.exists():
                shutil.copy2(f, dest)
