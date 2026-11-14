"""Knowledge-base fact tests (eq_log_suite/facts.py), through the real
importer, against a throwaway config and database. Log lines use the real
formats (checked against real logs). Plain Python:
    .venv/bin/python tests/test_facts.py"""

import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="eqls-facts-"))
(TMP / "config.yaml").write_text(f"database:\n  path: {TMP / 'kb.sqlite3'}\nlog_roots: {{}}\nenabled_games: [eql]\n")
os.environ["EQ_LOG_SUITE_CONFIG"] = str(TMP / "config.yaml")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from eq_log_suite import db, facts  # noqa: E402
from eq_log_suite.importer import import_file  # noqa: E402
from eq_log_suite.parsers.eq_legends import EQLegendsParser, parse_zone_tier  # noqa: E402

FMT = "%a %b %d %H:%M:%S %Y"
BASE = datetime(2026, 11, 7, 20, 0, 0)
ZONE = "The Permafrost Caverns - Solo 4 (Refined)"


def L(sec, text):
    return f"[{(BASE + timedelta(seconds=sec)).strftime(FMT)}] {text}\r\n"


LOG = [
    L(0, "A ghoul scowls at you, ready to attack -- looks kind of dangerous. (Lvl: 12)"),     # before any zone
    L(5, f"You have entered {ZONE}."),
    L(6, "A ghoul scowls at you, ready to attack -- looks kind of dangerous. (Lvl: 14)"),
    L(7, "You slash a ghoul for 20 points of damage."),
    L(8, "You have slain a ghoul!"),
    L(9, "You looted a Ruined Cat Pelt from a ghoul's corpse."),
    L(10, "A ghoul has been slain by Jenobn!"),                                               # a group kill, not yours
    L(11, "You looted 2 Bone Chips from a ghoul's corpse."),
    L(20, "Bloodgurgler - a rare creature - scowls at you, ready to attack -- what would you like your tombstone to say? (Lvl: 19)"),
    L(21, "You slash Bloodgurgler for 100 points of damage."),
    L(22, "You slash Bloodgurgler for 100 points of damage."),
    L(23, "You slash Bloodgurgler for 150 points of damage."),
    L(24, "You have slain Bloodgurgler!"),
    L(30, "You slash Test 10 for 999 points of damage."),                                    # sparring dummy
    L(31, "You have slain Test 10!"),
    L(40, "You slash Bloodgurgler for 400 points of damage."),                               # it respawned
    L(41, "You have slain Bloodgurgler!"),
]


def facts_rows(table, cols="*"):
    order = "1, 2" if cols.count(",") == 1 else "1, 2, 3"
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {cols} FROM {table} ORDER BY {order}")
            return cur.fetchall()
    finally:
        conn.close()


def mob(npc, base):
    return next((r for r in facts_rows("mob_facts") if r["npc"].lower() == npc.lower() and r["base_zone"] == base), None)


def test_parser_reads_these_lines_as_expected():
    kinds = [getattr(EQLegendsParser.parse_line(l), "event_type", None) for l in LOG]
    assert kinds.count("con") == 3 and kinds.count("death") == 5 and kinds.count("loot") == 2, kinds
    assert kinds.count("zone_change") == 1


def test_facts_from_one_import():
    d = TMP / "one"
    d.mkdir()
    log = d / "eqlog_Alpha_s1.txt"
    log.write_text("".join(LOG), newline="")
    import_file(str(log), "eql", None, None)

    base, tier, solo, label = parse_zone_tier(ZONE)
    visits = facts_rows("zone_visits", "zone_name, base_zone, tier, tier_label, solo")
    assert [(v["zone_name"], v["base_zone"], v["tier"], v["tier_label"], v["solo"]) for v in visits] == \
        [(ZONE, base, tier, label, 1 if solo else 0)], visits

    before_zone = mob("a ghoul", "")
    assert before_zone["cons"] == 1 and before_zone["level_min"] == 12 and before_zone["deaths"] == 0

    g = mob("a ghoul", base)
    assert (g["tier"], g["solo"]) == (tier, 1 if solo else 0)
    assert g["cons"] == 1 and g["level_min"] == g["level_max"] == 14
    assert g["deaths"] == 2 and g["kills_by_you"] == 1          # one yours, one Jenobn's
    assert g["kills_engaged"] == 2                               # ...both while you were fighting ghouls
    assert g["rare"] == 0 and g["hp_samples"] == 0               # never HP for an ordinary name

    b = mob("Bloodgurgler", base)
    assert b["rare"] == 1 and b["level_min"] == 19
    assert b["deaths"] == 2 and b["hp_samples"] == 2 and (b["hp_min"], b["hp_max"]) == (350, 400), dict(b)

    loot = {(r["npc"].lower(), r["item"]): (r["drops"], r["qty_total"]) for r in facts_rows("loot_facts")}
    assert loot == {("a ghoul", "Ruined Cat Pelt"): (1, 1), ("a ghoul", "Bone Chips"): (1, 2)}, loot

    assert not any(r["npc"].startswith("Test ") for r in facts_rows("mob_facts"))


