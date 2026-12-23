"""Hammers switched off for smashing: the bot never smashes with them, but they stay in the bag to be upgraded or go into a
recipe, and the dashboard only saves sensible choices (made-up bags, the real recipe book, temp files, a local test server)."""
import json
import tempfile
from pathlib import Path
import support
pb = support.load()
ok = support.Checks()
import dashboard  # noqa: E402

tmp = Path(tempfile.mkdtemp())
support.patch(OVERRIDES_FILE=tmp / "overrides.json", CRAFT_STATS_FILE=tmp / "stats.json", REMOVED_FILE=tmp / "removed.json",
              STATE_FILE=tmp / "state.json")
book, catalog = pb.recipe_book()
cards = support.cards(catalog)
H = lambda k, rate=0: {"hammer": k, "craft_count": 0, "break_rate": rate, "base_break_rate": 0}  # noqa: E731
bag = lambda inv, hammers: pb.Bag({"inventory": inv, "crafting_slot3_unlocked": True, "hammers": hammers}, cards)  # noqa: E731
make = lambda key: {"keys": [key], "recipe": None, "set_at": 1.0, "start": 0, "paused": False}  # noqa: E731
settings = lambda key, **kw: {"junk_cubes": False, "goal": None, "goal_again": False, "goal_paused": False, "goal_set_at": None, "locked": [],  # noqa: E731
                              "make": make(key), "steps": None, "hammer_order": pb.HAMMERS, "hammer_limits": {h: 95 for h in pb.HAMMERS}, "max_break_chance": 25,
                              "hammer_timing": False, "hammer_off": [], **kw}

# ---- the setting
(tmp / "overrides.json").write_text(json.dumps({"hammers": {"off": ["hammer_t4", "hammer_t9", 3]}}))
ok(pb.load_settings()["hammer_off"] == ["hammer_t4"], "read back: only real hammers")
(tmp / "overrides.json").write_text(json.dumps({"hammers": {"off": "all"}}))
ok(pb.load_settings()["hammer_off"] == [], "a broken one is ignored: every hammer smashes")

# ---- smashing: never with a switched-off hammer
flowers = {"ladybug": 1, "junk_cube_t1": 1, "green": 3, "hammer_t1": 1, "hammer_t4": 1}  # a Bronze beetle and a Junk Cube to smash into a Bronze flower
both = [H("hammer_t1"), H("hammer_t4")]
order = settings("@flower_3", hammer_order=["hammer_t4", "hammer_t1", "hammer_t2", "hammer_t3", "hammer_t5"])
ok(pb.next_craft(bag(flowers, both), True, order, {})[3] == "hammer_t4", "all on: it smashes with the first in your order (Adamantine)")
off = {**order, "hammer_off": ["hammer_t4"]}
ok(pb.next_craft(bag(flowers, both), True, off, {})[3] == "hammer_t1", "Adamantine switched off: it smashes with the Tin Hammer instead")
only = {"ladybug": 1, "junk_cube_t1": 1, "green": 3, "hammer_t4": 1}
ok(pb.next_craft(bag(only, [H("hammer_t4")]), True, off, {}) is None, "the only hammer is switched off: no smash")
sure = {"nectar": 1, "ladybug": 1, "green": 3, "hammer_t4": 1}  # a sure smash, ready but for a hammer
why = pb.craft_wait(bag(sure, [H("hammer_t4")]), True, settings("monarch", hammer_off=["hammer_t4"]), {})
ok(why == "hammers_off", f"and the screen says your hammers are switched off ({why})")
ok(pb.craft_wait(bag({"daisy": 2, "green": 3}, []), True, off, {}) != "hammers_off", "no hammer at all is a different wait")

