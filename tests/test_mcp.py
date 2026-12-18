"""The /mcp endpoint: the JSON-RPC transport, and each tool over a seeded DB.

The tools are thin reshapes of the payloads the pages already use, whose rules
test_public.py, test_brief.py and friends pin; these tests check the reshaping
and the arguments, not those rules again.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import auth as auth_mod
from app import busy
from app import mcp_server
from app.busy import FloorReading
import pytest
from pydantic import ValidationError

from app.config import BookingsConfig, McpConfig, PollConfig
from app.security import CsrfMiddleware
from tests.test_public import (
    _conn,
    _named_badges,
    _offer,
    _seed_catalog,
    _seed_player,
    _snap,
    _snap_scores,
)

SESSION = SimpleNamespace(cookie_name="atrk", secret_key="k" * 64, max_age_hours=1)


TOKEN = "t" * 40


def _cfg(token=None, **bookings):
    return SimpleNamespace(
        poll=PollConfig(),
        bookings=BookingsConfig(**bookings),
        mcp=McpConfig(token=token),
        session=SESSION,
    )


def _client(conn, cfg=None) -> TestClient:
    app = FastAPI()
    app.add_middleware(CsrfMiddleware, config=cfg or _cfg())
    app.include_router(mcp_server.router)
    app.state.db = conn
    app.state.config = cfg or _cfg()
    return TestClient(app)


def _rpc(client, method, params=None, msg_id=1):
    resp = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _call(conn, name, cfg=None, **arguments):
    """A tools/call result, straight through the handler."""
    ctx = mcp_server._Context(conn, cfg or _cfg())
    reply = mcp_server._handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": name, "arguments": arguments}},
        ctx,
    )
    return reply["result"]


def _ok(conn, name, cfg=None, **arguments):
    result = _call(conn, name, cfg, **arguments)
    assert not result.get("isError"), result["content"][0]["text"]
    if "structuredContent" in result:
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        return result["structuredContent"]
    return result["content"][0]["text"]


# ---------- transport ----------


def test_initialize_echoes_a_supported_version_and_offers_tools(tmp_path):
    client = _client(_conn(tmp_path))
    reply = _rpc(client, "initialize", {"protocolVersion": "2025-06-18"})
    assert reply["result"]["protocolVersion"] == "2025-06-18"
    assert reply["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert "get_overview" in reply["result"]["instructions"]


def test_initialize_answers_an_unknown_version_with_the_newest(tmp_path):
    reply = _rpc(_client(_conn(tmp_path)), "initialize", {"protocolVersion": "1999-01-01"})
    assert reply["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSIONS[0]


def test_a_notification_gets_202_and_no_body(tmp_path):
    resp = _client(_conn(tmp_path)).post(
        "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert resp.status_code == 202
    assert resp.content == b""


def test_protocol_errors(tmp_path):
    client = _client(_conn(tmp_path))
    assert _rpc(client, "resources/list")["error"]["code"] == -32601
    assert _rpc(client, "tools/call", {"name": "nope"})["error"]["code"] == -32602
    bad = client.post("/mcp", content=b"{not json", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
    assert client.post("/mcp", json={"id": 1, "method": "ping"}).json()["error"]["code"] == -32600


def test_there_is_no_stream_to_open(tmp_path):
    client = _client(_conn(tmp_path))
    assert client.get("/mcp").status_code == 405
    assert client.delete("/mcp").status_code == 405


def test_a_batch_answers_each_request_and_skips_notifications(tmp_path):
    resp = _client(_conn(tmp_path)).post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ],
    )
    assert [r["id"] for r in resp.json()] == [1, 2]


def test_an_admin_cookie_does_not_trip_the_csrf_check(tmp_path):
    """A JSON-RPC body never carries a form token; /mcp ignores the session."""
    client = _client(_conn(tmp_path))
    cookie, _ = auth_mod.issue_session(SimpleNamespace(session=SESSION), "admin")
    client.cookies.set("atrk", cookie)
    assert _rpc(client, "ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_without_a_token_configured_mcp_is_open(tmp_path):
    assert _rpc(_client(_conn(tmp_path)), "ping")["result"] == {}


def test_a_configured_token_must_come_as_a_bearer(tmp_path):
    client = _client(_conn(tmp_path), _cfg(token=TOKEN))
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for headers in (
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": TOKEN},                 # no scheme
        {"Authorization": f"Basic {TOKEN}"},
    ):
        resp = client.post("/mcp", json=body, headers=headers)
        assert resp.status_code == 401, headers
        assert resp.headers["WWW-Authenticate"].startswith("Bearer")
    # Not from the query string either: proxies log URLs.
    assert client.post(f"/mcp?token={TOKEN}", json=body).status_code == 401

    ok = client.post("/mcp", json=body, headers={"Authorization": f"bearer {TOKEN}"})
    assert ok.status_code == 200 and ok.json()["result"] == {}


def test_the_token_setting_refuses_a_weak_or_placeholder_value():
    assert McpConfig().token is None
    assert McpConfig(token="  ").token is None
    for bad in ("short", "REPLACE_ME_WITH_A_LONG_RANDOM_STRING"):
        with pytest.raises(ValidationError):
            McpConfig(token=bad)


def test_every_tool_is_listed_read_only_with_a_closed_schema(tmp_path):
    tools = _rpc(_client(_conn(tmp_path)), "tools/list")["result"]["tools"]
    assert {t["name"] for t in tools} == set(mcp_server.TOOLS)
    for t in tools:
        assert t["description"], t["name"]
        assert t["annotations"]["readOnlyHint"] is True
        assert t["inputSchema"]["additionalProperties"] is False
        params = set(mcp_server.TOOLS[t["name"]].fn.__code__.co_varnames[1:])
        assert set(t["inputSchema"]["properties"]) <= params, t["name"]


def test_bad_arguments_come_back_as_tool_errors_the_model_can_read(tmp_path):
    conn = _conn(tmp_path)
    _seed_player(conn)
    for name, args, says in [
        ("get_overview", {"bogus": 1}, "Unknown argument"),
        ("get_gamemode_progress", {}, "Missing required"),
        ("get_player_summaries", {"players": ["nobody"]}, "unknown players"),
        ("get_gamemode_progress", {"location": "Narnia"}, "unknown location"),
        ("get_score_history", {"since": "last week"}, "YYYY-MM-DD"),
    ]:
        result = _call(conn, name, **args)
        assert result["isError"] is True, name
        assert says in result["content"][0]["text"], name


# ---------- tools ----------


def test_overview_lists_players_locations_and_hides_hidden_players(tmp_path):
    conn = _conn(tmp_path)
    _seed_player(conn, "ace, ace2")
    hidden = _seed_player(conn, "ghost")
    conn.execute("UPDATE players SET hidden = 1 WHERE id = ?", (hidden,))
    out = _ok(conn, "get_overview")
    assert [p["handles"] for p in out["players"]] == [["ace", "ace2"]]
    assert out["players"][0]["locations"] == ["Coquitlam", "Langley"]
    assert [loc["name"] for loc in out["locations"]] == ["Coquitlam", "Langley"]
    assert out["busy_venues"] == []


def test_player_summaries_narrow_to_the_players_named(tmp_path):
    conn = _conn(tmp_path)
    ace = _seed_player(conn, "ace")
    _seed_player(conn, "bee")
    conn.execute("UPDATE players SET display_name = 'Ace' WHERE id = ?", (ace,))
    _snap(conn, ace, 38, "2026-08-01T00:00:00", position=12, beat=40)
    out = _ok(conn, "get_player_summaries", players=["ace"])
    assert [p["display_name"] for p in out["players"]] == ["Ace"]
    assert out["players"][0]["position"] == 12


def test_score_history_filters_by_player_and_date(tmp_path):
    conn = _conn(tmp_path)
    ace = _seed_player(conn, "ace")
    bee = _seed_player(conn, "bee")
    _snap(conn, ace, 38, "2026-08-01T11:00:00", position=1, beat=1, total=100)
    _snap(conn, ace, 38, "2026-08-05T11:00:00", position=1, beat=1, total=200)
    _snap(conn, bee, 38, "2026-08-05T11:00:00", position=1, beat=1, total=50)
    (p,) = _ok(conn, "get_score_history", players=["ace"], since="2026-08-03")["players"]
    assert p["handle"] == "ace"
    assert [pt["total_score"] for pt in p["points"]] == [200]


def test_records_and_gamemode_progress(tmp_path):
    conn = _conn(tmp_path)
    pid = _seed_player(conn, "ace")
    _seed_catalog(conn, 72)
    _snap_scores(conn, pid, 72, "2026-08-02T00:00:00", [
        {"gameId": 1003, "levelId": 0, "highScore": 2062},   # the top: a record
        {"gameId": 1003, "levelId": 1, "highScore": 1000},
    ])

    (rec,) = _ok(conn, "get_records_held", location="langley")["players"]
    assert rec["total"] == 1 and rec["rows"][0]["game"] == "Barrage"
    assert _ok(conn, "get_records_held", location="Coquitlam")["players"] == []

    out = _ok(conn, "get_gamemode_progress", location="72", room="hoops", game="barr")
    (g,) = out["gamemodes"]
    assert g["players"]["ace"] == {"levels_scored": 2, "records": 1}
    assert g["open_levels"] == 1
    # Level 3 has no top score anywhere at the venue; the median of level 3's
    # top scores stands in, and there are none, so it adds nothing.
    assert g["venue_unscored_levels"] == [3]
    assert g["level_scores"][0] == {"level": 1, "top_score": 2062, "scores": {"ace": 2062}}
    assert g["level_scores"][2] == {"level": 3, "top_score": None, "scores": {}}

    farm = _ok(conn, "get_gamemode_progress", location="Langley", order="point_farmer")
    # Every open gamemode, most open player-levels first, and no level detail
    # once more than one gamemode is in view.
    assert [g["gamemode"] for g in farm["gamemodes"]] == ["Simon Says", "Spot", "Barrage"]
    assert "level_scores" not in farm["gamemodes"][0]


def test_game_catalog_carries_the_master_document_rules(tmp_path):
    conn = _conn(tmp_path)
    _seed_player(conn)
    _seed_catalog(conn, 72)
    (loc,) = _ok(conn, "get_game_catalog", location="Langley", room="Hoops")["locations"]
    (room,) = loc["rooms"]
    barrage = room["gamemodes"][0]
    assert barrage["name"] == "Barrage" and barrage["levels"] == 3
    assert barrage["rules"]  # from master_document
    assert _ok(conn, "get_gamemode_rules", room="hoops", game="barrage")["gamemodes"][0]["description"]


def test_badges_search_detail_and_standings(tmp_path):
    conn = _conn(tmp_path)
    pid = _seed_player(conn, "ace")
    _seed_catalog(conn, 72)
    _named_badges(
        conn, pid,
        (111, "Untouchable 5.0", "Win level 5 of Piperooni without losing a life", False),
        (125, "Untouchable 5.0", "Win level 5 of Wormholes without losing a life", True),
        (4, "Activated", "Beat all game levels", False),
    )
    _offer(conn, 72, 111, 4)

    found = _ok(conn, "search_badges", query="untouchable", status="missing")
    assert [b["badge_id"] for b in found["badges"]] == [111]
    assert found["badges"][0]["players"] == {"ace": {"earned": False, "progress": "0/1"}}
    assert found["badges"][0]["where"]["Langley"] == "yes"
    # Off Langley's list, so a Langley search drops it.
    langley = _ok(conn, "search_badges", location="langley")
    assert 125 not in [b["badge_id"] for b in langley["badges"]]

    both = _ok(conn, "get_badge", badge="untouchable 5.0")["badges"]
    assert {b["badge_id"] for b in both} == {111, 125}
    assert {b["rooms"][0] for b in both} == {"Pipes", "Portals"}
    one = _ok(conn, "get_badge", badge="4")["badges"][0]
    assert one["name"] == "Activated"
    assert "optimal_players" in one and one["players"] == {"ace": {"earned": False, "progress": "0/1"}}
    assert "Langley" in one["location_facts"]
    assert "Did you mean" in _call(conn, "get_badge", badge="Untouch")["content"][0]["text"]

    (s,) = _ok(conn, "get_badge_standings")["players"]
    assert (s["earned"], s["possible"]) == (1, 3)


def test_favorites_and_the_plan_brief(tmp_path):
    conn = _conn(tmp_path)
    pid = _seed_player(conn, "ace")
    _named_badges(conn, pid, (4, "Activated", "Beat all game levels", False))
    conn.execute("INSERT INTO badge_favorites (badge_id, added_at) VALUES (4, '2026-08-01')")
    (group,) = _ok(conn, "get_favorite_badges")["groups"]
    assert group["badges"][0]["name"] == "Activated"
    assert group["badges"][0]["needs"] == ["ace"]

    text = _ok(conn, "get_badge_plan_brief", players=["ace"])
    assert text.startswith("# Activate badge plan") and "Activated" in text


def test_badge_tools_say_so_before_any_badge_poll(tmp_path):
    conn = _conn(tmp_path)
    _seed_player(conn)
    result = _call(conn, "search_badges")
    assert result["isError"] and "No badges" in result["content"][0]["text"]


def test_roast_and_rankings_pass_through(tmp_path):
    conn = _conn(tmp_path)
    pid = _seed_player(conn, "ace")
    _seed_catalog(conn, 72)
    _snap_scores(conn, pid, 72, "2026-08-02T00:00:00", [
        {"gameId": 1003, "levelId": 0, "highScore": 2000},
    ])
    roast = _ok(conn, "get_roast", days=9999)
    assert roast["window_days"] == 365 and roast["text"].startswith("#")
    ranked = _ok(conn, "get_gamemode_rankings", room="Hoops", game="Barrage", location="Langley")
    assert ranked["game"] == "Barrage"
    assert ranked["locations"][0]["standings"][0]["total"] == 2000
    assert _call(conn, "get_gamemode_rankings", game="Nothing")["isError"]


def test_busy_forecast_picks_one_visit_length(tmp_path):
    conn = _conn(tmp_path)
    cfg = _cfg(enabled=True)
    tz = ZoneInfo(cfg.bookings.timezone)
    now = datetime.now(tz).replace(tzinfo=None, second=0, microsecond=0)
    start = (now + timedelta(days=1)).replace(hour=18, minute=0)
    read_at = (now - timedelta(hours=1)).replace(tzinfo=tz).astimezone(timezone.utc)
    busy.record_day(
        conn, "coquitlam", start.date(),
        [FloorReading(start, 60, 81 - 30, 81), FloorReading(start, 90, 81 - 40, 81)],
        observed_at=read_at,
    )

    out = _ok(conn, "get_busy_forecast", cfg, venue="Coquitlam", length_minutes=90)
    (venue,) = out["venues"]
    assert venue["capacity"] == 81
    (day,) = venue["days"]
    assert day["date"] == start.date().isoformat()
    assert day["arrivals"] == [{"t": "18:00", "booked": 40, "expected": 40.0}]

    assert _call(conn, "get_busy_forecast", cfg, venue="Burnaby")["isError"]
    assert _call(conn, "get_busy_forecast", cfg, length_minutes=45)["isError"]
    assert _call(conn, "get_busy_forecast")["isError"]  # bookings off by default