def test_kills_you_were_in_on():
    d = TMP / "engaged"
    d.mkdir()
    log = d / "eqlog_Bravo_s1.txt"
    log.write_text("".join([
        L(0, "You have entered Kedge Keep."),
        L(1, "A skeleton has been slain by Jenobn!"),                  # not your fight
        L(100, "A skeleton hits YOU for 5 points of damage."),
        L(110, "A skeleton has been slain by Jenobn!"),                # your fight, his blow
        L(200, "You try to slash a skeleton, but miss!"),
        L(300, "A skeleton has been slain by Jenobn!"),                # last exchange 100s ago
    ]), newline="")
    import_file(str(log), "eql", None, None)
    s = mob("a skeleton", "Kedge Keep")
    assert (s["deaths"], s["kills_by_you"], s["kills_engaged"]) == (3, 0, 1), dict(s)


def test_looted_corpse_counts_as_your_kill():
    # dead (or healing, or pulling) while the party finished it -- you never
    # traded hits, but you looted it, so it was your encounter's kill
    d = TMP / "looted"
    d.mkdir()
    log = d / "eqlog_Charlie_s1.txt"
    log.write_text("".join([
        L(0, "You have entered The Plane of Fear - Group."),
        L(10, "A phantasm has been slain by Risutachi!"),
        L(11, "You looted a Crystallized Sulfur from a phantasm's corpse."),
        L(12, "You looted a Bone Chip from a phantasm's corpse."),      # same corpse: still one kill
        L(500, "A phantasm has been slain by Risutachi!"),              # not looted, not your fight
    ]), newline="")
    import_file(str(log), "eql", None, None)
    m = mob("a phantasm", parse_zone_tier("The Plane of Fear - Group")[0])
    assert (m["deaths"], m["kills_engaged"]) == (2, 1), dict(m)


def test_group_kills_count_while_grouped():
    d = TMP / "group"
    d.mkdir()
    log = d / "eqlog_Delta_s1.txt"
    log.write_text("".join([
        L(0, "You have entered Kedge Keep."),
        L(1, "You have joined the group."),
        L(2, "Risutachi has joined the group."),
        L(3, "Hunakea has joined the group."),
        L(10, "A seahorse has been slain by Risutachi!"),     # healing/pulling -- still yours
        L(20, "Hunakea has left the group."),
        L(30, "A seahorse has been slain by Hunakea!"),       # not in your group anymore
        L(40, "You have been slain by a seahorse!"),          # your death: parsed now
        L(50, "You have been removed from the group."),
        L(60, "A seahorse has been slain by Risutachi!"),     # you're not grouped now
    ]), newline="")
    import_file(str(log), "eql", None, None)
    m = mob("a seahorse", "Kedge Keep")
    assert (m["deaths"], m["kills_engaged"]) == (3, 1), dict(m)
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) n FROM events WHERE event_type='death' AND target_type='you'")
            assert cur.fetchone()["n"] == 1
    finally:
        conn.close()


def test_fought_ground_spawns_and_vendor_catalog():
    # Lines from a real Kerra Isle log (2026-11-07); "You picked up" is the
    # parser's confirmed-real ground spawn form.
    d = TMP / "kerra"
    d.mkdir()
    log = d / "eqlog_Echo_s1.txt"
    log.write_text("".join([
        L(0, "You have entered Kerra Isle."),
        L(1, "Mabel judges you amiably -- what would you like your tombstone to say? (Lvl: 70)"),
        L(2, "A kerran puma glares at you threateningly -- looks like quite a gamble. (Lvl: 4)"),
        L(3, "You slash a kerran puma for 12 points of damage."),
        L(4, "You picked up Gloomingdeep Mushrooms."),
        L(5, "You picked up Gloomingdeep Mushrooms."),
        L(6, "You purchased 100 Water Flask from Innkeep Evelona for  1 platinum."),   # real (2026-09-11)
        L(7, "You purchased 100 Water Flask from Innkeep Evelona for  1 platinum."),
    ]), newline="")
    import_file(str(log), "eql", None, None)
    assert mob("Mabel", "Kerra Isle")["fought"] == 0           # quest-giver: conned, never fought
    assert mob("a kerran puma", "Kerra Isle")["fought"] == 1
    ground = [(r["base_zone"], r["item"], r["times"]) for r in facts_rows("ground_spawn_facts", "base_zone, item, times")]
    assert ground == [("Kerra Isle", "Gloomingdeep Mushrooms", 2)], ground
    catalog = [(r["npc"], r["item"], r["qty"], r["price_text"], r["times"])
               for r in facts_rows("vendor_catalog_facts", "npc, item, qty, price_text, times")]
    assert catalog == [("Innkeep Evelona", "Water Flask", 100, "1 platinum", 2)], catalog


