"""The history database: reads a log once, counts right, and never twice (temp database)."""
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
import support
support.load()
import store
ok = support.Checks()
tmp = Path(tempfile.mkdtemp())
store.DB_FILE = tmp / "t.db"
log = tmp / "log.txt"
day = time.strftime("%Y-%m-%d")
count = lambda name, on=None: store.day_counts([name], on)[name]  # noqa: E731
log.write_text(f"""{day} 10:00:00 ~a (friend): poked. Today: 1 pokes, 0 friend requests.
{day} 10:01:00 ~b (other): poked; friend request sent. Today: 2 pokes, 1 friend requests.
{day} 10:02:00 Hunt: Green Beetle + Pebble (+94 XP). 2,226 cheese left.
{day} 10:03:00 Hunt: found nothing. 2,206 cheese left.
{day} 10:04:00 Free beetle: Green Beetle + Paperclip (+56 XP).
{day} 10:05:00 Daily cheese: +350, streak 5.
{day} 10:06:00 BeetleCraft: Assemble Pebble + Pebble -> Junk Cube.
{day} 10:07:00 BeetleCraft: Smash Nectar + Ladybug -> Monarch (sacrificing a Green Beetle; Tin Hammer at 5% break chance).
{day} 10:08:00 BeetleCraft: Smash Goliath Beetle + Junk Cube: smash failed (sacrificing a Green Beetle; Tin Hammer at 10% break chance); the Green Beetle is gone, the rest came back.
{day} 10:09:00 BeetleCraft: Assemble Phone + Cube -> Junk Cube (by you, on RemiliaNET).
{day} 10:10:00 BeetleCraft: Smash failed: 2 Green Beetles lost (by you, on RemiliaNET).
{day} 10:11:00 Level up! You're now level 26.
{day} 10:12:00 Profile views from the activity feed: 7.
{day} 10:13:00 ~c (other): accepted their friend request.
""")
n = store.ingest_log(log)
t = store.totals()
ok(n == 14, f"reads every line: {n}")
ok(t["pokes"] == 2 and t["requests"] == 1 and t["hunts"] == 2, f"pokes, friend requests and hunts: {t}")
ok(t["crafts"] == 3 and t["junk_cubes"] == 2, f"crafts (the bot's and yours) and junk cubes: {t}")
ok(sorted(t) == sorted(store.COUNTERS) and count("crafts", day) == 3, "only what the dashboard shows is counted, by day")
ok(store.streak() == 5, "the streak")
ok(store.ingest_log(log) == 0 and store.totals() == t, "reading again changes nothing")
with open(log, "a") as f:
    f.write(f"{day} 10:20:00 Hunt: Cube (+10 XP). 2,186 cheese left.\n{day} 10:21:00 half a li")
ok(store.ingest_log(log) == 1 and store.totals()["hunts"] == 3, "a new line is counted, a half-written one waits")

# the bot and the dashboard both read the log in: one that looked at the log just before the other read a new line in
# doesn't take the log for cleared and count it all again
main_db, store.DB_FILE = store.DB_FILE, tmp / "race.db"
race = tmp / "race.log"
race.write_text("".join(f"{day} 08:{n:02d}:00 Hunt: found nothing.\n" for n in range(20)))
store.ingest_log(race)
other = sqlite3.connect(str(store.DB_FILE), isolation_level=None)  # the bot, reading in a line it just wrote
other.execute("BEGIN IMMEDIATE")
waiting = threading.Thread(target=store.ingest_log, args=(race,))  # the dashboard, waiting its turn
waiting.start()
time.sleep(0.5)
with open(race, "a") as f:
    f.write(f"{day} 08:30:00 Hunt: found nothing.\n")
other.execute("UPDATE daily SET hunts = hunts + 1 WHERE day = ?", (day,))
store.set_meta(other, "log_offset", race.stat().st_size)
other.execute("COMMIT")
waiting.join(20)
ok(store.totals()["hunts"] == 21, f"read in by one while the other waits: counted once ({store.totals()['hunts']} hunts, 21 lines)")

