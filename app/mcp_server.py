"""A read-only MCP server over everything the public site shows, at `/mcp`.

Model Context Protocol over Streamable HTTP, stateless: every request is one
POST carrying a JSON-RPC message, answered with plain `application/json`, and
there is no session, no server-to-client stream and no GET. That is the whole of
the transport a read-only tool server needs, which is why this is written here
rather than taken from the `mcp` SDK — its current releases want newer FastAPI,
Starlette and Pydantic than this app pins.

The tools are the site's pages and `/api/` endpoints, reshaped for a model to
read: the same functions build them (`public.chart_payload`, `game_payload`,
`_badge_payload`, ...), so a tool can't disagree with the page. Public and
read-only, like `/api/` — nothing here can't already be read off `/` by anyone,
hidden players stay hidden, and no tool starts a poll or changes a favourite.
Setting `mcp.token` closes it to anyone without that bearer token.
"""
from __future__ import annotations

import hmac
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import badge_export as badge_export_mod
from . import busy as busy_mod
from . import catalog as catalog_mod
from . import master_document, poller
from .routes import public

log = logging.getLogger(__name__)

router = APIRouter()

#: Newest first; an `initialize` asking for one of these gets it back, anything
#: else gets the newest, which the client may then refuse.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

SERVER_INFO = {"name": "activateTracker", "title": "Activate Tracker", "version": "1.0.0"}

INSTRUCTIONS = """\
Activate Tracker follows a group of friends who play Activate (playactivate.com), \
the active gaming venue, at the locations they visit. It polls each player's \
Activate profile nightly and keeps the history Activate doesn't: visits, score \
growth, records held, badge progress, and how busy each venue is booked to be.

Start with get_overview: it lists the tracked players, locations and venues the \
other tools accept by name. Players can be named by display name, any of their \
Activate handles, or id; locations by name, slug or id.

Words differ from Activate's own site: a "room" is what the site calls a game \
(Hoops, Mega Grid); a "gamemode" is what it calls a game mode inside one \
(Hoops' Trivial); levels are numbered from 1. A location's "top score" for a \
level is the best anyone at that location has posted, tracked or not, and a \
player "holds the record" when their best equals or beats it.

Dates are the venue's local date and are the day of play, not the day of the \
poll that noticed it. Everything is as of the last poll (see get_overview); \
nothing here fetches from Activate live."""


# ---------- transport ----------


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    if not _authorized(request):
        return JSONResponse(
            _error(None, -32001, "Unauthorized: send Authorization: Bearer <mcp.token>"),
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="activateTracker"'},
        )
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse(_error(None, -32700, "Parse error"), status_code=400)

    ctx = _Context(request.app.state.db, request.app.state.config)
    if isinstance(body, list):  # batches: only 2025-03-26 had them, but they cost nothing
        replies = [r for m in body if (r := _handle(m, ctx)) is not None]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = _handle(body, ctx)
    if reply is None:
        return Response(status_code=202)
    return JSONResponse(reply)


def _authorized(request: Request) -> bool:
    """True when no `mcp.token` is configured, or the request carries it as a
    bearer token. Compared in constant time; never accepted from the query
    string, which proxies and access logs write down."""
    token = request.app.state.config.mcp.token
    if not token:
        return True
    scheme, _, given = request.headers.get("authorization", "").partition(" ")
    return scheme.casefold() == "bearer" and hmac.compare_digest(
        given.strip().encode(), token.encode()
    )


@router.get("/mcp")
async def mcp_get() -> Response:
    # No server-initiated messages, so no stream to open.
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp")
async def mcp_delete() -> Response:
    # Stateless: there is no session to end.
    return Response(status_code=405, headers={"Allow": "POST"})