# ---- still upgraded: a switched-off hammer goes into the recipe that names it
upgrade = {"hammer_t2": 1, "junk_cube_t2": 1, "pollen_uncommon": 1}
plan = pb.plan_make(pb.usable(bag(upgrade, [H("hammer_t2")]), settings("hammer_t3", hammer_off=["hammer_t2"])), True, make("hammer_t3"), book, catalog)
first = next(plan.ready(), None)
ok(first and first[2] == ["hammer_t2", "junk_cube_t2", "pollen_uncommon"], f"Bronze Hammer switched off: still upgraded into the Mithril Hammer ({first and first[2]})")
step = pb.next_craft(bag(upgrade, [H("hammer_t2")]), True, settings("hammer_t3", hammer_off=["hammer_t2"]), {})
ok(step and step[1] == pb.ASSEMBLE, "and the bot does it (an assemble needs no hammer)")
# with every hammer you have switched off, the plan doesn't make a second Tin Hammer you already have
tin_off = pb.plan_make(pb.usable(bag({"daisy": 2, "green": 3, "hammer_t1": 1}, [H("hammer_t1")]), settings("@flower_3", hammer_off=["hammer_t1"])), True, make("@flower_3"), book, catalog)
ok(not any(s.get("out") == "hammer_t1" for s in tin_off.steps), "a Tin Hammer you have but switched off isn't made again (you can only own one)")
no_tin = pb.plan_make(pb.usable(bag({"daisy": 2, "green": 3, "hammer_t4": 1, "junk_cube_t1": 2}, [H("hammer_t4")]), settings("@flower_3", hammer_off=["hammer_t4"])), True, make("@flower_3"), book, catalog)
ok(any(s.get("out") == "hammer_t1" for s in no_tin.steps), "only an Adamantine Hammer, switched off: the plan forges a Tin Hammer to smash with")

# ---- the dashboard's request
ask = support.serve(dashboard)
save = lambda body, path="/api/hammers": ask(path, body)[0]  # noqa: E731
base = {"order": pb.HAMMERS, "limits": {h: 25 for h in pb.HAMMERS}, "timing": True}
(tmp / "overrides.json").write_text("{}")
ok(save({**base, "off": ["hammer_t3", "hammer_t4", "hammer_t4"]}) == 200 and pb.read_json(pb.OVERRIDES_FILE)["hammers"]["off"] == ["hammer_t3", "hammer_t4"], "switched off and saved")
ok(save({**base, "off": ["hammer_t9"]}) == 400 and save({**base, "off": "hammer_t1"}) == 400, "only real hammers, in a list")
ok(save(base) == 200 and pb.read_json(pb.OVERRIDES_FILE)["hammers"]["off"] == [], "left out: every hammer smashes")
rack = dashboard.hammer_rack(bag({}, []), cards, {**pb.load_settings(), "hammer_off": ["hammer_t5"]})
ok([h["smash"] for h in rack] == [True, True, True, True, False], "the dialog is told which are switched off")
ok(save({"beetle": "purple"}, "/api/sacrifice") == 200 and pb.load_settings()["sacrifice"] == "purple", "Crafting Beetles: Purple is saved")
ok(save({"beetle": "auto"}, "/api/sacrifice") == 200 and "sacrifice" not in pb.read_json(pb.OVERRIDES_FILE) and pb.load_settings()["sacrifice"] == "auto",
   "Auto: back to the bot's own choice")
ok(save({"beetle": "red"}, "/api/sacrifice") == 400 and save({}, "/api/sacrifice") == 400, "only Green, Auto or Purple")
ok(save({"action": "tin_hammer", "auto": False}, "/api/switch") == 200 and pb.load_settings()["tin_hammer"] is False, "Auto Tin Hammer: switched off and saved")
ok(save({"action": "tin_hammer", "auto": True}, "/api/switch") == 200 and pb.load_settings()["tin_hammer"] is True, "and back on")

# ---- Auto Tin Hammer: one from two Junk Cubes while you have none, whatever else is going on; off, the bot never makes one
idle = {**settings("moss"), "make": None}
cubes = bag({"junk_cube_t1": 2}, [])
step = pb.next_craft(cubes, True, {**idle, "tin_hammer": True}, {})
ok(step and step[0] == pb.TIN_HAMMER_CRAFT and step[2] == ["junk_cube_t1", "junk_cube_t1"], f"on, with no Tin Hammer: it makes one, even with nothing picked ({step})")
ok(pb.side_craft({"tin_hammer": True}, pb.TIN_HAMMER_CRAFT) == "Auto Tin Hammer" and pb.side_craft({"tin_hammer": False}, pb.TIN_HAMMER_CRAFT) is None,
   "and it's the switch's craft, not the task's")
