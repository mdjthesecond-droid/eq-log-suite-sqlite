"""The per-file tailing loop: follows one log as it's appended to, writes
new lines to the database via the same path the importer uses (with the
same duplicate checks -- coverage.py), runs the alert engine on each parsed
event, and broadcasts live DPS/hit%/crit% snapshots + alert reactions to
any connected overlay process over a local Unix socket.

It runs inside the web app (tailer_service.py), following whichever log is
selected in the Live picker -- there's no separate tailer to start and no
folder scanning. tail_log_source() is the loop itself.
"""

import asyncio
import calendar
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eq_log_suite import coverage, db, facts, ingest
from eq_log_suite.alerts import AlertEngine
from eq_log_suite.parsers.registry import get_parser

POLL_INTERVAL = 0.25
DEFAULT_SOCKET_PATH = "/tmp/eq_log_suite_overlay.sock"
# While idle at the end of a log, how often to check whether the path now
# points at a different file than the one open (see _replaced).
FILE_IDENTITY_CHECK_SECONDS = 2


def _replaced(path, f) -> bool:
    """True if `path` now names a different file than the open handle `f`.
    A missing path is not "replaced" -- nothing to switch to yet."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    cur = os.fstat(f.fileno())
    return (st.st_dev, st.st_ino) != (cur.st_dev, cur.st_ino)

# Log rotation, to keep an actively-tailed eqlog file from growing unbounded
# over a long-running character. EQ doesn't hold the log file open for the
# whole session -- it notices the path disappear and starts writing a fresh
# file there (or picks up an existing empty one immediately) on its own, so
# renaming the file aside and recreating an empty one at the original path
# is safe to do live, not just while EQ is closed. Policy (whether to
# auto-rotate at all, and how) is per-game -- see db.get_rotation_settings --
# and configurable from the home page; mode='manual' (the default for a game
# that's never been configured) means no automatic schedule at all, only the
# "Rotate now" button (which sets manual_trigger_at, honored regardless of
# mode).
#
# Rather than scheduling a single "next rotation" moment (which would miss
# entirely if the tailer wasn't running at that exact instant), each
# log_source persists last_rotated_at (see db.mark_log_source_rotated) and
# every loop tick asks "has a rotation boundary passed since we last
# rotated?" via _most_recent_weekday_boundary/_most_recent_month_day_boundary.
# That covers all of: rotating right on time while running through the
# boundary, rotating on schedule even while idle (no new lines, loop still
# ticks), and catching up immediately on startup if the tailer was off when
# the boundary passed -- whether that was five minutes ago or two weeks ago
# (e.g. back from vacation) -- instead of waiting for the next one.
from eq_log_suite.rotation import ROTATION_TZ, next_file, rotate_log_file  # noqa: E402
ROTATION_SETTINGS_REFRESH_SECONDS = 15  # how often each tail task re-reads its game's policy


def _most_recent_weekday_boundary(before: datetime, weekday: int, hour: int) -> datetime:
    """The most recent `weekday` (0=Monday..6=Sunday) at `hour`:00 in
    ROTATION_TZ that is <= `before` (which must be tz-aware)."""
    local = before.astimezone(ROTATION_TZ)
    candidate = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    days_back = (candidate.weekday() - weekday) % 7
    candidate -= timedelta(days=days_back)
    if candidate > local:
        candidate -= timedelta(weeks=1)
    return candidate


def _most_recent_month_day_boundary(before: datetime, day_of_month: int, hour: int) -> datetime:
    """The most recent `day_of_month` (1-31, capped to the last real day of
    a short month -- e.g. 31 means "last day" in a 30-day month) at
    `hour`:00 in ROTATION_TZ that is <= `before`."""
    local = before.astimezone(ROTATION_TZ)

    def boundary_for(year: int, month: int) -> datetime:
        day = min(day_of_month, calendar.monthrange(year, month)[1])
        return datetime(year, month, day, hour, 0, 0, tzinfo=ROTATION_TZ)

    candidate = boundary_for(local.year, local.month)
    if candidate > local:
        year, month = (local.year, local.month - 1) if local.month > 1 else (local.year - 1, 12)
        candidate = boundary_for(year, month)
    return candidate


def _rotation_due(settings: dict, wall_now: datetime, last_rotated_at: datetime | None, current_size: int) -> bool:
    """True if `settings` (a rotation_settings row, or db.get_rotation_settings's
    manual-only default) calls for a rotation right now. The manual trigger
    (the home page's "Rotate now" button) always takes priority and applies
    regardless of mode."""
    manual_trigger_at = settings.get("manual_trigger_at")
    if manual_trigger_at is not None:
        trigger = manual_trigger_at.replace(tzinfo=timezone.utc)
        if last_rotated_at is None or last_rotated_at < trigger:
            return True

    mode = settings.get("mode", "manual")
    if mode == "day_of_week" and settings.get("day_of_week") is not None:
        boundary = _most_recent_weekday_boundary(wall_now, settings["day_of_week"], settings["hour"])
        return last_rotated_at is None or last_rotated_at < boundary
    if mode == "day_of_month" and settings.get("day_of_month") is not None:
        boundary = _most_recent_month_day_boundary(wall_now, settings["day_of_month"], settings["hour"])
        return last_rotated_at is None or last_rotated_at < boundary
    if mode == "size" and settings.get("size_bytes"):
        return current_size >= settings["size_bytes"]
    return False  # mode == "manual" (or an unconfigured mode field): no automatic schedule


def _unread(f) -> bool:
    """True if the open file has bytes past the current position."""
    return os.fstat(f.fileno()).st_size > f.tell()

# DPS meter tuning: how it decides combat has ended (freeze, don't reset to
# zero) vs. is still ongoing between hits, and how often it re-broadcasts a
# still-active encounter so the on-screen timer visibly keeps ticking even
# between hits.
COMBAT_TIMEOUT_SECONDS = 6.0
DPS_TICK_INTERVAL = 0.5
# How long an in-combat/out-of-combat alert stays on screen before the
# overlay clear it -- separate from COMBAT_TIMEOUT_SECONDS, which
# only decides when combat itself is considered over.
COMBAT_ALERT_DURATION_SECONDS = 10.0
# Off by default -- was useful to confirm CombatTracker/DPSTracker work
# correctly, but the user doesn't want a dedicated in/out-of-combat box
# any more now that fixed, user-assignable alert boxes exist (see
# eq_log_suite/overlay/boxes.py). Flip back to True to re-enable.
COMBAT_STATE_ALERTS_ENABLED = False


class DPSTracker:
    """Tracks one character's outgoing damage, melee accuracy, and crit rate
    for a live combat meter. Combat is considered over -- and the displayed
    numbers frozen rather than reset -- after COMBAT_TIMEOUT_SECONDS with no
    new activity from this character, matching the usual EQ-parser
    convention (GamParse/EQLogParser use a similar ~6s window).

    Hit%/crit% are computed from melee swings only (event_type == 'melee':
    autoattack plus weapon-skill specials like backstab), not spell/ability
    damage -- that's the conventional meaning of "hit rate" in EQ parlance.
    """

    def __init__(self, label: str):
        self.label = label
        self.active = False
        self.total_damage = 0
        self.swings = 0
        self.landed = 0
        self.crits = 0
        self.start_time: float | None = None
        self.last_activity_time: float | None = None
        self.last_broadcast = 0.0

    def _ensure_active(self, now: float):
        if not self.active:
            self.active = True
            self.start_time = now
            self.total_damage = 0
            self.swings = 0
            self.landed = 0
            self.crits = 0

    def record_damage(self, amount: int, now: float):
        self._ensure_active(now)
        self.total_damage += amount
        self.last_activity_time = now

    def record_swing(self, outcome: str | None, now: float):
        """Called for every melee event from you, hit or miss alike, so
        hit%/crit% reflect accuracy rather than just damage-dealing hits."""
        self._ensure_active(now)
        self.swings += 1
        if outcome in ("hit", "crit"):
            self.landed += 1
            if outcome == "crit":
                self.crits += 1
        self.last_activity_time = now

    def check_timeout(self, now: float) -> bool:
        """Returns True exactly on the active->paused transition."""
        if self.active and now - self.last_activity_time > COMBAT_TIMEOUT_SECONDS:
            self.active = False
            return True
        return False

    def force_start(self, now: float):
        """Forces a fresh window to begin exactly at `now`, discarding
        whatever was previously tracked -- unlike _ensure_active (which only
        resets if not already active), this always resets. Driven by an
        explicit "Encounter Start" /say marker (see h_encounter_marker) so a
        dummy/gear-testing pull gets its own clean window regardless of
        whatever combat state preceded it."""
        self.active = True
        self.start_time = now
        self.total_damage = 0
        self.swings = 0
        self.landed = 0
        self.crits = 0
        self.last_activity_time = now

    def force_stop(self, now: float) -> dict | None:
        """Freezes the window exactly at `now`, rather than waiting for the
        natural COMBAT_TIMEOUT_SECONDS gap, and returns its final snapshot.
        Driven by an explicit "Encounter Stop" /say marker."""
        if self.start_time is None:
            return None
        self.active = False
        self.last_activity_time = now
        return self.snapshot(now)

    def snapshot(self, now: float) -> dict | None:
        if self.start_time is None:
            return None
        end = now if self.active else self.last_activity_time
        elapsed = max(end - self.start_time, 0.1)
        return {
            "kind": "dps",
            "key": "dps_meter",
            "label": self.label,
            "state": "active" if self.active else "paused",
            "damage": self.total_damage,
            "elapsed": round(elapsed, 1),
            "dps": round(self.total_damage / elapsed, 1),
            "hit_pct": round(self.landed / self.swings * 100, 1) if self.swings else None,
            "crit_pct": round(self.crits / self.landed * 100, 1) if self.landed else None,
        }


class CombatTracker:
    """Tracks distinct mobs you've swung at recently, to broadcast an
    in-combat/out-of-combat alert with a live "how many mobs" count --
    same COMBAT_TIMEOUT_SECONDS window DPSTracker uses to decide combat
    has ended, but keyed per-mob rather than a single active/paused flag.
    """

    def __init__(self, label: str):
        self.label = label
        self.mobs: dict[str, float] = {}  # target_name -> last swing time

    def record(self, target_name: str, now: float) -> bool:
        """Adds/refreshes a mob's activity timestamp. Returns True whenever
        target_name is newly added -- covers both the first hit after being
        fully out of combat and a new mob joining an already-ongoing fight."""
        is_new = target_name not in self.mobs
        self.mobs[target_name] = now
        return is_new

    def prune(self, now: float) -> bool:
        """Drops mobs idle past the combat timeout. Returns True exactly on
        the non-empty -> empty transition (all mobs disengaged)."""
        was_active = bool(self.mobs)
        stale = [name for name, t in self.mobs.items() if now - t > COMBAT_TIMEOUT_SECONDS]
        for name in stale:
            del self.mobs[name]
        return was_active and not self.mobs

    @property
    def count(self) -> int:
        return len(self.mobs)


class MobDamageTracker:
    """Tracks cumulative damage taken by each currently-engaged mob, from
    any source -- you, another party member, or (per the same classify_actor
    ambiguity CombatTracker/DPSTracker's party numbers already accept) a
    pet or unique-named NPC ally. "The mob you're hitting" is just whichever
    target you personally dealt damage to most recently; its running total
    is everyone's damage against that specific name, not a fight-wide sum
    across every mob in an AoE pull.
    """

    def __init__(self):
        self.damage: dict[str, int] = {}
        self.last_hit: dict[str, float] = {}
        self.current_target: str | None = None

    def record(self, target_name: str, amount: int, now: float, *, is_self: bool):
        self.damage[target_name] = self.damage.get(target_name, 0) + amount
        self.last_hit[target_name] = now
        if is_self:
            self.current_target = target_name

    def clear(self, target_name: str):
        """Drops a mob's tally -- called on its death so the next mob with
        the same name (a fresh trash spawn) starts from zero, not wherever
        the last one's health bar left off."""
        self.damage.pop(target_name, None)
        self.last_hit.pop(target_name, None)
        if self.current_target == target_name:
            self.current_target = None

    def prune(self, now: float):
        stale = [name for name, t in self.last_hit.items() if now - t > COMBAT_TIMEOUT_SECONDS]
        for name in stale:
            self.clear(name)

    def current(self) -> tuple[str, int] | None:
        if self.current_target is None:
            return None
        return self.current_target, self.damage.get(self.current_target, 0)


class OverlayBroadcaster:
    def __init__(self):
        self.clients: set[asyncio.StreamWriter] = set()
        self.server = None

    async def start(self, socket_path: str):
        if os.path.exists(socket_path):
            os.remove(socket_path)
        self.server = await asyncio.start_unix_server(self._handle_client, path=socket_path)

    async def _handle_client(self, reader, writer):
        self.clients.add(writer)
        try:
            while not reader.at_eof():
                await reader.read(1024)  # overlay clients are receive-only; drain any input
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    def send(self, obj: dict):
        data = (json.dumps(obj, default=str) + "\n").encode("utf-8")
        for writer in list(self.clients):
            try:
                writer.write(data)
            except (ConnectionResetError, BrokenPipeError):
                self.clients.discard(writer)


async def tail_log_source(conn, log_source, broadcaster: OverlayBroadcaster):
    game_code = _game_code_for(conn, log_source["game_id"])
    character_name = _character_name_for(conn, log_source["character_id"])
    parser_cls = get_parser(game_code)
    alert_engine = AlertEngine(conn, log_source["game_id"], broadcast=broadcaster.send)
    dps = DPSTracker(label=f"{character_name} ({game_code})")
    combat = CombatTracker(label=f"{character_name} ({game_code})")
    mob_damage = MobDamageTracker()

    def snapshot_with_target(t: float) -> dict | None:
        """DPSTracker.snapshot() plus whichever mob you're currently hitting
        and its total damage taken from all sources -- merged at the call
        site rather than inside DPSTracker itself since target tracking is
        keyed by mob name, not by character."""
        msg = dps.snapshot(t)
        if msg is not None:
            current = mob_damage.current()
            if current is not None:
                msg["target_name"], msg["target_damage"] = current
        return msg
    # The lookups above are all bare SELECTs with autocommit off, so without
    # this the transaction they opened just sits there -- holding a metadata
    # lock on games/characters/alert_rules -- for as long as the game stays
    # down and no log line comes in to trigger a commit elsewhere. Blocked a
    # schema migration this way once already.
    conn.commit()

    path = log_source["file_path"]
    log_source_id = log_source["id"]
    game_id = log_source["game_id"]
    character_id = log_source["character_id"]
    offset = log_source["last_byte_offset"]
    last_rotated_at = log_source.get("last_rotated_at")
    if last_rotated_at is not None:
        last_rotated_at = last_rotated_at.replace(tzinfo=timezone.utc)

    rotation_settings = db.get_rotation_settings(conn, game_id)
    rotation_settings_refreshed_at = time.monotonic()
    rotation_retry_at = 0.0   # after a failed rotation, don't retry every tick

    f = open(path, "rb")
    size_now = os.fstat(f.fileno()).st_size
    if size_now < offset:
        # The file at this path is smaller than where we left off: it was
        # replaced (old log moved away, a fresh one started) or truncated.
        # Seeking to the old offset would silently skip everything until the
        # new file grew past it -- start over from the beginning instead.
        print(f"[tailer] {path} is smaller than its saved position ({size_now} < {offset} bytes) -- "
              "treating it as a new file and reading from the start")
        offset = 0
        db.update_log_source_offset(conn, log_source_id, 0)
    fp_now = coverage.fingerprint(f)
    fp_saved = log_source.get("fingerprint")
    if offset and fp_saved and fp_now and fp_now != fp_saved:
        # Same name, different file (first line differs) -- the old log was
        # moved away and a new one has since grown past the old offset, which
        # the size check above can't see. Read it from the start.
        print(f"[tailer] {path} is a different file than last time (first line changed) -- reading it from the start")
        offset = 0
        db.update_log_source_offset(conn, log_source_id, 0)
    if fp_now and fp_now != fp_saved:
        db.set_log_source_fingerprint(conn, log_source_id, fp_now)
    # Resuming the same file at its saved offset needs no duplicate checks;
    # reading a file from the start (new, replaced) checks every line against
    # what's already recorded for this character -- see coverage.py.
    recorder = coverage.Recorder(conn, character_id, log_source_id, continuing=offset > 0)
    fact_extractor = facts.FactExtractor(conn, game_id, character_id)
    fingerprint_pending = fp_now is None
    try:
        prefix = f.read(offset)
        line_no = prefix.count(b"\n")
        f.seek(offset)

        print(f"[tailer] watching {path} from byte {offset} (line {line_no})")
        last_identity_check = time.monotonic()
        while True:
            now = time.monotonic()
            if now - rotation_settings_refreshed_at > ROTATION_SETTINGS_REFRESH_SECONDS:
                rotation_settings = db.get_rotation_settings(conn, game_id)
                rotation_settings_refreshed_at = now

            wall_now = datetime.now(ROTATION_TZ)
            current_size = os.fstat(f.fileno()).st_size if rotation_settings.get("mode") == "size" else 0
            if now >= rotation_retry_at and _rotation_due(rotation_settings, wall_now, last_rotated_at, current_size):
                # Rename only; the handle stays open on the renamed file, so
                # whatever's still unread in it gets read first, and the
                # _replaced check below then moves on to the new file.
                try:
                    rotate_log_file(path)
                except OSError as e:
                    # e.g. Windows refuses to rename a file another program
                    # (the game) has open. Carry on following it; try again
                    # in ten minutes.
                    print(f"[tailer] couldn't rotate {path} ({e}) -- will retry in 10 minutes")
                    rotation_retry_at = now + 600
                    continue
                last_rotated_at = wall_now
                db.mark_log_source_rotated(conn, log_source_id, f.tell())
                last_identity_check = 0.0  # switch as soon as the old file's finished

            mob_damage.prune(now)

            # DPS bookkeeping runs every iteration -- including idle ones --
            # so the timeout fires and the on-screen timer keeps ticking
            # even during gaps between hits, not just when a new line lands.
            if dps.check_timeout(now):
                broadcaster.send(snapshot_with_target(now))
            elif dps.active and now - dps.last_broadcast >= DPS_TICK_INTERVAL:
                broadcaster.send(snapshot_with_target(now))
                dps.last_broadcast = now

            if combat.prune(now) and COMBAT_STATE_ALERTS_ENABLED:
                broadcaster.send({
                    "kind": "alert",
                    "key": "combat_state",
                    "text": "Out of Combat",
                    "color": [0.55, 0.55, 0.55],
                    "duration": COMBAT_ALERT_DURATION_SECONDS,
                })

            pos_before = f.tell()
            line_bytes = f.readline()
            if not line_bytes or not line_bytes.endswith(b"\n"):
                # partial line (still being written) or EOF -- rewind and wait
                f.seek(pos_before)
                if now - last_identity_check >= FILE_IDENTITY_CHECK_SECONDS:
                    last_identity_check = now
                    if _replaced(path, f) and not _unread(f):
                        # The log was moved/deleted and a new file started at
                        # the same path -- we'd otherwise keep reading the old
                        # (unlinked) file forever and never see the new one.
                        # Only once the old file's read to the end, though:
                        # a line written just before the rename (after the
                        # readline above hit EOF) is still in it. If it was
                        # rotated, and rotated again since, read the archives
                        # in between first (see rotation.next_file).
                        cur = os.fstat(f.fileno())
                        nxt = next_file(path, (cur.st_dev, cur.st_ino)) or path
                        print(f"[tailer] {path} was replaced by a new file -- reading "
                              f"{'it' if nxt == path else os.path.basename(nxt)} from the start")
                        f.close()
                        f = open(nxt, "rb")
                        last_identity_check = 0.0  # an archive's complete: check again as soon as it's read
                        offset, line_no = 0, 0
                        db.update_log_source_offset(conn, log_source_id, 0)
                        recorder = coverage.Recorder(conn, character_id, log_source_id, continuing=False)
                        fingerprint_pending = True
                        continue
                await asyncio.sleep(POLL_INTERVAL)
                continue

            offset += len(line_bytes)
            line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
            event = parser_cls.parse_line(line, line_no=line_no)
            parsed_ts = parser_cls.parse_timestamp(line)

            if fingerprint_pending:
                with open(path, "rb") as g:
                    fp = coverage.fingerprint(g)
                if fp:
                    db.set_log_source_fingerprint(conn, log_source_id, fp)
                    fingerprint_pending = False

            record = recorder.should_record(parsed_ts[0] if parsed_ts else None, line)
            if record:
                events_batch = [(0, event)] if event is not None else []
                raw_batch = [(0, line_no, event.ts if event else None, line)]
                recorder.flush()  # committed together with the line by insert_batch
                ingest.insert_batch(conn, game_id, character_id, log_source_id, events_batch, raw_batch,
                                    facts=fact_extractor)
            db.update_log_source_offset(conn, log_source_id, offset)
            line_no += 1

            # A line that was already recorded (an old copy being re-read)
            # is history, not something happening now -- no alerts/overlay.
            if record and event is not None:
                alert_engine.evaluate(event)

                if event.event_type == "zone_change" and event.source_type == "you":
                    broadcaster.send({
                        "kind": "zone",
                        "label": f"{character_name} ({game_code})",
                        "zone": event.target_name,
                    })

                if event.event_type == "encounter_marker" and event.source_type == "you":
                    # "Encounter Start"/"Encounter Stop" /say markers -- same
                    # concept as the server-side hard-start/hard-stop rows
                    # (see _derive_gap_based_encounters), applied to the live
                    # DPS meter too: freezes duration/damage exactly at the
                    # marker's own timestamp instead of the usual
                    # COMBAT_TIMEOUT_SECONDS gap, for dummy/gear-testing.
                    if event.verb == "start":
                        dps.force_start(now)
                        broadcaster.send(snapshot_with_target(now))
                        dps.last_broadcast = now
                    elif event.verb == "stop":
                        snap = dps.force_stop(now)
                        if snap:
                            broadcaster.send(snap)
                            dps.last_broadcast = now

                if event.source_type == "you":
                    activity = False
                    if event.event_type == "melee":
                        dps.record_swing(event.outcome, now)
                        activity = True
                        if event.amount is not None:
                            dps.record_damage(event.amount, now)
                    elif event.event_type in ("spell_damage", "ability_damage") and event.amount is not None:
                        dps.record_damage(event.amount, now)
                        activity = True
                    if (event.event_type in ("melee", "spell_damage", "ability_damage")
                            and event.target_name and event.amount is not None):
                        mob_damage.record(event.target_name, event.amount, now, is_self=True)
                    if activity:
                        broadcaster.send(snapshot_with_target(now))
                        dps.last_broadcast = now

                    if event.event_type in ("melee", "spell_damage", "ability_damage") and event.target_name:
                        if combat.record(event.target_name, now) and COMBAT_STATE_ALERTS_ENABLED:
                            mob_word = "mob" if combat.count == 1 else "mobs"
                            broadcaster.send({
                                "kind": "alert",
                                "key": "combat_state",
                                "text": f"In Combat ({combat.count} {mob_word})",
                                "color": [0.9, 0.3, 0.2],
                                "duration": COMBAT_ALERT_DURATION_SECONDS,
                            })

                elif event.source_type == "unknown" and event.target_type == "npc":
                    # Someone/something else (party member, pet, or a
                    # unique-named NPC ally -- see classify_actor, log text
                    # can't tell these apart) hitting a mob. Only feeds
                    # mob_damage's per-target total, not your own DPS/hit/
                    # crit numbers -- those stay yours alone.
                    if (event.event_type in ("melee", "spell_damage", "ability_damage")
                            and event.target_name and event.amount is not None):
                        mob_damage.record(event.target_name, event.amount, now, is_self=False)
                        if dps.active:
                            broadcaster.send(snapshot_with_target(now))

                if event.event_type == "death" and event.target_type == "npc" and event.target_name:
                    # Mob's gone -- clear its tally so the next same-named
                    # trash spawn starts from zero instead of inheriting
                    # whatever health the last one had lost.
                    mob_damage.clear(event.target_name)
    finally:
        f.close()


async def _tail_log_source_isolated(conn, log_source, broadcaster: OverlayBroadcaster):
    """Runs tail_log_source, turning a crash (file deleted, permission
    error, whatever) into a logged message instead of an unhandled task
    error -- the picker then shows recording as stopped (tailer_service)."""
    try:
        await tail_log_source(conn, log_source, broadcaster)
    except Exception as e:
        print(f"[tailer] {log_source['file_path']} stopped: {type(e).__name__}: {e}")


def _game_code_for(conn, game_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT code FROM games WHERE id=%s", (game_id,))
        return cur.fetchone()["code"]


def _character_name_for(conn, character_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM characters WHERE id=%s", (character_id,))
        return cur.fetchone()["name"]


def main():
    # The tailer runs inside the web app now, following whichever log is
    # selected in the Live picker (see tailer_service.py).
    print("The tailer runs inside the web app now: start it with bin/start-web.sh, open "
          "http://localhost:8000/encounters and select your log -- that records it and follows it.")


if __name__ == "__main__":
    main()