@dataclass
class _Context:
    conn: Any
    cfg: Any

    @property
    def today(self) -> date:
        """The venues' date: by evening UTC it is already tomorrow."""
        return datetime.now(ZoneInfo(self.cfg.poll.timezone)).date()


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _handle(msg: Any, ctx: _Context) -> dict[str, Any] | None:
    """One JSON-RPC message's reply, or None for a notification."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(
        msg.get("method"), str
    ):
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    if "id" not in msg:
        return None  # notifications/initialized, cancelled, ...: nothing to say

    msg_id, method = msg["id"], msg["method"]
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return _error(msg_id, -32602, "params must be an object")

    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(
            msg_id,
            {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": [t.listing() for t in TOOLS.values()]})
    if method == "tools/call":
        tool = TOOLS.get(params.get("name"))
        if tool is None:
            return _error(msg_id, -32602, f"Unknown tool: {params.get('name')!r}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(msg_id, -32602, "arguments must be an object")
        return _result(msg_id, tool.call(ctx, args))
    return _error(msg_id, -32601, f"Method not found: {method}")


# ---------- tool plumbing ----------


class ToolError(Exception):
    """A call the model can fix: bad arguments, an unknown name."""


@dataclass
class Tool:
    name: str
    title: str
    description: str
    properties: dict[str, Any]
    fn: Callable[..., Any]
    required: tuple[str, ...] = ()

    def listing(self) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": self.properties,
            "additionalProperties": False,
        }
        if self.required:
            schema["required"] = list(self.required)
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                # Reads this app's database only, never Activate itself.
                "openWorldHint": False,
            },
        }

    def call(self, ctx: _Context, args: dict[str, Any]) -> dict[str, Any]:
        """A tools/call result. Failures the model can act on come back as
        `isError` results, not protocol errors, so it sees them and retries."""
        unknown = sorted(set(args) - set(self.properties))
        missing = [k for k in self.required if args.get(k) in (None, "")]
        try:
            if unknown:
                raise ToolError(
                    f"Unknown argument(s) {', '.join(unknown)}; "
                    f"this tool takes {', '.join(self.properties) or 'none'}."
                )
            if missing:
                raise ToolError(f"Missing required argument(s): {', '.join(missing)}.")
            out = self.fn(ctx, **{k: v for k, v in args.items() if v is not None})
        except ToolError as e:
            return _text(str(e), error=True)
        except public.NotFound as e:
            return _text(json.dumps(e.payload, ensure_ascii=False), error=True)
        except Exception:
            log.exception("MCP tool %s failed", self.name)
            return _text(f"{self.name} failed on the server; the log has the details.", error=True)
        if isinstance(out, str):
            return _text(out)
        text = json.dumps(out, ensure_ascii=False)
        # Parsed back so the structured copy is exactly what the text says:
        # tuples as lists, int keys (visits_by_year) as strings.
        return {"content": [{"type": "text", "text": text}], "structuredContent": json.loads(text)}


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        out["isError"] = True
    return out


TOOLS: dict[str, Tool] = {}


def tool(name: str, title: str, properties: dict[str, Any] | None = None, required=()):
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        TOOLS[name] = Tool(
            name, title, (fn.__doc__ or "").strip(), properties or {}, fn, tuple(required)
        )
        return fn

    return register


# Shared argument schemas.
PLAYERS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Players to include, each by display name, any Activate handle, or id "
    "(case-insensitive). Omit for everyone.",
}
LOCATION = {
    "type": "string",
    "description": "A tracked location by name, slug or id, e.g. \"Coquitlam\".",
}
ROOM = {"type": "string", "description": "A room by name, e.g. \"Hoops\" (case-insensitive)."}
GAME = {
    "type": "string",
    "description": "A gamemode by name, or a prefix only one gamemode in the room has.",
}


def _names(players: Any) -> str:
    """The `players` argument as the comma-separated string `public` takes."""
    if players is None:
        return ""
    if isinstance(players, str):
        return players
    if isinstance(players, list) and all(isinstance(p, (str, int)) for p in players):
        return ",".join(str(p) for p in players)
    raise ToolError("players must be a list of names, handles or ids.")


def _player_rows(ctx: _Context, players: Any) -> list[Any]:
    return public._resolve_players(ctx.conn, _names(players))


def _location(ctx: _Context, location: Any) -> dict[str, Any]:
    return public.find_location(public._tracked_locations(ctx.conn), location)


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a whole number.") from None
    return max(lo, min(n, hi))


def _matches(name: str, wanted: str | None) -> bool:
    return not wanted or name.casefold() == wanted.strip().casefold()


# ---------- tools: players ----------


@tool("get_overview", "Overview")
def get_overview(ctx: _Context) -> dict[str, Any]:
    """Who and what this tracker follows, and how fresh its data is. Call this first.

    Returns the tracked players (id, display name, Activate handles, locations),
    the tracked locations with their catalog status, the venues the busy forecast
    covers, today's date at the venues, and when scores were last fetched from
    Activate. Every other tool takes the names listed here."""
    conn = ctx.conn
    locations = public._tracked_locations(conn)
    names = {loc["location_id"]: loc["name"] for loc in locations}
    at: dict[int, list[str]] = {}
    for r in conn.execute("SELECT player_id, location_id FROM player_locations ORDER BY slug"):
        at.setdefault(r["player_id"], []).append(names.get(r["location_id"], f"loc-{r['location_id']}"))

    last = public._last_refresh(conn)
    cfg = ctx.cfg
    return {
        "today": ctx.today.isoformat(),
        "timezone": cfg.poll.timezone,
        "scores_last_fetched": last.isoformat(timespec="seconds") if last else None,
        "poll_running": poller.poll_running(),
        "players": [
            {
                "id": r["id"],
                "display_name": r["display_name"] or r["handle"],
                "handles": [h.strip() for h in r["handle"].split(",")],
                "locations": at.get(r["id"], []),
            }
            for r in conn.execute(
                "SELECT id, handle, display_name FROM players WHERE hidden = 0 ORDER BY handle"
            )
        ],
        "locations": [
            {**loc, "catalog": catalog_mod.status_for_location(conn, loc["location_id"])}
            for loc in locations
        ],
        "busy_venues": (
            [{"slug": v.slug, "name": v.name} for v in cfg.bookings.venues]
            if cfg.bookings.enabled
            else []
        ),
    }


@tool("get_player_summaries", "Player summaries", {"players": PLAYERS})
def get_player_summaries(ctx: _Context, players: Any = None) -> dict[str, Any]:
    """The dashboard's table: each player's visits, discount, leaderboard standing,
    levels beaten, badges and coins, overall and per location.

    - discount_pct: Activate's return-visit discount, from unique visit days in the
      trailing 30 days (1 visit = 10%, +5% per extra visit, 25% at 4+). The headline
      is the best location's.
    - visits_last_30_days / visits_ytd / visits_by_year: unique days played. Visits
      are inferred from score increases, since Activate publishes no visit log.
    - position / position_ytd: the place on a location's all-time leaderboard, and
      on its leaderboard for this calendar year (lower is better); each headline is
      the best across locations. None = never observed, or no points to rank.
    - levels_beat / level_count: levels with any score, out of the location's total
      (which includes competitive games' single levels, as Activate's page does).
    - badges_earned / badges_possible and coins belong to the Activate account, so
      they appear on the player only, not per location."""
    wanted = {r["id"] for r in _player_rows(ctx, players)}
    rows = public._build_player_summaries(ctx.conn, today=ctx.today)
    return {"as_of": ctx.today.isoformat(), "players": [p for p in rows if p["id"] in wanted]}


@tool(
    "get_score_history",
    "Score history",
    {
        "players": PLAYERS,
        "since": {"type": "string", "description": "Only points on or after this date, YYYY-MM-DD."},
    },
)
def get_score_history(ctx: _Context, players: Any = None, since: str | None = None) -> dict[str, Any]:
    """Each player's total score over time — the dashboard's chart.

    One point per day of play on which a score moved. Each point carries
    top_score (the player's best single location), total_score (the sum across
    locations) and locations (each location's total that day, carried forward
    from earlier days where a location wasn't polled)."""
    if since:
        try:
            since = date.fromisoformat(since).isoformat()
        except ValueError:
            raise ToolError("since must be a date, YYYY-MM-DD.") from None
    handles = {r["handle"] for r in _player_rows(ctx, players)}
    out = []
    for p in public.chart_payload(ctx.conn)["players"]:
        if p["handle"] not in handles:
            continue
        out.append(
            {
                "display_name": p["display_name"],
                "handle": p["handle"],
                "points": [pt for pt in p["points"] if not since or pt["date"] >= since],
            }
        )
    return {"players": out}


@tool(
    "get_records_held",
    "Records held",
    {"players": PLAYERS, "location": LOCATION},
)
def get_records_held(ctx: _Context, players: Any = None, location: str | None = None) -> dict[str, Any]:
    """Levels where a player's best score is the location's top score.

    A tie counts for everyone tied. Grouped per player, then by location, room
    and gamemode, with each level's number and the day the record score was set
    (None when it was already held before tracking began). Players holding
    nothing are omitted."""
    wanted = {r["id"] for r in _player_rows(ctx, players)}
    where = _location(ctx, location)["name"] if location else None
    out = []
    for p in public._build_records(ctx.conn):
        if p["id"] not in wanted:
            continue
        rows = [r for r in p["rows"] if where is None or r["location"] == where]
        if rows:
            out.append({**p, "rows": rows, "total": sum(r["held"] for r in rows)})
    return {"players": out}


@tool(
    "get_roast",
    "Group roast",
    {
        "players": PLAYERS,
        "days": {"type": "integer", "description": "Window in days, 1-365. Default 30."},
    },
)
def get_roast(ctx: _Context, players: Any = None, days: Any = 30) -> dict[str, Any]:
    """The Discord bot's ranked roast of the chosen players over a window, plus the
    facts it was written from.

    `text` is Discord Markdown (under 2000 characters), ready to post. `players`
    holds each player's facts: points, visits, badges and records in the window,
    days since their last session and what it brought, records held, current
    discount, and whether they count as slacking (7+ days away or no points)."""
    return public.brief_payload(
        ctx.conn, ctx.cfg, _names(players), _int(days, "days", 1, 365)
    )


# ---------- tools: games ----------


@tool("get_game_catalog", "Game catalog", {"location": LOCATION, "room": ROOM})
def get_game_catalog(ctx: _Context, location: str | None = None, room: str | None = None) -> dict[str, Any]:
    """The rooms and cooperative gamemodes each tracked location runs, in the site's
    order, with level counts and the community master document's rules and
    optimal player count where it has them.

    optimal_disputed marks a player count the document records without consensus.
    Competitive gamemodes are not listed: they have no levels or leaderboard."""
    locations = [_location(ctx, location)] if location else public._tracked_locations(ctx.conn)
    out = []
    for loc in locations:
        rooms = public._described(catalog_mod.rooms_for_location(ctx.conn, loc["location_id"]))
        out.append(
            {
                "location": loc["name"],
                "location_id": loc["location_id"],
                "catalog": catalog_mod.status_for_location(ctx.conn, loc["location_id"]),
                "rooms": [
                    {
                        "room": r["name"],
                        "gamemodes": [
                            {
                                "game_id": g["game_id"],
                                "name": g["name"],
                                "levels": len(g["levels"]),
                                "optimal_players": g.get("optimal_players"),
                                "optimal_disputed": g.get("optimal_disputed"),
                                "rules": g.get("description"),
                            }
                            for g in r["games"]
                        ],
                    }
                    for r in rooms
                    if _matches(r["name"], room)
                ],
            }
        )
    return {"locations": out}


@tool(
    "get_gamemode_rules",
    "Gamemode rules",
    {"room": ROOM, "game": {"type": "string", "description": "A gamemode name."}},
)
def get_gamemode_rules(ctx: _Context, room: str | None = None, game: str | None = None) -> dict[str, Any]:
    """Rules and optimal player counts from the community Activate Games Master
    Document, for every cooperative gamemode in every room Activate builds —
    including rooms no tracked location has. Filter by room and/or gamemode name."""
    out = []
    for room_name, modes in master_document.GAMEMODES.items():
        if not _matches(room_name, room):
            continue
        for name, rec in modes.items():
            if _matches(name, game):
                out.append({"room": room_name, "gamemode": name, **rec})
    if not out:
        raise ToolError("No gamemode matches; omit both arguments to list them all.")
    return {"gamemodes": out}


@tool(
    "get_gamemode_progress",
    "Gamemode progress",
    {
        "location": LOCATION,
        "players": PLAYERS,
        "room": ROOM,
        "game": GAME,
        "include_levels": {
            "type": "boolean",
            "description": "Add every level's top score and each player's best. "
            "Default: only when one gamemode is selected.",
        },
        "order": {
            "type": "string",
            "enum": ["catalog", "point_farmer"],
            "description": "catalog (the site's order, default) or point_farmer "
            "(most unscored player-levels first, then most points on the table).",
        },
    },
    required=("location",),
)
def get_gamemode_progress(
    ctx: _Context,
    location: str,
    players: Any = None,
    room: str | None = None,
    game: str | None = None,
    include_levels: bool | None = None,
    order: str = "catalog",
) -> dict[str, Any]:
    """Per gamemode at one location: how far each player has got, which levels are
    still open, and the location's top scores — the /games page, including its
    Point Farmer and Never Scored views.

    Per gamemode: each player's levels_scored and records (levels where they hold
    the location's top score); open_levels, the (player, level) pairs with no
    score; points_on_table, the sum of the top scores behind those open pairs
    (using the median top score for that level number where nobody at the venue
    has scored — a rough ceiling, not a prediction); and venue_unscored_levels,
    levels nobody at the location has ever scored. With levels, each level's
    top_score and every player's best (a player missing from `scores` has none).
    Activate keeps only each player's best-ever run per level."""
    if order not in ("catalog", "point_farmer"):
        raise ToolError("order must be catalog or point_farmer.")
    loc = _location(ctx, location)
    wanted = {r["id"] for r in _player_rows(ctx, players)}
    data = public.game_payload(ctx.conn, loc["location_id"])
    roster = [p for p in data["players"] if p["id"] in wanted]
    scores, tops = data["scores"], data["top_scores"]

    by_level: dict[str, list[int]] = {}
    for levels in tops.values():
        for lvl, sc in levels.items():
            by_level.setdefault(lvl, []).append(sc)
    median = {lvl: sorted(v)[len(v) // 2] for lvl, v in by_level.items()}

    picked = []
    for r in data["rooms"]:
        if not _matches(r["name"], room):
            continue
        for g in r["games"]:
            if game and not g["name"].casefold().startswith(game.strip().casefold()):
                continue
            picked.append((r, g))
    if game:  # an exact name wins over the prefixes it shares, as in rankings
        exact = [(r, g) for r, g in picked if _matches(g["name"], game)]
        picked = exact or picked
    if include_levels is None:
        include_levels = len(picked) == 1

    out = []
    for r, g in picked:
        gid = str(g["game_id"])
        top = tops.get(gid, {})
        entry: dict[str, Any] = {
            "room": r["name"],
            "gamemode": g["name"],
            "game_id": g["game_id"],
            "levels": len(g["levels"]),
            "optimal_players": g.get("optimal_players"),
            "players": {},
            "open_levels": 0,
            "points_on_table": 0,
            "venue_unscored_levels": [lvl + 1 for lvl in g["levels"] if not top.get(str(lvl))],
        }
        for p in roster:
            mine = scores.get(str(p["id"]), {}).get(gid, {})
            scored = [lvl for lvl in g["levels"] if str(lvl) in mine]
            entry["players"][p["display_name"]] = {
                "levels_scored": len(scored),
                "records": sum(
                    1 for lvl in scored
                    if top.get(str(lvl)) and mine[str(lvl)] >= top[str(lvl)]
                ),
            }
            for lvl in g["levels"]:
                if str(lvl) not in mine:
                    entry["open_levels"] += 1
                    entry["points_on_table"] += top.get(str(lvl)) or median.get(str(lvl), 0)
        if include_levels:
            entry["level_scores"] = [
                {
                    "level": lvl + 1,
                    "top_score": top.get(str(lvl)) or None,
                    "scores": {
                        p["display_name"]: s
                        for p in roster
                        if (s := scores.get(str(p["id"]), {}).get(gid, {}).get(str(lvl)))
                    },
                }
                for lvl in g["levels"]
            ]
        out.append(entry)

    if order == "point_farmer":
        out = [e for e in out if e["open_levels"]]
        out.sort(key=lambda e: (-e["open_levels"], -e["points_on_table"]))
    return {
        "location": loc["name"],
        "catalog": data["catalog"],
        "players": [
            {"display_name": p["display_name"], "levels_scored": p["levels_beat"], "as_of": p["polled_at"]}
            for p in roster
        ],
        "gamemodes": out,
    }


@tool(
    "get_gamemode_rankings",
    "Gamemode rankings",
    {
        "room": {"type": "string", "description": "Room name. Default \"Hoops\"."},
        "game": {"type": "string", "description": "Gamemode name or unique prefix. Default \"Trivia\"."},
        "players": PLAYERS,
        "location": LOCATION,
    },
)
def get_gamemode_rankings(
    ctx: _Context,
    room: str = "Hoops",
    game: str = "Trivia",
    players: Any = None,
    location: str | None = None,
) -> dict[str, Any]:
    """Rank players in one gamemode at each tracked location.

    A standing's total is the sum of the player's best score on each level of the
    gamemode at that location; ties share a rank. Also gives levels scored, records
    held and each level's best. `text` is the Discord Markdown the bot posts."""
    return public.rankings_payload(
        ctx.conn, ctx.cfg, room=room, game=game, players=_names(players), location=location or ""
    )


# ---------- tools: badges ----------


def _badge_data(ctx: _Context):
    payload, locations = public._badge_payload(ctx.conn)
    if not payload["badges"]:
        raise ToolError("No badges have been polled yet.")
    return payload, locations


def _states(payload, badge, roster) -> dict[str, Any]:
    """Each roster player's state on one badge, keyed by display name."""
    out = {}
    for p in roster:
        st = payload["states"].get(str(p["id"]), {}).get(str(badge["badge_id"]))
        if st is None:
            continue
        if st["earned"]:
            out[p["display_name"]] = {"earned": True, "earned_on": st["earned_on"]}
        elif st["total_progress"]:
            out[p["display_name"]] = {
                "earned": False, "progress": f'{st["progress"]}/{st["total_progress"]}'
            }
        elif st["progress"]:
            out[p["display_name"]] = {"earned": False, "progress": st["progress"]}
        else:
            out[p["display_name"]] = {"earned": False}
    return out


def _where(badge, loc_names) -> dict[str, str]:
    return {
        loc_names[int(lid)]: w["status"] + (f' ({w["why"]})' if w.get("why") else "")
        for lid, w in badge.get("where", {}).items()
        if int(lid) in loc_names
    }


def _roster(payload, ctx, players) -> list[dict[str, Any]]:
    wanted = {r["id"] for r in _player_rows(ctx, players)}
    return [p for p in payload["players"] if p["id"] in wanted]


@tool("get_badge_standings", "Badge standings", {"players": PLAYERS})
def get_badge_standings(ctx: _Context, players: Any = None) -> dict[str, Any]:
    """How many badges each player has earned, their trophy tier (bronze 25,
    silver 50, gold 75, platinum = every badge offered) and what the next costs.

    `earned`/`possible` count the whole badge catalog. `reported_*` is the tally
    Activate's own score page showed at `reported_location`, which counts only that
    location's badges; `earned_in_scope` is our count over those same badges, so
    the two are comparable."""
    payload, _ = _badge_data(ctx)
    return {"players": _roster(payload, ctx, players)}


@tool(
    "search_badges",
    "Search badges",
    {
        "query": {"type": "string", "description": "Words to find in the name, description, rooms or gamemodes."},
        "players": PLAYERS,
        "status": {
            "type": "string",
            "enum": ["any", "missing", "earned"],
            "description": "missing: some chosen player lacks it; earned: every chosen player has it. Default any.",
        },
        "location": {
            "type": "string",
            "description": "Only badges that can be done at this location (name, slug or id).",
        },
        "room": ROOM,
        "difficulty": {"type": "string", "description": "e.g. Easy, Medium, Hard, Very Hard."},
        "favorites_only": {"type": "boolean", "description": "Only the group's starred badges."},
    },
)
def search_badges(
    ctx: _Context,
    query: str | None = None,
    players: Any = None,
    status: str = "any",
    location: str | None = None,
    room: str | None = None,
    difficulty: str | None = None,
    favorites_only: bool = False,
) -> dict[str, Any]:
    """Find Activate badges and see who has them. Compact rows; get_badge gives one
    badge's full detail (tips, hints, answers, location facts).

    Each row: Activate's name, description and star value; the room(s) it needs
    (rooms_mode "all" means every listed room, "any" means one of them);
    community difficulty and player count; whether the group starred it; `where`,
    whether each tracked location can host it (yes / no / unknown, with why); and
    `players`, each chosen player's state: earned (and the day, when observed) or
    progress as done/needed."""
    if status not in ("any", "missing", "earned"):
        raise ToolError("status must be any, missing or earned.")
    payload, _ = _badge_data(ctx)
    roster = _roster(payload, ctx, players)
    loc_names = {loc["location_id"]: loc["name"] for loc in payload["locations"]}
    loc_id = _location(ctx, location)["location_id"] if location else None
    words = (query or "").casefold().split()

    out = []
    for b in payload["badges"]:
        if favorites_only and not b.get("favorite"):
            continue
        if room and not any(_matches(r, room) for r in b.get("rooms") or ()):
            continue
        if difficulty and not _matches(b.get("difficulty") or "", difficulty):
            continue
        if loc_id is not None and b.get("where", {}).get(str(loc_id), {}).get("status") == "no":
            continue
        hay = " ".join(
            [b["name"], b["description"] or "", *(b.get("rooms") or ()),
             *(" ".join(g) for g in b.get("games") or ())]
        ).casefold()
        if any(w not in hay for w in words):
            continue
        states = _states(payload, b, roster)
        held = [s["earned"] for s in states.values()]
        if status == "missing" and (not held or all(held)):
            continue
        if status == "earned" and (not held or not all(held)):
            continue
        out.append(
            {
                "badge_id": b["badge_id"],
                "name": b["name"],
                "description": b["description"],
                "stars": b.get("stars"),
                "rooms": list(b.get("rooms") or ()),
                "rooms_mode": b.get("rooms_mode"),
                "difficulty": b.get("difficulty"),
                "difficulty_estimated": b.get("difficulty_estimated") or None,
                "optimal_players": b.get("players"),
                "favorite": b.get("favorite", False),
                "where": _where(b, loc_names),
                "players": states,
            }
        )
    return {"count": len(out), "badges": out}


@tool(
    "get_badge",
    "Badge detail",
    {
        "badge": {"type": "string", "description": "A badge's name (case-insensitive) or badge_id."},
        "players": PLAYERS,
    },
    required=("badge",),
)
def get_badge(ctx: _Context, badge: Any, players: Any = None) -> dict[str, Any]:
    """Everything known about one badge: Activate's wording, the community documents'
    room, level, difficulty, player count, notes, tips, watch-outs, overlapping
    badges, the Discord's confirmed methods, Easter Egg / Riddle hints and answers
    (spoilers: they can only be solved once), where each tracked location can host
    it with location-specific facts, and each player's progress.

    Some names are shared by two badges (Untouchable 5.0 is one in Pipes and one in
    Portals); both come back."""
    payload, _ = _badge_data(ctx)
    key = str(badge).strip()
    found = [
        b for b in payload["badges"]
        if str(b["badge_id"]) == key or b["name"].casefold() == key.casefold()
    ]
    if not found:
        close = [b["name"] for b in payload["badges"] if key.casefold() in b["name"].casefold()]
        raise ToolError(
            f"No badge named {key!r}."
            + (f" Did you mean: {', '.join(close[:10])}?" if close else " Try search_badges.")
        )
    roster = _roster(payload, ctx, players)
    loc_names = {loc["location_id"]: loc["name"] for loc in payload["locations"]}
    by_id = {p["id"]: p["display_name"] for p in payload["players"]}
    out = []
    for b in found:
        detail = {k: v for k, v in b.items() if k not in ("where", "here", "players")}
        # The reference's `players` is the community's optimal player count;
        # `players` below is the tracked players' progress, as in search_badges.
        detail["optimal_players"] = b.get("players")
        detail["where"] = _where(b, loc_names)
        detail["location_facts"] = {
            loc_names[int(lid)]: [
                {
                    "label": f["label"],
                    "text": f["text"],
                    "players": {
                        by_id.get(int(pid), pid): t for pid, t in (f.get("players") or {}).items()
                    },
                }
                for f in facts
            ]
            for lid, facts in b.get("here", {}).items()
            if int(lid) in loc_names
        }
        detail["players"] = _states(payload, b, roster)
        out.append(detail)
    return {"badges": out}


@tool("get_favorite_badges", "Favorite badges", {"players": PLAYERS})
def get_favorite_badges(ctx: _Context, players: Any = None) -> dict[str, Any]:
    """The group's shared wish list of starred badges, filed by room ("Any room"
    first), with who still needs each, any progress Activate is counting, and the
    tips, notes, hints and answers the /favorites page keeps behind a tap."""
    payload, _ = _badge_data(ctx)
    roster = {p["id"] for p in _roster(payload, ctx, players)}
    payload = {**payload, "players": [p for p in payload["players"] if p["id"] in roster]}
    keep = ("badge_id", "name", "description", "difficulty", "players", "notes", "tips",
            "watch_out", "hint", "giveaway", "needs", "progress")
    return {
        "groups": [
            {
                "room": g["room"],
                "badges": [
                    {("optimal_players" if k == "players" else k): b.get(k) for k in keep}
                    for b in g["badges"]
                ],
            }
            for g in public._favorite_groups(payload)
        ]
    }


@tool(
    "get_badge_plan_brief",
    "Badge plan brief",
    {
        "players": PLAYERS,
        "location": {
            "type": "string",
            "description": "Plan for one location (name, slug or id), or \"tracked\" for any "
            "tracked location. Omit for anywhere.",
        },
    },
)
def get_badge_plan_brief(ctx: _Context, players: Any = None, location: str | None = None) -> str:
    """The /badges page's "Copy for Claude" export, as Markdown: a brief asking for a
    route through one session that stacks badges, every badge a chosen player still
    lacks with Activate's wording and the community detail, and every gamemode at
    the location with each player's beaten levels. Use it to plan a visit.

    Long (tens of thousands of characters): prefer search_badges for questions
    about particular badges."""
    payload, locations = _badge_data(ctx)
    selected = _roster(payload, ctx, players)
    if not selected:
        raise ToolError("None of those players has badge data yet.")
    choice: int | str | None = None
    if location and location.strip().casefold() == badge_export_mod.TRACKED:
        choice = badge_export_mod.TRACKED
    elif location:
        choice = _location(ctx, location)["location_id"]
    return badge_export_mod.build(
        players=selected,
        badges=payload["badges"],
        states=payload["states"],
        locations=locations,
        choice=choice,
        today=ctx.today,
    )


# ---------- tools: busy ----------


@tool(
    "get_busy_forecast",
    "Busy forecast",
    {
        "venue": {"type": "string", "description": "Venue slug or name. Omit for every venue."},
        "date": {"type": "string", "description": "One day, YYYY-MM-DD. Omit for the next 7 days."},
        "length_minutes": {
            "type": "integer",
            "enum": list(busy_mod.LENGTHS),
            "description": "Visit length. Default 60.",
        },
    },
)
def get_busy_forecast(
    ctx: _Context, venue: str | None = None, date: str | None = None, length_minutes: Any = 60
) -> dict[str, Any]:
    """How crowded each venue is booked to be, per 15-minute arrival time, for the
    next 7 days — the /busy page.

    For a visit of length_minutes arriving at `t`: `booked` is how many booked
    people share the floor at the busiest moment of that visit, from the venue's
    booking checkout (groups and parties included); `expected` adds the bookings
    windows like it usually gain between now and then, learned from history.
    `capacity` is the floor's limit. None means no such visit can be booked
    (e.g. too close to closing). When learned_dates is 0 there is no history yet,
    so `expected` equals `booked` and later days look emptier than they will be."""
    cfg = ctx.cfg
    if not cfg.bookings.enabled:
        raise ToolError("The busy forecast is switched off on this tracker.")
    length = _int(length_minutes, "length_minutes", 0, 10_000)
    if length not in busy_mod.LENGTHS:
        raise ToolError(f"length_minutes must be one of {list(busy_mod.LENGTHS)}.")
    idx = busy_mod.LENGTHS.index(length)
    venues = [
        v for v in cfg.bookings.venues
        if not venue or venue.strip().casefold() in (v.slug.casefold(), v.name.casefold())
    ]
    if not venues:
        raise ToolError(
            f"Unknown venue {venue!r}; venues are "
            + ", ".join(v.name for v in cfg.bookings.venues) + "."
        )
    tz = ZoneInfo(cfg.bookings.timezone)
    out = []
    for v in venues:
        fc = busy_mod.forecast(ctx.conn, v.slug, now=datetime.now(timezone.utc), tz=tz, days=7)
        out.append(
            {
                "venue": v.name,
                "slug": v.slug,
                "capacity": fc["capacity"],
                "as_of_local": fc["as_of_local"],
                "learned_dates": fc["learned_dates"],
                "days": [
                    {
                        "date": d["date"],
                        "weekday": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[d["weekday"]],
                        "projected": d["projected"],
                        "arrivals": [
                            {"t": s["t"], "booked": s["now"][idx], "expected": s["exp"][idx]}
                            for s in d["steps"]
                            if s["now"][idx] is not None
                        ],
                    }
                    for d in fc["days"]
                    if not date or d["date"] == date
                ],
            }
        )
    return {"length_minutes": length, "venues": out}