ok(pb.next_craft(bag({"junk_cube_t1": 2, "hammer_t1": 1}, [H("hammer_t1")]), True, {**idle, "tin_hammer": True}, {}) is None, "not while you have one")
ok(pb.next_craft(bag({"junk_cube_t1": 2}, []), True, {**idle, "tin_hammer": True, "locked": ["junk_cube_t1"]}, {}) is None, "nor from Junk Cubes switched off")
ok(pb.next_craft(cubes, True, {**idle, "tin_hammer": False}, {}) is None, "off: it doesn't")
smash = bag({"junk_cube_t1": 2, "pond": 1, "pollen_rare": 1, "green": 3}, [])
step = pb.next_craft(smash, True, settings("moss", tin_hammer=True), {})
ok(step and step[0] == pb.TIN_HAMMER_CRAFT, f"a smash with no hammer: on, the Tin Hammer is made first ({step and step[0]})")
ok(pb.next_craft(smash, True, settings("moss", tin_hammer=False), {}) is None and pb.craft_wait(smash, True, settings("moss", tin_hammer=False), {}) == "hammer",
   "off: the smash waits for a hammer, and the dashboard says why")
plan = pb.plan_make(smash, True, make("moss"), book, catalog, forge=False)
ok(not any(s.get("out") == "hammer_t1" for s in plan.steps), "and the plan doesn't forge one")

# ---- craft_console omits Auto Junk Cubes and Auto Tin Hammer side crafts from now and done
jc_step = (pb.JUNK_CUBE_CRAFT, pb.ASSEMBLE, ["bottle_cap", "button"], "", pb.SACRIFICE, "junk_cube_t1", 0)
th_step = (pb.TIN_HAMMER_CRAFT, pb.ASSEMBLE, ["junk_cube_t1", "junk_cube_t1"], "", pb.SACRIFICE, "hammer_t1", 0)
st_log = {"task_logs": {pb.task_id("make", settings("moss")): {
    "count": 3, "made": 3,
    "done": [
        [10.0, "Assemble Bottle Cap + Button", "Junk Cube", "Junk Cube", 0],
        [20.0, "Assemble Junk Cube + Junk Cube", "Tin Hammer", "Tin Hammer", 0],
        [30.0, "Assemble Nectar + Ladybug", "Monarch", "Monarch", 0],
    ],
}}}
c_on = dashboard.craft_console(smash, True, {**settings("moss", tin_hammer=True), "junk_cubes": True}, st_log, jc_step, {"make": "Moss"})
c_th = dashboard.craft_console(smash, True, {**settings("moss", tin_hammer=True), "junk_cubes": True}, st_log, th_step, {"make": "Moss"})
c_off = dashboard.craft_console(smash, True, {**settings("moss", tin_hammer=False), "junk_cubes": False}, st_log, jc_step, {"make": "Moss"})
ok(c_on["now"] is None and c_th["now"] is None, "craft_console omits active Auto Junk Cubes and Auto Tin Hammer side crafts")
ok([d[2] for d in c_on["done"]] == ["Monarch"] and c_on["count"] == 1, f"craft_console hides Junk Cube and Tin Hammer when auto switches are on ({c_on['done']}, count={c_on['count']})")
ok([d[2] for d in c_off["done"]] == ["Junk Cube", "Tin Hammer", "Monarch"] and c_off["count"] == 3, "craft_console keeps them when auto switches are off")

# ---- Auto Junk Cubes and Auto Tin Hammer run in the background, never inside BeetleCraft (playing, paused or idle)
paused_make = {**make("moss"), "paused": True}
paused_jc = {**settings("moss", junk_cubes=True, tin_hammer=True), "make": paused_make}
loose_and_cubes = bag({"bottle_cap": 2, "junk_cube_t1": 2}, [])
ok(pb.next_craft(loose_and_cubes, True, paused_jc, {})[0] == pb.JUNK_CUBE_CRAFT,
   "paused Auto Make: Auto Junk Cubes still runs in the background")