# smashes and broken hammers, for the overall break rate (the bot's and yours; the craft screen's own lines aren't counted again)
store.DB_FILE = tmp / "hammers.db"
smashes = tmp / "smashes.log"
smashes.write_text(f"""{day} 09:00:00 BeetleCraft: Smash Poppy + Poppy -> Large White Petunia (sacrificing a Green Beetle; Tin Hammer at 30% break chance). The hammer shattered!
{day} 09:00:00 BeetleCraft screen: YOU SACRIFICED A Green Beetle AND SMASHED 2 PoppyS INTO A Large White Petunia! YOUR HAMMER SHATTERED!
{day} 09:02:00 BeetleCraft: Smash Pond Beetle + Mithril Pollen: smash failed (sacrificing a Green Beetle; Tin Hammer at 20% break chance); the Green Beetle is gone, the rest came back.
{day} 09:03:00 BeetleCraft: Smash failed: 2 Green Beetles lost (by you, on RemiliaNET; Tin Hammer at 20% break chance). The hammer shattered!
{day} 09:04:00 BeetleCraft: Assemble Pebble + Pebble -> Junk Cube.
""")
store.ingest_log(smashes)
t = store.totals()
ok(t["smashes"] == 4 and t["hammers_broken"] == 2, f"smashes made and failed, two failed on RemiliaNET as two, and the hammers they broke ({t['smashes']}, {t['hammers_broken']})")

store.DB_FILE = main_db
ok(store.log_time(f"{day} 10:00:00") > 0 and store.log_time("not a time") == 0, "log times")
store.mark_viewed("someone")
ok("someone" in store.viewed_lately(), "who was viewed")
store.feed_touch({"x", "y"})
ok(set(store.feed_recent()) == {"x", "y"}, "who the feed showed")

# the Cheeseman's lines are kept for good (the feed only holds the last day or so of the log)
two = tmp / "two.log"
two.write_text("2026-10-10 09:00:00 Cheeseman: Glue Stick.\n2026-10-11 09:00:05 Hunt: Cube (+10 XP). 1,000 cheese left.\n2026-10-11 09:00:09 Cheeseman: Pebble + Paperclip (+3 XP).\n")
store.DB_FILE = tmp / "cheese.db"
store.ingest_log(two)
got = store.cheeseman()
ok(got == [("2026-10-10 09:00:00", "Cheeseman: Glue Stick."), ("2026-10-11 09:00:09", "Cheeseman: Pebble + Paperclip (+3 XP).")], f"his lines, oldest first ({got})")
ok(store.cheeseman(before="2026-10-11 00:00:00") == got[:1] and store.cheeseman(limit=1) == got[1:], "only those before a time, or only the newest few")
store.ingest_log(two)
ok(len(store.cheeseman()) == 2, "read again, nothing is doubled")
with open(two, "a") as f:
    f.write("2026-10-12 09:00:00 Cheeseman: Bottle Cap.\n")
store.ingest_log(two)
ok([line for _, line in store.cheeseman()][-1] == "Cheeseman: Bottle Cap." and len(store.cheeseman()) == 3, "a new one is added")

# views of your profile, counted as each person's count grows
store.DB_FILE = tmp / "views.db"
day0 = time.mktime(time.strptime("2026-10-10 12:00:00", "%Y-%m-%d %H:%M:%S"))
store.record_views([("a", 3, day0), ("b", 1, day0), ("c", 2, time.time())])
t = store.totals()["viewed_you"]
ok(t == 6 and count("viewed_you") == 2 and count("viewed_you", "2026-10-10") == 4, f"the first time: everything seen, each on its own day ({t})")
store.record_views([("a", 3, day0), ("b", 4, day0), ("d", 1, time.time())])
ok(store.totals()["viewed_you"] == 10 and count("viewed_you") == 2 + 3 + 1, "later: only what grew, on the day it was seen")
store.record_views([("a", 3, day0)])
ok(store.totals()["viewed_you"] == 10, "the same again changes nothing")
store.record_views([])
ok(count("viewed_you", "1999-01-01") == 0, "a day with none")
try:
    store.day_counts(["pokes", "pokes; drop table daily"])
    ok(False, "only a counter's name is accepted")
