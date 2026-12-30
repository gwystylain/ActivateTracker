"""Public, unauthenticated routes: landing page, chart data, game breakdown."""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from .. import badge_locations, badge_reference, badge_tips
from .. import badge_export as badge_export_mod
from .. import brief as brief_mod
from .. import busy as busy_mod
from .. import catalog as catalog_mod
from .. import master_document
from .. import poller
from .. import rankings as rankings_mod
from .. import streak as streak_mod
from ..auth import csrf_ok, csrf_token_for, read_session
from ..db import transaction

log = logging.getLogger(__name__)

router = APIRouter()


@router.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots() -> str:
    return "User-agent: *\nDisallow: /\n"


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    cfg = request.app.state.config
    conn = request.app.state.db
    templates = request.app.state.templates

    session = read_session(cfg, request.cookies.get(cfg.session.cookie_name))

    today = date.today()
    summaries = _build_player_summaries(conn, today=today)

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "players": summaries,
            "records": _records_by_location(_build_records(conn)),
            "logged_in": session is not None,
            "csrf_token": csrf_token_for(session),
            "history_years": [today.year - i for i in range(4)],
            "refresh": _refresh_state(request),
        },
    )


# ---------- public refresh ----------

#: When the button last started a poll. Set before the poll is even scheduled,
#: so two presses in the same instant can't both get past the cooldown.
_refresh_requested_at: datetime | None = None


def _last_refresh(conn) -> datetime | None:
    """When scores were last fetched: the newest poll this process ran or
    queued, else the newest snapshot — which is what survives a restart."""
    seen = [poller.last_poll["started_at"], _refresh_requested_at]
    row = conn.execute("SELECT MAX(polled_at) AS t FROM score_snapshots").fetchone()
    if row and row["t"]:
        seen.append(datetime.fromisoformat(row["t"]))
    seen = [t if t.tzinfo else t.replace(tzinfo=timezone.utc) for t in seen if t]
    return max(seen) if seen else None


def _when_label(when: datetime, now: datetime, tz: ZoneInfo) -> str:
    local, today = when.astimezone(tz), now.astimezone(tz).date()
    clock = local.strftime("%I:%M %p").lstrip("0").lower()
    if local.date() == today:
        return f"today at {clock}"
    if (today - local.date()).days == 1:
        return f"yesterday at {clock}"
    return f"{local.strftime('%b')} {local.day} at {clock}"


def _refresh_state(request: Request, now: datetime | None = None) -> dict[str, Any]:
    cfg = request.app.state.config
    now = now or datetime.now(timezone.utc)
    last = _last_refresh(request.app.state.db)
    remaining = 0
    if last is not None:
        remaining = max(0, int(cfg.poll.manual_cooldown_seconds - (now - last).total_seconds()))
    return {
        "running": poller.poll_running(),
        "cooldown_remaining": remaining,
        "last_label": _when_label(last, now, ZoneInfo(cfg.poll.timezone)) if last else None,
    }


@router.get("/api/refresh-status")
async def refresh_status(request: Request) -> JSONResponse:
    return JSONResponse(_refresh_state(request), headers={"Cache-Control": "no-store"})


@router.post("/refresh")
async def public_refresh(request: Request, background: BackgroundTasks) -> JSONResponse:
    """Poll every player now, from the front page's button. Open to anyone.

    A manual poll credits its scores to *today* (`streak.poll_day`) where the
    nightly one credits yesterday: nobody presses Refresh at 4am. The catalog
    walk stays throttled to score changes — the nightly poll forces it.

    The cooldown counts from the last poll of either kind, so it protects
    playactivate.com from the button however the last one started. Logged-in
    callers' CSRF tokens are checked by CsrfMiddleware; an anonymous POST from
    another site can at worst spend the cooldown, which anyone could anyway.
    """
    global _refresh_requested_at
    cfg = request.app.state.config
    conn = request.app.state.db
    state = _refresh_state(request)
    if state["running"] or state["cooldown_remaining"] > 0:
        wait = max(state["cooldown_remaining"], 1)
        return JSONResponse(
            {**state, "started": False},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )

    _refresh_requested_at = datetime.now(timezone.utc)

    async def run():
        try:
            await poller.poll_all(conn, cfg.poll, badge_cfg=cfg.badges, manual=True)
        except Exception:
            log.exception("manual poll failed")

    background.add_task(run)
    return JSONResponse(
        {**_refresh_state(request), "running": True, "started": True}, status_code=202
    )


@router.get("/api/chart-data")
async def chart_data(request: Request) -> JSONResponse:
    return JSONResponse(chart_payload(request.app.state.db))