def test_only_history_is_stored_and_visits_are_summarized():
    # Real line formats (Lady Vox, 2026-09; your casts/Gate, 2026-09-19).
    d = TMP / "vox"
    d.mkdir()
    log = d / "eqlog_Foxtrot_s1.txt"
    log.write_text("".join([
        L(0, "You have entered Permafrost Keep."),
        L(1, "You pierce Lady Vox for 67 points of damage."),
        L(2, "You pierce Lady Vox for 138 points of damage. (Critical)"),
        L(3, "You try to pierce Lady Vox, but miss!"),
        L(4, "Lady Vox pierces YOU for 68 points of damage."),
        L(5, "Lady Vox pierces YOU for 74 points of damage."),
        L(6, "Lady Vox begins casting Immobilize."),
        L(7, "Lady Vox hit you for 415 points of cold damage by Frost Breath."),
        L(8, "You have slain Lady Vox!"),
        L(20, "You begin casting Gate."),
        L(35, "You have entered The Plane of Knowledge."),
        L(40, "You begin casting Tashania."),
    ]), newline="")
    import_file(str(log), "eql", None, None)
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT event_type FROM events ev JOIN characters c ON c.id=ev.character_id "
                        "WHERE c.name='Foxtrot' ORDER BY ev.id")
            assert [r["event_type"] for r in cur.fetchall()] == ["zone_change", "death", "zone_change"]
            cur.execute("SELECT zv.* FROM zone_visits zv JOIN characters c ON c.id=zv.character_id "
                        "WHERE c.name='Foxtrot' ORDER BY zv.ts")
            keep, pok = cur.fetchall()
            cur.execute("SELECT extra FROM events ev JOIN characters c ON c.id=ev.character_id "
                        "WHERE c.name='Foxtrot' AND event_type='zone_change' ORDER BY ev.id")
            extras = [r["extra"] for r in cur.fetchall()]
    finally:
        conn.close()
    assert (keep["total_damage"], keep["swings"], keep["landed"], keep["crits"]) == (205, 3, 2, 1), dict(keep)
    assert (keep["first_fight_at"], keep["last_fight_at"]) == (BASE + timedelta(seconds=1), BASE + timedelta(seconds=3))
    assert keep["left_at"] == BASE + timedelta(seconds=35)
    assert pok["left_at"] is None and pok["last_line_at"] == BASE + timedelta(seconds=40)
    assert '"gate_s_before": 15' in extras[1] and '"cast_s_before": 15' in extras[1], extras
    abilities = {(r["kind"], r["name"]): (r["uses"], r["hits"], r["max_hit"])
                 for r in facts_rows("npc_ability_facts", "npc, kind, name, uses, hits, max_hit") if r["npc"] == "Lady Vox"}
    assert abilities == {("attack", "pierce"): (2, 2, 74), ("spell", "Immobilize"): (1, 0, None),
                         ("spell", "Frost Breath"): (0, 1, 415)}, abilities


def test_eql_task_rewards_and_repeats():
    # Real EQL lines (2026-11-07, Kerra Isle): the reward names no task -- it's
    # the one updated in the same second -- and a repeatable task's reward and
    # next pickup share a second, so only line order separates the runs.
    d = TMP / "tasks"
    d.mkdir()
    log = d / "eqlog_Golf_s1.txt"
    log.write_text("".join([
        L(0, "You have entered Kerra Isle."),
        L(1, "You have been assigned the task 'Something is Wrrrong'."),
        L(5, "You have slain a kerran `amir!"),
        L(5, "Your task 'Something is Wrrrong' has been updated."),
        L(9, "You offered 1 Desecrated Kejaar Totem to The Kerran Sha`rr."),
        L(10, "Your task 'Something is Wrrrong' has been updated."),
        L(10, "You have been given: Hamed's Ring of Tears"),
        L(10, "You have been assigned the task 'Something is Wrrrong'."),
        L(20, "Your task 'Something is Wrrrong' has been updated."),
        L(20, "You have been given: Hamed's Ring of Tears"),
    ]), newline="")
    import_file(str(log), "eql", None, None)
    from eq_log_suite.web import app
    runs = sorted((r for r in app._compute_tasks("eql", character="Golf")), key=lambda r: r["assigned_at"])
    got = [(r["assigned_at"], r["reward_at"], r["reward_item"], len(r["updates"])) for r in runs]
    assert got == [(BASE + timedelta(seconds=1), BASE + timedelta(seconds=10), "Hamed's Ring of Tears", 2),
                   (BASE + timedelta(seconds=10), BASE + timedelta(seconds=20), "Hamed's Ring of Tears", 1)], got