ok(pb.next_craft(loose_and_cubes, True, paused_jc, {}, include_side=False) is None
   and pb.craft_wait(loose_and_cubes, True, paused_jc, {}) == "paused",
   "paused Auto Make: BeetleCraft ignores Auto Junk Cubes and stays paused")
paused_th = {**settings("moss", junk_cubes=False, tin_hammer=True), "make": paused_make}
cubes_only = bag({"junk_cube_t1": 2}, [])
ok(pb.next_craft(cubes_only, True, paused_th, {})[0] == pb.TIN_HAMMER_CRAFT
   and pb.next_craft(cubes_only, True, paused_th, {}, include_side=False) is None
   and pb.craft_wait(cubes_only, True, paused_th, {}) == "paused",
   "paused Auto Make: Auto Tin Hammer runs in the background while BeetleCraft stays paused")
paused_both = {**paused_jc, "goal": "tesseract", "goal_again": True, "goal_paused": True, "goal_set_at": 1.0}
ok(pb.next_craft(loose_and_cubes, True, paused_both, {})[0] == pb.JUNK_CUBE_CRAFT
   and pb.next_craft(loose_and_cubes, True, paused_both, {}, include_side=False) is None
   and pb.craft_wait(loose_and_cubes, True, paused_both, {}) == "paused",
   "paused Auto Make and Quest: background crafts run while BeetleCraft stays paused")
idle_jc = {**settings("moss", junk_cubes=True, tin_hammer=True), "make": None}
ok(pb.next_craft(loose_and_cubes, True, idle_jc, {})[0] == pb.JUNK_CUBE_CRAFT
   and pb.next_craft(loose_and_cubes, True, idle_jc, {}, include_side=False) is None
   and pb.craft_wait(loose_and_cubes, True, idle_jc, {}) == "idle",
   "idle (nothing picked): Auto Junk Cubes runs in the background while BeetleCraft stays idle")
smash_no_hammer = bag({"junk_cube_t1": 2, "pond": 1, "pollen_rare": 1, "green": 3}, [])
ok(pb.next_craft(smash_no_hammer, True, settings("moss", tin_hammer=True), {}, include_side=False) is None
   and pb.craft_wait(smash_no_hammer, True, settings("moss", tin_hammer=True), {}) == "hammer",
   "playing Auto Make needing a hammer: BeetleCraft waits on hammer while Auto Tin Hammer forges it in the background")

# ---- background crafts keep the 5s wait and don't touch craft_now.json or task_logs
now_file = tmp / "craft_now.json"
support.patch(CRAFT_NOW_FILE=now_file, GAME_FILE=tmp / "game.json")
bg_states, bg_waits = [], []
bg_game = {"inventory": {"bottle_cap": 2}, "crafting_slot3_unlocked": True, "hammers": []}
bg_after = {"inventory": {"junk_cube_t1": 1}, "crafting_slot3_unlocked": True, "hammers": []}


class BgSite:
    def api(self, method, path, body=None):
        return (200, bg_game) if path == "/api/beetle/user" else (200, cards)

    def signed_api(self, method, path, body=None):
        return 200, {"message": "SUCCESS", "result": {"beetle": "junk_cube_t1", "beetle_name": "Junk Cube"}, "user": bg_after}

    def wait(self, s):
        bg_waits.append(s)
        bg_states.append(pb.read_json(now_file))


from remidex import craft as craft_mod  # noqa: E402
now_file.write_text("{}")
bg_state = {"handle": "me"}
pb.beetlecraft(BgSite(), bg_state, paused_jc)
ok(sum(bg_waits) == craft_mod.CRAFT_GAP and all(not st for st in bg_states) and not pb.read_json(now_file) and not bg_state.get("task_logs"),
   f"background Auto Junk Cubes waits {craft_mod.CRAFT_GAP}s without writing craft_now.json or task_logs (waits={bg_waits}, now={bg_states})")
ok.done()
