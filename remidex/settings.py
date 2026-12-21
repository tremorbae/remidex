"""The dashboard's switches and picks (saved in overrides.json)."""

import math
import threading

from remidex.core import HAMMERS, OVERRIDES_FILE, PURPLE, SACRIFICE, read_json, stamp


SOCIAL_SETTINGS = ("pokes", "friend_requests", "view_profiles")  # the dashboard's switches for what reaches other people
# BeetleBoy: the free claims whenever they're ready, then hunts with whatever cheese there is (each has its switch on the
# dashboard). Actions are named as the website names them.
BEETLE_SETTINGS = ("catchBeetle", "claimUBC", "junkFaucet", "beetleHunt")
# The bot works in short rounds with its browser closed in between, so the server can run everyone's: a round pokes up
# to POKES_PER_SESSION people, POKE_GAP seconds apart, and then rests SESSION_REST seconds. (About as many pokes a day as
# one every 1–2 minutes, but with a browser open a few minutes in every half hour, not all day.)
POKE_GAP = (4, 10)  # seconds from one poke to the next within a round: a random wait between these
POKES_PER_SESSION = 20
SESSION_REST = (20 * 60, 30 * 60)  # legacy batch rest
LAYER_3 = False  # Layer 3 (batch limits and 20-30m rests) is removed: continuous poking for all due users
HAMMER_LIMIT = 25  # a hammer smashes while its break chance is under this, unless its own limit is set on the dashboard
def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clamp_int(value, lo, hi, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return max(lo, min(hi, int(round(value))))


def sanitize_poke_settings(raw):
    d = raw if isinstance(raw, dict) else {}
    gap_min = _clamp_int(d.get("gap_min"), 2, 300, POKE_GAP[0])
    gap_max = _clamp_int(d.get("gap_max"), gap_min, 300, max(gap_min, POKE_GAP[1]))
    batch_size = _clamp_int(d.get("batch_size"), 0, 200, 0)
    rest_min = _clamp_int(d.get("rest_min"), 1, 240, SESSION_REST[0] // 60)
    rest_max = _clamp_int(d.get("rest_max"), rest_min, 240, max(rest_min, SESSION_REST[1] // 60))
    max_failures = _clamp_int(d.get("max_failures"), 1, 20, 5)
    friends_first = d.get("friends_first") is True
    return {
        "gap_min": gap_min,
        "gap_max": gap_max,
        "batch_size": batch_size,
        "rest_min": rest_min,
        "rest_max": rest_max,
        "max_failures": max_failures,
        "friends_first": friends_first,
    }


def sanitize_friend_settings(raw):
    d = raw if isinstance(raw, dict) else {}
    return {
        "accept_per_run": _clamp_int(d.get("accept_per_run"), 1, 50, 20),
        "accept_interval": _clamp_int(d.get("accept_interval"), 1, 120, 5),
        "friends_refresh": _clamp_int(d.get("friends_refresh"), 10, 360, 60),
    }


def valid_make(make):
    """An Auto make picked on the dashboard: {"keys": what to make, "recipe": which recipe or None, "set_at", "start",
    "paused": whether it's on hold}."""
    return (isinstance(make, dict) and isinstance(make.get("keys"), list) and bool(make["keys"])
            and all(isinstance(k, str) for k in make["keys"])
            and (make.get("recipe") is None or (type(make.get("recipe")) is int and make["recipe"] >= 0))
            and is_number(make.get("start")) and is_number(make.get("set_at")) and isinstance(make.get("paused", False), bool))


def valid_steps(steps):
    """What's picked on the dashboard for the steps of one Auto make or quest, by recipe label: {"task": its id (see
    task_id), "skipped": [labels done last], "first": the label worked on first or None, "sacrifice": {label: the beetle
    it sacrifices}, "hammer": {label: the hammer it uses}}, or None."""
    if not (isinstance(steps, dict) and isinstance(steps.get("task"), str)):
        return None
    picked = lambda key, allowed: {k: v for k, v in (steps[key] if isinstance(steps.get(key), dict) else {}).items() if v in allowed}  # noqa: E731
    return {"task": steps["task"], "skipped": [k for k in steps["skipped"] if isinstance(k, str)] if isinstance(steps.get("skipped"), list) else [],
            "first": steps["first"] if isinstance(steps.get("first"), str) else None,
            "sacrifice": picked("sacrifice", (SACRIFICE, PURPLE)), "hammer": picked("hammer", HAMMERS)}


def load_settings(path=None):
    """How the bot runs: what was picked on the dashboard (overrides.json, or path: another bot's). A switch nobody has
    flipped yet is on, except junk cubes (a first sign-in turns them all off: see browser.first_sign_in_defaults)."""
    overrides = read_json(path or OVERRIDES_FILE)
    flipped = {**(overrides.get("beetleboy") or {}), **(overrides.get("social") or {}), **(overrides.get("crafting") or {}), **(overrides.get("bot") or {})}

    def switch(action, default=True):
        return flipped[action] if isinstance(flipped.get(action), bool) else default

    picked = overrides.get("hammers") if isinstance(overrides.get("hammers"), dict) else {}
    order = [h for h in picked.get("order") or [] if h in HAMMERS]
    limits = picked.get("limits") if isinstance(picked.get("limits"), dict) else {}
    layer3 = overrides.get("layer3", LAYER_3)
    always_on_top = overrides.get("always_on") if isinstance(overrides.get("always_on"), bool) else False
    poke_cfg = sanitize_poke_settings(overrides.get("poke_settings"))
    friend_cfg = sanitize_friend_settings(overrides.get("friend_settings"))
    batch_size = poke_cfg["batch_size"] if poke_cfg["batch_size"] > 0 else (POKES_PER_SESSION if layer3 else 0)
    rest_window = (poke_cfg["rest_min"] * 60, poke_cfg["rest_max"] * 60) if poke_cfg["batch_size"] > 0 else (SESSION_REST if layer3 else (30, 60))
    return {
        "friends_first": poke_cfg["friends_first"],
        "layer3": layer3,
        "always_on": switch("always_on", always_on_top),
        "gap": (poke_cfg["gap_min"], poke_cfg["gap_max"]),
        "batch": batch_size,
        "rest": rest_window,
        "poke_settings": poke_cfg,
        "friend_settings": friend_cfg,
        **{action: switch(action) for action in SOCIAL_SETTINGS},
        "beetleboy": {action: switch(action) for action in BEETLE_SETTINGS},
        "junk_cubes": switch("junk_cubes", False),
        "tin_hammer": switch("tin_hammer"),  # Auto Tin Hammer: the bot makes one when you have none (see tin_hammer_crafts), and plans may forge one to smash with
        "goal": overrides.get("goal") if isinstance(overrides.get("goal"), str) else None,
        "goal_again": overrides.get("goal_again") is True,
        "goal_set_at": overrides.get("goal_set_at"),
        "goal_paused": overrides.get("goal_paused") is True,
        "make": overrides["make"] if valid_make(overrides.get("make")) else None,
        "sacrifice": overrides["sacrifice"] if overrides.get("sacrifice") in (SACRIFICE, PURPLE) else "auto",  # Crafting Beetles in Analytics: what every smash sacrifices (see pick_sacrifice)
        "max_break_chance": HAMMER_LIMIT,
        "hammer_order": list(dict.fromkeys(order + HAMMERS)),
        "hammer_limits": {h: limits[h] if is_number(limits.get(h)) and limits[h] >= 0 else HAMMER_LIMIT for h in HAMMERS},
        "hammer_timing": picked.get("timing") is not False,
        "hammer_off": [h for h in HAMMERS if h in (picked.get("off") if isinstance(picked.get("off"), list) else [])],  # never smashed with (still upgraded)
        "locked": sorted({k for k in overrides["locked"] if isinstance(k, str)}) if isinstance(overrides.get("locked"), list) else [],  # items switched off on the dashboard: the bot never uses them
        "steps": valid_steps(overrides.get("steps")),  # what's picked for the plan's steps on the dashboard (see step_picks)
    }


_SETTINGS = {"key": None, "value": None}
_SETTINGS_LOCK = threading.Lock()


def current_settings():
    """load_settings, but read again only when what the dashboard saved has changed."""
    key = stamp(OVERRIDES_FILE)
    with _SETTINGS_LOCK:
        if key != _SETTINGS["key"] or _SETTINGS["value"] is None:  # (None: not read yet, which no file at all would look like)
            _SETTINGS.update(key=key, value=load_settings())
        return _SETTINGS["value"]