except ValueError:
    ok(True, "only a counter's name is accepted")

# export_snapshot / import_snapshot roundtrip with MAX counter merge
snap_db = tmp / "snap.db"
store.DB_FILE = snap_db
db = store.connect(snap_db)
store.add_days(db, {"2026-10-10": {"pokes": 5, "hunts": 2}})
store.set_meta(db, "streak", 7)
db.close()
snap = store.export_snapshot(snap_db)
restored_db = tmp / "restored.db"
db2 = store.connect(restored_db)
store.add_days(db2, {"2026-10-10": {"pokes": 3, "hunts": 4}})
store.set_meta(db2, "streak", 4)
db2.close()
store.import_snapshot(snap, restored_db)
store.DB_FILE = restored_db
ok(store.totals()["pokes"] == 5 and store.totals()["hunts"] == 4 and store.streak() == 7,
   f"import_snapshot preserves max counts and streak ({store.totals()}, streak={store.streak()})")

# ---- Batch 3: record_views preserves active ids when pruning > 2000, streak() tolerates corrupt value, trim_log rotates cleanly
views_cap_db = tmp / "views_cap.db"
store.DB_FILE = views_cap_db
batch_old = [("active_view", 5, day0)] + [(f"old_{i}", 1, day0) for i in range(2050)]
store.record_views(batch_old)
before_total = store.totals()["viewed_you"]
store.record_views([("active_view", 5, day0), ("old_0", 1, day0)])
ok(store.totals()["viewed_you"] == before_total,
   f"record_views does not evict active ids and double-count ({store.totals()['viewed_you']} == {before_total})")

split_db = tmp / "split_kinds.db"
store.DB_FILE = split_db
poke_notes = [(f"poke {i}", 4, day0) for i in range(300)]
store.record_views(poke_notes, "pokes_received")
poke_total = store.totals()["pokes_received"]
store.record_views([(f"view{i}", 1, day0) for i in range(2001)])
store.record_views(poke_notes, "pokes_received")
ok(poke_total == 1200 and store.totals()["pokes_received"] == poke_total,
   f"filling the view table does not count the same pokes again ({poke_total} -> {store.totals()['pokes_received']})")

legacy = tmp / "legacy_views.db"
import sqlite3  # noqa: E402
conn = sqlite3.connect(legacy)
conn.execute("CREATE TABLE views_seen (id TEXT PRIMARY KEY, count INTEGER NOT NULL)")
conn.execute("INSERT INTO views_seen(id, count) VALUES ('poke 9', 4)")
conn.commit()
conn.close()
store.DB_FILE = legacy
store.record_views([("poke 9", 4, day0)], "pokes_received")
legacy_db = store.connect(legacy)
legacy_kind = legacy_db.execute("SELECT kind, count FROM views_seen WHERE id = 'poke 9'").fetchone()
legacy_db.close()
ok(legacy_kind == ("pokes_received", 4) and store.totals()["pokes_received"] == 0,
   f"an old views table gains a kind and is not counted a second time ({legacy_kind}, {store.totals()['pokes_received']})")
db_corrupt = store.connect(views_cap_db)
store.set_meta(db_corrupt, "streak", "corrupt")
db_corrupt.close()
ok(store.streak() is None, "streak() returns None safely on non-numeric metadata")

trim_path = tmp / "trim.log"
lines_data = b"".join(f"2026-10-12 09:00:{i % 60:02d} ~friend{i}: poked.\n".encode() for i in range(40))
trim_path.write_bytes(lines_data)
trimmed_db = tmp / "trim.db"
store.DB_FILE = trimmed_db
store.ingest_log(trim_path)
did_trim = store.trim_log(trim_path, most=400, keep=200)
ok(did_trim and trim_path.with_name("trim.log.old").exists() and trim_path.stat().st_size < len(lines_data),
   f"trim_log rotates prefix to .old safely ({did_trim})")
ok.done()
