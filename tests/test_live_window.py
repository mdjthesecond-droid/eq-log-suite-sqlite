"""Tests for eq_log_suite/live_window.py, against a throwaway config and
database (never the real ones). Runs with plain Python:
    .venv/bin/python tests/test_live_window.py"""

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="eqls-livewin-"))
LOGS = TMP / "Logs"
LOGS.mkdir()
(TMP / "config.yaml").write_text(
    f"database:\n  path: {TMP / 'kb.sqlite3'}\nlog_roots:\n  eql: {LOGS}\nenabled_games: [eql]\n"
)
os.environ["EQ_LOG_SUITE_CONFIG"] = str(TMP / "config.yaml")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from eq_log_suite import ingest, live_window as lw  # noqa: E402
from eq_log_suite.parsers.eq_legends import EQLegendsParser  # noqa: E402

FMT = "%a %b %d %H:%M:%S %Y"
EPOCH = datetime(2000, 1, 1)  # a From / To range from here = the whole file
parse_ts = EQLegendsParser.parse_timestamp


def line(ts: datetime, text: str) -> bytes:
    # EQ writes CRLF, even under Proton
    return f"[{ts.strftime(FMT)}] {text}\r\n".encode()


def melee(ts, dmg=10):
    return line(ts, f"You slash a ghoul for {dmg} points of damage.")


def write_log(path, base, seconds):
    with open(path, "wb") as f:
        for s in seconds:
            f.write(melee(base + timedelta(seconds=s), dmg=s + 1))


def test_find_offset_edges():
    base = datetime(2026, 11, 7, 10, 0, 0)
    p = TMP / "edges.txt"
    # duplicate seconds (5,5,5) and an untimestamped line in the middle
    with open(p, "wb") as f:
        for s in (0, 1, 2, 5, 5, 5, 9):
            f.write(melee(base + timedelta(seconds=s)))
            if s == 2:
                f.write(b"garbage without a timestamp\r\n")
    data = p.read_bytes()
    starts = [0] + [i + 1 for i, b in enumerate(data) if b == ord("\n")][:-1]
    timed_starts = [s for s in starts if data[s:s + 1] == b"["]
    size = len(data)
    with open(p, "rb") as f:
        def at(sec):
            return lw.find_offset(f, size, base + timedelta(seconds=sec), parse_ts)
        assert at(-100) == 0                      # window starts before the file
        assert at(0) == 0                         # exact match on the first line
        assert at(1) == timed_starts[1]
        assert at(3) == timed_starts[3]           # between lines -> next line (first of the dupes)
        assert at(5) == timed_starts[3]           # first of several same-second lines, not a later one
        assert at(9) == timed_starts[6]
        assert at(10) == size                     # window starts after the file -> nothing
    # half-written last line is never treated as a line
    with open(p, "ab") as f:
        f.write(b"[Sat Nov 07 10:00:20 2026] You slash a gh")
    size = p.stat().st_size
    with open(p, "rb") as f:
        assert lw.find_offset(f, size, base + timedelta(seconds=15), parse_ts) == size


def _count():
    raw = lw._raw()
    try:
        return raw.execute("SELECT COUNT(*), MIN(amount), MAX(amount) FROM events").fetchone()
    finally:
        raw.close()


def test_load_window_append_shrink_replace():
    now = datetime.now().replace(microsecond=0)
    log = LOGS / "eqlog_Tester_testserver.txt"
    # 48 hours of one line per hour, ending an hour ago: hours -48 .. -1,
    # each a minute inside its hour so none sits exactly on the 24h boundary
    # (the cutoff is measured a few ms after `now`)
    with open(log, "wb") as f:
        for h in range(48, 0, -1):
            f.write(melee(now - timedelta(hours=h) + timedelta(minutes=1), dmg=100 - h))

    st = lw.select(str(log), "24h")
    n, lo, hi = _count()
    assert n == 24 and lo == 100 - 24 and hi == 99, (n, lo, hi)   # hours -24 .. -1 only
    assert st["window"] == "24h"

    st = lw.select(str(log), "range", start=EPOCH)
    assert _count()[0] == 48

    # "now": loads nothing that's already there...
    lw.select(str(log), "now")
    assert _count()[0] == 0
    # ...but picks up what's written next, on the next connection()
    with open(log, "ab") as f:
        f.write(melee(datetime.now(), dmg=500))
        f.write(b"[Sat Nov 07 10:00:20 2026] half a li")   # partial: must wait
    lw.connection().close()
    assert _count()[0] == 1 and _count()[2] == 500
    with open(log, "ab") as f:
        f.write(b"ne\r\n")
    lw.connection().close()
    assert _count()[0] == 1  # the completed line is an old timestamp but was written after "now": still read
    # (it isn't a melee line, so no event -- but it must not break anything)

    # log moved away (to another folder) and a fresh empty one started at
    # the same path: reload, not a seek past the end of the new file
    lw.select(str(log), "24h")
    (TMP / "Logs_old").mkdir(exist_ok=True)
    log.rename(TMP / "Logs_old" / log.name)
    write_log(log, datetime.now() - timedelta(seconds=30), [0, 1, 2])
    lw.connection().close()
    n, lo, hi = _count()
    assert n == 3 and (lo, hi) == (1, 3), (n, lo, hi)

    # the file got smaller in place (truncated): reload too
    with open(log, "wb") as f:
        f.write(melee(datetime.now(), dmg=7))
    lw.connection().close()
    n, lo, hi = _count()
    assert n == 1 and lo == 7, (n, lo, hi)


