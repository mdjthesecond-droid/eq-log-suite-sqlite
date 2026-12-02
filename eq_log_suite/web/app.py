import bisect
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from eq_log_suite import db, live_window, tailer_service
from eq_log_suite.overlay import boxes as overlay_boxes
from eq_log_suite.parsers.base import GameParser

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent

app = FastAPI(title="EQ Log Suite")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

_TS_TEXT = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?")


def military_time(value) -> str:
    """Display form of a timestamp: 24-hour military time, HHMM with the
    seconds after a colon -- "2026-11-28 1805:30", or "2026-11-28 1805" when
    there are no seconds. Takes a datetime or a timestamp string (space or
    T, any fraction dropped); anything else comes back unchanged. Display
    only: links, form values and data-* attributes keep the raw value.
    Mirrored in base.html's militaryTime() for script-built tables."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        value = value.isoformat(sep=" ", timespec="seconds")
    m = _TS_TEXT.match(str(value))
    if not m:
        return str(value)
    date, hh, mm, ss = m.groups()
    return f"{date} {hh}{mm}" + (f":{ss}" if ss is not None else "")


templates.env.filters["mt"] = military_time

# Zone correlation for an event `ev`: the most recent zone_change logged
# before it. Falls back to zone_start_overrides (a one-time, per-character,
# user-confirmed answer -- see schema.sql) for the leading gap before a
# character's first-ever logged zone_change, where there's nothing to
# correlate against. Used identically by /loot and /quests.
_ZONE_LOOKUP_EXPR = (
    "COALESCE("
    "(SELECT z.target_name FROM events z WHERE z.event_type='zone_change' "
    "AND z.character_id=ev.character_id AND z.ts<=ev.ts ORDER BY z.ts DESC LIMIT 1), "
    "(SELECT zso.zone FROM zone_start_overrides zso WHERE zso.character_id=ev.character_id))"
)


def _unresolved_zone_starts(game):
    """Characters (in this game) with activity that predates their first-ever
    logged zone_change (or have no zone_change logged at all yet) and don't
    already have a zone_start_overrides entry -- i.e. need a human to confirm
    what zone they were actually in before the log record begins."""
    sql = (
        "SELECT c.id AS character_id, c.name AS character_name, MIN(ev.ts) AS earliest_ts "
        "FROM events ev "
        "JOIN characters c ON ev.character_id = c.id "
        "JOIN games g ON c.game_id = g.id "
        "LEFT JOIN zone_start_overrides zso ON zso.character_id = c.id "
        "WHERE g.code = %s AND zso.character_id IS NULL "
        "  AND ev.ts < COALESCE("
        "        (SELECT MIN(z.ts) FROM events z WHERE z.event_type='zone_change' AND z.character_id=c.id), "
        "        '9999-12-31'"
        "      ) "
        "GROUP BY c.id, c.name "
        "ORDER BY c.name"
    )
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (game,))
            return cur.fetchall()
    finally:
        conn.close()


def _fetch_zone_at(game, character=""):
    """Same correlation as _ZONE_LOOKUP_EXPR (most recent zone_change at or
    before ts, falling back to zone_start_overrides for the leading gap
    before a character's first-ever zone_change) but fetched once and
    resolved with bisect in Python instead of as a per-row correlated SQL
    subquery. Confirmed real (2026-09-07): /tasks/eq and /quests/eql, which
    embedded that subquery once (tasks) and six times over per-branch
    UNIONs (quests) with no date/character narrowing before it ran, took
    62s and 19s respectively against a real ~2.65M-row events table --
    same root cause already fixed for /loot, just not carried over here.
    Returns a zone_at(character_id, ts) closure."""
    clauses, params = ["g.code = %s"], [game]
    if character:
        clauses.append("c.name = %s"); params.append(character)
    where = f"AND {' AND '.join(clauses)}"

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.target_name AS zone "
                "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                f"WHERE ev.event_type='zone_change' {where} ORDER BY ev.character_id, ev.ts",
                params,
            )
            zone_changes = cur.fetchall()
            cur.execute(
                "SELECT zso.character_id, zso.zone FROM zone_start_overrides zso "
                "JOIN characters c ON zso.character_id=c.id JOIN games g ON c.game_id=g.id "
                f"WHERE {' AND '.join(clauses)}",
                params,
            )
            overrides = {r["character_id"]: r["zone"] for r in cur.fetchall()}
    finally:
        conn.close()

    zc_by_char: dict = {}
    for r in zone_changes:
        zc = zc_by_char.setdefault(r["character_id"], {"ts": [], "zone": []})
        zc["ts"].append(r["ts"])
        zc["zone"].append(r["zone"])

    def zone_at(character_id, ts):
        zc = zc_by_char.get(character_id)
        if zc:
            i = bisect.bisect_right(zc["ts"], ts) - 1
            if i >= 0:
                return zc["zone"][i]
        return overrides.get(character_id)

    return zone_at


@app.post("/zone-start/set")
def zone_start_set(character_id: int = Form(...), zone: str = Form(...), note: str = Form(""), next: str = Form("/")):
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO zone_start_overrides (character_id, zone, note) VALUES (%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE zone=VALUES(zone), note=VALUES(note)",
                (character_id, zone, note or None),
            )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(next, status_code=303)


def run_select(sql: str):
    stripped = sql.strip().rstrip(";")
    if not stripped.lower().startswith("select"):
        return [], [], "Only SELECT statements are allowed here."
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(stripped)
            rows = cur.fetchall()
            columns = [d[0] for d in cur.description] if cur.description else []
        return rows, columns, ""
    except Exception as e:
        return [], [], str(e)
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, code, name FROM games ORDER BY name")
            games = cur.fetchall()
        rotation = {g["id"]: db.get_rotation_settings(conn, g["id"]) for g in games}
    finally:
        conn.close()
    return templates.TemplateResponse(request, "home.html", {"games": games, "rotation": rotation})


@app.post("/rotation/settings")
def rotation_settings_update(
    game_id: int = Form(...),
    mode: str = Form(...),
    day_of_week: str = Form(""),
    day_of_month: str = Form(""),
    hour: int = Form(9),
    size_value: str = Form(""),
    size_unit: str = Form("MB"),
):
    size_bytes = None
    if size_value:
        multiplier = 1024 * 1024 * 1024 if size_unit == "GB" else 1024 * 1024
        size_bytes = int(float(size_value) * multiplier)
    conn = db.get_connection()
    try:
        db.upsert_rotation_settings(
            conn, game_id, mode,
            int(day_of_week) if day_of_week != "" else None,
            int(day_of_month) if day_of_month != "" else None,
            hour, size_bytes,
        )
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.post("/rotation/trigger")
def rotation_trigger(game_id: int = Form(...)):
    # Sets manual_trigger_at, which tail_log_source honors regardless of the
    # game's configured mode -- see db.trigger_rotation_now.
    conn = db.get_connection()
    try:
        db.trigger_rotation_now(conn, game_id)
    finally:
        conn.close()
    return RedirectResponse("/", status_code=303)


@app.get("/eql", response_class=HTMLResponse)
def eql_hub(request: Request):
    return templates.TemplateResponse(request, "game_hub.html", {
        "game": "eql", "game_label": "EQ Legends",
    })


@app.get("/eq", response_class=HTMLResponse)
def eq_hub(request: Request):
    return templates.TemplateResponse(request, "game_hub.html", {
        "game": "eq", "game_label": "EverQuest",
    })


@app.get("/query", response_class=HTMLResponse)
def query_form(request: Request):
    return templates.TemplateResponse(request, "query.html", {"sql": "", "rows": [], "columns": [], "error": ""})


@app.post("/query", response_class=HTMLResponse)
def query_submit(request: Request, sql: str = Form(...)):
    rows, columns, error = run_select(sql)
    return templates.TemplateResponse(request, "query.html", {
        "sql": sql, "rows": rows, "columns": columns, "error": error,
    })


@app.get("/events", response_class=HTMLResponse)
def events_browse(
    request: Request, game: str = "", character: str = "", event_type: str = "",
    source: str = "", target: str = "", verb: str = "", outcome: str = "",
    since: str = "", until: str = "", limit: int = 500,
):
    clauses, params = [], []
    if game:
        clauses.append("g.code = %s"); params.append(game)
    if character:
        clauses.append("c.name = %s"); params.append(character)
    if event_type:
        clauses.append("e.event_type = %s"); params.append(event_type)
    if source:
        clauses.append("e.source_name LIKE %s"); params.append(f"%{source}%")
    if target:
        clauses.append("e.target_name LIKE %s"); params.append(f"%{target}%")
    if verb:
        clauses.append("e.verb LIKE %s"); params.append(f"%{verb}%")
    if outcome:
        clauses.append("e.outcome = %s"); params.append(outcome)
    if since:
        clauses.append("e.ts >= %s"); params.append(since)
    if until:
        clauses.append("e.ts <= %s"); params.append(until)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit = max(1, min(limit, 5000))
    if clauses:
        sql = (
            "SELECT e.id, e.ts, g.code AS game, c.name AS character_name, e.event_type, e.source_name, "
            "e.source_type, e.target_name, e.target_type, e.verb, e.amount, e.outcome, e.raw_line "
            "FROM events e JOIN games g ON e.game_id=g.id JOIN characters c ON e.character_id=c.id "
            f"{where} ORDER BY e.ts DESC LIMIT {limit}"
        )
    else:
        # No filters -- "browse recent activity" across every game/character.
        # With no WHERE to narrow it, none of the game/character-scoped
        # indexes below help; the planner instead drove the join from the
        # tiny `games` table and filesorted the whole result to get the
        # top N by ts (confirmed real, 2026-09-07: 5.8s over ~2.65M rows).
        # STRAIGHT_JOIN + FORCE INDEX pins the join to start from `events`
        # via idx_ts, walking it backwards and stopping at `limit` -- 0.01s
        # against the same data.
        sql = (
            "SELECT STRAIGHT_JOIN e.id, e.ts, g.code AS game, c.name AS character_name, e.event_type, "
            "e.source_name, e.source_type, e.target_name, e.target_type, e.verb, e.amount, e.outcome, e.raw_line "
            "FROM events e FORCE INDEX (idx_ts) "
            "JOIN games g ON e.game_id=g.id JOIN characters c ON e.character_id=c.id "
            f"ORDER BY e.ts DESC LIMIT {limit}"
        )

    # The Live window's events (live_window.py) -- every line of the
    # selected log, combat included; the permanent database keeps only history.
    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()
    columns = list(rows[0].keys()) if rows else [
        "id", "ts", "game", "character_name", "event_type", "source_name", "source_type",
        "target_name", "target_type", "verb", "amount", "outcome", "raw_line",
    ]

    filled_sql = sql
    for p in params:
        filled_sql = filled_sql.replace("%s", repr(p), 1)

    return templates.TemplateResponse(request, "events.html", {
        "rows": rows, "columns": columns, "sql": filled_sql,
        "filters": {
            "game": game, "character": character, "event_type": event_type, "source": source,
            "target": target, "verb": verb, "outcome": outcome, "since": since, "until": until,
            "limit": limit,
        },
    })


LOOT_RESULT_LIMIT = 50


def _compute_loot(game, npc="", item="", zone=""):
    """/loot from the knowledge base (facts.py): drops and quantities per
    npc x zone x item, drop chance against your kills there -- every kill you
    were in the fight for (mob_facts.kills_engaged: encounter locking means
    you see its loot whoever landed the blow; the pre-facts page only counted
    killing blows, which put group kills over 100%) -- and each NPC's level
    range from its cons, summed over tiers."""
    loot_where, loot_params = ["g.code = %s"], [game]
    if npc:
        loot_where.append("lf.npc LIKE %s"); loot_params.append(f"%{npc}%")
    if item:
        loot_where.append("lf.item LIKE %s"); loot_params.append(f"%{item}%")
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT lf.npc, lf.base_zone AS zone, lf.item, SUM(lf.drops) AS drops, SUM(lf.qty_total) AS qty "
                "FROM loot_facts lf JOIN games g ON g.id=lf.game_id "
                f"WHERE {' AND '.join(loot_where)} GROUP BY lf.npc, lf.base_zone, lf.item",
                loot_params,
            )
            loot = cur.fetchall()
            cur.execute(
                "SELECT mf.npc, mf.base_zone AS zone, SUM(mf.kills_engaged) AS kills, "
                "MIN(mf.level_min) AS level_min, MAX(mf.level_max) AS level_max "
                "FROM mob_facts mf JOIN games g ON g.id=mf.game_id WHERE g.code=%s GROUP BY mf.npc, mf.base_zone",
                (game,),
            )
            mobs = cur.fetchall()
    finally:
        conn.close()

    kills = {(m["npc"].lower(), m["zone"]): int(m["kills"] or 0) for m in mobs}
    levels: dict = {}
    for m in mobs:
        lv = levels.setdefault(m["npc"].lower(), [None, None])
        if m["level_min"] is not None:
            lv[0] = m["level_min"] if lv[0] is None else min(lv[0], m["level_min"])
            lv[1] = m["level_max"] if lv[1] is None else max(lv[1], m["level_max"])

    rows = []
    for r in loot:
        kill_count = kills.get((r["npc"].lower(), r["zone"])) or None
        rows.append({
            "zone": r["zone"] or None, "npc": r["npc"], "item": r["item"],
            "avg_qty": round(r["qty"] / r["drops"], 1),
            "drops": r["drops"],
            "kill_count": kill_count,
            "chance_pct": round(r["drops"] / kill_count * 100, 2) if kill_count else None,
        })
    if zone:
        needle = zone.lower()
        rows = [r for r in rows if needle in (r["zone"] or "").lower()]
    # NULLs (no kill_count) last; zone/npc break ties, so the order is stable
    rows.sort(key=lambda r: (r["item"] or "", r["chance_pct"] is None, -(r["chance_pct"] or 0),
                             (r["zone"] or "").lower(), (r["npc"] or "").lower()))
    truncated = len(rows) > LOOT_RESULT_LIMIT
    rows = rows[:LOOT_RESULT_LIMIT]
    for r in rows:
        r["zone"] = r["zone"] or "(unknown zone)"
        r["npc"] = r["npc"] or "(unknown npc)"
        lo, hi = levels.get(r["npc"].lower(), [None, None])
        r["level"] = None if lo is None else (str(lo) if lo == hi else f"{lo}-{hi}")
    return rows, truncated


@app.get("/loot/eql", response_class=HTMLResponse)
def loot_report_eql(request: Request, npc: str = "", item: str = "", zone: str = ""):
    rows, truncated = _compute_loot("eql", npc, item, zone)
    return templates.TemplateResponse(request, "loot.html", {
        "rows": rows,
        "truncated": truncated,
        "game": "eql",
        "game_label": "EQ Legends",
        "unresolved_zone_starts": _unresolved_zone_starts("eql"),
        "filters": {"npc": npc, "item": item, "zone": zone},
    })


@app.get("/loot/eq", response_class=HTMLResponse)
def loot_report_eq(request: Request, npc: str = "", item: str = "", zone: str = ""):
    rows, truncated = _compute_loot("eq", npc, item, zone)
    return templates.TemplateResponse(request, "loot.html", {
        "rows": rows,
        "truncated": truncated,
        "game": "eq",
        "game_label": "EverQuest",
        "unresolved_zone_starts": _unresolved_zone_starts("eq"),
        "filters": {"npc": npc, "item": item, "zone": zone},
    })


def _compute_quests(game, character="", quest="", zone="", npc=""):
    inner_clauses, inner_params = ["g.code = %s"], [game]
    if character:
        inner_clauses.append("c.name = %s"); inner_params.append(character)
    inner_where = f"AND {' AND '.join(inner_clauses)}" if inner_clauses else ""

    outer_clauses, outer_params = [], []
    if quest:
        outer_clauses.append("quest LIKE %s"); outer_params.append(f"%{quest}%")
    if zone:
        outer_clauses.append("zone LIKE %s"); outer_params.append(f"%{zone}%")
    if npc:
        outer_clauses.append("npc LIKE %s"); outer_params.append(f"%{npc}%")
    outer_where = f"WHERE {' AND '.join(outer_clauses)}" if outer_clauses else ""

    sql = (
        # zone/npc aren't stated on the quest-completion line itself --
        # correlate against whichever zone_change/hail happened most
        # recently before it for that character (same technique /zones
        # already uses). npc is a best-effort "who was I probably
        # talking to" via the last NPC you hailed, not a guaranteed turn-in
        # target -- quest chains can involve hailing several NPCs before
        # the actual completion.
        "SELECT * FROM ("
        "  SELECT ev.ts, c.name AS character_name, g.code AS game, ev.target_name AS quest, "
        "    JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.reward')) AS reward, "
        f"    {_ZONE_LOOKUP_EXPR} AS zone, "
        "    (SELECT h.target_name FROM events h WHERE h.event_type='hail' "
        "       AND h.character_id=ev.character_id AND h.ts<=ev.ts ORDER BY h.ts DESC LIMIT 1) AS npc "
        "  FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
        f"  WHERE ev.event_type='quest' {inner_where}"
        ") t "
        f"{outer_where} ORDER BY ts DESC"
    )

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, inner_params + outer_params)
            return cur.fetchall()
    finally:
        conn.close()


def _correlate_task_updates(game, character=""):
    # task_updated (see parsers/eq.py) fires with no detail of its own, but
    # confirmed real (eqlog_Cheerfulish_povar.txt, checked line-by-line):
    # every task_updated shares its exact (second-resolution) ts with either
    # a "You have slain <mob>!" (event_type death, source_name "You") or a
    # "--You have looted ...--" (event_type loot) line for that same
    # character -- never both being wrong, but sometimes more than one
    # candidate ties on ts (a burst of kills/loots in the same second), so
    # line_no proximity breaks the tie. Deliberately NOT correlating by
    # "nearest in time" across seconds -- confirmed real that some
    # task_updated lines (assignment-adjacent, or other non-kill/loot
    # triggers like hailing an NPC) have no same-second kill/loot at all, and
    # guessing a distant one would be worse than leaving it unmatched.
    inner_clauses, inner_params = ["g.code = %s"], [game]
    if character:
        inner_clauses.append("c.name = %s"); inner_params.append(character)
    inner_where = f"AND {' AND '.join(inner_clauses)}"

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.character_id, ev.target_name AS task, ev.ts, ev.line_no "
                "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                f"WHERE ev.event_type='task_updated' {inner_where}",
                inner_params,
            )
            updates = list(cur.fetchall())

            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.line_no, ev.event_type, ev.target_name, ev.amount "
                "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                # EQ Legends adds two more, both confirmed real (2026-11-07): a
                # completed trade (a turn-in -- "You complete the trade with
                # X.") and the pickup itself (steps you'd already done
                # complete on the spot, in a burst right after it).
                f"WHERE (ev.event_type IN ('loot','trade_complete','task_assigned') "
                f"OR (ev.event_type='death' AND ev.source_name='You')) {inner_where}",
                inner_params,
            )
            triggers = cur.fetchall()
    finally:
        conn.close()

    triggers_by_key = {}
    for t in triggers:
        triggers_by_key.setdefault((t["character_id"], t["ts"]), []).append(t)

    for u in updates:
        candidates = [t for t in triggers_by_key.get((u["character_id"], u["ts"]), [])
                      if t["event_type"] != "task_assigned" or t["target_name"] == u["task"]]
        if not candidates:
            u["trigger"] = None
            continue
        best = min(candidates, key=lambda t: abs(t["line_no"] - u["line_no"]))
        if best["event_type"] == "death":
            u["trigger"] = f'slain {best["target_name"]}'
        elif best["event_type"] == "trade_complete":
            u["trigger"] = f'turned in to {best["target_name"]}'
        elif best["event_type"] == "task_assigned":
            u["trigger"] = "done on pickup"
        else:
            qty = best["amount"] or 1
            u["trigger"] = f'looted {best["target_name"]}' if qty == 1 else f'looted {qty} {best["target_name"]}'
    return updates


def _compute_tasks(game, character="", task="", npc="", zone=""):
    # Live EQ's structured "Tasks" system (task_assigned/task_reward, see
    # parsers/eq.py) -- distinct from /quests/{game}'s dialogue transcript.
    # Neither the assignment nor the reward line names an NPC or zone, so
    # both are correlated the same way /quests already does: zone via
    # whichever zone_change happened most recently before the assignment,
    # npc via whichever NPC most recently spoke (npc_dialogue, not hail --
    # the NPC's own line is what actually explains/hands out the task)
    # before it. reward_at is the nearest task_reward for that same
    # character+task name at or after the assignment -- known gap: a
    # sub-task's reward can be granted under a different name than the task
    # was assigned under (confirmed real: assigned 'Achievements', reward
    # granted for 'Mastering Achievements'), so that reward won't link back
    # to its assignment here; it's not dropped from the game, just from
    # this correlation.
    inner_clauses, inner_params = ["g.code = %s"], [game]
    if character:
        inner_clauses.append("c.name = %s"); inner_params.append(character)
    inner_where = f"AND {' AND '.join(inner_clauses)}"

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            # Unfiltered by task/npc/zone -- those apply in Python below,
            # after correlation, the same way the outer SQL WHERE used to
            # apply after the subquery-correlated inner SELECT. Also doubles
            # as the window-boundary source a few lines down (every
            # assignment of that character+task, not just ones surviving the
            # task/npc/zone filter, or a narrow search could cut a window
            # short and misattach an update to the wrong assignment).
            cur.execute(
                "SELECT ev.character_id AS character_id, ev.ts AS assigned_at, ev.line_no, "
                "c.name AS character_name, ev.target_name AS task "
                "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                f"WHERE ev.event_type='task_assigned' {inner_where}",
                inner_params,
            )
            all_assignments = list(cur.fetchall())

            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.source_name "
                "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                f"WHERE ev.event_type='npc_dialogue' {inner_where}",
                inner_params,
            )
            npc_dialogue_rows = cur.fetchall()

            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.line_no, ev.target_name AS task, "
                "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.item')) AS item "
                "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                f"WHERE ev.event_type='task_reward' {inner_where}",
                inner_params,
            )
            reward_rows = cur.fetchall()
    finally:
        conn.close()

    zone_at = _fetch_zone_at(game, character)

    # npc: most recent npc_dialogue.source_name at/before assigned_at, per
    # character -- same bisect technique as zone_at, replacing what used to
    # be a correlated subquery evaluated once per task_assigned row.
    npc_pairs_by_char: dict = {}
    for r in npc_dialogue_rows:
        npc_pairs_by_char.setdefault(r["character_id"], []).append((r["ts"], r["source_name"]))
    for pairs in npc_pairs_by_char.values():
        pairs.sort(key=lambda p: p[0])
    npc_ts_by_char = {cid: [ts for ts, _ in pairs] for cid, pairs in npc_pairs_by_char.items()}

    def npc_at(character_id, ts):
        pairs = npc_pairs_by_char.get(character_id)
        if not pairs:
            return None
        i = bisect.bisect_right(npc_ts_by_char[character_id], ts) - 1
        return pairs[i][1] if i >= 0 else None

    # reward: the first task_reward for the same (character, task) after the
    # assignment and before that task's next assignment.
    # Positions are (ts, line_no), not ts alone: a repeatable task's reward
    # and its next pickup land in the same second (confirmed real, EQL's
    # "Something is Wrrrong": update, reward, then assigned again), and only
    # line order says which run the reward and that update belong to.
    def pos(ts, line_no):
        return (ts, line_no or 0)

    rewards_by_key: dict = {}
    for r in reward_rows:
        rewards_by_key.setdefault((r["character_id"], r["task"]), []).append((pos(r["ts"], r["line_no"]), r))
    for lst in rewards_by_key.values():
        lst.sort(key=lambda x: x[0])

    windows = {}  # (character_id, task) -> sorted assignment positions
    for a in all_assignments:
        windows.setdefault((a["character_id"], a["task"]), []).append(pos(a["assigned_at"], a["line_no"]))
    for lst in windows.values():
        lst.sort()

    def window_end(r):
        starts = windows.get((r["character_id"], r["task"]), [])
        i = bisect.bisect_right(starts, pos(r["assigned_at"], r["line_no"]))
        return starts[i] if i < len(starts) else None

    for r in all_assignments:
        r["zone"] = zone_at(r["character_id"], r["assigned_at"])
        r["npc"] = npc_at(r["character_id"], r["assigned_at"])
        start, end = pos(r["assigned_at"], r["line_no"]), window_end(r)
        reward = next((rw for p, rw in rewards_by_key.get((r["character_id"], r["task"]), [])
                       if p > start and (end is None or p < end)), None)
        r["reward_at"] = reward["ts"] if reward else None
        r["reward_item"] = reward["item"] if reward else None

    rows = all_assignments
    if task:
        needle = task.lower()
        rows = [r for r in rows if needle in (r["task"] or "").lower()]
    if npc:
        needle = npc.lower()
        rows = [r for r in rows if needle in (r["npc"] or "").lower()]
    if zone:
        needle = zone.lower()
        rows = [r for r in rows if needle in (r["zone"] or "").lower()]
    rows.sort(key=lambda r: (r["assigned_at"], r["line_no"] or 0), reverse=True)

    updates = _correlate_task_updates(game, character)
    updates_by_key = {}
    for u in updates:
        updates_by_key.setdefault((u["character_id"], u["task"]), []).append(u)

    for r in rows:
        start, end = pos(r["assigned_at"], r["line_no"]), window_end(r)
        r["updates"] = sorted(
            (u for u in updates_by_key.get((r["character_id"], r["task"]), [])
             if start <= pos(u["ts"], u["line_no"]) and (end is None or pos(u["ts"], u["line_no"]) < end)),
            key=lambda u: pos(u["ts"], u["line_no"]),
        )

    return rows


_CURRENCY_TEXT_RE = re.compile(r"^[\d,]+\s*(platinum|gold|silver|copper)\b", re.IGNORECASE)


_CHATTER_EXCLUDED_NPCS = {"voidling"}  # the raid encounter generator, not a real dialogue NPC


def _is_chatter_excluded_npc(name):
    lower = name.lower()
    if lower in _CHATTER_EXCLUDED_NPCS:
        return True
    # Translocators just move you between zones (see _compute_zone_translocators,
    # which surfaces that as its own zone-connection method) -- hailing one
    # isn't real quest dialogue.
    return lower.startswith("translocator ")


def _is_test_dummy(name):
    # Overseer Rael's sparring-partner NPCs (confirmed real, 2026-08-24:
    # Rael's own npc_dialogue lists 15 valid levels -- "[10], [15], [20],
    # ..., [70]" -- spawned as "Test <spelled-out level>", e.g. "Test
    # Fifty"/"Test Seventy", both confirmed real in the events table).
    # Prefix-matched rather than hardcoding all 15 name variants -- robust
    # to Rael's list changing, and "Test " (with the trailing space) doesn't
    # collide with any real name in the data (e.g. "Testimony of Truth" has
    # no space after "Test", so it's untouched). These have artificial
    # unlimited HP for testing, so they're excluded wherever NPC health/
    # level/rare stats get aggregated -- otherwise they'd skew a zone's
    # level range or show up as meaningless "NPCs" on a Zone Info page.
    return bool(name) and name.startswith("Test ")


def _compute_dialogue(game, character="", npc="", zone="", exclude_chatter=False):
    # Classic EQ quests aren't structured turn-ins like EQ2's -- they're
    # branching NPC dialogue (bracketed [keywords] you echo back) plus
    # whatever you're handed in return. There's no logged "give item to
    # NPC" action at all (confirmed empty across a 425k-line real log), so
    # this can't produce a single "quest completed" row the way EQ2's does;
    # instead it's a flat chronological transcript of hail/say/npc_dialogue/
    # reward events, filterable by npc/zone, so a real dialogue tree emerges
    # from repeated visits over time. zone is correlated the same way
    # /loot already does.
    inner_clauses, inner_params = ["g.code = %s"], [game]
    if character:
        inner_clauses.append("c.name = %s"); inner_params.append(character)
    inner_where = f"AND {' AND '.join(inner_clauses)}"

    def branch(event_type, npc_expr, text_expr):
        return (
            "SELECT ev.character_id AS character_id, ev.ts, c.name AS character_name, ev.event_type AS kind, "
            f"{npc_expr} AS npc, {text_expr} AS text, ev.amount AS amount "
            "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
            f"WHERE ev.event_type='{event_type}' {inner_where}"
        )

    branches = [
        branch("hail", "ev.target_name", "NULL"),
        branch("say", "NULL", "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.text'))"),
        branch("npc_dialogue", "ev.source_name", "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.text'))"),
        branch("reward", "ev.source_name", "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.text'))"),
        # "You offered 1 Letter For Doug to Doug." -- the actual turn-in
        # action (see h_item_offer); item name lives in extra, qty in amount.
        branch("item_offer", "ev.target_name", "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.item'))"),
        # "You complete the trade with Doug." -- no text of its own, just a
        # marker that an offer succeeded.
        branch("trade_complete", "ev.target_name", "NULL"),
    ]
    sql = "SELECT * FROM (" + " UNION ALL ".join(branches) + ") t ORDER BY character_name, ts"

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, inner_params * len(branches))
            # pymysql's fetchall() returns () for zero rows but a list for
            # one-or-more -- list() here so the `rows + reward_extras` below
            # doesn't blow up on any NPC with no dialogue lines at all (i.e.
            # most plain combat mobs).
            rows = list(cur.fetchall())

            # zone can no longer be a SQL column selected per-branch above
            # (see _fetch_zone_at) -- resolved once via bisect instead of a
            # correlated subquery embedded in each of the 6 UNION branches.
            # Confirmed real (2026-09-07): that was 19s on /quests/eql with
            # no character filter at all -- six unfiltered correlated scans
            # over the whole events table.
            zone_at = _fetch_zone_at(game, character)
            for r in rows:
                r["zone"] = zone_at(r["character_id"], r["ts"])

            # npc/zone filters -- applied here in Python (zone has to be,
            # now that it's not a SQL column; npc moved alongside it for one
            # consistent filtering step) before any of the trade-reward/
            # dedup/chatter logic below, same as the outer SQL WHERE used to
            # run before any of that.
            if npc:
                needle = npc.lower()
                rows = [r for r in rows if r["npc"] and needle in r["npc"].lower()]
            if zone:
                needle = zone.lower()
                rows = [r for r in rows if needle in (r["zone"] or "").lower()]

            # The reward for a trade isn't always the currency-from-npc
            # `reward` event -- confirmed real: the one trade in the log
            # (Doug/Letter For Doug) paid out as a plain XP gain instead,
            # with no `reward` event at all. Rewards can also be a faction
            # adjustment, or several of these at once (XP + faction + a
            # `reward` row, all for the same trade). None of those carry an
            # npc of their own, so they're fetched separately (scoped only
            # by character/game, not npc/zone -- those filters already ran
            # above) and matched to the nearest trade_complete within
            # TRADE_REWARD_WINDOW_S for the same character.
            exp_rows = faction_rows = []
            if any(r["kind"] == "trade_complete" for r in rows):
                cur.execute(
                    "SELECT c.name AS character_name, ev.ts, JSON_EXTRACT(ev.extra,'$.percent') AS percent "
                    "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                    f"WHERE ev.event_type='exp' {inner_where}",
                    inner_params,
                )
                exp_rows = cur.fetchall()
                cur.execute(
                    "SELECT c.name AS character_name, ev.ts, ev.target_name AS faction, ev.amount AS delta "
                    "FROM events ev JOIN games g ON ev.game_id=g.id JOIN characters c ON ev.character_id=c.id "
                    f"WHERE ev.event_type='faction' {inner_where}",
                    inner_params,
                )
                faction_rows = cur.fetchall()
    finally:
        conn.close()

    TRADE_REWARD_WINDOW_S = 10  # the one confirmed real trade paid its XP
    # in the same second as "You complete the trade..."; generous margin
    # against timing jitter without reaching into unrelated combat XP/faction.

    # Matching every trade_complete against every exp/faction row (both
    # unfiltered by npc/zone, and -- since this app is usually one
    # character's whole history -- effectively all under one character
    # name) was an O(trade_complete x (exp+faction)) nested loop: confirmed
    # real, 2026-09-07, 742 trade_completes x ~14.5k exp+faction rows (all
    # one character) was ~10.8M comparisons, ~3.7s of /quests/eql's
    # remaining time even after the zone-lookup fix above. Grouped by
    # character and sorted by ts here so each trade_complete only bisects
    # into its own character's window instead of scanning every row.
    def _by_char_sorted_ts(table):
        by_char: dict = {}
        for r in table:
            by_char.setdefault(r["character_name"], []).append(r)
        for lst in by_char.values():
            lst.sort(key=lambda r: r["ts"])
        return by_char, {name: [r["ts"] for r in lst] for name, lst in by_char.items()}

    exp_by_char, exp_ts_by_char = _by_char_sorted_ts(exp_rows)
    faction_by_char, faction_ts_by_char = _by_char_sorted_ts(faction_rows)
    window = timedelta(seconds=TRADE_REWARD_WINDOW_S)

    def _within_window(rows_by_char, ts_by_char, character_name, center_ts):
        ts_list = ts_by_char.get(character_name)
        if not ts_list:
            return []
        lo = bisect.bisect_left(ts_list, center_ts - window)
        hi = bisect.bisect_right(ts_list, center_ts + window)
        return rows_by_char[character_name][lo:hi]

    reward_extras = []
    for tc in (r for r in rows if r["kind"] == "trade_complete"):
        for er in _within_window(exp_by_char, exp_ts_by_char, tc["character_name"], tc["ts"]):
            reward_extras.append({
                "ts": er["ts"], "character_name": tc["character_name"], "kind": "exp",
                "npc": tc["npc"], "zone": tc["zone"],
                "text": (f'{_json_float(er["percent"]):.3g}% experience' if _json_float(er["percent"]) is not None
                         else "experience"), "amount": None,
            })
        for fr in _within_window(faction_by_char, faction_ts_by_char, tc["character_name"], tc["ts"]):
            sign = "+" if fr["delta"] >= 0 else ""
            reward_extras.append({
                "ts": fr["ts"], "character_name": tc["character_name"], "kind": "faction",
                "npc": tc["npc"], "zone": tc["zone"],
                "text": f'{fr["faction"]} {sign}{fr["delta"]}', "amount": None,
            })
    rows = sorted(rows + reward_extras, key=lambda r: (r["character_name"], r["ts"]))

    # Collapse repeats of the exact same line (everything but ts) -- e.g. a
    # generic mob's canned bark ("A grikbar kobold says, 'Grrrrr...'")
    # showing up dozens of times is noise, not a new dialogue-tree branch.
    # Rows are already ordered by character_name, ts, so the first time a
    # key is seen is its earliest occurrence; keep that one.
    seen = set()
    deduped = []
    for r in rows:
        # npc lowered in the key -- same sentence-position casing variance
        # as elsewhere (a no-article NPC's name can be capitalized or not
        # depending on where in the sentence it landed), so two otherwise-
        # identical lines shouldn't dodge dedup just because of that.
        key = (r["character_name"], r["kind"], (r["npc"] or "").lower(), r["zone"], r["text"], r["amount"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(r)
    rows = deduped

    if exclude_chatter:
        # /quests wants to hide pure ambient chatter (a generic mob's bark
        # with no [bracketed] keyword and no reward attached) -- that data
        # isn't lost, it's just not quest-relevant enough for the aggregate
        # transcript; it's still on that NPC's own /npcs page (which calls
        # _compute_dialogue without this flag). Qualification is per-NPC,
        # not per-line: once an NPC has shown even one bracketed line or a
        # reward, ALL of that NPC's rows here are kept (including the hail/
        # say around it) so the surrounding conversation still reads in
        # context, rather than showing isolated bracketed lines with no
        # setup. "say" rows have no npc attribution in this data model (the
        # log doesn't say who you were replying to) and so never qualify on
        # their own, same as npc_detail's existing npc-filtered view.
        # Grouped case-insensitively -- e.g. a no-article NPC's reward line
        # (npc from a mid-sentence target, naturally lowercase) and its own
        # dialogue line (npc from source_name, always sentence-initial so
        # always capitalized) are the same real NPC but different raw
        # casing; without this, one could qualify the NPC into quest_npcs
        # while the other silently fails the membership check below.
        quest_npcs = {
            r["npc"].lower() for r in rows
            if r["npc"] and (
                r["kind"] in ("reward", "item_offer", "trade_complete")
                or (r["kind"] == "npc_dialogue" and r["text"] and "[" in r["text"])
            )
            and not _is_chatter_excluded_npc(r["npc"])
        }
        rows = [r for r in rows if r["npc"] and r["npc"].lower() in quest_npcs]

    # A reward whose text doesn't read as a currency amount is (once bare
    # item-reward parsing exists -- see h_npc_reward's known gaps) an item
    # name, worth linking to the loot report so you can see every mob/zone
    # that item drops from elsewhere, rather than tracking that separately.
    for r in rows:
        r["loot_link"] = None
        if r["kind"] == "reward" and r["text"] and not _CURRENCY_TEXT_RE.match(r["text"]):
            r["loot_link"] = f"/loot/{game}?item={quote(r['text'])}"
    return rows


QUESTS_RECENT_LIMIT = 20  # anything deeper than this is what npc/character/zone
# search is for -- keeps this page a quick recent-activity glance rather than
# an ever-growing full history.


@app.get("/quests/eql", response_class=HTMLResponse)
def quests_report_eql(request: Request, character: str = "", npc: str = "", zone: str = ""):
    rows = _compute_dialogue("eql", character, npc, zone, exclude_chatter=True)
    truncated = len(rows) > QUESTS_RECENT_LIMIT
    rows = sorted(rows, key=lambda r: r["ts"])[-QUESTS_RECENT_LIMIT:]
    return templates.TemplateResponse(request, "dialogue.html", {
        "rows": rows, "game": "eql", "game_label": "EQ Legends",
        "unresolved_zone_starts": _unresolved_zone_starts("eql"),
        "filters": {"character": character, "npc": npc, "zone": zone},
        "truncated": truncated, "limit": QUESTS_RECENT_LIMIT,
    })


@app.get("/quests/eq", response_class=HTMLResponse)
def quests_report_eq(request: Request, character: str = "", npc: str = "", zone: str = ""):
    rows = _compute_dialogue("eq", character, npc, zone, exclude_chatter=True)
    truncated = len(rows) > QUESTS_RECENT_LIMIT
    rows = sorted(rows, key=lambda r: r["ts"])[-QUESTS_RECENT_LIMIT:]
    return templates.TemplateResponse(request, "dialogue.html", {
        "rows": rows, "game": "eq", "game_label": "EverQuest",
        "unresolved_zone_starts": _unresolved_zone_starts("eq"),
        "filters": {"character": character, "npc": npc, "zone": zone},
        "truncated": truncated, "limit": QUESTS_RECENT_LIMIT,
    })


@app.get("/tasks/eql", response_class=HTMLResponse)
def tasks_report_eql(request: Request, character: str = "", task: str = "", npc: str = "", zone: str = ""):
    rows = _compute_tasks("eql", character, task, npc, zone)
    return templates.TemplateResponse(request, "tasks.html", {
        "rows": rows, "game": "eql", "game_label": "EQ Legends",
        "unresolved_zone_starts": _unresolved_zone_starts("eql"),
        "filters": {"character": character, "task": task, "npc": npc, "zone": zone},
    })


@app.get("/tasks/eq", response_class=HTMLResponse)
def tasks_report_eq(request: Request, character: str = "", task: str = "", npc: str = "", zone: str = ""):
    rows = _compute_tasks("eq", character, task, npc, zone)
    return templates.TemplateResponse(request, "tasks.html", {
        "rows": rows, "game": "eq", "game_label": "EverQuest",
        "unresolved_zone_starts": _unresolved_zone_starts("eq"),
        "filters": {"character": character, "task": task, "npc": npc, "zone": zone},
    })


def _compute_zones(game, character="", zone="", start_ts="", end_ts=""):
    # Each zone visit's summary (zone_visits, written as lines are recorded
    # -- facts.py): when you left, your damage/swings/hits/crits and
    # first/last fight there. Kills come from the kill lines kept as history.
    # A visit with no left_at is the character's latest: if the log simply
    # ended (logout, crash), its last line there stands in for when you left.
    clauses, params = ["g.code = %s"], [game]
    if character:
        clauses.append("c.name = %s"); params.append(character)
    if zone:
        clauses.append("zv.zone_name LIKE %s"); params.append(f"%{zone}%")
    if start_ts:
        clauses.append("zv.ts >= %s"); params.append(start_ts)
    if end_ts:
        clauses.append("zv.ts <= %s"); params.append(end_ts)

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT zv.character_id, c.name AS character_name, g.code AS game, zv.zone_name AS zone, "
                "  zv.ts AS entered_at, zv.left_at, zv.last_line_at, zv.first_fight_at, zv.last_fight_at, "
                "  zv.total_damage, zv.swings, zv.landed, zv.crits "
                "FROM zone_visits zv JOIN characters c ON c.id=zv.character_id JOIN games g ON g.id=c.game_id "
                f"WHERE {' AND '.join(clauses)} ORDER BY zv.ts DESC",
                params,
            )
            rows = cur.fetchall()

            # Not just kills you personally landed -- group/raid content means
            # someone else often gets the credit, but the mob still died on
            # your watch. Per-name counts too, bucketed per visit via bisect.
            all_char_ids = sorted({r["character_id"] for r in rows})
            deaths_by_char = {}
            if all_char_ids:
                fmt = ",".join(["%s"] * len(all_char_ids))
                cur.execute(
                    f"SELECT character_id, ts, target_name FROM events "
                    f"WHERE character_id IN ({fmt}) AND event_type='death' AND target_type != 'you' "
                    "ORDER BY character_id, ts",
                    all_char_ids,
                )
                for d in cur.fetchall():
                    deaths_by_char.setdefault(d["character_id"], {"ts": [], "name": []})
                    deaths_by_char[d["character_id"]]["ts"].append(d["ts"])
                    deaths_by_char[d["character_id"]]["name"].append(d["target_name"])
    finally:
        conn.close()

    for r in rows:
        d = deaths_by_char.get(r["character_id"], {"ts": [], "name": []})
        lo = bisect.bisect_left(d["ts"], r["entered_at"])
        r["kills"] = (bisect.bisect_left(d["ts"], r["left_at"]) if r["left_at"] else len(d["ts"])) - lo
        hi = bisect.bisect_right(d["ts"], r["left_at"]) if r["left_at"] else len(d["ts"])
        counts = {}
        for name in d["name"][lo:hi]:
            counts[name] = counts.get(name, 0) + 1
        r["npc_kills"] = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)

        total_damage = float(r["total_damage"] or 0)
        r["total_damage"] = total_damage
        r["left_at_estimated"] = False
        last_line = r.pop("last_line_at")
        if r["left_at"] is None and last_line and last_line > r["entered_at"]:
            r["left_at"] = last_line
            r["left_at_estimated"] = True
        if r["entered_at"] and r["left_at"]:
            r["duration_min"] = round((r["left_at"] - r["entered_at"]).total_seconds() / 60, 1)
        else:
            r["duration_min"] = None
        if r["first_fight_at"] and r["last_fight_at"]:
            span = (r["last_fight_at"] - r["first_fight_at"]).total_seconds()
            r["dps"] = round(total_damage / span, 1) if span > 0 else total_damage
        else:
            r["dps"] = None
        r["hit_pct"] = round(r["landed"] / r["swings"] * 100, 1) if r["swings"] else None
        r["crit_pct"] = round(r["crits"] / r["landed"] * 100, 1) if r["landed"] else None

    return rows


@app.get("/zones/eql", response_class=HTMLResponse)
def zones_report_eql(request: Request, character: str = "", zone: str = "", start_ts: str = "", end_ts: str = ""):
    searched = bool(character or zone or start_ts or end_ts)
    rows = _compute_zones("eql", character, zone, start_ts, end_ts) if searched else []
    return templates.TemplateResponse(request, "zones.html", {
        "rows": rows, "game": "eql", "game_label": "EQ Legends",
        "filters": {"character": character, "zone": zone, "start_ts": start_ts, "end_ts": end_ts},
        "searched": searched,
    })


@app.get("/zones/eq", response_class=HTMLResponse)
def zones_report_eq(request: Request, character: str = "", zone: str = "", start_ts: str = "", end_ts: str = ""):
    searched = bool(character or zone or start_ts or end_ts)
    rows = _compute_zones("eq", character, zone, start_ts, end_ts) if searched else []
    return templates.TemplateResponse(request, "zones.html", {
        "rows": rows, "game": "eq", "game_label": "EverQuest",
        "filters": {"character": character, "zone": zone, "start_ts": start_ts, "end_ts": end_ts},
        "searched": searched,
    })


# Real gate/origin casts land the resulting zone_change 9-41s later in the
# actual log; anything beyond the window is an unrelated later zone change.
# Defined with the knowledge base, which notes casts on each zone change.
from eq_log_suite.facts import GATE_EXCLUSION_WINDOW_S, GATE_SPELLS  # noqa: E402

# Classic EQ's "Plane of Knowledge Book" -- a static, no-cast zone item found
# in nearly every zone that teleports directly to/from PoK. Only confirmed
# for live EQ so far (not EQL/EQ2, hence keyed by game rather than a bare
# constant); a PoK-involved transition with no spell_cast in the preceding
# GATE_EXCLUSION_WINDOW_S is assumed to be a book trip, per the user's own
# framing -- there's no distinguishing log text for "clicked a book" beyond
# that absence.
POK_ZONE_BY_GAME = {"eq": "The Plane of Knowledge"}


def _base_zone_expr(alias="ev"):
    # Every zone_change event already carries base_zone/tier/solo in its own
    # `extra` (see parse_zone_tier() in eq_legends.py) -- this correlates any
    # OTHER event (con, npc_dialogue, loot, ...) to whichever zone_change
    # happened most recently before it, same "most recent prior row"
    # technique as _ZONE_LOOKUP_EXPR, but resolving to the base zone name
    # (e.g. "Permafrost Keep") rather than the raw tiered string (e.g.
    # "Permafrost Keep 4 (Refined)") so instance variants of the same zone
    # aggregate together on the Zone Info pages.
    return (
        "(SELECT JSON_UNQUOTE(JSON_EXTRACT(z.extra,'$.base_zone')) FROM events z "
        f"WHERE z.event_type='zone_change' AND z.character_id={alias}.character_id "
        f"AND z.ts<={alias}.ts ORDER BY z.ts DESC LIMIT 1)"
    )


def _tier_expr(alias="ev"):
    # Same correlated "most recent zone_change" lookup as _base_zone_expr,
    # for tier only -- used by _compute_npc_detail's loot-tier breakdown,
    # which _zone_window_where's per-zone time-window approach doesn't fit
    # (there's no single zone to window; it's one NPC's loot across
    # whichever zones/tiers it's been looted in). Left as a correlated
    # subquery rather than converted to the bisect pattern: unlike the zone
    # detail page (which correlated ~27k zone-wide rows against the whole
    # events table), every caller here scopes by source_name first via
    # idx_game_type_source, so the correlation only ever runs over one
    # NPC's own events -- confirmed real (2026-09-22): 0.08s for a
    # 64-loot-row NPC (Phinigel Autropos), 0.62s for the single worst case
    # in eql's data (a fire giant warrior, 507 loot rows). Not the same bug
    # as [[feedback-correlated-subquery-per-row-not-per-group]].
    return (
        "(SELECT JSON_EXTRACT(z.extra,'$.tier') FROM events z "
        f"WHERE z.event_type='zone_change' AND z.character_id={alias}.character_id "
        f"AND z.ts<={alias}.ts ORDER BY z.ts DESC LIMIT 1)"
    )


def _zone_window_where(game, zone, tier="all", solo="any", alias="ev"):
    """A (where_sql, params) fragment matching events that happened in
    `zone` -- optionally narrowed to one tier/solo variant -- expressed as
    per-character time windows resolved in Python from a single bulk
    zone_change fetch, instead of correlating every candidate row back to
    its most recent zone_change in SQL (_base_zone_expr(), plus the two
    matching tier/solo subqueries this replaced).

    Confirmed real (2026-09-22): /zoneinfo/eql/detail?zone=Kedge Keep took
    51s, 46s of it inside two queries that ran those correlated subqueries
    once per candidate row. The subquery is the trap even though it looks
    indexed: idx_char_ts seeks straight to the character's rows at or
    before ev.ts, but nothing indexes event_type within that, so each of
    the ~27k con/npc_dialogue/death/loot rows scans backwards through that
    character's whole history (2.3M melee rows, for eql) to find the one
    zone_change. Cost scales with total logged events, not with the zone --
    every zone, real or nonexistent, took the same ~50s. Same root cause
    and fix as [[feedback-correlated-subquery-per-row-not-per-group]],
    already applied in _compute_zone_list/_fetch_zone_at; doing it as a
    WHERE fragment rather than a Python-side filter keeps every caller's
    GROUP BY/aggregation in SQL untouched. 32.2s -> 0.09s for the NPC
    query, 51s -> 1.3s for the page.

    Each matching zone_change opens a window running until that character's
    next zone_change of any kind (or forever, for their most recent one);
    adjacent windows are merged, so the fragment stays small -- 55 Kedge
    Keep visits collapse to 27 windows.
    """
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.extra "
                "FROM events ev JOIN games g ON ev.game_id=g.id "
                "WHERE ev.event_type='zone_change' AND g.code=%s "
                "ORDER BY ev.character_id, ev.ts",
                (game,),
            )
            zone_changes = cur.fetchall()
    finally:
        conn.close()

    by_char: dict = {}
    for r in zone_changes:
        by_char.setdefault(r["character_id"], []).append(r)

    windows = []  # (character_id, start_ts, end_ts or None)
    for character_id, changes in by_char.items():
        for i, r in enumerate(changes):
            extra = json.loads(r["extra"]) if r["extra"] else {}
            if extra.get("base_zone") != zone:
                continue
            # Mirrors the COALESCE(..., 0) / COALESCE(..., false) the SQL
            # tier/solo comparisons used: a zone_change with no tier/solo
            # in its extra is the plain, non-solo tier 0 version of the zone.
            if tier != "all" and (extra.get("tier") or 0) != int(tier):
                continue
            # Doing the solo test here also fixes it. COALESCE() strips
            # JSON_EXTRACT's JSON typing down to a plain string (same trap
            # as MAX() in the NPC query below, verified: COALESCE(
            # JSON_EXTRACT('{"solo":true}','$.solo'), false) is the *string*
            # 'true'), and pymysql sends a Python bool as 1/0 -- so the old
            # `COALESCE(solo_expr, false) = %s` compared 'true'/'false'
            # against 1/0 numerically, and both sides of that cast to 0.
            # Solo-only therefore matched nothing at all and Group-only
            # matched everything. The tier filter escaped it because
            # COALESCE('4', 0) = 4 still compares numerically true.
            if solo != "any" and bool(extra.get("solo")) != (solo == "1"):
                continue
            end = changes[i + 1]["ts"] if i + 1 < len(changes) else None
            if windows and windows[-1][0] == character_id and windows[-1][2] == r["ts"]:
                windows[-1] = (character_id, windows[-1][1], end)
            else:
                windows.append((character_id, r["ts"], end))

    if not windows:
        return "0", []

    clauses, params = [], []
    for character_id, start, end in windows:
        if end is None:
            clauses.append(f"({alias}.character_id=%s AND {alias}.ts>=%s)")
            params += [character_id, start]
        else:
            clauses.append(f"({alias}.character_id=%s AND {alias}.ts>=%s AND {alias}.ts<%s)")
            params += [character_id, start, end]
    return "(" + " OR ".join(clauses) + ")", params


def _compute_zone_list(game):
    # From the knowledge base (facts.py), per base zone over all tiers:
    # level range = the cons of mobs fought somewhere (mob_facts.fought --
    # quest-givers/vendors are often far above what you fight there), npcs
    # seen = conned or spoke here, rare mobs = a con here said rare. Zones =
    # every zone you've entered (zone_visits). Names that differ only in
    # capitalization count once.
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT zv.base_zone AS zone FROM zone_visits zv "
                "JOIN characters c ON c.id=zv.character_id JOIN games g ON g.id=c.game_id "
                "WHERE g.code=%s AND zv.base_zone != '' ORDER BY zv.base_zone",
                (game,),
            )
            zones = [r["zone"] for r in cur.fetchall()]
            cur.execute(
                "SELECT f.base_zone AS zone, "
                "  MIN(CASE WHEN fought.npc IS NOT NULL THEN f.level_min END) AS level_min, "
                "  MAX(CASE WHEN fought.npc IS NOT NULL THEN f.level_max END) AS level_max, "
                "  COUNT(DISTINCT CASE WHEN f.cons>0 OR f.dialogue_lines>0 THEN LOWER(f.npc) END) AS npc_count, "
                "  COUNT(DISTINCT CASE WHEN f.rare=1 THEN LOWER(f.npc) END) AS rare_count "
                "FROM mob_facts f JOIN games g ON g.id=f.game_id "
                "LEFT JOIN (SELECT DISTINCT game_id, npc FROM mob_facts WHERE fought=1) fought "
                "  ON fought.game_id=f.game_id AND fought.npc=f.npc "
                "WHERE g.code=%s GROUP BY f.base_zone",
                (game,),
            )
            stats = {r["zone"].lower(): r for r in cur.fetchall()}
            cur.execute("SELECT zone, level_min_override, level_max_override, note FROM zone_info")
            overrides = {r["zone"]: r for r in cur.fetchall()}
    finally:
        conn.close()

    rows = []
    for zone in zones:
        st = stats.get(zone.lower()) or {}
        override = overrides.get(zone)
        level_min, level_max = st.get("level_min"), st.get("level_max")
        if override:
            if override["level_min_override"] is not None:
                level_min = override["level_min_override"]
            if override["level_max_override"] is not None:
                level_max = override["level_max_override"]
        rows.append({
            "zone": zone,
            "level_min": level_min,
            "level_max": level_max,
            "npc_count": st.get("npc_count") or 0,
            "rare_count": st.get("rare_count") or 0,
            "note": override["note"] if override else None,
        })
    return rows


def _translocator_routes(game):
    """Raw (translocator, character_id, from_zone, to_zone, hail_ts,
    zone_ts) rows: a hail directed at an NPC named "Translocator ..."
    followed by a zone_change within GATE_EXCLUSION_WINDOW_S for that same
    character -- confirmed real (12-19s gaps for every real translocator
    hail in the log, well within that window). Translocators offer a menu
    of destinations in their own dialogue text ("[travel to Ocean of
    Tears]", "[Qeynos]", ...), but that flavor text doesn't reliably match
    the canonical zone names used everywhere else here (e.g. "Qeynos" isn't
    itself a real zone -- "North Qeynos"/"South Qeynos" are), so this uses
    the same real zone_change correlation as everything else instead of
    parsing the dialogue, same as _compute_zone_connections's gate-cast
    exclusion. Shared by _compute_zone_translocators (for display) and
    _compute_zone_connections (to exclude these from the walkable-
    connection graph -- a translocator ride isn't a walkable path either).
    """
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.target_name AS translocator, "
                f"{_base_zone_expr()} AS from_zone "
                "FROM events ev JOIN games g ON ev.game_id=g.id "
                "WHERE ev.event_type='hail' AND g.code=%s AND ev.target_name LIKE %s",
                (game, "Translocator %"),
            )
            hails = cur.fetchall()

            cur.execute(
                "SELECT ev.character_id, ev.ts, "
                "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.base_zone')) AS zone "
                "FROM events ev JOIN games g ON ev.game_id=g.id "
                "WHERE ev.event_type='zone_change' AND g.code=%s",
                (game,),
            )
            zone_changes = cur.fetchall()
    finally:
        conn.close()

    zc_by_char = {}
    for zc in zone_changes:
        zc_by_char.setdefault(zc["character_id"], []).append(zc)
    for lst in zc_by_char.values():
        lst.sort(key=lambda r: r["ts"])

    routes = []
    for h in hails:
        for zc in zc_by_char.get(h["character_id"], []):
            gap = (zc["ts"] - h["ts"]).total_seconds()
            if gap < 0:
                continue
            if gap <= GATE_EXCLUSION_WINDOW_S:
                routes.append({
                    "translocator": h["translocator"], "character_id": h["character_id"],
                    "from_zone": h["from_zone"], "to_zone": zc["zone"],
                    "hail_ts": h["ts"], "zone_ts": zc["ts"],
                })
            break  # only the next zone_change after this hail matters
    return routes


def _compute_zone_translocators(game):
    """(translocator, from_zone, to_zone, times, last_seen) -- translocators
    seen standing in from_zone and where hailing them actually sent you,
    aggregated across every confirmed real trip. See _translocator_routes."""
    pairs = {}
    for r in _translocator_routes(game):
        key = (r["translocator"], r["from_zone"], r["to_zone"])
        entry = pairs.setdefault(key, {
            "translocator": r["translocator"], "from_zone": r["from_zone"], "to_zone": r["to_zone"],
            "times": 0, "last_seen": r["hail_ts"],
        })
        entry["times"] += 1
        entry["last_seen"] = max(entry["last_seen"], r["hail_ts"])
    return sorted(pairs.values(), key=lambda r: (r["from_zone"] or "", r["translocator"]))


def _zone_transitions(game):
    """(character_id, ts, zone, prev_zone) for every consecutive zone_change
    pair per character where the zone actually changed. Shared by
    _compute_zone_connections and _pok_book_routes -- both need "what
    zone did this transition go from/to", just with different exclusion
    rules layered on top."""
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "WITH zone_seq AS ("
                "  SELECT e.character_id, e.ts, "
                "    JSON_UNQUOTE(JSON_EXTRACT(e.extra,'$.base_zone')) AS zone, "
                "    LAG(JSON_UNQUOTE(JSON_EXTRACT(e.extra,'$.base_zone'))) OVER (PARTITION BY e.character_id ORDER BY e.ts) AS prev_zone, "
                # How soon after your last cast / Gate it came (facts.py notes
                # it on the zone change, since casts aren't stored).
                "    JSON_EXTRACT(e.extra,'$.cast_s_before') AS cast_s_before, "
                "    JSON_EXTRACT(e.extra,'$.gate_s_before') AS gate_s_before "
                "  FROM events e JOIN games g ON e.game_id=g.id "
                "  WHERE e.event_type='zone_change' AND g.code=%s"
                ") "
                "SELECT character_id, ts, zone, prev_zone, cast_s_before, gate_s_before FROM zone_seq "
                "WHERE prev_zone IS NOT NULL AND prev_zone <> zone",
                (game,),
            )
            return cur.fetchall()
    finally:
        conn.close()


def _pok_book_routes(game):
    """Raw (character_id, ts, from_zone, to_zone) transitions classified as a
    PoK Book trip: either side of the transition is POK_ZONE_BY_GAME[game]
    and this character cast no spell at all in the GATE_EXCLUSION_WINDOW_S
    before it (a real Gate/Origin/translocator trip would show a cast or a
    translocator hail -- see _compute_zone_connections -- so absence of any
    cast is what's left to mean "clicked a book"; noted on the zone change as
    cast_s_before when it's recorded -- facts.py). Empty for any game not in
    POK_ZONE_BY_GAME."""
    pok_zone = POK_ZONE_BY_GAME.get(game)
    if not pok_zone:
        return []

    transitions = [
        tr for tr in _zone_transitions(game)
        if tr["zone"] == pok_zone or tr["prev_zone"] == pok_zone
    ]
    if not transitions:
        return []

    routes = []
    for tr in transitions:
        if tr["cast_s_before"] is not None:   # you cast within GATE_EXCLUSION_WINDOW_S before it
            continue
        routes.append({
            "character_id": tr["character_id"], "ts": tr["ts"],
            "from_zone": tr["prev_zone"], "to_zone": tr["zone"],
        })
    return routes


def _compute_pok_books(game):
    """(from_zone, to_zone, times, last_seen) pairs aggregated from
    _pok_book_routes, same shape/role as _compute_zone_translocators."""
    pairs = {}
    for r in _pok_book_routes(game):
        key = (r["from_zone"], r["to_zone"])
        entry = pairs.setdefault(key, {"from_zone": key[0], "to_zone": key[1], "times": 0, "last_seen": r["ts"]})
        entry["times"] += 1
        entry["last_seen"] = max(entry["last_seen"], r["ts"])
    return sorted(pairs.values(), key=lambda r: (r["from_zone"] or "", r["to_zone"] or ""))


def _compute_zone_connections(game):
    """(from_zone, to_zone, times, last_seen) pairs derived from consecutive
    zone_change events per character, excluding any transition where a
    Gate/Origin cast, a translocator hail, or a PoK Book trip from that
    character landed in the GATE_EXCLUSION_WINDOW_S before it -- none of
    those are a walkable connection (translocators and PoK Books each get
    their own section -- see _compute_zone_translocators/_compute_pok_books).
    Both zones are base zones (tiered instance variants collapse together,
    same as _compute_zone_list).

    Whether a Gate/Origin came just before is noted on the zone change
    itself when it's recorded (gate_s_before -- facts.py), since your casts
    aren't stored.
    """
    transitions = _zone_transitions(game)

    translocated_zone_ts = {(r["character_id"], r["zone_ts"]) for r in _translocator_routes(game)}
    book_zone_ts = {(r["character_id"], r["ts"]) for r in _pok_book_routes(game)}

    pairs = {}
    for tr in transitions:
        if (tr["character_id"], tr["ts"]) in translocated_zone_ts:
            continue
        if (tr["character_id"], tr["ts"]) in book_zone_ts:
            continue
        if tr["gate_s_before"] is not None:   # a Gate/Origin within GATE_EXCLUSION_WINDOW_S before it
            continue
        key = (tr["prev_zone"], tr["zone"])
        entry = pairs.setdefault(key, {"from_zone": key[0], "to_zone": key[1], "times": 0, "last_seen": tr["ts"]})
        entry["times"] += 1
        entry["last_seen"] = max(entry["last_seen"], tr["ts"])

    return sorted(pairs.values(), key=lambda r: (r["from_zone"], -r["times"]))


def _zone_quest_history(cur, game, match_where, match_params):
    """(quest_items, completed_trades) for a zone's _zone_window_where
    fragment -- timestamped history, not counts, so from the kept history
    lines (like /quests) rather than the knowledge base."""
    # quest/reward items (non-currency reward text) given by NPCs here
    cur.execute(
        "SELECT ev.source_name AS npc, "
        "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.text')) AS item, ev.ts "
        "FROM events ev JOIN games g ON ev.game_id=g.id "
        f"WHERE ev.event_type='reward' AND g.code=%s AND {match_where} "
        "ORDER BY ev.ts DESC",
        [game] + match_params,
    )
    reward_rows = cur.fetchall()
    quest_items = [r for r in reward_rows if r["item"] and not _CURRENCY_TEXT_RE.match(r["item"])]

    # Completed item turn-ins (item_offer -> trade_complete pairs) --
    # a different signal from the reward-based quest_items above.
    # trade_complete carries no info about what was given, only that
    # an offer succeeded, so items are paired back to whichever
    # item_offer row(s) immediately preceded it for the same NPC
    # (same pairing shape as _compute_dialogue). Confirmed real
    # (Plane of Sky, 2026-08-13): dozens of completed Wind Rune/
    # artifact exchanges with no `reward` event at all -- the
    # reward-only quest_items query above silently missed every one
    # of these, which is what a user noticed as "completed more
    # quests than the loot list accounts for".
    cur.execute(
        "SELECT ev.event_type AS kind, ev.ts, ev.target_name AS npc, "
        "JSON_UNQUOTE(JSON_EXTRACT(ev.extra,'$.item')) AS item "
        "FROM events ev JOIN games g ON ev.game_id=g.id "
        f"WHERE ev.event_type IN ('item_offer','trade_complete') AND g.code=%s AND {match_where} "
        "ORDER BY ev.ts",
        [game] + match_params,
    )
    trade_events = cur.fetchall()
    pending_offers = {}
    completed_trades = []
    for r in trade_events:
        if r["kind"] == "item_offer":
            pending_offers.setdefault(r["npc"], []).append(r["item"])
        else:
            items = pending_offers.pop(r["npc"], [])
            if items:
                # Not "items" -- Jinja's dot-lookup on a dict tries
                # getattr() before __getitem__, and dict already has
                # a real .items() method, so `t.items` in the
                # template silently resolves to that bound method
                # instead of this key (confirmed real: 500 error,
                # "'builtin_function_or_method' object is not
                # iterable" from the |join filter).
                completed_trades.append({"ts": r["ts"], "npc": r["npc"], "items_given": items})
    completed_trades.sort(key=lambda t: t["ts"], reverse=True)

    return quest_items, completed_trades


def _zone_rares(npcs, loot):
    # rare mobs seen here, cross-referenced with their own drops
    # (from the zone's loot rows) per the user's
    # explicit ask to be able to check a rare's drops at a glance.
    # Matched case-insensitively -- same sentence-position
    # capitalization issue as _compute_zone_list's fought_names
    # (e.g. "Orc centurion" vs "orc centurion"), so npcs/loot rows
    # for the same real mob don't fail to cross-reference just
    # because they came from lines with different casing.
    rare_names = {n["npc"] for n in npcs if n["rare"]}
    rares = []
    for name in sorted(rare_names):
        rares.append({
            "npc": name,
            "level": next((n["level"] for n in npcs if n["npc"].lower() == name.lower()), None),
            "drops": [l for l in loot if l["npc"].lower() == name.lower()],
        })

    return rares


def _compute_zone_detail(game, zone, tier="all", solo="any"):
    # From the knowledge base (facts.py): NPCs, loot and ground spawns are
    # summed from the zone's mob_facts/loot_facts/ground_spawn_facts rows for
    # the chosen tier/solo variant; the tier toggle comes from zone_visits.
    # Quest rewards and completed turn-ins are timestamped history, from the
    # kept history lines (_zone_quest_history).
    where, params = ["g.code=%s", "f.base_zone=%s"], [game, zone]
    if tier != "all":
        where.append("f.tier=%s"); params.append(int(tier))
    if solo != "any":
        where.append("f.solo=%s"); params.append(1 if solo == "1" else 0)
    where = " AND ".join(where)

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            # Shaped like the zone_change extras the template was written
            # for: tier as text, solo as 'true'/'false'.
            cur.execute(
                "SELECT DISTINCT zv.tier, zv.tier_label, zv.solo FROM zone_visits zv "
                "JOIN characters c ON c.id=zv.character_id JOIN games g ON g.id=c.game_id "
                "WHERE g.code=%s AND zv.base_zone=%s",
                (game, zone),
            )
            variants = sorted(
                ({"tier": str(v["tier"]), "tier_label": v["tier_label"], "solo": "true" if v["solo"] else "false"}
                 for v in cur.fetchall()),
                key=lambda v: (int(v["tier"]), v["solo"]),
            )

            # NPCs that conned, spoke or died here (not ones only looted or
            # traded with -- as before).
            cur.execute(
                "SELECT f.npc, MAX(f.level_max) AS level, MAX(f.rare) AS rare, MAX(f.named) AS named, MAX(f.raid_class) AS raid_class, "
                "SUM(f.deaths) AS kills, SUM(f.dialogue_lines) AS dialogue_lines "
                "FROM mob_facts f JOIN games g ON g.id=f.game_id "
                f"WHERE {where} AND (f.cons>0 OR f.dialogue_lines>0 OR f.deaths>0) "
                "GROUP BY f.npc ORDER BY f.npc",
                params,
            )
            npcs = cur.fetchall()
            classes = _npc_class_overrides(cur, [n["npc"] for n in npcs])
            for n in npcs:
                _apply_mob_class(n, classes.get(n["npc"].lower()))

            cur.execute(
                "SELECT f.npc, f.item, ROUND(1.0 * SUM(f.qty_total) / SUM(f.drops), 1) AS avg_qty, "
                "SUM(f.drops) AS drops "
                "FROM loot_facts f JOIN games g ON g.id=f.game_id "
                f"WHERE {where} GROUP BY f.npc, f.item ORDER BY f.npc, f.item",
                params,
            )
            loot = cur.fetchall()

            cur.execute(
                "SELECT f.item, SUM(f.times) AS times "
                "FROM ground_spawn_facts f JOIN games g ON g.id=f.game_id "
                f"WHERE {where} GROUP BY f.item ORDER BY f.item",
                params,
            )
            ground_spawns = cur.fetchall()

            match_where, match_params = _zone_window_where(game, zone, tier, solo)
            quest_items, completed_trades = _zone_quest_history(cur, game, match_where, match_params)
            rares = _zone_rares(npcs, loot)

            cur.execute(
                "SELECT level_min_override, level_max_override, note FROM zone_info WHERE zone=%s",
                (zone,),
            )
            override = cur.fetchone()
    finally:
        conn.close()

    return {
        "variants": variants,
        "npcs": npcs,
        "loot": loot,
        "ground_spawns": ground_spawns,
        "quest_items": quest_items,
        "completed_trades": completed_trades,
        "rares": rares,
        "override": override,
    }


@app.get("/zoneinfo/eql", response_class=HTMLResponse)
def zoneinfo_list_eql(request: Request):
    rows = _compute_zone_list("eql")
    return templates.TemplateResponse(request, "zoneinfo_list.html", {
        "rows": rows, "game": "eql", "game_label": "EQ Legends",
    })


@app.get("/zoneinfo/eq", response_class=HTMLResponse)
def zoneinfo_list_eq(request: Request):
    rows = _compute_zone_list("eq")
    return templates.TemplateResponse(request, "zoneinfo_list.html", {
        "rows": rows, "game": "eq", "game_label": "EverQuest",
    })


def _render_zoneinfo_detail(request, game, game_label, zone, tier, solo):
    detail = _compute_zone_detail(game, zone, tier, solo)
    connections = _compute_zone_connections(game)
    translocators = _compute_zone_translocators(game)
    books = _compute_pok_books(game)
    return templates.TemplateResponse(request, "zoneinfo_detail.html", {
        "game": game, "game_label": game_label, "zone": zone,
        "tier": tier, "solo": solo,
        "in_from": [c for c in connections if c["to_zone"] == zone],
        "out_to": [c for c in connections if c["from_zone"] == zone],
        "translocators_here": [t for t in translocators if t["from_zone"] == zone],
        "books_here": [b for b in books if b["from_zone"] == zone or b["to_zone"] == zone],
        **detail,
    })


@app.get("/zoneinfo/eql/detail", response_class=HTMLResponse)
def zoneinfo_detail_eql(request: Request, zone: str, tier: str = "all", solo: str = "any"):
    return _render_zoneinfo_detail(request, "eql", "EQ Legends", zone, tier, solo)


@app.get("/zoneinfo/eq/detail", response_class=HTMLResponse)
def zoneinfo_detail_eq(request: Request, zone: str, tier: str = "all", solo: str = "any"):
    return _render_zoneinfo_detail(request, "eq", "EverQuest", zone, tier, solo)


@app.post("/zoneinfo/set-level")
def zoneinfo_set_level(
    zone: str = Form(...), level_min: str = Form(""), level_max: str = Form(""),
    note: str = Form(""), game: str = Form("eql"),
):
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO zone_info (zone, level_min_override, level_max_override, note) "
                "VALUES (%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE level_min_override=VALUES(level_min_override), "
                "level_max_override=VALUES(level_max_override), note=VALUES(note)",
                (zone, level_min or None, level_max or None, note or None),
            )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/zoneinfo/{game}/detail?zone={quote(zone)}", status_code=303)


def _suggest_npc_type(name, rare_or_vendor_stats):
    if rare_or_vendor_stats["vendor"]:
        return "vendor"
    if re.match(r"^(a|an|the)\s", name.strip(), re.IGNORECASE):
        return "mob"
    return "npc"


def _compute_npc_list(game, search="", zone=""):
    # From the knowledge base (facts.py): mob_facts rows marked `listed`
    # (conned / spoke / traded / looted / died), summed over zones and tiers.
    # Zones follow the log's line order, so a mob that died in the same
    # second you zoned counts where it died.
    sql = (
        "SELECT mf.npc, MIN(mf.level_min) AS level_min, MAX(mf.level_max) AS level_max, "
        "  MAX(mf.rare) AS rare, MAX(mf.named) AS named, MAX(mf.raid_class) AS raid_class, (SUM(mf.vendor_events) > 0) AS vendor, "
        "  SUM(mf.dialogue_lines) AS dialogue_lines, SUM(mf.deaths) AS kills, "
        "  REPLACE(GROUP_CONCAT(DISTINCT NULLIF(mf.base_zone, '') ORDER BY NULLIF(mf.base_zone, '')), ',', ', ') AS zones "
        "FROM mob_facts mf JOIN games g ON g.id=mf.game_id WHERE g.code=%s AND mf.listed=1 GROUP BY mf.npc"
    )
    params = [game]
    having_clauses, having_params = [], []
    if search:
        having_clauses.append("npc LIKE %s"); having_params.append(f"%{search}%")
    if zone:
        having_clauses.append("zones LIKE %s"); having_params.append(f"%{zone}%")
    if having_clauses:
        sql += " HAVING " + " AND ".join(having_clauses)
        params += having_params
    sql += " ORDER BY npc"

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            names = [r["npc"] for r in rows]
            overrides = {}
            if names:
                fmt = ",".join(["%s"] * len(names))
                cur.execute(f"SELECT npc, npc_type, note, mob_class FROM npc_info WHERE npc IN ({fmt})", names)
                # Matched case-insensitively -- npc_info.npc was saved via
                # whatever casing a different query's GROUP BY happened to
                # pick as that NPC's representative row at the time (e.g.
                # from /npcs/{game}/detail, a separate query from this
                # list), which can differ from this query's own pick for
                # the exact same real NPC.
                overrides = {r["npc"].lower(): r for r in cur.fetchall()}
    finally:
        conn.close()

    for r in rows:
        override = overrides.get(r["npc"].lower())
        r["suggested_type"] = _suggest_npc_type(r["npc"], r)
        r["npc_type"] = (override["npc_type"] if override and override["npc_type"] else r["suggested_type"])
        r["note"] = override["note"] if override else None
        _apply_mob_class(r, override["mob_class"] if override else None)
    return rows


MOB_CLASSES = ("regular", "raid trash", "raid named")


def _apply_mob_class(row, mob_class):
    """npc_info.mob_class, a manual override of the class the con line
    gave (e.g. a spite golem: an "army" con, but really raid trash). Sets
    the row's named/raid_class flags to match; HP shows for raid nameds
    only, so callers hide it when this clears `named`."""
    if mob_class in MOB_CLASSES:
        row["named"] = int(mob_class == "raid named")
        row["raid_class"] = int(mob_class == "raid trash")
        row["class_overridden"] = True
    return row


def _npc_class_overrides(cur, names):
    # name (lowercase) -> npc_info.mob_class, matched case-insensitively
    # (see _compute_npc_list)
    if not names:
        return {}
    fmt = ",".join(["%s"] * len(names))
    cur.execute(f"SELECT npc, mob_class FROM npc_info WHERE mob_class IS NOT NULL AND npc IN ({fmt})", list(names))
    return {r["npc"].lower(): r["mob_class"] for r in cur.fetchall()}


def _compute_npc_combat_tiers(game, name):
    # Per zone tier, from the knowledge base (facts.py): level range from
    # cons, your kills (killing blow yours), and HP -- for rare and named mobs
    # only, since only one is ever up at a time, as the range of the damage each
    # one took until it died (it reads low if others' damage is missing from
    # your log). An ordinary name can't be pinned to one mob, so no HP.
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT f.tier, MAX(zv.tier_label) AS tier_label, SUM(f.kills_by_you) AS kills, "
                "  MIN(f.level_min) AS level_min, MAX(f.level_max) AS level_max, MAX(f.rare) AS rare, "
                "  MAX(f.named) AS named, MIN(f.hp_min) AS hp_min, MAX(f.hp_max) AS hp_max, SUM(f.hp_samples) AS hp_samples "
                "FROM mob_facts f JOIN games g ON g.id=f.game_id "
                "LEFT JOIN (SELECT DISTINCT base_zone, tier, tier_label FROM zone_visits) zv "
                "  ON zv.base_zone=f.base_zone AND zv.tier=f.tier "
                "WHERE g.code=%s AND f.npc=%s AND (f.cons>0 OR f.kills_by_you>0) "
                "GROUP BY f.tier ORDER BY f.tier",
                (game, name),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    for r in rows:
        r["tier"] = str(r["tier"])
        if not (r["rare"] or r["named"]):
            r["hp_min"] = r["hp_max"] = None
    return rows


def _compute_npc_abilities(game, name):
    """(attacks, spells) the mob used, over every zone and tier: each melee
    attack with its tries, hits and max hit; each skill/spell with how often
    it was cast/landed and its max hit / max heal (facts.py)."""
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT f.kind, MIN(f.name) AS name, SUM(f.uses) AS uses, SUM(f.hits) AS hits, "
                "  MAX(f.max_hit) AS max_hit, MAX(f.max_heal) AS max_heal "
                "FROM npc_ability_facts f JOIN games g ON g.id=f.game_id "
                "WHERE g.code=%s AND f.npc=%s GROUP BY f.kind, f.name",
                (game, name),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    attacks = sorted((r for r in rows if r["kind"] == "attack"), key=lambda r: (-(r["max_hit"] or 0), r["name"].lower()))
    spells = sorted((r for r in rows if r["kind"] == "spell"), key=lambda r: r["name"].lower())
    return attacks, spells


def _compute_npc_detail(game, name, tier="all"):
    # From the knowledge base (facts.py): zones, level range, rare, kills,
    # loot (and its tier pulldown), the vendor catalog, the combat table
    # (HP for rare/named mobs only) and the mob's attacks and spells. The dialogue
    # transcript is history, from the kept history lines.
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT f.base_zone, f.tier, f.level_min, f.level_max, f.rare, f.named, f.raid_class, f.deaths, f.vendor_events, f.listed "
                "FROM mob_facts f JOIN games g ON g.id=f.game_id WHERE g.code=%s AND f.npc=%s",
                (game, name),
            )
            mobs = cur.fetchall()

            # Tier labels ("Refined") live on the zone visits, not the facts.
            cur.execute(
                "SELECT DISTINCT f.tier, zv.tier_label FROM loot_facts f JOIN games g ON g.id=f.game_id "
                "LEFT JOIN (SELECT DISTINCT base_zone, tier, tier_label FROM zone_visits) zv "
                "  ON zv.base_zone=f.base_zone AND zv.tier=f.tier "
                "WHERE g.code=%s AND f.npc=%s ORDER BY f.tier",
                (game, name),
            )
            loot_tiers = [{"tier": str(r["tier"]), "tier_label": r["tier_label"]} for r in cur.fetchall()]

            loot_where, loot_params = "g.code=%s AND f.npc=%s", [game, name]
            if tier != "all":
                loot_where += " AND f.tier=%s"; loot_params.append(int(tier))
            cur.execute(
                "SELECT f.item, ROUND(1.0 * SUM(f.qty_total) / SUM(f.drops), 1) AS avg_qty, SUM(f.drops) AS drops "
                "FROM loot_facts f JOIN games g ON g.id=f.game_id "
                f"WHERE {loot_where} GROUP BY f.item ORDER BY f.item",
                loot_params,
            )
            loot = cur.fetchall()

            cur.execute(
                "SELECT f.item, f.qty, f.price_text AS price FROM vendor_catalog_facts f JOIN games g ON g.id=f.game_id "
                "WHERE g.code=%s AND f.npc=%s ORDER BY f.item, f.qty, f.price_text",
                (game, name),
            )
            catalog = cur.fetchall()

            cur.execute("SELECT npc_type, note, mob_class FROM npc_info WHERE npc=%s", (name,))
            override = cur.fetchone()
    finally:
        conn.close()

    levels_min = [m["level_min"] for m in mobs if m["level_min"] is not None]
    levels_max = [m["level_max"] for m in mobs if m["level_max"] is not None]
    is_vendor = bool(catalog) or any(m["vendor_events"] for m in mobs)
    detail = _npc_dialogue_part(game, name)
    attacks, spells = _compute_npc_abilities(game, name)
    suggested_type = _suggest_npc_type(name, {"vendor": is_vendor})
    mob_class = override["mob_class"] if override else None
    combat_tiers = _compute_npc_combat_tiers(game, name)
    for t in combat_tiers:
        _apply_mob_class(t, mob_class)
        if not (t["rare"] or t["named"]):
            t["hp_min"] = t["hp_max"] = None
    cls = _apply_mob_class({"named": int(any(m["named"] for m in mobs)),
                            "raid_class": int(any(m["raid_class"] for m in mobs))}, mob_class)
    return {
        "name": name,
        "zones": sorted({m["base_zone"] for m in mobs if m["listed"] and m["base_zone"]}),
        "level_min": min(levels_min) if levels_min else None,
        "level_max": max(levels_max) if levels_max else None,
        "rare": any(m["rare"] for m in mobs),
        "named": bool(cls["named"]),
        "raid_class": bool(cls["raid_class"]),
        "class_overridden": bool(cls.get("class_overridden")),
        "mob_class": mob_class,
        "mob_classes": MOB_CLASSES,
        "total_kills": sum(m["deaths"] for m in mobs),
        "combat_tiers": combat_tiers,
        "attacks": attacks,
        "spells": spells,
        "vendor": is_vendor,
        "catalog": catalog,
        "loot": loot,
        "loot_tiers": loot_tiers,
        "tier": tier,
        **detail,
        "npc_type": (override["npc_type"] if override and override["npc_type"] else suggested_type),
        "suggested_type": suggested_type,
        "note": override["note"] if override else None,
    }


def _npc_dialogue_part(game, name):
    """The NPC page's dialogue transcript and quest begun/ended markers --
    history, so from the kept history lines."""
    dialogue = _compute_dialogue(game, character="", npc=name, zone="")
    # Best-effort "quest begun/ended" markers -- classic EQ rarely logs a
    # turn-in action at all (only one confirmed real example exists across
    # a 425k-line log: "You offered 1 Letter For Doug to Doug." / "You
    # complete the trade with Doug." -- see h_item_offer/h_trade_complete),
    # so this stays a heuristic, not guaranteed quest tracking. "ended"
    # prefers trade_complete over reward where both exist -- a completed
    # trade is a stronger/more direct completion signal than a reward, and
    # is the ONLY signal at all when the actual reward was XP/faction
    # rather than an item/currency `reward` event (confirmed: the one real
    # trade found gave experience, not a reward line).
    contact_rows = [r for r in dialogue if r["kind"] in ("hail", "npc_dialogue", "item_offer")]
    ended_rows = [r for r in dialogue if r["kind"] in ("reward", "trade_complete")]
    quest_begun_at = min((r["ts"] for r in contact_rows), default=None)
    quest_ended_at = max((r["ts"] for r in ended_rows), default=None)

    return {"dialogue": dialogue, "quest_begun_at": quest_begun_at, "quest_ended_at": quest_ended_at}


@app.get("/npcs/eql", response_class=HTMLResponse)
def npcs_list_eql(request: Request, search: str = "", zone: str = ""):
    rows = _compute_npc_list("eql", search, zone) if (search or zone) else []
    return templates.TemplateResponse(request, "npc_list.html", {
        "rows": rows, "game": "eql", "game_label": "EQ Legends",
        "search": search, "zone": zone, "searched": bool(search or zone),
    })


@app.get("/npcs/eq", response_class=HTMLResponse)
def npcs_list_eq(request: Request, search: str = "", zone: str = ""):
    rows = _compute_npc_list("eq", search, zone) if (search or zone) else []
    return templates.TemplateResponse(request, "npc_list.html", {
        "rows": rows, "game": "eq", "game_label": "EverQuest",
        "search": search, "zone": zone, "searched": bool(search or zone),
    })


@app.get("/npcs/eql/detail", response_class=HTMLResponse)
def npc_detail_eql(request: Request, npc: str, tier: str = "all"):
    detail = _compute_npc_detail("eql", npc, tier)
    return templates.TemplateResponse(request, "npc_detail.html", {
        "game": "eql", "game_label": "EQ Legends", **detail,
    })


@app.get("/npcs/eq/detail", response_class=HTMLResponse)
def npc_detail_eq(request: Request, npc: str, tier: str = "all"):
    detail = _compute_npc_detail("eq", npc, tier)
    return templates.TemplateResponse(request, "npc_detail.html", {
        "game": "eq", "game_label": "EverQuest", **detail,
    })


@app.post("/npc-info/set")
def npc_info_set(npc: str = Form(...), npc_type: str = Form(""), note: str = Form(""), mob_class: str = Form(""),
                 game: str = Form("eql")):
    mob_class = mob_class if mob_class in MOB_CLASSES else None
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO npc_info (npc, npc_type, note, mob_class) VALUES (%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE npc_type=VALUES(npc_type), note=VALUES(note), mob_class=VALUES(mob_class)",
                (npc, npc_type or None, note or None, mob_class),
            )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/npcs/{game}/detail?npc={quote(npc)}", status_code=303)


@app.get("/api/events/since/{last_id}")
def events_since(last_id: int, limit: int = 200):
    # The Live window's events (live_window.py). `generation` identifies
    # the load they belong to: ids restart when another log/window is
    # loaded (or the app restarts), so the page starts over when it changes.
    conn = live_window.connection()
    generation = live_window.generation()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ts, event_type, source_name, source_type, target_name, target_type, verb, amount, outcome, raw_line "
                "FROM events WHERE id > %s ORDER BY id ASC LIMIT %s",
                (last_id, limit),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return JSONResponse({"generation": generation, "events": [{**r, "ts": r["ts"].isoformat()} for r in rows]})


# XP/hour (the Live page's Experience box). Computed on every request from
# the loaded Live window only -- never stored: a rate depends on where you
# draw the session lines, so it isn't knowledge (user, 2026-11-30).
# An "XP session" is a run of XP gains with no gap over XP_SESSION_GAP_S.
XP_SESSION_GAP_S = 600
XP_ROLLING_WINDOWS_S = (("15m", 900), ("1h", 3600))


def _json_float(v):
    """A JSON_EXTRACT'd number: sqlite_compat's `->` gives JSON text, so a
    JSON null comes back as the string 'null' rather than None."""
    return None if v is None or v == "null" else float(v)


def _xp_sessions(rows):
    """rows: exp/level_up/aa_point/zone_change events ordered by ts. Returns
    sessions (oldest first): runs of quantified XP gains and AA points with no
    gap over XP_SESSION_GAP_S. AA points count as activity on their own, so
    a session still forms at level cap if the % lines ever stop."""
    sessions, zone, cur, pending_dings = [], None, None, []
    for r in rows:
        kind = r["event_type"]
        if kind == "zone_change":
            zone = r["target_name"]
            continue
        if kind == "level_up":
            # The log writes "Welcome to level N" BEFORE the XP line of the
            # kill that caused it, so a ding belongs to the next gain's session.
            pending_dings.append(r["amount"])
            continue
        if kind == "exp" and r["percent"] is None:  # quest/crawl reward: amount unknown
            if cur is not None:
                cur["unquantified"] += 1
            continue
        if cur is None or (r["ts"] - cur["end"]).total_seconds() > XP_SESSION_GAP_S:
            cur = {"start": r["ts"], "end": r["ts"], "zone": zone, "pct": 0.0, "gains": 0,
                   "unquantified": 0, "dings": [], "aa": 0}
            sessions.append(cur)
        cur["end"] = r["ts"]
        if kind == "aa_point":
            cur["aa"] += r["amount"]
        else:
            cur["pct"] += r["percent"]
            cur["gains"] += 1
        cur["dings"] += pending_dings
        pending_dings = []
    if cur is not None:
        cur["dings"] += pending_dings
    return sessions


@app.get("/api/xp")
def api_xp():
    window = live_window.state()
    if not window or window.get("missing"):
        return JSONResponse({"ready": False})
    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ts, event_type, target_name, amount, JSON_EXTRACT(extra,'$.percent') AS percent, "
                "JSON_EXTRACT(extra,'$.total') AS total "
                "FROM events WHERE event_type IN ('exp','level_up','aa_point','aa_spent') "
                "OR (event_type='zone_change' AND source_type='you') ORDER BY ts, id"
            )
            rows = cur.fetchall()
            # "now" = the newest line read from the log: wall-clock time
            # while tailing, and still meaningful when reviewing an old window.
            cur.execute("SELECT MAX(ts) AS ts FROM events")
            now = cur.fetchone()["ts"]
    finally:
        conn.close()
    for r in rows:
        r["percent"] = _json_float(r["percent"])
    # Unspent AA: the last "You now have N ability points", less any spent since.
    unspent = None
    for r in rows:
        if r["event_type"] == "aa_point":
            unspent = int(_json_float(r["total"]))
        elif r["event_type"] == "aa_spent" and unspent is not None:
            unspent -= r["amount"]
    sessions = _xp_sessions([r for r in rows if r["event_type"] != "aa_spent"])
    if not sessions or now is None:
        return JSONResponse({"ready": True, "sessions": [], "aa_unspent": unspent})

    last = sessions[-1]
    ongoing = (now - last["end"]).total_seconds() <= XP_SESSION_GAP_S
    gains = [r for r in rows if r["event_type"] == "exp" and r["percent"] is not None]
    aa_gains = [r for r in rows if r["event_type"] == "aa_point"]

    def per_hour(pct, seconds):
        return pct * 3600 / seconds if seconds >= 60 else None

    def session_json(sess, is_current):
        end = now if is_current else sess["end"]
        secs = (end - sess["start"]).total_seconds()
        return {
            "start": sess["start"].isoformat(sep=" "), "end": sess["end"].isoformat(sep=" "),
            "zone": sess["zone"], "duration_s": round(secs), "pct": round(sess["pct"], 3),
            "gains": sess["gains"], "avg_pct": round(sess["pct"] / sess["gains"], 3) if sess["gains"] else None,
            "aa": sess["aa"], "aa_per_hour": per_hour(sess["aa"], secs),
            "unquantified": sess["unquantified"], "dings": sess["dings"],
            "pct_per_hour": per_hour(sess["pct"], secs), "current": is_current,
        }

    current = session_json(last, True) if ongoing else None
    rolling = {}
    if ongoing:
        for label, span in XP_ROLLING_WINDOWS_S:
            # Clipped to the session start: a run 10 minutes old shouldn't
            # read as a quarter of its rate over a 1h window.
            since = max(now - timedelta(seconds=span), last["start"])
            secs = (now - since).total_seconds()
            rolling[label] = per_hour(sum(r["percent"] for r in gains if r["ts"] > since), secs)
            rolling["aa_" + label] = per_hour(sum(r["amount"] for r in aa_gains if r["ts"] > since), secs)

    # Level progress: only known after a ding inside the window, and only
    # roughly -- the ding kill's XP line comes after "Welcome to level N" and
    # summing whole levels in real logs gives 100% +/- ~3% either way it's
    # assigned (checked all 78 dings, 2026-11-30). Quest/crawl XP has no
    # percent, so after one the progress is a lower bound.
    level = None
    dings = [r for r in rows if r["event_type"] == "level_up"]
    if dings:
        ding = dings[-1]
        after = [r for r in rows if r["event_type"] == "exp" and r["ts"] >= ding["ts"]]
        progress = sum(r["percent"] for r in after if r["percent"] is not None)
        level = {"level": ding["amount"], "progress_pct": round(progress, 2),
                 "at_least": any(r["percent"] is None for r in after)}
        rate = (current or {}).get("pct_per_hour")
        if rate and progress < 100:
            level["eta_s"] = round((100 - progress) / rate * 3600)

    return JSONResponse({
        "ready": True, "now": now.isoformat(sep=" "), "current": current, "rolling": rolling,
        "level": level, "gap_s": XP_SESSION_GAP_S, "aa_unspent": unspent,
        "sessions": [session_json(x, ongoing and x is last) for x in reversed(sessions)],
    })


DAMAGE_EVENT_TYPES_SQL = "('melee','spell_damage','ability_damage')"

# No parser has a "You stop fighting." marker, so encounters are derived
# purely from activity: out of combat is 5 seconds since the last combat
# action, same idea as the DPS meter's own pause timeout
# (COMBAT_TIMEOUT_SECONDS in tailer.py) -- OR immediately, regardless of the
# timer, on your own death, using Escape, or a zone change (hard stops).
EQL_OUT_OF_COMBAT_SECONDS = 5


def _derive_gap_based_encounters(rows, gap_seconds):
    """rows: chronological (character_id, character_name, game, ts,
    is_hard_stop, is_hard_start, marker_name) rows -- regular activity (both
    flags False) extends the encounter and is closed after gap_seconds of no
    further activity; a hard-stop row (your death, Escape, zone change, or an
    "Encounter Stop" /say marker) closes it immediately at its own
    timestamp, without itself starting a new encounter. A hard-start row
    (an "Encounter Start" /say marker) closes whatever's currently open
    (if anything) the same way a hard-stop does, but then immediately opens
    a new encounter starting at its own ts regardless of the gap timer --
    lets dummy/gear-testing pulls of the same mob with no death involved
    still split into separate encounters instead of merging into one.
    marker_name (only ever set on a hard-start row, e.g. "daggers" from
    "Encounter Start daggers") is carried onto the new encounter as its
    "name", for telling several such runs apart in the results table."""
    open_encounters: dict[int, dict] = {}
    finished = []

    for row in rows:
        cid = row["character_id"]
        current = open_encounters.get(cid)

        # A stale encounter naturally times out before *any* row -- hard-stop
        # or activity -- gets to touch it, so a hard-stop arriving long after
        # the last real action can't retroactively balloon its duration out
        # to the hard-stop's own (much later) timestamp.
        if current is not None and (row["ts"] - current["last_ts"]).total_seconds() > gap_seconds:
            current["stop_ts"] = current["last_ts"]
            finished.append(current)
            current = None
            open_encounters[cid] = None

        if row["is_hard_stop"] or row["is_hard_start"]:
            if current is not None:
                current["stop_ts"] = row["ts"]
                finished.append(current)
                open_encounters[cid] = None
                current = None
            if not row["is_hard_start"]:
                continue
            # fall through: a hard-start immediately opens a fresh encounter
            # at this same row's ts, unlike a plain hard-stop.

        if current is None:
            current = {
                "character_id": cid, "character_name": row["character_name"],
                "game": row["game"], "start_ts": row["ts"], "last_ts": row["ts"], "stop_ts": None,
                "name": row["marker_name"] if row["is_hard_start"] else None,
            }
            open_encounters[cid] = current
        else:
            current["last_ts"] = row["ts"]

    now = datetime.now()
    for current in open_encounters.values():
        if current is None:
            continue
        if (now - current["last_ts"]).total_seconds() > gap_seconds:
            current["stop_ts"] = current["last_ts"]  # naturally ended, just nothing came in to trigger the check above
        finished.append(current)
    finished.sort(key=lambda e: e["start_ts"], reverse=True)
    return finished


def _compute_encounters(character="", start_ts="", end_ts="", npc="", limit=30, ascending=False):
    clauses, params = [], []
    if character:
        clauses.append("c.name = %s"); params.append(character)
    if start_ts:
        clauses.append("ev.ts >= %s"); params.append(start_ts)
    if end_ts:
        clauses.append("ev.ts <= %s"); params.append(end_ts)
    where = f"AND {' AND '.join(clauses)}" if clauses else ""

    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            # Regular activity: extends the encounter, subject to the
            # gap_seconds timeout. Damage either direction, or a kill BY you
            # (an NPC's death doesn't end your combat -- there may be adds).
            cur.execute(
                "SELECT ev.character_id, c.name AS character_name, g.code AS game, ev.ts, "
                "  0 AS is_hard_stop, 0 AS is_hard_start, NULL AS marker_name "
                "FROM events ev JOIN characters c ON ev.character_id=c.id JOIN games g ON g.id=c.game_id "
                "WHERE ("
                f"  (ev.event_type IN {DAMAGE_EVENT_TYPES_SQL} AND (ev.source_type='you' OR ev.target_type='you'))"
                "  OR (ev.event_type='death' AND ev.source_type='you')"
                f") {where} "
                "UNION ALL "
                # Hard stops: close the encounter immediately regardless of
                # the timer -- your own death, Escape, a zone change, or an
                # "Encounter Stop" /say marker (see h_encounter_marker).
                "SELECT ev.character_id, c.name AS character_name, g.code AS game, ev.ts, "
                "  1 AS is_hard_stop, 0 AS is_hard_start, NULL AS marker_name "
                "FROM events ev JOIN characters c ON ev.character_id=c.id JOIN games g ON g.id=c.game_id "
                "WHERE ("
                "  (ev.event_type='death' AND ev.target_type='you')"
                "  OR ev.event_type='escape'"
                "  OR (ev.event_type='zone_change' AND ev.source_type='you')"
                "  OR (ev.event_type='encounter_marker' AND ev.verb='stop' AND ev.source_type='you')"
                f") {where} "
                "UNION ALL "
                # Hard start: an "Encounter Start[ name]" /say marker -- closes
                # whatever's open (same as a hard stop, above) but then
                # immediately opens a fresh encounter at its own ts, carrying
                # the marker's optional name onto it. See
                # _derive_gap_based_encounters for the actual behavior.
                "SELECT ev.character_id, c.name AS character_name, g.code AS game, ev.ts, "
                "  0 AS is_hard_stop, 1 AS is_hard_start, ev.target_name AS marker_name "
                "FROM events ev JOIN characters c ON ev.character_id=c.id JOIN games g ON g.id=c.game_id "
                "WHERE (ev.event_type='encounter_marker' AND ev.verb='start' AND ev.source_type='you') "
                f"{where} "
                "ORDER BY ts",
                params + params + params,
            )
            activity = cur.fetchall()

            # NPC filter: which (character_id, ts) combat events touched a
            # name matching the search, bulk-fetched once and checked with a
            # binary search (bisect) per encounter window below -- same
            # "fetch once, check in Python" reasoning as the zone-lookup
            # helpers elsewhere in this file, and avoids a correlated
            # subquery per encounter. Applied before the sort+limit slice so
            # e.g. "just Vox today" isn't silently truncated by unrelated
            # encounters eating the limit first.
            npc_hits: dict[int, list] = {}
            if npc:
                cur.execute(
                    "SELECT ev.character_id, ev.ts "
                    "FROM events ev JOIN characters c ON ev.character_id=c.id "
                    f"WHERE ev.event_type IN {DAMAGE_EVENT_TYPES_SQL} "
                    "AND (ev.source_name LIKE %s OR ev.target_name LIKE %s) "
                    f"{where} ORDER BY ev.ts",
                    [f"%{npc}%", f"%{npc}%"] + params,
                )
                for row in cur.fetchall():
                    npc_hits.setdefault(row["character_id"], []).append(row["ts"])

        encounters = _derive_gap_based_encounters(activity, EQL_OUT_OF_COMBAT_SECONDS)

        if npc:
            def _touches_npc(e):
                hits = npc_hits.get(e["character_id"])
                if not hits:
                    return False
                end = e["stop_ts"] or datetime.now()
                idx = bisect.bisect_left(hits, e["start_ts"])
                return idx < len(hits) and hits[idx] <= end
            encounters = [e for e in encounters if _touches_npc(e)]

        encounters.sort(key=lambda e: e["start_ts"], reverse=not ascending)
        if limit:
            encounters = encounters[:limit]

        result = []
        for enc in encounters:
            end = enc["stop_ts"]
            active = end is None
            span = max(((end or datetime.now()) - enc["start_ts"]).total_seconds(), 0.1)
            stats_params = [enc["character_id"], enc["start_ts"]]
            ts_clause = "ts >= %s"
            if end:
                # inclusive: the killing blow / death line is commonly logged
                # at the exact same (second-precision) timestamp as "You stop
                # fighting.", so a strict < would cut off the encounter's own
                # final hit and kill.
                ts_clause += " AND ts <= %s"
                stats_params.append(end)

            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT "
                    f"  SUM(CASE WHEN source_type='you' AND event_type IN {DAMAGE_EVENT_TYPES_SQL} THEN amount ELSE 0 END) AS damage_out, "
                    f"  SUM(CASE WHEN target_type='you' AND event_type IN {DAMAGE_EVENT_TYPES_SQL} THEN amount ELSE 0 END) AS damage_in, "
                    f"  SUM(CASE WHEN source_type='you' AND event_type='spell_heal' THEN amount ELSE 0 END) AS healing_out, "
                    f"  SUM(CASE WHEN target_type='you' AND event_type='spell_heal' THEN amount ELSE 0 END) AS healing_in, "
                    f"  SUM(CASE WHEN source_type='you' AND event_type='spell_heal' THEN CAST(JSON_EXTRACT(extra,'$.overheal') AS UNSIGNED) ELSE 0 END) AS overheal_out, "
                    f"  SUM(CASE WHEN target_type='you' AND event_type='spell_heal' THEN CAST(JSON_EXTRACT(extra,'$.overheal') AS UNSIGNED) ELSE 0 END) AS overheal_in, "
                    f"  SUM(CASE WHEN source_type='you' AND event_type='melee' THEN 1 ELSE 0 END) AS swings, "
                    f"  SUM(CASE WHEN source_type='you' AND event_type='melee' AND outcome IN ('hit','crit') THEN 1 ELSE 0 END) AS landed, "
                    f"  SUM(CASE WHEN source_type='you' AND event_type='melee' AND outcome='crit' THEN 1 ELSE 0 END) AS crits, "
                    # not just kills you personally landed -- see the /zones
                    # query for why (group/raid content, not solo-only)
                    f"  SUM(CASE WHEN event_type='death' AND target_type != 'you' THEN 1 ELSE 0 END) AS kills "
                    f"FROM events WHERE character_id=%s AND {ts_clause}",
                    stats_params,
                )
                s = cur.fetchone()

                # First mob engaged + distinct mob count, for naming the
                # encounter ("a dale snake (+1 more, 2 mobs total)"). Not
                # just your own lines -- group/raid content means a party
                # member (or, once pets are nameable, a pet) can be the one
                # actually trading blows with a mob while you're doing
                # something else for a few seconds. Two-pass: first collect
                # mobs confirmed via your own direct engagement (you vs an
                # article-prefixed generic name is unambiguous either way),
                # then walk the window again and count anyone else's combat
                # against an article-prefixed name OR an already-confirmed
                # mob name as "engaged" too. A proper-noun name (boss, player,
                # or pet) with no direct link to you or a confirmed mob is
                # left alone -- there's no text-only way to tell those apart.
                cur.execute(
                    f"SELECT source_type, source_name, target_type, target_name FROM events "
                    f"WHERE character_id=%s AND {ts_clause} AND event_type IN {DAMAGE_EVENT_TYPES_SQL} "
                    "ORDER BY ts, id",
                    stats_params,
                )
                rows = cur.fetchall()

                confirmed_mobs = set()
                for ev in rows:
                    if ev["source_type"] == "you" and ev["target_name"]:
                        confirmed_mobs.add(ev["target_name"])
                    elif ev["target_type"] == "you" and ev["source_name"]:
                        confirmed_mobs.add(ev["source_name"])

                def _is_mob(actor_type, name):
                    return bool(name) and (actor_type == "npc" or name in confirmed_mobs)

                mob_names, seen_mobs = [], set()
                for ev in rows:
                    for actor_type, name in (
                        (ev["source_type"], ev["source_name"]),
                        (ev["target_type"], ev["target_name"]),
                    ):
                        if _is_mob(actor_type, name) and name not in seen_mobs:
                            seen_mobs.add(name)
                            mob_names.append(name)

            damage_out = float(s["damage_out"] or 0)
            damage_in = float(s["damage_in"] or 0)
            healing_out = float(s["healing_out"] or 0)
            healing_in = float(s["healing_in"] or 0)
            overheal_out = float(s["overheal_out"] or 0)
            overheal_in = float(s["overheal_in"] or 0)
            swings = int(s["swings"] or 0)
            landed = int(s["landed"] or 0)
            crits = int(s["crits"] or 0)
            kills = int(s["kills"] or 0)
            result.append({
                "character": enc["character_name"],
                "game": enc["game"],
                "name": enc.get("name"),
                "start_ts": enc["start_ts"].isoformat(),
                "stop_ts": end.isoformat() if end else None,
                "active": active,
                "duration_s": round(span),
                "damage_out": damage_out,
                "damage_in": damage_in,
                "dps_out": round(damage_out / span, 1),
                "dps_in": round(damage_in / span, 1),
                "healing_out": healing_out,
                "healing_in": healing_in,
                "overheal_out": overheal_out,
                "overheal_in": overheal_in,
                "hit_pct": round(landed / swings * 100, 1) if swings else None,
                "crit_pct": round(crits / landed * 100, 1) if landed else None,
                "kills": kills,
                "first_mob": mob_names[0] if mob_names else None,
                "mob_count": len(mob_names),
            })
    finally:
        conn.close()

    return result


@app.get("/api/encounters")
def api_encounters(character: str = "", start_ts: str = "", end_ts: str = "", npc: str = "", limit: int = 30):
    return JSONResponse(_compute_encounters(character, start_ts, end_ts, npc, limit))


@app.get("/encounters", response_class=HTMLResponse)
def encounters_browse(
    request: Request, character: str = "", start_ts: str = "", end_ts: str = "", npc: str = "",
    limit: int = 200, order: str = "desc",
):
    limit = max(0, min(limit, 5000))
    # Reads the Live window (live_window.py) -- one log over the picker's
    # time range, already bounded, so it can run on page load. character /
    # start / end are optional narrowing within it; they default to the
    # window's own character and start.
    window = live_window.state()
    if window and not window.get("missing"):
        character = character or window.get("character_name") or ""
        if not start_ts and window.get("cutoff_dt"):
            start_ts = window["cutoff_dt"].isoformat(timespec="seconds")
    ready = bool(window) and not window.get("missing")
    encounters = []
    totals = {"count": 0, "damage_out": 0, "damage_in": 0, "healing_out": 0, "healing_in": 0, "kills": 0, "duration_s": 0}
    if ready:
        encounters = _compute_encounters(character, start_ts, end_ts, npc, limit, ascending=(order == "asc"))
        totals = {
            "count": len(encounters),
            "damage_out": sum(e["damage_out"] for e in encounters),
            "damage_in": sum(e["damage_in"] for e in encounters),
            "healing_out": sum(e["healing_out"] for e in encounters),
            "healing_in": sum(e["healing_in"] for e in encounters),
            "kills": sum(e["kills"] for e in encounters),
            "duration_s": sum(e["duration_s"] for e in encounters),
        }

    return templates.TemplateResponse(request, "encounters.html", {
        "encounters": encounters,
        "totals": totals,
        "ready": ready,
        "picker": _picker_context(request),
        "filters": {"character": character, "start_ts": start_ts, "end_ts": end_ts, "npc": npc, "limit": limit, "order": order},
    })


def _compute_encounter_combat_breakdown(windows, label_self_as_you=True):
    """Full breakdown across one or more (character, start_ts, stop_ts[, npc])
    windows: every attack type (melee verb or spell name), split by
    combatant vs NPC and by direction (combatant attacking the NPC, or the
    NPC attacking the combatant) -- hit/crit rate, evasion, resist rate,
    min/avg/max damage per verb (the standalone /attacks page used to show
    this unscoped to any encounter; removed 2026-08-24 since the numbers
    meant nothing without knowing which fight they came from -- this is
    the same data, scoped to the given window(s) instead of just to 'you').
    Each window is OR'd into a single query, so rows from several (possibly
    disjoint, possibly different-character) windows land in the same
    verb/npc buckets and merge for free -- this is what powers both a
    single encounter's breakdown (one window) and a merged multi-encounter
    breakdown (several windows).

    A window may optionally carry an 'npc' filter (case-insensitive) -- used
    when the caller cherry-picked one specific mob out of an encounter
    rather than the whole thing (see /encounters' per-mob checkboxes). A row
    is kept if it falls in *any* window's character+time range AND, when
    that window has an npc filter, the row's mob-side name matches it; an
    unfiltered window covering the same range always lets the row through.

    Same two-pass mob-vs-combatant resolution as _compute_encounters/
    api_encounter_detail: confirm mobs via your own engagement first (since
    a proper-named boss and a player name are textually identical), then use
    that plus unambiguous article-prefixed NPC names to sort everyone else's
    lines into combatant vs NPC too. EQL is combat-locked to your own
    group/raid, so anyone showing up this way is legitimately part of it.

    label_self_as_you: when True (the single-encounter case), the window's
    own log-owner is labelled "You". When merging windows that may belong to
    different characters, that label would collide between them, so the
    caller passes False and each log-owner is labelled by their real
    character name instead.

    Returns (verb_rows, npc_totals, totals_rows): verb_rows is the flat
    per-(combatant, npc, verb, direction) list; npc_totals is per-NPC melee/
    spell damage aggregated across every combatant, keyed by NPC name;
    totals_rows is the same per-verb data but merged across NPCs too --
    per-(combatant, verb, direction), for a single "whole thing merged"
    outgoing/incoming view instead of one broken out per mob."""
    if not windows:
        return [], {}, []

    clauses, params = [], []
    for w in windows:
        clause = "(c.name = %s AND ev.ts >= %s"
        wparams = [w["character"], w["start_ts"]]
        if w.get("stop_ts"):
            clause += " AND ev.ts <= %s"
            wparams.append(w["stop_ts"])
        clause += ")"
        clauses.append(clause)
        params.extend(wparams)
    where = " OR ".join(clauses)

    # Parsed once for the per-row npc-filter check below, rather than
    # re-parsing each window's timestamps for every row.
    parsed_windows = [
        {
            "character": w["character"],
            "start_dt": datetime.fromisoformat(w["start_ts"]),
            "stop_dt": datetime.fromisoformat(w["stop_ts"]) if w.get("stop_ts") else None,
            "npc": (w.get("npc") or "").lower() or None,
        }
        for w in windows
    ]

    def row_allowed(character_name, ts, npc_name):
        npc_lower = npc_name.lower()
        for w in parsed_windows:
            if w["character"] != character_name:
                continue
            if ts < w["start_dt"] or (w["stop_dt"] is not None and ts > w["stop_dt"]):
                continue
            if w["npc"] is not None and w["npc"] != npc_lower:
                continue
            return True
        return False

    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.ts, ev.source_name, ev.source_type, ev.target_name, ev.target_type, "
                "ev.event_type, ev.verb, ev.amount, ev.outcome, c.name AS character_name "
                "FROM events ev JOIN characters c ON ev.character_id=c.id "
                f"WHERE ({where}) "
                "AND ev.event_type IN ('melee','spell_damage','ability_damage','spell_resist') "
                "AND ev.verb IS NOT NULL",
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    # Matched/grouped case-insensitively throughout this function: the same
    # mob's name can appear both sentence-initial-capitalized ("Orc
    # centurion hits YOU...") and mid-sentence-lowercase ("You pierce orc
    # centurion...") -- confirmed real. normalize_actor_name() at ingest
    # only catches this for the "A"/"An" leading-article case; a no-article
    # name like this one isn't caught there (nothing to anchor the regex
    # on), so without this it wouldn't just cosmetically split into two
    # breakdown blocks -- an unconfirmed casing could fail the is_mob()
    # check entirely and get silently dropped as "neither side reads as a
    # mob". npc_display picks one casing per real mob (whichever is seen
    # first) so buckets/npc_totals below stay keyed consistently.
    confirmed_mobs = set()
    for ev in rows:
        if ev["source_type"] == "you" and ev["target_name"]:
            confirmed_mobs.add(ev["target_name"].lower())
        elif ev["target_type"] == "you" and ev["source_name"]:
            confirmed_mobs.add(ev["source_name"].lower())

    def is_mob(actor_type, name):
        return bool(name) and (actor_type == "npc" or name.lower() in confirmed_mobs)

    npc_display: dict[str, str] = {}

    def canonical_npc(name):
        return npc_display.setdefault(name.lower(), name)

    def new_bucket(**identity):
        return {
            **identity,
            "attempts": 0, "landed": 0, "crits": 0, "misses": 0,
            "dodged": 0, "parried": 0, "blocked": 0, "riposted": 0, "resisted": 0, "absorbed": 0,
            "hit_amounts": [], "crit_amounts": [],
        }

    # Per-(combatant, npc, verb, direction), for the single-encounter/
    # per-mob view, and per-(combatant, verb, direction) -- the same data
    # merged across every NPC -- for the "whole thing merged" totals view.
    buckets: dict[tuple, dict] = {}
    totals_buckets: dict[tuple, dict] = {}

    def bucket(combatant, npc, verb, direction):
        key = (combatant, npc, verb, direction)
        return buckets.setdefault(key, new_bucket(combatant=combatant, npc=npc, verb=verb, direction=direction))

    def totals_bucket(combatant, verb, direction):
        key = (combatant, verb, direction)
        return totals_buckets.setdefault(key, new_bucket(combatant=combatant, verb=verb, direction=direction))

    # NPC-level totals: melee vs spell, aggregated across every combatant --
    # "how much did the whole group do to this NPC" / "how much did the NPC
    # do to the whole group", independent of who specifically dealt/took it.
    npc_totals: dict[str, dict] = {}

    def npc_total(npc):
        return npc_totals.setdefault(npc, {"melee_to": 0, "spell_to": 0, "melee_from": 0, "spell_from": 0})

    for ev in rows:
        s_type, s_name = ev["source_type"], ev["source_name"]
        t_type, t_name = ev["target_type"], ev["target_name"]
        if not s_name or not t_name:
            continue
        s_is_mob, t_is_mob = is_mob(s_type, s_name), is_mob(t_type, t_name)
        amount = ev["amount"] or 0
        is_melee = ev["event_type"] == "melee"
        if t_is_mob and not s_is_mob:
            combatant = ("You" if label_self_as_you else ev["character_name"]) if s_type == "you" else s_name
            npc, direction = canonical_npc(t_name), "out"
        elif s_is_mob and not t_is_mob:
            combatant = ("You" if label_self_as_you else ev["character_name"]) if t_type == "you" else t_name
            npc, direction = canonical_npc(s_name), "in"
        else:
            continue  # both or neither side reads as a mob -- too ambiguous to place

        if not row_allowed(ev["character_name"], ev["ts"], npc):
            continue  # excluded by an npc-scoped window (a cherry-picked mob, not this one)

        nt = npc_total(npc)
        nt["melee_to" if (is_melee and direction == "out") else
           "spell_to" if direction == "out" else
           "melee_from" if is_melee else "spell_from"] += amount

        outcome = ev["outcome"]
        for b in (bucket(combatant, npc, ev["verb"], direction), totals_bucket(combatant, ev["verb"], direction)):
            b["attempts"] += 1
            if outcome in ("hit", "crit"):
                b["landed"] += 1
                if ev["amount"]:
                    b["crit_amounts" if outcome == "crit" else "hit_amounts"].append(ev["amount"])
                if outcome == "crit":
                    b["crits"] += 1
            elif outcome == "miss":
                b["misses"] += 1
            elif outcome == "dodge":
                b["dodged"] += 1
            elif outcome == "parry":
                b["parried"] += 1
            elif outcome == "block":
                b["blocked"] += 1
            elif outcome == "riposte":
                b["riposted"] += 1
            elif outcome == "resist":
                b["resisted"] += 1
            elif outcome == "absorb":
                b["absorbed"] += 1

    def pct(n, den):
        return round(n / den * 100, 1) if den else None

    def shape(b):
        attempts, landed = b["attempts"], b["landed"]
        hit_amts, crit_amts = b["hit_amounts"], b["crit_amounts"]
        row = {k: v for k, v in b.items() if k not in (
            "attempts", "landed", "crits", "misses", "dodged", "parried",
            "blocked", "riposted", "resisted", "absorbed", "hit_amounts", "crit_amounts",
        )}
        row.update({
            "total_damage": sum(hit_amts) + sum(crit_amts),
            "attempts": attempts,
            "hit_pct": pct(landed, attempts),
            "crit_pct": pct(b["crits"], landed),
            "miss_pct": pct(b["misses"], attempts),
            "dodge_pct": pct(b["dodged"], attempts),
            "parry_pct": pct(b["parried"], attempts),
            "block_pct": pct(b["blocked"], attempts),
            "riposte_pct": pct(b["riposted"], attempts),
            "resist_pct": pct(b["resisted"], attempts),
            "absorb_pct": pct(b["absorbed"], attempts),
            "min_hit": min(hit_amts) if hit_amts else None,
            "avg_hit": round(sum(hit_amts) / len(hit_amts), 1) if hit_amts else None,
            "max_hit": max(hit_amts) if hit_amts else None,
            "min_crit": min(crit_amts) if crit_amts else None,
            "avg_crit": round(sum(crit_amts) / len(crit_amts), 1) if crit_amts else None,
            "max_crit": max(crit_amts) if crit_amts else None,
        })
        return row

    verb_rows = [shape(b) for b in buckets.values()]
    # total_damage then verb break attempt-count ties -- without them, tied
    # rows (e.g. two abilities used 6 times each) came out in whatever order
    # the database returned them.
    verb_rows.sort(key=lambda r: (r["npc"], r["combatant"], r["direction"], -r["attempts"],
                                  -r["total_damage"], (r.get("verb") or "").lower()))
    totals_rows = [shape(b) for b in totals_buckets.values()]
    totals_rows.sort(key=lambda r: (r["combatant"], r["direction"], -r["attempts"],
                                    -r["total_damage"], (r.get("verb") or "").lower()))
    return verb_rows, npc_totals, totals_rows


def _compute_encounter_healing_breakdown(windows, label_self_as_you=True):
    """Per-(healer, spell) heal breakdown across one or more windows -- same
    window-OR'ing and You-labeling convention as
    _compute_encounter_combat_breakdown. Unlike the damage breakdown this
    isn't split by target: the ask was "who healed with what spell for how
    much", not a per-target table, so casts of the same spell by the same
    healer land in one bucket regardless of who they targeted.

    "effective" is `amount` -- what the target actually gained, already
    capped by their missing HP -- and "raw"/"overheal" come from the
    `extra` JSON's potential/overheal (see _heal_extra in eq_legends.py);
    raw with no cap hit just equals amount, so overheal is 0. Returns a
    flat list of per-(healer, spell) dicts; the caller aggregates per healer
    and computes percentages."""
    if not windows:
        return []

    clauses, params = [], []
    for w in windows:
        clause = "(c.name = %s AND ev.ts >= %s"
        wparams = [w["character"], w["start_ts"]]
        if w.get("stop_ts"):
            clause += " AND ev.ts <= %s"
            wparams.append(w["stop_ts"])
        clause += ")"
        clauses.append(clause)
        params.extend(wparams)
    where = " OR ".join(clauses)

    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.source_name, ev.source_type, ev.verb AS spell, ev.amount, ev.outcome, ev.extra, "
                "c.name AS character_name "
                "FROM events ev JOIN characters c ON ev.character_id=c.id "
                f"WHERE ({where}) AND ev.event_type='spell_heal' AND ev.verb IS NOT NULL",
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    buckets: dict[tuple, dict] = {}

    def bucket(healer, spell):
        return buckets.setdefault((healer, spell), {
            "healer": healer, "spell": spell,
            "casts": 0, "crits": 0, "effective": 0, "raw": 0, "overheal": 0,
        })

    for ev in rows:
        healer = ("You" if label_self_as_you else ev["character_name"]) if ev["source_type"] == "you" else ev["source_name"]
        extra = json.loads(ev["extra"]) if ev["extra"] else {}
        amount = ev["amount"] or 0

        b = bucket(healer, ev["spell"])
        b["casts"] += 1
        if ev["outcome"] == "crit":
            b["crits"] += 1
        b["effective"] += amount
        b["raw"] += extra.get("potential", amount)
        b["overheal"] += extra.get("overheal", 0)

    return list(buckets.values())


def _compute_encounter_procs(windows):
    """Proc-trigger counts (event_type='proc_trigger', see h_proc_trigger in
    eq_legends.py) and rune instances (rune_buff_start...rune_buff_end, with
    rune_gain top-ups accumulated in between -- see h_rune_buff_start/
    h_rune_gain/h_rune_buff_end), across one or more windows -- same
    window-OR'ing convention as _compute_encounter_combat_breakdown.
    Self-only events (no target/npc), so no per-mob split. Lets a named
    "Encounter Start daggers"-style run (see [[project_encounter_markers]])
    be compared against another gear loadout for proc rate and rune
    size/uptime, not just damage.

    Confirmed real (2026-08-24): "gain a rune for N points" fires far more
    often than the buff icon actually (re)applying or breaking -- most
    ticks just top up an already-active rune rather than starting a new
    one, and a rune can persist across the gap between two encounters
    (confirmed real: 7 top-ups landed in a window whose own rune_buff_start
    was several minutes earlier, in the previous pull). So each window is
    seeded with whatever rune was already open as of its own start_ts
    (looked up separately below) before pairing the in-window
    start/gain/end events sequentially per character. A gain with no rune
    open even after seeding (confirmed real: a burst of ticks with no
    rune_buff_start nearby at all -- turned out to be a Focus-effect item
    "shimmers briefly" pulse, not a rune source, so deliberately not
    attributed to it) lands in an "Unknown source" bucket instead of being
    dropped -- see the rune_gain branch below.

    Runes do NOT stack (confirmed real, user): a new rune_buff_start while
    one's already open overwrites it for a full-value reset rather than
    adding to what's left, discarding any unused absorption on the old
    one -- each instance's "ended_by" is 'overwritten' or 'faded'
    accordingly (or None if still open at the window's end)."""
    if not windows:
        return {"procs": [], "rune_instances": []}

    clauses, params = [], []
    for w in windows:
        clause = "(c.name = %s AND ev.ts >= %s"
        wparams = [w["character"], w["start_ts"]]
        if w.get("stop_ts"):
            clause += " AND ev.ts <= %s"
            wparams.append(w["stop_ts"])
        clause += ")"
        clauses.append(clause)
        params.extend(wparams)
    where = " OR ".join(clauses)

    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.target_name AS proc, COUNT(*) AS triggers "
                "FROM events ev JOIN characters c ON ev.character_id=c.id "
                f"WHERE ({where}) AND ev.event_type='proc_trigger' "
                "GROUP BY ev.target_name ORDER BY triggers DESC",
                params,
            )
            procs = cur.fetchall()

            cur.execute(
                "SELECT ev.character_id, ev.ts, ev.event_type, ev.target_name AS tier, ev.amount "
                "FROM events ev JOIN characters c ON ev.character_id=c.id "
                f"WHERE ({where}) "
                "AND ev.event_type IN ('rune_buff_start','rune_gain','rune_buff_end') "
                "ORDER BY ev.character_id, ev.ts",
                params,
            )
            rune_events = cur.fetchall()

            # A rune can already be active when a window starts (confirmed
            # real: it can persist across the gap between two encounters,
            # getting silently topped up the whole time) -- its own
            # rune_buff_start then falls before this window and would
            # otherwise never be seen, leaving every in-window top-up
            # orphaned with no instance to attribute to. Seed each window's
            # character with whatever rune_buff_start most recently
            # preceded it, unless a rune_buff_end already closed it first.
            seed_by_char: dict[int, dict] = {}
            for w in windows:
                cur.execute(
                    "SELECT ev.character_id, ev.ts, ev.event_type, ev.target_name AS tier "
                    "FROM events ev JOIN characters c ON ev.character_id=c.id "
                    "WHERE c.name=%s AND ev.ts <= %s "
                    "AND ev.event_type IN ('rune_buff_start','rune_buff_end') "
                    "ORDER BY ev.ts DESC LIMIT 1",
                    (w["character"], w["start_ts"]),
                )
                row = cur.fetchone()
                if row and row["event_type"] == "rune_buff_start":
                    seed_by_char[row["character_id"]] = {
                        "tier": row["tier"], "start_ts": row["ts"], "end_ts": None,
                        "gain_count": 0, "total": 0,
                    }
    finally:
        conn.close()

    # Confirmed real (2026-08-24): at 1s log resolution, "You gain a rune
    # for N points" and "A coat of shimmering runes surrounds you." can
    # share the exact same timestamp with the gain line printed FIRST in
    # the raw log -- SQL's ORDER BY ts alone doesn't guarantee a stable tie-
    # break, and the physical log order would otherwise have the gain
    # arrive with no instance open yet to attribute it to. Re-sorted here
    # so same-tick events always resolve start-before-gain-before-end,
    # regardless of raw row order.
    _RUNE_EVENT_PRIORITY = {"rune_buff_start": 0, "rune_gain": 1, "rune_buff_end": 2}
    rune_events = sorted(
        rune_events,
        key=lambda e: (e["character_id"], e["ts"], _RUNE_EVENT_PRIORITY[e["event_type"]]),
    )

    rune_instances = []
    open_by_char: dict[int, dict] = seed_by_char
    for ev in rune_events:
        cid = ev["character_id"]
        if ev["event_type"] == "rune_buff_start":
            if cid in open_by_char:
                # Confirmed real (2026-08-24, user): a rune does NOT stack
                # -- a new application overwrites whatever's currently
                # active for a full-value reset, discarding any absorption
                # still left on the old one. Not a rare edge case, this is
                # the normal mechanic. The old instance's absorption total
                # is what it was actually granted, not what necessarily got
                # used -- "magical skin absorbs the blow!" (outcome='absorb')
                # carries no point value in its text, so how much of that
                # total was actually consumed vs. discarded on overwrite
                # isn't knowable from the log.
                prev = open_by_char.pop(cid)
                prev["end_ts"] = ev["ts"]
                prev["ended_by"] = "overwritten"
                rune_instances.append(prev)
            open_by_char[cid] = {
                "tier": ev["tier"], "start_ts": ev["ts"], "end_ts": None,
                "gain_count": 0, "total": 0, "ended_by": None,
            }
        elif ev["event_type"] == "rune_gain":
            inst = open_by_char.get(cid)
            if inst is None:
                # No known rune-tier instance open, even after seeding --
                # confirmed real (2026-08-24): a burst of "gain a rune"
                # ticks with no rune_buff_start anywhere nearby, preceded
                # instead by "<Item> (Exaltation) shimmers briefly." (a
                # Focus effect pulsing, e.g. "Djarn's Amethyst Ring") --
                # deliberately NOT attributed to that item, since a Focus
                # effect firing isn't the same thing as it being the rune's
                # actual source (unconfirmed link, same reasoning as not
                # linking rune_gain to Rampage). Bucketed here instead of
                # dropped, so the real point total isn't silently lost.
                inst = open_by_char.setdefault(cid, {
                    "tier": "Unknown source", "start_ts": ev["ts"], "end_ts": None,
                    "gain_count": 0, "total": 0, "ended_by": None,
                })
            inst["gain_count"] += 1
            inst["total"] += ev["amount"] or 0
        elif ev["event_type"] == "rune_buff_end":
            inst = open_by_char.pop(cid, None)
            if inst is not None:
                inst["end_ts"] = ev["ts"]
                inst["ended_by"] = "faded"
                rune_instances.append(inst)
    rune_instances.extend(open_by_char.values())  # still active at window end

    for inst in rune_instances:
        inst["duration_s"] = round((inst["end_ts"] - inst["start_ts"]).total_seconds()) if inst["end_ts"] else None
    rune_instances.sort(key=lambda i: i["start_ts"])
    return {"procs": procs, "rune_instances": rune_instances}


def _build_encounter_healing(windows, label_self_as_you, duration_s):
    rows = _compute_encounter_healing_breakdown(windows, label_self_as_you)

    def pct(n, den):
        return round(n / den * 100, 1) if den else None

    def stat_row(name, casts, crits, effective, raw, overheal):
        return {
            "name": name, "casts": casts,
            "crit_pct": pct(crits, casts),
            "total_heal": raw, "effective_heal": effective, "overheal": overheal,
            "efficiency_pct": pct(effective, raw),
            "hps": round(effective / duration_s, 1),
        }

    by_healer: dict[str, list] = {}
    for r in rows:
        by_healer.setdefault(r["healer"], []).append(r)

    healers = []
    for healer, spells in by_healer.items():
        spell_rows = [
            stat_row(s["spell"], s["casts"], s["crits"], s["effective"], s["raw"], s["overheal"])
            for s in sorted(spells, key=lambda s: -s["effective"])
        ]
        summary = stat_row(
            healer,
            sum(s["casts"] for s in spells), sum(s["crits"] for s in spells),
            sum(s["effective"] for s in spells), sum(s["raw"] for s in spells), sum(s["overheal"] for s in spells),
        )
        summary["spells"] = spell_rows
        healers.append(summary)
    healers.sort(key=lambda h: -h["effective_heal"])
    return healers


def _build_encounter_breakdown_npcs(windows, label_self_as_you, split_you, duration_s):
    """Shared by the single-encounter and merged-encounters breakdown routes.
    split_you controls whether the log-owner's own rows get pulled into a
    dedicated "You" section (single-encounter view) or just sit in the
    combatant list with everyone else (merged view, where "own" isn't a
    single well-defined combatant once several characters are merged)."""
    verb_rows, npc_totals, _ = _compute_encounter_combat_breakdown(windows, label_self_as_you)

    # combatant -> direction -> [attack-type rows], per NPC
    by_npc_combatant: dict[str, dict[str, dict[str, list]]] = {}
    for r in verb_rows:
        combatants = by_npc_combatant.setdefault(r["npc"], {})
        combatants.setdefault(r["combatant"], {"out": [], "in": []})[r["direction"]].append(r)

    def combatant_summary(name, dirs):
        out_total = sum(r["total_damage"] for r in dirs["out"])
        in_total = sum(r["total_damage"] for r in dirs["in"])
        return {
            "combatant": name,
            "out": dirs["out"], "in": dirs["in"],
            "out_total": out_total, "in_total": in_total,
            "out_dps": round(out_total / duration_s, 1),
            "in_dps": round(in_total / duration_s, 1),
        }

    npcs = []
    for npc_name, combatants in by_npc_combatant.items():
        you_dirs = combatants.pop("You", None) if split_you else None
        others = sorted(
            (combatant_summary(name, dirs) for name, dirs in combatants.items()),
            key=lambda c: -c["out_total"],
        )
        nt = npc_totals.get(npc_name, {"melee_to": 0, "spell_to": 0, "melee_from": 0, "spell_from": 0})
        npcs.append({
            "npc": npc_name,
            "melee_damage_to": nt["melee_to"], "spell_damage_to": nt["spell_to"],
            "melee_damage_from": nt["melee_from"], "spell_damage_from": nt["spell_from"],
            "you": combatant_summary("You", you_dirs) if you_dirs is not None else None,
            "others": others,
        })
    npcs.sort(key=lambda n: -(n["melee_damage_to"] + n["spell_damage_to"]))
    return npcs


def _build_encounter_damage_totals(totals_rows, duration_s):
    """The merged-encounters counterpart to _build_encounter_breakdown_npcs:
    same per-(combatant, verb, direction) rows, but summed across every NPC
    into one outgoing/incoming total per combatant instead of one block per
    mob -- for a "whole thing merged" view once several fights (or several
    cherry-picked mobs) are combined and a per-mob breakdown isn't the
    point."""
    def by_direction(direction):
        by_combatant: dict[str, list] = {}
        for r in totals_rows:
            if r["direction"] == direction:
                by_combatant.setdefault(r["combatant"], []).append(r)
        combatants = []
        for name, attacks in by_combatant.items():
            total_damage = sum(a["total_damage"] for a in attacks)
            combatants.append({
                "name": name,
                "total_damage": total_damage,
                "attempts": sum(a["attempts"] for a in attacks),
                "dps": round(total_damage / duration_s, 1),
                "attacks": sorted(attacks, key=lambda a: -a["total_damage"]),
            })
        combatants.sort(key=lambda c: -c["total_damage"])
        return combatants

    return {"out": by_direction("out"), "in": by_direction("in")}


@app.get("/encounters/breakdown", response_class=HTMLResponse)
def encounter_breakdown(request: Request, character: str, start_ts: str, stop_ts: str = "", npc: str = "", embed: bool = False):
    start_dt = datetime.fromisoformat(start_ts)
    end_dt = datetime.fromisoformat(stop_ts) if stop_ts else datetime.now()
    duration_s = max(round((end_dt - start_dt).total_seconds()), 1)

    windows = [{"character": character, "start_ts": start_ts, "stop_ts": stop_ts, "npc": npc or None}]
    npcs = _build_encounter_breakdown_npcs(windows, label_self_as_you=True, split_you=True, duration_s=duration_s)
    healers = _build_encounter_healing(windows, label_self_as_you=True, duration_s=duration_s)
    procs = _compute_encounter_procs(windows)

    return templates.TemplateResponse(request, "encounter_breakdown.html", {
        "npcs": npcs,
        "damage_totals": None,
        "healers": healers,
        "procs": procs["procs"],
        "rune_instances": procs["rune_instances"],
        "merged": False,
        "windows": None,
        "start_ts": start_ts,
        "stop_ts": stop_ts or end_dt.isoformat(timespec="seconds"),
        "duration_s": duration_s,
        "filters": {"character": character, "start_ts": start_ts, "stop_ts": stop_ts, "npc": npc},
        # Suppresses base.html's nav -- set when loaded inside /encounters/compare's
        # iframes, where a full nav banner per side just wastes vertical space and
        # its links would navigate that iframe away from the breakdown.
        "embed": embed,
    })


@app.get("/encounters/breakdown/merged", response_class=HTMLResponse)
def encounter_breakdown_merged(
    request: Request,
    character: list[str] = Query(...),
    start_ts: list[str] = Query(...),
    stop_ts: list[str] = Query(default=[]),
    npc: list[str] = Query(default=[]),
):
    # Aligned by index -- one (character, start_ts, stop_ts, npc) tuple per
    # selected item. Missing/blank stop_ts/npc entries pad out to an
    # open-ended window / no-mob-filter respectively, same as the
    # single-encounter route's stop_ts default. A blank npc means "the whole
    # encounter"; a set npc means one specific mob was cherry-picked out of
    # it (via the per-mob checkboxes on /encounters and /live).
    stop_ts = stop_ts + [""] * (len(character) - len(stop_ts))
    npc = npc + [""] * (len(character) - len(npc))
    windows = [
        {"character": c, "start_ts": s, "stop_ts": e or None, "npc": n or None}
        for c, s, e, n in zip(character, start_ts, stop_ts, npc)
    ]
    if not windows:
        raise HTTPException(400, "at least one encounter is required")

    # Damage is scoped per-selection (an npc-filtered window only lets that
    # mob's rows through), but duration/healing aren't npc-scoped -- heals
    # don't have a mob side, and two mob selections that share the same
    # encounter time range shouldn't double-count that time. So duration and
    # healing use the distinct (character, start, stop) ranges only, with
    # any npc filters collapsed out.
    seen_ranges = set()
    unique_time_windows = []
    for w in windows:
        key = (w["character"], w["start_ts"], w["stop_ts"])
        if key not in seen_ranges:
            seen_ranges.add(key)
            unique_time_windows.append({"character": w["character"], "start_ts": w["start_ts"], "stop_ts": w["stop_ts"]})

    # Combined duration is the sum of each distinct range's own span, not
    # the wall-clock distance between the first and last -- these are
    # disjoint fights merged together, and DPS should reflect only the time
    # actually spent in them.
    duration_s = 0.0
    for w in unique_time_windows:
        start_dt = datetime.fromisoformat(w["start_ts"])
        end_dt = datetime.fromisoformat(w["stop_ts"]) if w["stop_ts"] else datetime.now()
        duration_s += max((end_dt - start_dt).total_seconds(), 0.1)
    duration_s = max(round(duration_s), 1)

    _, _, totals_rows = _compute_encounter_combat_breakdown(windows, label_self_as_you=False)
    damage_totals = _build_encounter_damage_totals(totals_rows, duration_s)
    healers = _build_encounter_healing(unique_time_windows, label_self_as_you=False, duration_s=duration_s)
    procs = _compute_encounter_procs(unique_time_windows)

    return templates.TemplateResponse(request, "encounter_breakdown.html", {
        "npcs": [],
        "damage_totals": damage_totals,
        "healers": healers,
        "procs": procs["procs"],
        "rune_instances": procs["rune_instances"],
        "merged": True,
        "windows": windows,
        "start_ts": windows[0]["start_ts"],
        "stop_ts": windows[-1]["stop_ts"] or "",
        "duration_s": duration_s,
        "filters": {"character": "", "start_ts": "", "stop_ts": ""},
    })


@app.get("/encounters/compare", response_class=HTMLResponse)
def encounters_compare(
    request: Request,
    character: list[str] = Query(...),
    start_ts: list[str] = Query(...),
    stop_ts: list[str] = Query(default=[]),
    npc: list[str] = Query(default=[]),
):
    # Exactly 2 -- unlike /encounters/breakdown/merged (which sums an
    # arbitrary number of picks into one combined view), this shows each
    # side's own full breakdown independently (embedded via iframe, so
    # zero duplication of the single-encounter rendering/computation) with
    # their .scroll-frame tables scroll-synced left/right -- for lining up
    # the same column (e.g. hit%) across two gear-loadout runs, most useful
    # paired with a named Encounter Start marker (see
    # [[project_encounter_markers]]).
    if len(character) != 2 or len(start_ts) != 2:
        raise HTTPException(400, "compare requires exactly 2 encounters")
    stop_ts = stop_ts + [""] * (2 - len(stop_ts))
    npc = npc + [""] * (2 - len(npc))
    sides = [
        {"character": c, "start_ts": s, "stop_ts": e, "npc": n}
        for c, s, e, n in zip(character, start_ts, stop_ts, npc)
    ]
    return templates.TemplateResponse(request, "encounter_compare.html", {"sides": sides})


@app.get("/api/encounters/detail")
def api_encounter_detail(character: str, start_ts: str, stop_ts: str = ""):
    # Per-mob breakdown for one encounter -- fetched on demand (only when
    # expanded in the UI) rather than eagerly for every encounter in the
    # list, since that's cheap for one encounter's handful of events but
    # wasteful multiplied across dozens of list rows. Aggregated in Python
    # since per-encounter event volume is small and it avoids a much uglier
    # multi-way-pivot SQL query.
    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            clauses = [
                "c.name = %s", "ev.ts >= %s",
                f"ev.event_type IN {DAMAGE_EVENT_TYPES_SQL[:-1]},'spell_resist')",
            ]
            params = [character, start_ts]
            if stop_ts:
                clauses.append("ev.ts <= %s")  # inclusive -- see api_encounters for why
                params.append(stop_ts)
            cur.execute(
                "SELECT ev.source_name, ev.source_type, ev.target_name, ev.target_type, "
                "ev.event_type, ev.amount, ev.outcome, ev.extra "
                "FROM events ev JOIN characters c ON ev.character_id=c.id "
                f"WHERE {' AND '.join(clauses)}",
                params,
            )
            events = cur.fetchall()
    finally:
        conn.close()

    def _is_damage_shield(ev):
        if not ev["extra"]:
            return False
        return json.loads(ev["extra"]).get("damage_shield", False)

    mobs: dict[str, dict] = {}
    _EVADE_OUTCOMES = ("dodge", "parry", "block", "riposte")

    def mob_row(name):
        return mobs.setdefault(name, {
            "mob": name, "damage_out": 0, "damage_in": 0,
            "swings": 0, "landed": 0, "crits": 0,
            "their_swings": 0, "their_landed": 0, "their_crits": 0, "evaded": 0,
            "spell_attempts": 0, "resisted": 0, "ds_out": 0, "ds_in": 0,
        })

    for ev in events:
        is_ds = _is_damage_shield(ev)
        if ev["source_type"] == "you" and ev["target_name"]:
            row = mob_row(ev["target_name"])
            if ev["amount"]:
                row["damage_out"] += ev["amount"]
                if is_ds:
                    row["ds_out"] += ev["amount"]
            if ev["event_type"] == "melee":
                row["swings"] += 1
                if ev["outcome"] in ("hit", "crit"):
                    row["landed"] += 1
                if ev["outcome"] == "crit":
                    row["crits"] += 1
            elif ev["event_type"] in ("spell_damage", "spell_resist") and not is_ds:
                # damage shield ticks are automatic reflect damage, not a
                # targeted spell cast -- excluded so they don't dilute resist%
                row["spell_attempts"] += 1
                if ev["outcome"] == "resist":
                    row["resisted"] += 1
        if ev["target_type"] == "you" and ev["source_name"]:
            row = mob_row(ev["source_name"])
            if ev["amount"]:
                row["damage_in"] += ev["amount"]
                if is_ds:
                    row["ds_in"] += ev["amount"]
            if ev["event_type"] == "melee":
                row["their_swings"] += 1
                if ev["outcome"] in ("hit", "crit"):
                    row["their_landed"] += 1
                if ev["outcome"] == "crit":
                    row["their_crits"] += 1
                if ev["outcome"] in _EVADE_OUTCOMES:
                    row["evaded"] += 1

    # Contributor breakdown per mob -- not just your own damage, but anyone
    # else's (party member, or eventually a named pet) who also fought it.
    # "Mob" confirmed above via your own engagement is reused here as the
    # anchor: a proper-noun name only counts as the mob side if it's already
    # confirmed, or is an unambiguous article-prefixed generic name -- same
    # reasoning as the encounter-level mob detection.
    confirmed_mobs = set(mobs.keys())

    def _is_mob(actor_type, name):
        return bool(name) and (actor_type == "npc" or name in confirmed_mobs)

    contributors: dict[str, dict[str, int]] = {}
    for ev in events:
        if not ev["amount"]:
            continue
        s_type, s_name, t_type, t_name = ev["source_type"], ev["source_name"], ev["target_type"], ev["target_name"]
        if s_name and t_name and _is_mob(t_type, t_name) and not _is_mob(s_type, s_name):
            actor = "You" if s_type == "you" else s_name
            contributors.setdefault(t_name, {})
            contributors[t_name][actor] = contributors[t_name].get(actor, 0) + ev["amount"]

    result = []
    for row in mobs.values():
        row_contributors = contributors.get(row["mob"], {})
        result.append({
            "mob": row["mob"],
            "damage_out": row["damage_out"],
            "damage_in": row["damage_in"],
            "ds_out": row["ds_out"],
            "ds_in": row["ds_in"],
            "contributors": [
                {"name": name, "damage_out": dmg}
                for name, dmg in sorted(row_contributors.items(), key=lambda kv: -kv[1])
            ],
            "hit_pct": round(row["landed"] / row["swings"] * 100, 1) if row["swings"] else None,
            "crit_pct": round(row["crits"] / row["landed"] * 100, 1) if row["landed"] else None,
            "their_hit_pct": round(row["their_landed"] / row["their_swings"] * 100, 1) if row["their_swings"] else None,
            "their_crit_pct": round(row["their_crits"] / row["their_landed"] * 100, 1) if row["their_landed"] else None,
            # your evasion against this mob's attacks (dodge/parry/block/riposte)
            "evasion_pct": round(row["evaded"] / row["their_swings"] * 100, 1) if row["their_swings"] else None,
            # this mob resisting your spells -- resisted / (landed + resisted)
            "resist_pct": round(row["resisted"] / row["spell_attempts"] * 100, 1) if row["spell_attempts"] else None,
        })
    result.sort(key=lambda r: r["damage_out"], reverse=True)
    return JSONResponse(result)


@app.get("/api/encounters/log")
def api_encounter_log(character: str, start_ts: str, stop_ts: str = "", mob: str = ""):
    # The filtered "combat log" for one encounter (or one mob within it) --
    # sourced from `events`, not raw_lines, so it's inherently just the
    # already-parsed/relevant lines (chat and skill-up noise never became
    # events in the first place). Same-named mobs can't be told apart from
    # text alone, so a mob filter matches every instance of that name.
    clauses = ["c.name = %s", "ev.ts >= %s"]
    params = [character, start_ts]
    if stop_ts:
        clauses.append("ev.ts <= %s")
        params.append(stop_ts)
    if mob:
        clauses.append("(ev.source_name = %s OR ev.target_name = %s)")
        params.extend([mob, mob])

    conn = live_window.connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ev.ts, ev.raw_line FROM events ev JOIN characters c ON ev.character_id=c.id "
                f"WHERE {' AND '.join(clauses)} ORDER BY ev.ts, ev.id",
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    return JSONResponse([{"ts": r["ts"].isoformat(), "raw_line": r["raw_line"]} for r in rows])


def _safe_next(next_url: str) -> str:
    # Only ever redirect back within this app.
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else "/encounters"


def _picker_context(request: Request, error: str = "") -> dict:
    """Everything the Live log picker bar (_live_picker.html) shows."""
    try:
        window = live_window.state()
    except Exception as e:  # unreadable/unidentifiable remembered log -- still show the picker
        window, error = {}, error or f"{type(e).__name__}: {e}"
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return {
        "state": window,
        "logs": live_window.list_logs(),
        "last": live_window.last_selected(),
        "default_window": live_window.DEFAULT_WINDOW,
        "has_folder": bool(db.enabled_log_roots()),
        "suggested": [] if db.enabled_log_roots() else live_window.suggested_log_folders(),
        "tailer": tailer_service.current().status() if tailer_service.current() else None,
        "windows": live_window.WINDOWS,
        "error": error or request.query_params.get("picker_error", ""),
        "next": here,
    }


def _picker_datetime(date: str, hhmm: str, which: str, end_of_day: bool) -> datetime | None:
    date, hhmm = date.strip(), hhmm.strip()
    if not date:
        if hhmm:
            raise ValueError(f"{which} has a time but no date.")
        return None
    day = datetime.strptime(date, "%Y-%m-%d")
    if not hhmm:
        return day.replace(hour=23, minute=59, second=59) if end_of_day else day
    m = re.fullmatch(r"([01]?\d|2[0-3]):?([0-5]\d)", hhmm)
    if not m:
        raise ValueError(f"{which} time {hhmm!r} isn't a 24-hour HHMM time (e.g. 1830).")
    # a To time covers its whole minute ("0200" = through 02:00:59)
    return day.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=59 if end_of_day else 0)


@app.post("/live-window/select")
def live_window_select(
    log_path: str = Form(...), window: str = Form(live_window.DEFAULT_WINDOW), next: str = Form("/encounters"),
    character: str = Form(""), server: str = Form(""),
    start_date: str = Form(""), start_time: str = Form(""), end_date: str = Form(""), end_time: str = Form(""),
):
    target = _safe_next(next)
    try:
        start_dt = end_dt = None
        if window == "range":
            # date pickers + 24-hour HHMM text boxes (a colon is fine too); no From time = start of
            # that day, no To time = the end of it
            start_dt = _picker_datetime(start_date, start_time, "From", end_of_day=False)
            end_dt = _picker_datetime(end_date, end_time, "To", end_of_day=True)
        state = live_window.select(log_path, window, character, server, start=start_dt, end=end_dt)
        # ...and that's the log the in-app tailer follows from now on.
        tailer_service.get().follow(state["path"])
    except (ValueError, OSError, RuntimeError) as e:
        sep = "&" if "?" in target else "?"
        return RedirectResponse(f"{target}{sep}picker_error={quote(str(e))}", status_code=303)
    # Drop the page's own time filters -- they belonged to the old window.
    path = target.split("?", 1)[0]
    return RedirectResponse(path, status_code=303)


@app.post("/live-window/rotate")
def live_window_rotate(next: str = Form("/live")):
    """mv <log> <log>.<date>; touch <log> -- see live_window.rotate. The
    window keeps what it has and the tailer keeps recording; neither misses
    a line across the switch."""
    target = _safe_next(next).split("?", 1)[0]
    try:
        result = live_window.rotate()
    except (ValueError, OSError) as e:
        return RedirectResponse(f"{target}?picker_error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"{target}?rotated={quote(Path(result['archive']).name)}", status_code=303)


@app.post("/live-window/log-folder")
def live_window_log_folder(dir: str = Form(...), game: str = Form(...), next: str = Form("/encounters")):
    """Browse's "use this folder as my log folder" -- what the picker's
    dropdown lists from then on. Stored in the database, not a file."""
    if game not in ("eql", "eq") or not os.path.isdir(dir):
        return RedirectResponse(_safe_next(next), status_code=303)
    db.set_log_folder(game, dir)
    return RedirectResponse(_safe_next(next).split("?", 1)[0], status_code=303)


@app.get("/live-window/browse", response_class=HTMLResponse)
def live_window_browse(request: Request, dir: str = "", next: str = "/encounters", window: str = ""):
    listing = live_window.browse(dir or None)
    current = live_window.state() if not window else {}
    return templates.TemplateResponse(request, "live_browse.html", {
        "listing": listing,
        "next": _safe_next(next),
        "window": window or (current.get("window") if current else "") or live_window.DEFAULT_WINDOW,
        "windows": live_window.WINDOWS,
    })


@app.get("/live", response_class=HTMLResponse)
def live(request: Request):
    # Live view: the selected log's window (live_window.py). The current
    # zone comes from the window if it has a zone change, else from what's
    # recorded for this character before it (e.g. a "From now on" window
    # that started mid-zone).
    window = live_window.state()
    max_id, current_zone = 0, None
    if window and not window.get("missing"):
        conn = live_window.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(id) AS max_id FROM events")
                max_id = cur.fetchone()["max_id"] or 0
                cur.execute(
                    "SELECT target_name FROM events WHERE event_type='zone_change' AND source_type='you' "
                    "ORDER BY id DESC LIMIT 1"
                )
                row = cur.fetchone()
                if not row:
                    cur.execute(
                        "SELECT target_name FROM kb.events WHERE event_type='zone_change' AND source_type='you' "
                        "AND character_id=%s ORDER BY ts DESC, id DESC LIMIT 1",
                        (window["character_id"],),
                    )
                    row = cur.fetchone()
                current_zone = row["target_name"] if row else None
        finally:
            conn.close()
    return templates.TemplateResponse(request, "live.html", {
        "start_id": max_id, "current_zone": current_zone, "ready": bool(window) and not window.get("missing"),
        "generation": window.get("generation") if window else None, "picker": _picker_context(request),
        "rotated": request.query_params.get("rotated", ""),
    })


@app.get("/alerts", response_class=HTMLResponse)
def alerts_list(request: Request):
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ar.*, g.code AS game_code FROM alert_rules ar "
                "LEFT JOIN games g ON ar.game_id=g.id ORDER BY ar.id DESC"
            )
            rules = cur.fetchall()
            for r in rules:
                r["reaction_types_list"] = (r["reaction_types"] or "").split(",")
                r["reaction_config_dict"] = json.loads(r["reaction_config"]) if r["reaction_config"] else {}
            cur.execute(
                "SELECT al.*, ar.name AS rule_name FROM alert_log al "
                "JOIN alert_rules ar ON al.rule_id=ar.id ORDER BY al.ts DESC LIMIT 100"
            )
            log = cur.fetchall()
            cur.execute("SELECT id, code FROM games")
            games = cur.fetchall()
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "alerts.html",
        {"rules": rules, "log": log, "games": games, "boxes": overlay_boxes.BOXES},
    )


def _reaction_config(sound_file: str, overlay_text: str, duration_seconds: str, countdown: bool, box: str) -> dict:
    reaction_config = {}
    if sound_file:
        reaction_config["sound_file"] = sound_file
    if overlay_text:
        reaction_config["overlay_text"] = overlay_text
    if duration_seconds:
        reaction_config["duration_seconds"] = int(duration_seconds)
    if countdown:
        reaction_config["countdown"] = True
    if box:
        reaction_config["box"] = box
    return reaction_config


@app.post("/alerts/create")
def alerts_create(
    name: str = Form(...), description: str = Form(""), game_id: str = Form(""),
    match_type: str = Form(...), pattern: str = Form(...),
    reaction_types: list[str] = Form([]), sound_file: str = Form(""),
    overlay_text: str = Form(""), duration_seconds: str = Form(""),
    countdown: bool = Form(False), cooldown_seconds: int = Form(0), box: str = Form(""),
):
    reaction_config = _reaction_config(sound_file, overlay_text, duration_seconds, countdown, box)

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO alert_rules (game_id, name, description, match_type, pattern, "
                "reaction_types, reaction_config, cooldown_seconds, enabled) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1)",
                (
                    int(game_id) if game_id else None, name, description, match_type, pattern,
                    ",".join(reaction_types), json.dumps(reaction_config) if reaction_config else None,
                    cooldown_seconds,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/{rule_id}/update")
def alerts_update(
    rule_id: int,
    name: str = Form(...), description: str = Form(""), game_id: str = Form(""),
    match_type: str = Form(...), pattern: str = Form(...),
    reaction_types: list[str] = Form([]), sound_file: str = Form(""),
    overlay_text: str = Form(""), duration_seconds: str = Form(""),
    countdown: bool = Form(False), cooldown_seconds: int = Form(0), box: str = Form(""),
):
    reaction_config = _reaction_config(sound_file, overlay_text, duration_seconds, countdown, box)

    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE alert_rules SET game_id=%s, name=%s, description=%s, match_type=%s, pattern=%s, "
                "reaction_types=%s, reaction_config=%s, cooldown_seconds=%s WHERE id=%s",
                (
                    int(game_id) if game_id else None, name, description, match_type, pattern,
                    ",".join(reaction_types), json.dumps(reaction_config) if reaction_config else None,
                    cooldown_seconds, rule_id,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/{rule_id}/toggle")
def alerts_toggle(rule_id: int):
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE alert_rules SET enabled = NOT enabled WHERE id=%s", (rule_id,))
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.post("/alerts/{rule_id}/delete")
def alerts_delete(rule_id: int):
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            # A firing-history row is meaningless once its rule is gone --
            # alert_log.rule_id FKs to alert_rules, so it has to go first.
            cur.execute("DELETE FROM alert_log WHERE rule_id=%s", (rule_id,))
            cur.execute("DELETE FROM alert_rules WHERE id=%s", (rule_id,))
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/alerts", status_code=303)


@app.get("/import")
def import_form():
    return RedirectResponse("/database", status_code=303)


def _database_context(request: Request, folder: str = "", message: str = "", error: str = "") -> dict:
    from eq_log_suite import facts, maintenance
    conn = db.get_connection()
    try:
        recorded = facts.recorded_logs(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT log_source_id, MIN(start_ts) AS first, MAX(end_ts) AS last FROM recorded_ranges "
                        "GROUP BY log_source_id")
            spans = {r["log_source_id"]: r for r in cur.fetchall()}
    finally:
        conn.close()
    for r in recorded:
        r["exists"] = os.path.isfile(r["file_path"])
        span = spans.get(r["id"]) or {}
        r["first"], r["last"] = span.get("first"), span.get("last")
    listing = live_window.browse(folder or None)
    recorded_paths = {r["file_path"] for r in recorded}
    for l in listing["logs"]:
        l["recorded"] = l["path"] in recorded_paths
    svc = tailer_service.current()
    return {
        "recorded": recorded, "listing": listing, "archives": maintenance.list_archives(),
        "archive_dir": str(maintenance.archive_dir()), "job": maintenance.status(),
        "following": svc.following if svc else None, "games": sorted(db.enabled_games()) or ["eql"],
        "message": message, "error": error,
    }


@app.get("/database", response_class=HTMLResponse)
def database_page(request: Request, folder: str = "", message: str = "", error: str = ""):
    return templates.TemplateResponse(request, "database.html", _database_context(request, folder, message, error))


@app.get("/api/database/status")
def database_status():
    from eq_log_suite import maintenance
    return JSONResponse(maintenance.status())


def _start_job(kind, folder="", **kwargs):
    from eq_log_suite import maintenance
    try:
        maintenance.start(kind, **kwargs)
    except (RuntimeError, ValueError) as e:
        return RedirectResponse(f"/database?folder={quote(folder)}&error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/database?folder={quote(folder)}", status_code=303)


@app.post("/database/add")
async def database_add(request: Request):
    form = await request.form()
    folder = form.get("folder", "")
    game = form.get("game") or None
    items = [{"path": p, "game": game, "character": form.get(f"character:{p}") or None,
              "server": form.get(f"server:{p}") or None} for p in form.getlist("path")]
    items += [{"path": p.strip(), "game": game} for p in (form.get("other_paths") or "").splitlines() if p.strip()]
    if not items:
        return RedirectResponse(f"/database?folder={quote(folder)}&error={quote('Tick at least one file.')}",
                                status_code=303)
    return _start_job("add", folder, items=items)


@app.post("/database/rebuild")
async def database_rebuild(request: Request):
    form = await request.form()
    logs = form.getlist("log")
    if not logs:
        return RedirectResponse("/database?error=" + quote("Tick at least one log to rebuild from."), status_code=303)
    if form.get("confirm") != "yes":
        return RedirectResponse("/database?error=" + quote("Tick the confirmation box to rebuild."), status_code=303)
    archive_first = None
    if form.get("archive_first"):
        archive_first = {"name": form.get("archive_name", ""), "note": form.get("archive_note", ""),
                         "folder": form.get("archive_folder", "")}
    return _start_job("rebuild", logs=logs, archive_first=archive_first,
                      reset_settings=bool(form.get("reset_settings")))


@app.post("/database/archive")
def database_archive(name: str = Form(""), note: str = Form(""), folder: str = Form("")):
    return _start_job("archive", name=name, note=note, folder=folder)