def chart_payload(conn) -> dict[str, Any]:
    """/api/chart-data's payload: each visible player's score history, one
    point per play day on which either plotted metric moved."""
    rows = conn.execute(
        """
        SELECT p.handle           AS handle,
               p.display_name     AS display_name,
               s.player_id        AS player_id,
               s.location_id      AS location_id,
               s.polled_at        AS polled_at,
               s.activity_date    AS activity_date,
               s.total_score      AS total_score
        FROM score_snapshots s
        JOIN players p ON p.id = s.player_id
        WHERE p.hidden = 0
        ORDER BY p.handle, s.location_id, s.polled_at
        """
    ).fetchall()

    # location_id -> slug, looked up from current tracked locations. Snapshots
    # for a (player, location) pair whose row has since been removed will fall
    # back to "loc-<id>" in the breakdown.
    loc_slug = {
        (r["player_id"], r["location_id"]): r["slug"]
        for r in conn.execute(
            "SELECT player_id, location_id, slug FROM player_locations"
        ).fetchall()
    }

    # Group by handle. For each (handle, day), record the latest total_score per location.
    per_handle_per_day_per_loc: dict[str, dict[str, dict[int, int]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    display_name_for: dict[str, str | None] = {}
    handle_to_player_id: dict[str, int] = {}

    for r in rows:
        handle = r["handle"]
        display_name_for[handle] = r["display_name"]
        handle_to_player_id[handle] = r["player_id"]
        # The day of *play*, not the day of the poll — the site's scores lag by
        # ~1 day, so an x-axis of raw poll dates puts every point a day late
        # (and a day away from the visit dates the dashboard counts). A manual
        # refresh records its own same-day date, which snapshot_day prefers.
        day = streak_mod.snapshot_day(r["polled_at"], r["activity_date"]).isoformat()
        per_handle_per_day_per_loc[handle][day][r["location_id"]] = r["total_score"]

    payload: list[dict[str, Any]] = []
    for handle, days in per_handle_per_day_per_loc.items():
        pid = handle_to_player_id[handle]
        # Forward-fill per-location scores so each day's breakdown reflects all
        # locations the player has ever scored at, not just ones polled that day.
        # Every point carries both metrics the front-end can plot — the best
        # single location and the sum of all of them — because the chart toggles
        # between them without re-fetching. A day is emitted when *either* moved
        # (or it's the first observation); dropping the days where neither did
        # keeps the chart from growing a dot per poll on uneventful days. Which
        # of the two actually moved is left to the front-end to work out, since
        # it can compare consecutive points itself.
        carry: dict[int, int] = {}
        points: list[dict[str, Any]] = []
        last_top: int | None = None
        last_total: int | None = None
        for day in sorted(days):
            carry.update(days[day])
            top = max(carry.values())
            total = sum(carry.values())
            if last_top is not None and top == last_top and total == last_total:
                continue
            breakdown = {
                loc_slug.get((pid, loc_id), f"loc-{loc_id}"): score
                for loc_id, score in sorted(carry.items())
            }
            points.append(
                {
                    "date": day,
                    "top_score": top,
                    "total_score": total,
                    "locations": breakdown,
                }
            )
            last_top = top
            last_total = total
        display = display_name_for.get(handle) or handle
        legend_label = display if display == handle else f"{display} ({handle})"
        payload.append(
            {
                "handle": handle,
                "display_name": display,
                "legend_label": legend_label,
                "points": points,
            }
        )

    return {"players": payload}


@router.get("/games", response_class=HTMLResponse)
async def games(request: Request):
    cfg = request.app.state.config
    conn = request.app.state.db
    templates = request.app.state.templates

    session = read_session(cfg, request.cookies.get(cfg.session.cookie_name))
    locations = _tracked_locations(conn)

    return templates.TemplateResponse(
        "games.html",
        {
            "request": request,
            "locations": locations,
            "logged_in": session is not None,
            "csrf_token": csrf_token_for(session),
        },
    )


@router.get("/badges", response_class=HTMLResponse)
async def badges(request: Request):
    cfg = request.app.state.config
    conn = request.app.state.db
    templates = request.app.state.templates

    session = read_session(cfg, request.cookies.get(cfg.session.cookie_name))
    has_badges = conn.execute("SELECT 1 FROM badges LIMIT 1").fetchone() is not None

    return templates.TemplateResponse(
        "badges.html",
        {
            "request": request,
            "has_badges": has_badges,
            "logged_in": session is not None,
            "csrf_token": csrf_token_for(session),
        },
    )


@router.get("/favorites", response_class=HTMLResponse)
async def favorites(request: Request):
    """The starred badges, as a list short enough to read on a phone at the
    venue. Server-rendered and script-free: it is a page to glance at between
    games, so it should be whole the moment it loads."""
    cfg = request.app.state.config
    conn = request.app.state.db
    templates = request.app.state.templates
    session = read_session(cfg, request.cookies.get(cfg.session.cookie_name))

    payload, _ = _badge_payload(conn)
    return templates.TemplateResponse(
        "favorites.html",
        {
            "request": request,
            "groups": _favorite_groups(payload),
            "logged_in": session is not None,
            "csrf_token": csrf_token_for(session),
        },
    )


@router.post("/badges/{badge_id}/favorite")
async def set_favorite(
    badge_id: int,
    request: Request,
    on: str = Form("1"),
    csrf_token: str = Form(""),
):
    """Star or unstar a badge. The list is shared, so only the admin changes it.

    The token is checked here as well as in CsrfMiddleware, which only reads
    urlencoded bodies: this route is called by fetch, and a body of any other
    type would otherwise arrive unchecked.
    """
    cfg = request.app.state.config
    conn = request.app.state.db
    session = read_session(cfg, request.cookies.get(cfg.session.cookie_name))
    wants_json = "application/json" in request.headers.get("accept", "")
    if session is None:
        if wants_json:
            return JSONResponse({"error": "log in to change favorites"}, status_code=401)
        return RedirectResponse("/login", status_code=303)
    if not csrf_ok(session, csrf_token):
        return JSONResponse({"error": "CSRF token missing or invalid"}, status_code=403)

    favorite = on not in ("0", "false", "")
    with transaction(conn):
        if favorite:
            if conn.execute("SELECT 1 FROM badges WHERE badge_id = ?", (badge_id,)).fetchone() is None:
                return JSONResponse({"error": "unknown badge"}, status_code=404)
            conn.execute(
                "INSERT OR IGNORE INTO badge_favorites (badge_id, added_at) VALUES (?, ?)",
                (badge_id, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        else:
            conn.execute("DELETE FROM badge_favorites WHERE badge_id = ?", (badge_id,))
    if wants_json:
        return JSONResponse({"badge_id": badge_id, "favorite": favorite})
    return RedirectResponse("/favorites", status_code=303)


@router.get("/busy", response_class=HTMLResponse)
async def busy_page(request: Request):
    cfg = request.app.state.config
    templates = request.app.state.templates
    session = read_session(cfg, request.cookies.get(cfg.session.cookie_name))

    return templates.TemplateResponse(
        "busy.html",
        {
            "request": request,
            "venues": [{"slug": v.slug, "name": v.name} for v in cfg.bookings.venues],
            "enabled": cfg.bookings.enabled,
            "logged_in": session is not None,
            "csrf_token": csrf_token_for(session),
            "refresh": _busy_refresh_state(request),
        },
    )


#: When /busy's button last started a poll; see `_refresh_requested_at`.
_busy_requested_at: datetime | None = None


def _busy_refresh_state(request: Request, now: datetime | None = None) -> dict[str, Any]:
    """The booking poll's counterpart of `_refresh_state`.

    The label is the last *successful* read, not the last press, so a poll
    that got nothing doesn't claim the numbers are newer than they are. The
    cooldown counts from whichever is later.
    """
    cfg = request.app.state.config.bookings
    now = now or datetime.now(timezone.utc)
    read = busy_mod.last_read(request.app.state.db)
    last = max((t for t in (read, _busy_requested_at) if t), default=None)
    remaining = 0
    if last is not None:
        remaining = max(0, int(cfg.manual_cooldown_seconds - (now - last).total_seconds()))
    return {
        "running": busy_mod.poll_running(),
        "cooldown_remaining": remaining,
        "last_label": _when_label(read, now, ZoneInfo(cfg.timezone)) if read else None,
    }


@router.get("/api/busy-refresh-status")
async def busy_refresh_status(request: Request) -> JSONResponse:
    return JSONResponse(_busy_refresh_state(request), headers={"Cache-Control": "no-store"})


@router.post("/busy/refresh")
async def busy_refresh(request: Request, background: BackgroundTasks) -> JSONResponse:
    """Read every venue's bookings now, from /busy's button. Open to anyone,
    on the same terms as `public_refresh` but with a cooldown of its own: the
    two polls read different hosts. Refused while bookings.enabled is off,
    since nothing may reach the booking host until that says so."""
    global _busy_requested_at
    cfg = request.app.state.config.bookings
    conn = request.app.state.db
    if not cfg.enabled:
        return JSONResponse({"error": "booking polling is off"}, status_code=404)
    state = _busy_refresh_state(request)
    if state["running"] or state["cooldown_remaining"] > 0:
        return JSONResponse(
            {**state, "started": False},
            status_code=429,
            headers={"Retry-After": str(max(state["cooldown_remaining"], 1))},
        )

    _busy_requested_at = datetime.now(timezone.utc)

    async def run():
        try:
            await busy_mod.poll_bookings(conn, cfg)
        except Exception:
            log.exception("manual booking poll failed")

    background.add_task(run)
    return JSONResponse(
        {**_busy_refresh_state(request), "running": True, "started": True}, status_code=202
    )


@router.get("/api/busy-forecast")
async def busy_forecast(request: Request, venue: str) -> JSONResponse:
    """Every upcoming day's expected floor load at one venue, in 15-minute steps.

    One fetch per venue: the page averages whichever steps fall inside the
    visitor's chosen time and session length itself.
    """
    cfg = request.app.state.config
    if venue not in {v.slug for v in cfg.bookings.venues}:
        return JSONResponse({"error": "unknown venue"}, status_code=404)
    payload = busy_mod.forecast(
        request.app.state.db,
        venue,
        now=datetime.now(timezone.utc),
        tz=ZoneInfo(cfg.bookings.timezone),
        days=7,
    )
    return JSONResponse(payload)


@router.get("/api/badge-data")
async def badge_data(request: Request) -> JSONResponse:
    """Every tracked player's badge state, in one payload.

    Badges are player-level — they transfer between locations — so the page
    never refetches, even to change location: what a location changes
    is whether a badge can be done there and a few location-specific facts, and
    both are sent for every tracked location up front. ~120 badges times a
    handful of players is small enough to send whole and re-filter client-side.
    """
    payload, _ = _badge_payload(request.app.state.db)
    return JSONResponse(payload)


@router.get("/badges/export.md")
async def badge_export(
    request: Request, players: str = "", location: str = ""
) -> PlainTextResponse:
    """What the ticked players still lack, as Markdown to paste into Claude.

    `players` is comma-separated ids, everyone when absent; `location` is the
    page's Location filter value — an id, `tracked`, or empty for anywhere. The
    page's other filters don't apply; `badge_export` says why.
    """
    conn = request.app.state.db
    payload, locations = _badge_payload(conn)

    wanted = {int(x) for x in players.split(",") if x.strip().isdigit()}
    selected = [p for p in payload["players"] if not wanted or p["id"] in wanted]
    if not selected:
        return PlainTextResponse("No such players.\n", status_code=404)

    choice: int | str | None = None
    if location == badge_export_mod.TRACKED:
        choice = badge_export_mod.TRACKED
    elif location.isdigit():
        choice = int(location)

    text = badge_export_mod.build(
        players=selected,
        badges=payload["badges"],
        states=payload["states"],
        locations=locations,
        choice=choice,
        today=date.today(),
    )
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")


def _badge_payload(conn) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """/api/badge-data's payload, and the per-location catalogs it was built
    from — the export needs those whole, gamemodes and beaten levels included,
    where the page only needs each location's room names."""
    catalog = _describe_badges(
        [
            dict(r)
            for r in conn.execute(
                "SELECT badge_id, name, description, stars FROM badges"
                " ORDER BY name, badge_id"
            ).fetchall()
        ]
    )
    if not catalog:
        return {"players": [], "badges": [], "states": {}, "locations": []}, []

    offers = _location_offers(conn)
    locations = _badge_locations(conn, offers)
    starred = {r["badge_id"] for r in conn.execute("SELECT badge_id FROM badge_favorites")}
    for badge in catalog:
        badge["favorite"] = badge["badge_id"] in starred
        # Keyed by location id as a string, the way JSON will key it anyway.
        badge["where"] = {
            str(loc["location_id"]): w
            for loc in locations
            if (w := badge_locations.availability(badge, loc["games"], loc["offer"]))
            is not None
        }
        badge["here"] = {
            str(loc["location_id"]): f
            for loc in locations
            if (f := badge_locations.facts(badge, loc["games"], loc["beaten"]))
        }

    reported = _reported_badges(conn)
    names = {loc["location_id"]: loc["name"] for loc in _tracked_locations(conn)}
    states: dict[str, dict[str, Any]] = {}
    players: list[dict[str, Any]] = []

    for p in conn.execute(
        "SELECT id, handle, display_name FROM players WHERE hidden = 0 ORDER BY handle"
    ).fetchall():
        rows = conn.execute(
            """
            SELECT badge_id, earned, progress, total_progress, earned_on, updated_at
            FROM player_badges WHERE player_id = ?
            """,
            (p["id"],),
        ).fetchall()
        if not rows:
            continue

        states[str(p["id"])] = {
            str(r["badge_id"]): {
                "earned": bool(r["earned"]),
                "progress": r["progress"] or 0,
                "total_progress": r["total_progress"] or 0,
                "earned_on": r["earned_on"],
            }
            for r in rows
        }
        earned = sum(1 for r in rows if r["earned"])
        said = reported.get(p["id"], {})
        offer = offers.get(said.get("location_id"))
        players.append(
            {
                "id": p["id"],
                "handle": p["handle"],
                "display_name": p["display_name"] or p["handle"],
                "earned": earned,
                "possible": len(rows),
                # What the score page's own trophyProgress worked out to, kept
                # separate rather than reconciled: they come from different
                # endpoints and a disagreement is worth seeing, not smoothing.
                "reported_earned": said.get("earned"),
                "reported_possible": said.get("possible"),
                # trophyProgress counts one location's offer, so the like-for-
                # like figure is what we hold among *those* badges. Without
                # that location's list the page falls back to the whole count,
                # which disagrees honestly whenever a badge was earned at a
                # room no tracked location has.
                "reported_location": names.get(said.get("location_id")),
                "earned_in_scope": (
                    sum(1 for r in rows if r["earned"] and r["badge_id"] in offer)
                    if offer
                    else None
                ),
                "updated_at": max(r["updated_at"] for r in rows),
                **_trophy_for(earned, len(rows)),
            }
        )

    return {
        "players": players,
        "badges": catalog,
        "states": states,
        "locations": [
            {
                "location_id": loc["location_id"],
                "slug": loc["slug"],
                "name": loc["name"],
                "rooms": sorted({g["room"] for g in loc["games"]}),
            }
            for loc in locations
        ],
    }, locations


@router.get("/api/brief")
async def player_brief(request: Request, players: str = "", days: int = 30) -> JSONResponse:
    """A rude summary of chosen players for a Discord bot to post.

    `players` is comma-separated; each name matches a player's display name,
    any one of their handles, or their id, ignoring case. Everyone visible when
    absent. Hidden players can't be named, the same as everywhere else public.
    Answers `{"text": <Discord Markdown>, "players": [facts...]}` — the facts
    for a bot that would rather write its own, the text for one that wouldn't.
    """
    try:
        payload = brief_payload(request.app.state.db, request.app.state.config, players, days)
    except NotFound as e:
        return JSONResponse(e.payload, status_code=404)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def brief_payload(conn, cfg, players: str = "", days: int = 30) -> dict[str, Any]:
    """/api/brief's payload. Raises NotFound for a name it can't place."""
    chosen = _resolve_players(conn, players)
    days = max(1, min(days, 365))
    # The venues' date, not the server's: by evening UTC is already tomorrow,
    # and every "days ago" would be one too many.
    today = datetime.now(ZoneInfo(cfg.poll.timezone)).date()
    briefs = brief_mod.gather(
        conn, chosen, records=_build_records(conn), today=today, window_days=days
    )
    return {
        "as_of": today.isoformat(),
        "window_days": days,
        "text": brief_mod.render(briefs, window_days=days, today=today),
        "players": [b.to_json() for b in briefs],
    }


@router.get("/api/rankings")
async def gamemode_rankings(
    request: Request,
    room: str = rankings_mod.DEFAULT_ROOM,
    game: str = rankings_mod.DEFAULT_GAME,
    players: str = "",
    location: str = "",
) -> JSONResponse:
    """How tracked players rank in one gamemode at each tracked location —
    Hoops' Trivia unless `room`/`game` say otherwise — for the Discord bot.

    `game` matches the catalog's name or a prefix only one gamemode in the room
    has, so "trivia" finds the site's "Trivial". `players` works as in
    `/api/brief`; `location` narrows to one location by slug or id. Answers
    `{"text": <Discord Markdown>, "locations": [...]}`.
    """
    try:
        payload = rankings_payload(
            request.app.state.db, request.app.state.config,
            room=room, game=game, players=players, location=location,
        )
    except NotFound as e:
        return JSONResponse(e.payload, status_code=404)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def rankings_payload(
    conn,
    cfg,
    *,
    room: str = rankings_mod.DEFAULT_ROOM,
    game: str = rankings_mod.DEFAULT_GAME,
    players: str = "",
    location: str = "",
) -> dict[str, Any]:
    """/api/rankings' payload. Raises NotFound for an unknown player or
    location, or a gamemode no tracked location has."""
    chosen = _resolve_players(conn, players)
    wanted = {r["id"] for r in chosen}

    locations = _tracked_locations(conn)
    if location:
        locations = [find_location(locations, location)]

    out: list[rankings_mod.LocationRanking] = []
    game_name: str | None = None
    room_name = room
    for loc in locations:
        lid = loc["location_id"]
        catalog = [
            {"room": r["name"], "name": g["name"], "game_id": g["game_id"], "levels": g["levels"]}
            for r in catalog_mod.rooms_for_location(conn, lid)
            for g in r["games"]
        ]
        found = rankings_mod.find_game(catalog, room, game)
        if found is None:
            out.append(rankings_mod.LocationRanking(lid, loc["name"], None, None, 0, [], []))
            continue
        game_name, room_name = game_name or found["name"], found["room"]
        snaps = [
            {
                "id": r["player_id"],
                "name": r["display_name"] or r["handle"],
                "beaten": _beaten_levels(r["raw_scores_json"]),
            }
            for r in _latest_snapshots(conn, lid)
            if r["player_id"] in wanted
        ]
        standings, never = rankings_mod.rank(
            found["game_id"],
            found["levels"],
            snaps,
            catalog_mod.top_scores_for_location(conn, lid).get(found["game_id"], {}),
        )
        out.append(
            rankings_mod.LocationRanking(
                lid, loc["name"], found["game_id"], found["name"],
                len(found["levels"]), standings, never,
            )
        )

    if game_name is None:
        raise NotFound(
            {"error": "no such gamemode at any tracked location", "room": room, "game": game}
        )
    today = datetime.now(ZoneInfo(cfg.poll.timezone)).date()
    return {
        "as_of": today.isoformat(),
        "room": room_name,
        "game": game_name,
        "text": rankings_mod.render(room_name, game_name, out, today=today),
        "locations": [r.to_json() for r in out],
    }


def find_location(locations: list[dict[str, Any]], location: str | int) -> dict[str, Any]:
    """The tracked location `location` names by id, slug or name, ignoring
    case. Raises NotFound."""
    key = str(location).strip().casefold()
    for loc in locations:
        if key in (str(loc["location_id"]), loc["slug"].casefold(), loc["name"].casefold()):
            return loc
    raise NotFound({"error": "unknown location", "location": str(location)})


class NotFound(Exception):
    """A lookup named something that isn't there. `payload` is the 404 body:
    the routes send it as JSON and the MCP tools report it as a tool error."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(payload.get("error", "not found"))
        self.payload = payload


def _resolve_players(conn, players: str) -> list[Any]:
    """The visible players a comma-separated `players` names, or all of them.

    Each name matches a display name, any one handle, or the id, ignoring case;
    naming one twice lists them once. A 404 naming the ones it can't place, so
    the bot can say who it didn't recognise. Hidden players can't be named.
    """
    rows = conn.execute(
        """
        SELECT id, handle, display_name, initial_streak, initial_streak_set_at
        FROM players WHERE hidden = 0 ORDER BY id
        """
    ).fetchall()

    index: dict[str, Any] = {}
    for r in rows:
        keys = [str(r["id"]), *(h.strip() for h in r["handle"].split(","))]
        if r["display_name"]:
            keys.append(r["display_name"])
        for k in keys:
            index.setdefault(k.strip().casefold(), r)

    wanted = [t.strip() for t in players.split(",") if t.strip()]
    unknown = [t for t in wanted if t.casefold() not in index]
    if unknown:
        raise NotFound({"error": "unknown players", "unknown": unknown})
    chosen = list({index[t.casefold()]["id"]: index[t.casefold()] for t in wanted}.values())
    chosen = chosen or rows
    if not chosen:
        raise NotFound({"error": "no players tracked"})
    return chosen


@router.get("/api/game-data")
async def game_data(request: Request, location_id: int | None = None) -> JSONResponse:
    """Everything the /games page needs for one location, in one payload.

    Sent whole rather than filtered server-side: a location is ~500 levels and
    each player's beaten set is sparse, so the page can re-filter, expand rows
    and re-rank Point Farmer without another round trip. Only changing the
    location refetches.
    """
    return JSONResponse(game_payload(request.app.state.db, location_id))


def game_payload(conn, location_id: int | None = None) -> dict[str, Any]:
    """/api/game-data's payload for one location, the first tracked one when
    `location_id` is None."""
    locations = _tracked_locations(conn)
    if location_id is None:
        location_id = locations[0]["location_id"] if locations else None
    if location_id is None:
        return {
            "locations": [],
            "location_id": None,
            "catalog": None,
            "players": [],
            "rooms": [],
            "top_scores": {},
            "scores": {},
        }

    rooms = _described(catalog_mod.rooms_for_location(conn, location_id))
    top_scores = catalog_mod.top_scores_for_location(conn, location_id)
    status = catalog_mod.status_for_location(conn, location_id)

    snapshot_rows = _latest_snapshots(conn, location_id)

    players: list[dict[str, Any]] = []
    scores: dict[str, dict[str, dict[str, int]]] = {}
    for r in snapshot_rows:
        beaten: dict[str, dict[str, int]] = {}
        for (game_id, level_id), high in _beaten_levels(r["raw_scores_json"]).items():
            beaten.setdefault(str(game_id), {})[str(level_id)] = high
        pid = str(r["player_id"])
        scores[pid] = beaten
        players.append(
            {
                "id": r["player_id"],
                "handle": r["handle"],
                "display_name": r["display_name"] or r["handle"],
                "polled_at": r["polled_at"],
                "levels_beat": sum(len(v) for v in beaten.values()),
            }
        )

    return {
        "locations": locations,
        "location_id": location_id,
        "catalog": status,
        "players": players,
        "rooms": rooms,
        "top_scores": {
            str(game_id): {str(lvl): sc for lvl, sc in levels.items()}
            for game_id, levels in top_scores.items()
        },
        "scores": scores,
    }


# ---------- helpers ----------

# Badge counts that earn a trophy, from the community master document and
# corroborated by the site's own trophyProgress thresholds. Platinum is not a
# count but *all* of them — "100% of badges, not 100 badges" — and how many that
# is varies by location, since a badge needing a room the location lacks is
# never offered. So platinum's threshold is passed in rather than fixed here.
TROPHY_TIERS = (("bronze", 25), ("silver", 50), ("gold", 75))


def _trophy_for(earned: int, possible: int | None) -> dict[str, Any]:
    """Which trophy this many badges earns, and what the next one costs.

    A threshold above the number of badges on offer is unreachable and is
    dropped rather than dangled: a location with 40 badges can never produce
    the 50 silver wants, so "24 to silver" would be an errand with no end.
    """
    tiers = sorted(
        [
            *(t for t in TROPHY_TIERS if possible is None or t[1] <= possible),
            *([("platinum", possible)] if possible else []),
        ],
        key=lambda t: t[1],
    )
    tier = None
    for name, need in tiers:
        if earned >= need:
            tier = name
    nxt = next(((n, need) for n, need in tiers if earned < need), None)
    return {
        "tier": tier,
        "next_tier": nxt[0] if nxt else None,
        "to_next": nxt[1] - earned if nxt else None,
    }


# The rooms a favorite is filed under when it names none: it can be done in
# whatever is being played, so it leads the list.
ANY_ROOM = "Any room"


def _favorite_groups(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The starred badges of a /api/badge-data payload, grouped by room.

    By room because the list is read at the venue, where the question is "what
    can we do while we are in here". A badge that wants several rooms (The
    Marathon) or offers a choice of them is filed under all of them joined the
    way /badges joins them, rather than repeated under each. Each badge carries
    who still lacks it, which is the other thing the list is read for. Where a
    badge can be done is left to /badges: a star is put on a badge the group
    means to go and get, so the list doesn't argue with it.
    """
    players = payload["players"]
    states = payload["states"]

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for b in payload["badges"]:
        if not b.get("favorite"):
            continue
        bid = str(b["badge_id"])
        tracked = [p for p in players if bid in states.get(str(p["id"]), {})]
        needs = [p["display_name"] for p in tracked if not states[str(p["id"])][bid]["earned"]]
        progress = [
            f'{p["display_name"]} {st["progress"]}/{st["total_progress"]}'
            for p in tracked
            if not (st := states[str(p["id"])][bid])["earned"]
            and st["total_progress"] > 0 and st["progress"] > 0
        ]
        rooms = b.get("rooms") or ()
        room = (" + " if b.get("rooms_mode") == "all" else " / ").join(rooms) or ANY_ROOM
        groups[room].append(
            {
                **b,
                "needs": needs,
                # Only worth a line when it singles somebody out: "everyone"
                # is the default reading of a badge on a shared wish list.
                "some_need": bool(needs) and len(needs) < len(tracked),
                "nobody_needs": bool(tracked) and not needs,
                "progress": progress,
            }
        )
    order = sorted(groups, key=lambda r: (r != ANY_ROOM, r.lower()))
    return [{"room": room, "badges": groups[room]} for room in order]


def _describe_badges(badges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Hang the community documents' detail on each badge.

    Attached here rather than stored with the badge, for the same reason
    `_described` does it for gamemodes: it is static reference data keyed by
    name, not something Activate told us, so it has no business in a table that
    mirrors upstream. Looked up by name *and* description because the name alone
    is ambiguous — "Untouchable 5.0" is two badges in two different rooms. The
    players' Discord tips go on top (`badge_tips`).
    """
    for badge in badges:
        detail = badge_tips.overlay(
            badge["name"], badge_reference.lookup(badge["name"], badge["description"])
        )
        badge.update({k: v for k, v in detail.items() if k != "name"})
    return badges


def _location_offers(conn) -> dict[int, set[int]]:
    """{location_id: badge ids} — each location's offer, as the site lists it."""
    out: dict[int, set[int]] = defaultdict(set)
    for r in conn.execute("SELECT location_id, badge_id FROM location_badges").fetchall():
        out[r["location_id"]].add(r["badge_id"])
    return dict(out)


def _badge_locations(conn, offers: dict[int, set[int]]) -> list[dict[str, Any]]:
    """Each tracked location's catalog, its badge offer, and who has beaten
    what there — the inputs `badge_locations` needs to say where a badge can be
    done.

    The two locations probed genuinely differ — Pipes at Langley, Portals at
    Coquitlam — which is what makes it worth saying. A location with neither a
    catalog nor the site's badge list is left out entirely: with nothing to go
    on, every answer would be a guess, and an empty game list would read as
    "nothing can be done here", which the page would turn into a wall of "no".
    """
    games: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT location_id, room_name, game_id, game_name, levels_json
        FROM location_games
        ORDER BY location_id, room_order, game_order
        """
    ).fetchall():
        try:
            levels = [int(x) for x in json.loads(r["levels_json"])]
        except (json.JSONDecodeError, TypeError, ValueError):
            levels = []
        games[r["location_id"]].append(
            {
                "room": r["room_name"],
                "game_id": r["game_id"],
                "name": r["game_name"],
                "levels": levels,
            }
        )

    out = []
    for loc in _tracked_locations(conn):
        lid = loc["location_id"]
        if not games.get(lid) and lid not in offers:
            continue
        out.append(
            {
                **loc,
                "games": games.get(lid, []),
                "offer": offers.get(lid),
                "beaten": {
                    r["player_id"]: set(_beaten_levels(r["raw_scores_json"]))
                    for r in _latest_snapshots(conn, loc["location_id"])
                },
            }
        )
    return out


def _reported_badges(conn) -> dict[int, dict[str, int | None]]:
    """The badge tally each player's newest snapshot read off the score page.

    Independent of the enumerated list: this is `trophyProgress` reduced to a
    count at poll time. Used only to corroborate — where the two disagree the
    page says so rather than picking one. The tally covers the offer of the
    location it was read at, so that location rides along: `badge_data`
    narrows our own count to the same badges before anything is compared.
    """
    out: dict[int, dict[str, int | None]] = {}
    for r in conn.execute(
        """
        SELECT player_id, location_id, badges_earned, badges_possible
        FROM score_snapshots
        WHERE badges_earned IS NOT NULL
        ORDER BY player_id, polled_at, id
        """
    ).fetchall():
        # Ascending, so the last row per player wins — the newest observation.
        out[r["player_id"]] = {
            "location_id": r["location_id"],
            "earned": r["badges_earned"],
            "possible": r["badges_possible"],
        }
    return out


def _badge_counts(conn) -> dict[int, dict[str, int]]:
    """Per-player (earned, possible) for the dashboard's Badges column."""
    return {
        r["player_id"]: {"earned": r["earned"], "possible": r["possible"]}
        for r in conn.execute(
            """
            SELECT player_id,
                   SUM(earned) AS earned,
                   COUNT(*)    AS possible
            FROM player_badges
            GROUP BY player_id
            """
        ).fetchall()
    }


def _described(rooms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Hang the master document's rules and player count on each gamemode.

    Attached here rather than stored with the catalog because it is static
    reference data keyed by name, not something the site tells us. A gamemode
    the document doesn't cover gets nulls, and renders with neither a tooltip
    nor an optimal-players figure.
    """
    for room in rooms:
        for game in room["games"]:
            game.update(master_document.lookup(room["name"], game["name"]))
    return rooms


def _latest_snapshots(conn, location_id: int) -> list[Any]:
    """Newest snapshot per visible player at one location.

    Current per-level scores only — Activate banks the best-ever run, so older
    snapshots carry nothing the level views need.
    """
    return conn.execute(
        """
        SELECT s.player_id       AS player_id,
               s.polled_at       AS polled_at,
               s.raw_scores_json AS raw_scores_json,
               p.handle          AS handle,
               p.display_name    AS display_name
        FROM score_snapshots s
        JOIN players p ON p.id = s.player_id
        WHERE s.location_id = ?
          AND p.hidden = 0
          AND s.id = (
              SELECT s2.id FROM score_snapshots s2
              WHERE s2.player_id = s.player_id AND s2.location_id = s.location_id
              ORDER BY s2.polled_at DESC, s2.id DESC
              LIMIT 1
          )
        ORDER BY p.handle
        """,
        (location_id,),
    ).fetchall()


def _beaten_levels(raw_scores_json: str | None) -> dict[tuple[int, int], int]:
    """{(game_id, level_id): high_score} from a snapshot's raw_scores_json.

    A zero high score is "no score", the same rule levels_beat applies.
    """
    try:
        raw = json.loads(raw_scores_json) or []
    except (json.JSONDecodeError, TypeError):
        raw = []

    out: dict[tuple[int, int], int] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        high = int(entry.get("highScore") or 0)
        if high <= 0:
            continue
        try:
            key = (int(entry["gameId"]), int(entry["levelId"]))
        except (KeyError, TypeError, ValueError):
            continue
        out[key] = high
    return out


def _build_records(conn) -> list[dict[str, Any]]:
    """Per player, the levels where their best *is* a location's top score.

    Held means score >= top. Equality is the ordinary case — a location's top
    score is only ever somebody's own number, so matching it means holding it,
    shared with whoever else tied. Greater-than is the catalog throttle: room
    pages are only re-walked when a tracked player's score at that location
    moved, so a player who has just beaten the board reads high until then.

    Walks every tracked location, since the dashboard isn't location-scoped.
    Locations with no catalog yet contribute nothing — with no top scores there
    is nothing to hold.
    """
    by_player: dict[int, dict[str, Any]] = {}

    for loc in _tracked_locations(conn):
        top_scores = catalog_mod.top_scores_for_location(conn, loc["location_id"])
        if not top_scores:
            continue
        games = {
            g["game_id"]: (room["name"], g["name"], len(g["levels"]))
            for room in catalog_mod.rooms_for_location(conn, loc["location_id"])
            for g in room["games"]
        }

        for r in _latest_snapshots(conn, loc["location_id"]):
            held: dict[int, list[int]] = defaultdict(list)
            scores: dict[tuple[int, int], int] = {}
            for (game_id, level_id), high in _beaten_levels(r["raw_scores_json"]).items():
                top = top_scores.get(game_id, {}).get(level_id)
                if not top or high < top or game_id not in games:
                    continue
                held[game_id].append(level_id)
                scores[(game_id, level_id)] = high
            if not held:
                continue
            set_on = _record_dates(conn, r["player_id"], loc["location_id"], scores)

            player = by_player.setdefault(
                r["player_id"],
                {
                    "id": r["player_id"],
                    "handle": r["handle"],
                    "display_name": r["display_name"] or r["handle"],
                    "total": 0,
                    "rows": [],
                },
            )
            for game_id, levels in held.items():
                room_name, game_name, level_count = games[game_id]
                player["total"] += len(levels)
                player["rows"].append(
                    {
                        "location": loc["name"],
                        "room": room_name,
                        "game": game_name,
                        "held": len(levels),
                        "level_count": level_count,
                        # Level ids are 0-based in the data; the site numbers from 1.
                        # `date` is when the current score was first observed,
                        # None when it predates tracking (see _record_dates).
                        "levels": [
                            {"n": lvl + 1, "date": set_on.get((game_id, lvl))}
                            for lvl in sorted(levels)
                        ],
                    }
                )

    out = sorted(by_player.values(), key=lambda p: p["handle"])
    for player in out:
        # Grouped by location, biggest holdings first within each.
        player["rows"].sort(key=lambda r: (r["location"], -r["held"], r["room"], r["game"]))
    return out


def _records_by_location(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`_build_records`' output turned inside out, for the dashboard's card:
    locations by name, each with the players holding something there and their
    totals *at that location*. Player and row order carry over."""
    by_location: dict[str, dict[str, Any]] = {}
    for player in records:
        for row in player["rows"]:
            loc = by_location.setdefault(
                row["location"], {"location": row["location"], "total": 0, "players": {}}
            )
            here = loc["players"].setdefault(
                player["id"],
                {"display_name": player["display_name"], "total": 0, "rows": []},
            )
            here["rows"].append(row)
            here["total"] += row["held"]
            loc["total"] += row["held"]
    return [
        {**loc, "players": list(loc["players"].values())}
        for _, loc in sorted(by_location.items())
    ]


def _record_dates(
    conn, player_id: int, location_id: int, scores: dict[tuple[int, int], int]
) -> dict[tuple[int, int], str]:
    """When each held score was first observed, as an activity day.

    Activate banks only the best-ever run, so a level's stored high is
    monotonic: the day the record was set is the first snapshot in which it
    reached its current value. Dated with `streak.snapshot_day`, the day the
    visit rows got — yesterday for the nightly poll, today for a manual one.

    A level already at its current value in the player's *earliest* snapshot
    has no observed transition: it was set at some unknown point before
    tracking, so it is left out rather than backdated to the first poll, the
    same rule `earned_on` follows for badges. Walking stops as soon as every
    level is accounted for, which for an unchanged board is the first row.
    """
    if not scores:
        return {}

    pending = dict(scores)
    out: dict[tuple[int, int], str] = {}
    cur = conn.execute(
        """
        SELECT polled_at, activity_date, raw_scores_json
        FROM score_snapshots
        WHERE player_id = ? AND location_id = ?
        ORDER BY polled_at, id
        """,
        (player_id, location_id),
    )
    for i, row in enumerate(cur):
        if not pending:
            break
        beaten = _beaten_levels(row["raw_scores_json"])
        for key in [k for k, target in pending.items() if beaten.get(k, 0) >= target]:
            del pending[key]
            if i:  # the first snapshot is "already held", not a transition
                out[key] = streak_mod.snapshot_day(
                    row["polled_at"], row["activity_date"]
                ).isoformat()
    return out


def _tracked_locations(conn) -> list[dict[str, Any]]:
    """Distinct locations any visible player is tracked at, label included."""
    rows = conn.execute(
        """
        SELECT DISTINCT pl.location_id AS location_id, pl.slug AS slug
        FROM player_locations pl
        JOIN players p ON p.id = pl.player_id
        WHERE p.hidden = 0
        ORDER BY pl.slug
        """
    ).fetchall()
    return [
        {
            "location_id": r["location_id"],
            "slug": r["slug"],
            "name": _location_label(r["slug"]),
        }
        for r in rows
    ]


def _location_label(slug: str) -> str:
    """Human-readable location name from its slug (e.g. 'langley' -> 'Langley')."""
    return slug.replace("-", " ").replace("_", " ").title()


def _build_player_summaries(conn, *, today: date) -> list[dict[str, Any]]:
    players = conn.execute(
        """
        SELECT id, handle, display_name, initial_streak, initial_streak_set_at
        FROM players WHERE hidden = 0 ORDER BY handle
        """
    ).fetchall()

    # Player-level, not per-location: badges transfer between locations, so the
    # figure sits on the headline row only and the location rows leave it blank.
    badge_counts = _badge_counts(conn)

    out: list[dict[str, Any]] = []
    for p in players:
        visit_rows = conn.execute(
            "SELECT visit_date, location_id FROM visits WHERE player_id = ? ORDER BY visit_date",
            (p["id"],),
        ).fetchall()
        dates = [date.fromisoformat(r["visit_date"]) for r in visit_rows]

        # Group visit days by location id so each location's stamp card can be
        # summarised independently. A location whose player_locations row was
        # removed still surfaces under "loc-<id>".
        loc_name = {
            r["location_id"]: _location_label(r["slug"])
            for r in conn.execute(
                "SELECT location_id, slug FROM player_locations WHERE player_id = ?",
                (p["id"],),
            ).fetchall()
        }
        visit_dates_by_loc: dict[int, list[date]] = defaultdict(list)
        for r in visit_rows:
            visit_dates_by_loc[r["location_id"]].append(
                date.fromisoformat(r["visit_date"])
            )

        # Latest snapshot per location carries that location's leaderboard
        # position and levels beaten. Ordered ascending so the last write per
        # location wins.
        latest_snap: dict[int, Any] = {}
        for r in conn.execute(
            """
            SELECT location_id, polled_at, total_score, yearly_score,
                   leaderboard_position, yearly_rank, levels_beat, level_count,
                   coins
            FROM score_snapshots
            WHERE player_id = ?
            ORDER BY location_id, polled_at
            """,
            (p["id"],),
        ).fetchall():
            latest_snap[r["location_id"]] = r

        baseline = (
            date.fromisoformat(p["initial_streak_set_at"])
            if p["initial_streak_set_at"]
            else None
        )
        summary_kwargs = dict(
            initial_streak=p["initial_streak"] or 0,
            initial_streak_set_at=baseline,
            today=today,
        )
        summary = streak_mod.summarize(dates, **summary_kwargs)

        # Per-location breakdown using the same columns: every tracked location,
        # plus any historical-only ones still present in visits. The admin
        # baseline is player-level (no location attached) so it's applied to
        # each location's window — same rule as the aggregate above.
        loc_ids = list(loc_name) + [
            lid for lid in visit_dates_by_loc if lid not in loc_name
        ]
        locations: list[dict[str, Any]] = []
        for lid in loc_ids:
            ls = streak_mod.summarize(visit_dates_by_loc.get(lid, []), **summary_kwargs)
            snap = latest_snap.get(lid)
            locations.append(
                {
                    "name": loc_name.get(lid, f"loc-{lid}"),
                    "discount_pct": ls.discount_pct,
                    "days_since_last_visit": ls.days_since_last_visit,
                    "last_visit_date": ls.last_visit_date.isoformat()
                    if ls.last_visit_date
                    else None,
                    "visits_last_30_days": ls.visits_last_30_days,
                    "visits_ytd": ls.visits_ytd,
                    # A rank with no points behind it is the site's filler
                    # (it can even read 1). The scraper drops those now; rows
                    # stored before that still carry them.
                    "position": snap["leaderboard_position"]
                    if snap and snap["total_score"]
                    else None,
                    # Last year's snapshot can't speak for this year.
                    "position_ytd": snap["yearly_rank"]
                    if snap
                    and snap["yearly_score"]
                    and snap["polled_at"][:4] == str(today.year)
                    else None,
                    "levels_beat": snap["levels_beat"] if snap else None,
                    "level_count": snap["level_count"] if snap else None,
                }
            )
        # Highest discount first, then alphabetical; headline discount is the best.
        locations.sort(key=lambda l: (-l["discount_pct"], l["name"]))
        discount_pct = max((l["discount_pct"] for l in locations), default=0)
        # Each headline leaderboard position is the best (lowest) across locations
        # — the two may come from different ones — and headline levels beat is the highest, carrying that location's
        # level total with it. Both pick one location's *queried* value; neither
        # blends locations into a number the site never reported.
        positions = [l["position"] for l in locations if l["position"] is not None]
        best_position = min(positions) if positions else None
        positions_ytd = [
            l["position_ytd"] for l in locations if l["position_ytd"] is not None
        ]
        beat_locs = [l for l in locations if l["levels_beat"] is not None]
        top_beat = max(beat_locs, key=lambda l: l["levels_beat"], default=None)
        # Coins belong to the Activate account, not to a location — every
        # location's snapshot from one poll carries the same figure — so the
        # newest snapshot anywhere is the answer, and it sits on the headline
        # row alone, like badges.
        newest = max(latest_snap.values(), key=lambda r: r["polled_at"], default=None)
        out.append(
            {
                "id": p["id"],
                "handle": p["handle"],
                "display_name": p["display_name"] or p["handle"],
                "discount_pct": discount_pct,
                "locations": locations,
                "position": best_position,
                "position_ytd": min(positions_ytd) if positions_ytd else None,
                "levels_beat": top_beat["levels_beat"] if top_beat else None,
                "level_count": top_beat["level_count"] if top_beat else None,
                "badges_earned": badge_counts.get(p["id"], {}).get("earned"),
                "badges_possible": badge_counts.get(p["id"], {}).get("possible"),
                "coins": newest["coins"] if newest else None,
                "days_since_last_visit": summary.days_since_last_visit,
                "last_visit_date": summary.last_visit_date.isoformat()
                if summary.last_visit_date
                else None,
                "visits_last_30_days": summary.visits_last_30_days,
                "visits_ytd": summary.visits_ytd,
                "visits_by_year": summary.visits_by_year,
            }
        )
    return out