def test_rotate_keeps_window_and_misses_nothing():
    log = LOGS / "eqlog_Rotator_testserver.txt"
    base = datetime.now() - timedelta(minutes=10)
    write_log(log, base, [0, 1, 2])
    lw.select(str(log), "24h")
    gen = lw.generation()
    # written after the window last caught up, before the rename: must
    # still be read (from the renamed file)
    with open(log, "ab") as f:
        f.write(melee(base + timedelta(seconds=3), dmg=4))
    archive = lw.rotate()["archive"]
    assert Path(archive).name.startswith(log.name + ".") and log.stat().st_size == 0
    assert _count() == (4, 1, 4), _count()
    # the game keeps writing to the (new) log
    with open(log, "ab") as f:
        f.write(melee(base + timedelta(seconds=4), dmg=5))
    lw.connection().close()
    assert _count() == (5, 1, 5), _count()
    assert lw.generation() == gen  # same load: pages polling by id carry on

    # a rotation done by someone else (the tailer's schedule, by hand), with
    # a line left unread in the old file: same thing
    with open(log, "ab") as f:
        f.write(melee(base + timedelta(seconds=5), dmg=6))
    os.rename(log, str(log) + ".20991201-090000")
    write_log(log, base, [6])
    lw.connection().close()
    assert _count() == (7, 1, 7), _count()

    # rotated twice before the window looked again: the archive in between
    # is read too, in order
    with open(log, "ab") as f:
        f.write(melee(base + timedelta(seconds=7), dmg=8))
    os.rename(log, str(log) + ".20991201-090100")
    write_log(log, base, [8])
    os.rename(log, str(log) + ".20991201-090100-2")
    write_log(log, base, [9])
    lw.connection().close()
    assert _count() == (10, 1, 10), _count()

    # twice in the same second never overwrites an archive (the hand-named
    # 2099 archives above would sort after today's -- out of the way)
    for p in LOGS.glob(log.name + ".2099*"):
        p.unlink()
    a1 = lw.rotate()["archive"]
    with open(log, "ab") as f:
        f.write(melee(base + timedelta(seconds=10), dmg=11))
    a2 = lw.rotate()["archive"]
    assert a1 != a2 and os.path.getsize(a1) and os.path.getsize(a2)
    assert _count() == (11, 1, 11), _count()

    # nothing to rotate
    try:
        lw.rotate()
        raise AssertionError("rotating an empty log should refuse")
    except ValueError:
        pass
    assert lw.state()["archives"][-2:] == [Path(a1).name, Path(a2).name]


def test_load_spans_rotated_archives():
    log = LOGS / "eqlog_Spanner_testserver.txt"
    now = datetime.now().replace(microsecond=0)
    # three files: 30h ago, 10h ago (rotated twice), and the current log
    write_log(str(log) + ".20991201-000000", now - timedelta(hours=30), [0, 1])
    write_log(str(log) + ".20991201-000000-2", now - timedelta(hours=10), [0, 1, 2])
    write_log(log, now - timedelta(hours=1), [0, 1, 2, 3])
    for name, hours in ((".20991201-000000", 30), (".20991201-000000-2", 10)):
        t = (now - timedelta(hours=hours) + timedelta(seconds=5)).timestamp()
        os.utime(str(log) + name, (t, t))    # last written when its last line was

    lw.select(str(log), "range", start=EPOCH)
    assert _count()[0] == 9
    assert lw.state()["archives"] == [log.name + ".20991201-000000", log.name + ".20991201-000000-2"]

    lw.select(str(log), "24h")   # the 30h-old archive is skipped, the 10h one read
    assert _count()[0] == 7
    assert lw.state()["archives"] == [log.name + ".20991201-000000-2"]

    lw.select(str(log), "now")   # none of it
    assert _count()[0] == 0 and lw.state()["archives"] == []

    # ...and the window still follows the log afterwards
    lw.select(str(log), "24h")
    with open(log, "ab") as f:
        f.write(melee(now, dmg=99))
    lw.connection().close()
    assert _count()[0] == 8 and _count()[2] == 99