def test_con_class_named_and_raid():
    # Real shape (Master Yael, 2026-11-13): the army line is its own line,
    # same second as the con, and names no mob.
    d = TMP / "named"
    d.mkdir()
    log = d / "eqlog_India_s1.txt"
    log.write_text("".join([
        L(0, "You have entered Kedge Keep."),
        L(1, "Master Yael scowls at you, ready to attack -- what would you like your tombstone to say? (Lvl: 56)"),
        L(1, "This creature would take an army to defeat!"),
        L(2, "You pierce Master Yael for 500 points of damage."),
        L(3, "You pierce Master Yael for 700 points of damage."),
        L(4, "Master Yael has been slain by Risutachi!"),
        L(10, "A ghoul scowls at you, ready to attack -- looks kind of dangerous. (Lvl: 14)"),
        L(20, "This creature would take an army to defeat!"),       # not the same second as a con
        L(30, "An ire ghast scowls at you, ready to attack -- looks like it would wipe the floor with you! (Lvl: 50)"),
        L(30, "This creature would take considerable effort to defeat!"),
        L(31, "You pierce an ire ghast for 300 points of damage."),
        L(32, "An ire ghast has been slain by Risutachi!"),
    ]), newline="")
    import_file(str(log), "eql", None, None)
    y = mob("Master Yael", "Kedge Keep")
    assert (y["named"], y["rare"], y["hp_samples"], y["hp_min"], y["hp_max"]) == (1, 0, 1, 1200, 1200), dict(y)
    g = mob("a ghoul", "Kedge Keep")
    assert (g["named"], g["raid_class"]) == (0, 0), dict(g)
    # raid trash: flagged, but no HP (several can be up at once)
    r = mob("an ire ghast", "Kedge Keep")
    assert (r["named"], r["raid_class"], r["hp_samples"]) == (0, 1, 0), dict(r)
    assert y["raid_class"] == 0, dict(y)


def test_copy_of_same_log_adds_no_facts():
    before = ([dict(r) for r in facts_rows("mob_facts")], [dict(r) for r in facts_rows("loot_facts")],
              [dict(r) for r in facts_rows("ground_spawn_facts")],
              [dict(r) for r in facts_rows("vendor_catalog_facts")])
    visits_before = len(facts_rows("zone_visits"))
    copy = TMP / "one" / "eqlog_Alpha_s1.txt.archived"
    shutil.copy(TMP / "one" / "eqlog_Alpha_s1.txt", copy)
    import_file(str(copy), "eql", None, None)
    after = ([dict(r) for r in facts_rows("mob_facts")], [dict(r) for r in facts_rows("loot_facts")],
             [dict(r) for r in facts_rows("ground_spawn_facts")],
             [dict(r) for r in facts_rows("vendor_catalog_facts")])
    assert before == after
    assert len(facts_rows("zone_visits")) == visits_before


def _visits_and_history():
    """Zone visit summaries and kept history, without row ids (a rebuild renumbers them)."""
    conn = db.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM zone_visits ORDER BY character_id, ts")
            visits = [{k: v for k, v in r.items() if k != "id"} for r in cur.fetchall()]
            cur.execute("SELECT character_id, ts, event_type, raw_line, extra FROM events ORDER BY character_id, ts, line_no")
            return visits, [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def test_rebuild_from_logs_matches_incremental():
    incremental = ([dict(r) for r in facts_rows("mob_facts")], [dict(r) for r in facts_rows("loot_facts")],
                   [dict(r) for r in facts_rows("ground_spawn_facts")],
                   [dict(r) for r in facts_rows("vendor_catalog_facts")],
                   [dict(r) for r in facts_rows("npc_ability_facts")],
                   _visits_and_history())
    conn = db.get_connection()
    try:
        facts.rebuild(conn, verbose=False)
    finally:
        conn.close()
    rebuilt = ([dict(r) for r in facts_rows("mob_facts")], [dict(r) for r in facts_rows("loot_facts")],
               [dict(r) for r in facts_rows("ground_spawn_facts")],
               [dict(r) for r in facts_rows("vendor_catalog_facts")],
               [dict(r) for r in facts_rows("npc_ability_facts")],
               _visits_and_history())
    assert incremental == rebuilt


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
