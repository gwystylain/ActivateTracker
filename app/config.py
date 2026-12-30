from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator


class AdminConfig(BaseModel):
    username: str
    password_bcrypt: str

    @field_validator("password_bcrypt")
    @classmethod
    def _check_hash(cls, v: str) -> str:
        if not v.startswith(("$2a$", "$2b$", "$2y$")):
            raise ValueError(
                "admin.password_bcrypt must be a bcrypt hash. "
                "Generate one with: python -m app.tools.hashpw"
            )
        return v


class SessionConfig(BaseModel):
    secret_key: str
    cookie_name: str = "atrk_session"
    max_age_hours: int = 24

    @field_validator("secret_key")
    @classmethod
    def _check_secret(cls, v: str) -> str:
        if len(v) < 32 or v.startswith("REPLACE_ME"):
            raise ValueError(
                "session.secret_key must be at least 32 characters of random data. "
                "Generate with: python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        return v


class PollConfig(BaseModel):
    schedule: str = "daily"  # "daily" | "manual" | crontab
    hour_utc: int = 11
    # The venues' zone. A manual refresh credits its scores to *today* here
    # (see streak.poll_day); UTC's date would be tomorrow by evening.
    timezone: str = "America/Vancouver"
    # Shortest gap between refreshes started from the public button.
    manual_cooldown_seconds: int = 600
    request_timeout_sec: float = 20.0
    user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )

    @field_validator("hour_utc")
    @classmethod
    def _check_hour(cls, v: int) -> int:
        if not 0 <= v <= 23:
            raise ValueError("poll.hour_utc must be in 0..23")
        return v

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"poll.timezone {v!r} is not a known time zone") from e
        return v


class BadgeConfig(BaseModel):
    """The badge proxy: where badge *progress* and star values come from.

    Which badges a player holds comes from playactivate.com itself, one list
    per tracked location, on every poll whatever this says. That list stops at
    earned or not, so this community-run proxy in front of an official Activate
    badge API supplies the rest — how far along each unearned badge is, what
    each is worth, and the badges no tracked location offers. It is somebody's
    personal server, so the base URL is configuration: pointing at the upstream
    directly, or at a mirror, should never need a code change. Setting
    `enabled: false` skips it entirely; earned badges still update, while
    progress and stars stay at whatever the proxy last said.
    """

    enabled: bool = True
    api_base: str = "https://www.activate-scores.ca/api/activate/badges"

    # The only spacing left in a poll — playactivate.com's own API is asked
    # back to back — because this is the one leg that leaves playactivate.com and the host that serves
    # it publishes a limit. The predecessor at api.ryflix.ca let five handles
    # through a minute and refused the rest with an instant 429; this one states
    # `X-RateLimit-Limit: 120` over a window whose reset sat ~30s out when
    # measured, which is two orders of magnitude more room. A couple of seconds
    # apart clears a dozen handles in well under a minute and stays polite on
    # somebody else's server.
    spacing_seconds: tuple[float, float] = (1.0, 3.0)

    # A 429 is waited out rather than lost. Without this the handles that lose
    # are the ones at the back of a stable queue, every night, which is how a
    # player's badge row goes ten days stale while the dashboard shows a count
    # that was true when it was written. The current host looks like
    # `express-rate-limit`, which sends a real `Retry-After` on a 429, so the
    # backoff below should now be the fallback rather than the usual path.
    max_retries: int = 3
    backoff_seconds: float = 30.0
    # But never wait longer than this in one go, whatever `Retry-After` asks
    # for. A poll holds a global lock, so an hour-long sleep would block the
    # scheduler and the admin's Refresh button behind it; tomorrow's poll is a
    # better place to try again than the inside of today's.
    max_wait_seconds: float = 120.0

    @field_validator("spacing_seconds")
    @classmethod
    def _check_spacing(cls, v: tuple[float, float]) -> tuple[float, float]:
        lo, hi = v
        if lo < 0 or hi < lo:
            raise ValueError("badges.spacing_seconds must be (lo, hi) with 0 <= lo <= hi")
        return v

    @field_validator("max_retries")
    @classmethod
    def _check_retries(cls, v: int) -> int:
        if v < 0:
            raise ValueError("badges.max_retries must be >= 0")
        return v

    @field_validator("backoff_seconds", "max_wait_seconds")
    @classmethod
    def _check_positive(cls, v: float) -> float:
        if v < 0:
            raise ValueError("badge backoff/wait seconds must be >= 0")
        return v