def test_from_to_range():
    log = LOGS / "eqlog_Ranger_testserver.txt"
    day = datetime(2026, 11, 28, 18, 0, 0)
    # an archive covering 18:00-18:09 and the current log 18:10-18:19, a line a minute
    with open(str(log) + ".20991201-000000", "wb") as f:
        for m in range(10):
            f.write(melee(day + timedelta(minutes=m), dmg=m))
    with open(log, "wb") as f:
        for m in range(10, 20):
            f.write(melee(day + timedelta(minutes=m), dmg=m))
    t = (day + timedelta(minutes=9, seconds=1)).timestamp()
    os.utime(str(log) + ".20991201-000000", (t, t))

    # spans the rotation; To is inclusive of its own second
    lw.select(str(log), "range", start=day + timedelta(minutes=5), end=day + timedelta(minutes=14))
    assert _count() == (10, 5, 14), _count()
    st = lw.state()
    assert st["archives"] == [log.name + ".20991201-000000"] and st["window_label"] == "Sat Nov 28 1805 to Sat Nov 28 1814"
    # a fixed stretch: lines written later aren't added
    with open(log, "ab") as f:
        f.write(melee(day + timedelta(minutes=12, seconds=30), dmg=99))
    lw.connection().close()
    assert _count()[0] == 10

    # entirely inside the archive: the current log adds nothing
    lw.select(str(log), "range", start=day, end=day + timedelta(minutes=3))
    assert _count() == (4, 0, 3), _count()

    # no To: from then on, followed
    lw.select(str(log), "range", start=day + timedelta(minutes=18))
    n = _count()[0]
    assert lw.state()["window_label"] == "from Sat Nov 28 1818 on"
    with open(log, "ab") as f:
        f.write(melee(datetime.now(), dmg=500))
    lw.connection().close()
    assert _count()[0] == n + 1

    # a To that hasn't happened yet means the same
    lw.select(str(log), "range", start=day + timedelta(minutes=18), end=datetime.now() + timedelta(hours=1))
    assert lw.state().get("until") is None

    for bad in (dict(), dict(start=day, end=day)):
        try:
            lw.select(str(log), "range", **bad)
            raise AssertionError(f"should refuse {bad}")
        except ValueError:
            pass
    try:
        lw.select(str(log), "all")
        raise AssertionError("All time is gone")
    except ValueError:
        pass


def test_pick_before_first_page_load_sticks():
    # Real bug, found loading a real log: picking "all" (now a From/To range) as the very first
    # thing in a fresh process, then loading a page, reset it to 24h.
    log = LOGS / "eqlog_Tester_testserver.txt"
    lw._started = False
    lw.select(str(log), "range", start=EPOCH)
    st = lw.state()
    assert st["window"] == "range", st["window"]


def test_launch_starts_empty_last_log_only_preselected():
    log = LOGS / "eqlog_Tester_testserver.txt"
    lw.select(str(log), "1w")
    assert _count()[0] > 0
    # simulate a fresh launch of the app
    lw._started = False
    assert lw.ensure_started() == {} and lw.state() == {}
    assert _count()[0] == 0                      # nothing carried over from last run
    assert lw.last_selected() == str(log)        # ...just remembered for the dropdown


# Raw lines aren't stored, so count what the importer hands the database
# to record for the character (insert_batch's lines).
_RECORDED = []   # character_id per recorded line
_insert_batch = ingest.insert_batch


def _capture(conn, game_id, character_id, log_source_id, events_batch, raw_batch, facts=None):
    _RECORDED.extend(character_id for _ in raw_batch)
    return _insert_batch(conn, game_id, character_id, log_source_id, events_batch, raw_batch, facts=facts)


ingest.insert_batch = _capture


def _kb_lines(path):
    conn = lw.db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM characters WHERE name=%s", ("Recorder",))
            ids = {r["id"] for r in cur.fetchall()}
    finally:
        conn.close()
    return sum(1 for cid in _RECORDED if cid in ids)


def test_selecting_records_into_database_once():
    log = LOGS / "eqlog_Recorder_testserver.txt"
    base = datetime.now() - timedelta(hours=2)
    write_log(log, base, range(50))
    lw.select(str(log), "24h")
    assert _kb_lines(log) == 50
    lw.select(str(log), "range", start=EPOCH)                   # same file again: nothing new
    assert _kb_lines(log) == 50
    copy = LOGS / "eqlog_Recorder_testserver.txt.archived"
    copy.write_bytes(log.read_bytes())
    lw.select(str(copy), "range", start=EPOCH)                  # a copy under another name: nothing new
    assert _kb_lines(log) == 50
    with open(log, "ab") as f:                   # the game kept writing
        for i in range(50, 60):
            f.write(melee(base + timedelta(seconds=i)))
    lw.select(str(log), "24h")
    assert _kb_lines(log) == 60
    # and it's the one log marked as followed
    conn = lw.db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT file_path FROM log_sources WHERE live=1")
            assert [r["file_path"] for r in cur.fetchall()] == [str(log)]
    finally:
        conn.close()


def test_oddly_named_copy_with_confirmed_character_adds_nothing():
    log = LOGS / "eqlog_Recorder_testserver.txt"
    before = _kb_lines(log)
    odd = TMP / "friday raid.txt"                # name says nothing about whose it is
    odd.write_bytes(log.read_bytes())
    try:
        lw.select(str(odd), "range", start=EPOCH)               # no name to guess from -> must ask
        raise AssertionError("expected a request for the character name")
    except ValueError as e:
        assert "character" in str(e)
    lw.select(str(odd), "range", start=EPOCH, character="Recorder", server="testserver")
    assert _kb_lines(log) == before              # confirmed identity -> recognized as already recorded
    try:
        lw.select(str(odd), "range", start=EPOCH, character="Someone", server="else")
        raise AssertionError("expected refusal to re-assign")
    except ValueError as e:
        assert "already recorded as Recorder" in str(e)


def test_recorded_log_keeps_its_game_when_sniffing_would_flip():
    # Real 2026-11-07: an EQ Legends log grew task lines (then only the
    # classic-EQ parser knew them), sniffing flipped to EverQuest, and
    # reselecting it recorded lines under a second, EverQuest "Cheerful".
    # EQL parses task lines now, so this uses another real EQL line only the
    # classic-EQ parser reads: an achievement's "granted your reward for".
    from eq_log_suite.parsers.registry import detect_parser
    d = TMP / "elsewhere"           # not a configured log folder: only the record can tell
    d.mkdir()
    log = d / "eqlog_Tasker_qeynos.txt"
    base = datetime.now() - timedelta(hours=1)
    log.write_bytes(line(base, "You have entered Kerra Isle."))
    lw.select(str(log), "range", start=EPOCH)
    with open(log, "ab") as f:
        for i in range(3):
            f.write(line(base + timedelta(seconds=10 + i), "You have successfully been granted your reward for: Level 50"))
    assert detect_parser(str(log)).game_code == "eq"     # sniffing alone gets it wrong now
    lw.select(str(log), "range", start=EPOCH)
    conn = lw.db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT g.code, COUNT(*) n FROM characters c JOIN games g ON g.id=c.game_id "
                        "WHERE c.name='Tasker' GROUP BY g.code")
            assert [(r["code"], r["n"]) for r in cur.fetchall()] == [("eql", 1)]
    finally:
        conn.close()


def test_live_connection_sees_both_databases():
    conn = lw.connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT c.name AS who, COUNT(*) n FROM events ev JOIN characters c ON c.id=ev.character_id GROUP BY c.name")
            rows = cur.fetchall()
    finally:
        conn.close()
    # events live in the live file, character names in the permanent database
    assert rows and rows[0]["who"] == lw.state()["character_name"] and rows[0]["n"] == lw.state()["event_count"], rows


def test_lists_rotated_and_recent():
    rotated = LOGS / "eqlog_Tester_testserver.txt.20261101-090000"
    rotated.write_bytes(melee(datetime(2026, 11, 1, 9)))
    elsewhere = TMP / "eqlog_Friend_otherserver.txt"
    elsewhere.write_bytes(melee(datetime(2026, 11, 2, 9)))
    lw.select(str(elsewhere), "range", start=EPOCH)
    names = {l["name"]: l for l in lw.list_logs()}
    assert rotated.name in names and names[rotated.name]["server"] == "testserver"
    assert elsewhere.name in names and not names[elsewhere.name]["in_default_folder"]