class BookingVenue(BaseModel):
    """One location's booking checkout.

    `slug` is this app's name for the location (the same word as a
    `player_locations.slug`); `roller_venue` is the venue's name in ROLLER,
    Activate's booking system — the path segment of its checkout,
    `ecom.roller.app/<roller_venue>/main`, which is the iframe the site's own
    Book Now button opens.
    """

    slug: str
    name: str
    roller_venue: str


def _default_booking_venues() -> list[BookingVenue]:
    return [
        BookingVenue(slug="coquitlam", name="Coquitlam", roller_venue="activatecoquitlam"),
        BookingVenue(slug="langley", name="Langley", roller_venue="activatelangley"),
    ]


class BookingsConfig(BaseModel):
    """The booking checkout, read for how full each upcoming session is.

    Off by default, like every leg that leaves playactivate.com: ROLLER is
    Activate's booking vendor, a different host from the scores, and nothing
    should reach it unless this says so.
    """

    enabled: bool = False
    api_base: str = "https://api.roller.app/api"
    checkout: str = "main"
    venues: list[BookingVenue] = Field(default_factory=_default_booking_venues)
    # Session times are the venue's wall clock; this is that clock.
    timezone: str = "America/Vancouver"
    # Today plus this many days, read on every poll.
    days_ahead: int = 7
    # Hourly through opening hours. Most of an evening's bookings land the same
    # day, so the forecast learns how much a session fills late only if a poll
    # lands shortly before it starts. UTC, like poll.schedule: 16:05 to 06:05
    # UTC is 08:05 to 22:05 Pacific in winter, 09:05 to 23:05 in summer.
    schedule: str = "5 0-6,16-23 * * *"
    # Shortest gap between refreshes started from /busy's public button.
    manual_cooldown_seconds: int = 600
    spacing_seconds: tuple[float, float] = (1.0, 3.0)

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"bookings.timezone {v!r} is not a known time zone") from e
        return v

    @field_validator("days_ahead")
    @classmethod
    def _check_days(cls, v: int) -> int:
        if not 0 <= v <= 30:
            raise ValueError("bookings.days_ahead must be in 0..30")
        return v

    @field_validator("spacing_seconds")
    @classmethod
    def _check_spacing(cls, v: tuple[float, float]) -> tuple[float, float]:
        lo, hi = v
        if lo < 0 or hi < lo:
            raise ValueError("bookings.spacing_seconds must be (lo, hi) with 0 <= lo <= hi")
        return v


class McpConfig(BaseModel):
    # A shared secret for /mcp. Unset, /mcp is open like /api/; set, every
    # request must send "Authorization: Bearer <token>".
    token: str | None = None

    @field_validator("token")
    @classmethod
    def _check_token(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        v = v.strip()
        if len(v) < 32 or v.startswith("REPLACE_ME"):
            raise ValueError(
                "mcp.token must be at least 32 characters of random data, or left unset. "
                "Generate with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
            )
        return v


class ServerConfig(BaseModel):
    trusted_proxy_hops: int = 1
    forwarded_allow_ips: str = "*"


class AppConfig(BaseModel):
    admin: AdminConfig
    session: SessionConfig
    poll: PollConfig = Field(default_factory=PollConfig)
    badges: BadgeConfig = Field(default_factory=BadgeConfig)
    bookings: BookingsConfig = Field(default_factory=BookingsConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)


def load_config(path: str | os.PathLike[str] | None = None) -> AppConfig:
    config_path = Path(path or os.environ.get("ACTIVATETRACKER_CONFIG", "config.yaml"))
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Config file not found at {config_path}. "
            "Copy config.yaml.example to config.yaml and fill in real values."
        )
    with config_path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return AppConfig.model_validate(raw)


def db_path() -> Path:
    return Path(os.environ.get("ACTIVATETRACKER_DB", "data/tracker.db"))