def test_exp_line_forms():
    # Every XP form found in real logs (2026-11-30 scan).
    base = datetime(2026, 11, 30, 10, 0, 0)
    cases = {
        "You gain experience! (2.074%)": {"percent": 2.074},
        "You gain experience (with a bonus)! (1.878%)": {"percent": 1.878, "bonus": True},
        "You gain party experience! (0.5%)": {"percent": 0.5, "party": True},
        "You gain experience!": {"percent": None},
        "You gained reward experience from the Dungeon Crawl!": {"percent": None, "crawl": True},
    }
    for text, extra in cases.items():
        e = EQLegendsParser.parse_line(line(base, text).decode())
        assert e and e.event_type == "exp" and e.extra == extra, (text, e)
    e = EQLegendsParser.parse_line(line(base, "You have gained a level! Welcome to level 30!").decode())
    assert e.event_type == "level_up" and e.amount == 30
    for text, gained, total in (
        ("You have gained an ability point!  You now have 3 ability points.", 1, 3),
        ("You have gained an ability point!  You now have 1 ability point.", 1, 1),
        ("You have gained 2 ability point(s)!  You now have 7 ability point(s).", 2, 7),
    ):
        e = EQLegendsParser.parse_line(line(base, text).decode())
        assert e.event_type == "aa_point" and e.amount == gained and e.extra == {"total": total}, text
    for text, ability, cost in (
        ('You have gained the ability "Steadfast Will" at a cost of 2 ability points.', "Steadfast Will", 2),
        ("You have improved Steadfast Will 3 at a cost of 3 ability points.", "Steadfast Will 3", 3),
        ("You have improved Mnemonic Retention 2 at a cost of 1 ability point.", "Mnemonic Retention 2", 1),
    ):
        e = EQLegendsParser.parse_line(line(base, text).decode())
        assert e.event_type == "aa_spent" and e.target_name == ability and e.amount == cost, text
    e = EQLegendsParser.parse_line(line(base, "You receive no experience for defeating this creature as you are in a raid.").decode())
    assert e is None or e.event_type != "exp"


def test_xp_per_hour():
    import json
    from eq_log_suite.web.app import api_xp
    log = LOGS / "eqlog_Xper_testserver.txt"
    base = datetime.now().replace(microsecond=0) - timedelta(hours=2)
    with open(log, "wb") as f:
        f.write(line(base, "You have entered Solusek's Eye 1 (Awakened)."))
        # session 1: 3 x 1% over 20 min
        for m in (0, 10, 20):
            f.write(line(base + timedelta(minutes=m), "You gain experience! (1.000%)"))
        # 30 min gap, then session 2: a ding, 6 x 2% over 30 min, a quest reward
        b2 = base + timedelta(minutes=50)
        f.write(line(b2, "You have gained a level! Welcome to level 30!"))
        for m in range(0, 31, 6):
            f.write(line(b2 + timedelta(minutes=m), "You gain experience (with a bonus)! (2.000%)"))
        f.write(line(b2 + timedelta(minutes=30), "You gain experience!"))
        f.write(line(b2 + timedelta(minutes=12), "You have gained an ability point!  You now have 4 ability points."))
        f.write(line(b2 + timedelta(minutes=13), "You have improved Steadfast Will 3 at a cost of 3 ability points."))
        f.write(line(b2 + timedelta(minutes=24), "You have gained an ability point!  You now have 2 ability points."))
    lw.select(str(log), "24h")
    d = json.loads(api_xp().body)
    s2, s1 = d["sessions"]
    assert (s1["pct"], s1["gains"], s1["duration_s"], s1["pct_per_hour"]) == (3.0, 3, 1200, 9.0), s1
    assert s1["zone"] == "Solusek's Eye 1 (Awakened)" and not s1["current"]
    assert s2["current"] and s2["pct"] == 12.0 and s2["dings"] == [30] and s2["unquantified"] == 1, s2
    assert d["current"]["pct_per_hour"] == 24.0                    # 12% in 30 min
    assert d["rolling"]["15m"] == 24.0                             # 3 gains after now-15m: 6% / 15m
    assert d["level"]["level"] == 30 and d["level"]["progress_pct"] == 12.0 and d["level"]["at_least"]
    assert d["level"]["eta_s"] == round(88 / 24 * 3600)
    assert s2["aa"] == 2 and s2["aa_per_hour"] == 4.0 and s1["aa"] == 0   # 2 AA in 30 min
    assert d["aa_unspent"] == 2                                    # last "now have 2", nothing spent after
    assert d["rolling"]["aa_15m"] == 4.0                           # the 24-min point: 1 in 15 min


if __name__ == "__main__":
    failures = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:
                failures += 1
                import traceback
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
                traceback.print_exc()
    sys.exit(1 if failures else 0)
