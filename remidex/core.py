"""Paths, timings and constants, plus the small helpers every other part uses: log, read_json, write_json."""

import contextlib
import fcntl
import json
import os
import threading
import time
from datetime import datetime

from remidex.places import APP_DIR, LOG_FILE, SHARED_DIR, homes  # noqa: F401 (other parts import these from here)


SITE = "https://www.remilia.net"
USER_AGENT = "remilianet-poke (personal script)"
COOKIES_FILE = APP_DIR / "cookies.json"
STATE_FILE = APP_DIR / "state.json"
OVERRIDES_FILE = APP_DIR / "overrides.json"  # the switches, picks and hammer limits set on the dashboard
GAME_FILE = APP_DIR / "game.json"  # the last BeetleBoy state and cards seen, for the dashboard
FEED_US_FILE = APP_DIR / "feed_us.json"  # live news about you from the activity feed (written by the website's feed watcher)
ADDRESS = os.environ.get("REMIDEX_ADDRESS") or "https://remidex.xyz"  # the website
LOGIN_HELP = f"To sign in again, open RemiDex ({ADDRESS})"
DASH_DIR = APP_DIR / "dashboard"  # your theme, profile picture and item icons, for the dashboard
PEOPLE_PICS = DASH_DIR / "viewers"  # profile pictures for the dashboard's activity: who viewed you, and who was poked
ICONS_PER_RUN = 25  # item icons fetched per run, so a big inventory fills in over a few runs
VIEWS_KEPT = 300



DELAY = 0.5
BEETLE_RETRY = 15 * 60  # after the game refuses an action, leave it alone this long
# BeetleCraft: crafts toward the Auto makes and quests picked on the dashboard, with recipes the community has found
# (beetle.wiki, BeetleBoy Advance). With none picked, it crafts nothing.
# Item tiers come from the game's own cards; rarity 2 is tin, 3 bronze, 4 mithril, 5 adamantine, 6 diamond.
ASSEMBLE, SMASH = 1, 2
KEY = "beetleboy_key"
HAMMERS = ["hammer_t1", "hammer_t2", "hammer_t3", "hammer_t4", "hammer_t5"]  # Tin to Diamond: the order they're used in unless picked
SACRIFICE = "green"  # what a smash sacrifices: a Green Beetle, the commonest catch...
PURPLE = "purple"  # ...or a Purple Beetle, which is rarer: kept for smashes proven to be low odds (see proven_low_odds)
_HEALTH = {"ok_at": 0, "errors": 0}  # how the site's answering, for the dashboard


def note_health(status):
    """Notes an answer from the site: when it last worked, and how many in a row didn't (no answer or a server error)."""
    if 200 <= status < 500 and status != 429:
        _HEALTH.update(ok_at=time.time(), errors=0)
    else:
        _HEALTH["errors"] += 1


class NeedsLogin(Exception):
    """Something only a new sign-in can solve: the bot pauses until then."""


def log(message):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def http_error(status, body):
    """An HTTP failure in words, for the log: "HTTP 400 {...}"."""
    return f"HTTP {status} {json.dumps(body)[:120] if body else ''}".strip()


def as_dict(value):
    """value if it's a JSON object (a dict), else an empty one: for the parts of the site's answers the bot reads, so an
    answer of an unexpected shape is like an empty one, not a crash."""
    return value if isinstance(value, dict) else {}


def user_handle(user):
    """Normalized handle (without leading ~) from a RemiliaNET user object, or None."""
    if not isinstance(user, dict):
        return None
    for key in ("handle", "userHandle", "username"):
        val = user.get(key)
        if isinstance(val, str) and (clean := val.strip().lstrip("~")):
            return clean
    return None


def parse_user(user, default_handle=None):
    """Normalized (handle, display_name, pic_url) from a RemiliaNET user object, or None if no handle."""
    if not isinstance(user, dict):
        return None
    handle = user_handle(user) or default_handle
    if not handle:
        return None
    name = user.get("display_name") or user.get("displayName") or handle
    pic = user.get("profile_pic_url") or user.get("pfpUrl") or user.get("pfp")
    return handle, name, pic


def read_json(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def write_json(path, data):
    """Atomic write, readable only by you (cookies.json holds the sign-in). Each writer has its own temporary file, so two
    writing at once (the dashboard answers requests side by side) can't take each other's."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


@contextlib.contextmanager
def editing(path):
    """A lock the bot and the dashboard share, held while one of them reads a file both change (overrides.json,
    profile_edit.json), changes it and writes it back: so neither undoes what the other saved a moment before."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(f"{path.name}.lock"), "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # (let go when the file closes)
        yield


LOOKING_FILE = APP_DIR / "dashboard_open.json"  # the dashboard writes this while it's open: someone has the app open
LOOKING_FOR = 30  # ... and it counts as open this long after its last heartbeat (or 0 when left)


def someone_looking(path=None):
    """Whether the dashboard is open in a browser (it sends a heartbeat every few seconds while it is). path: another bot's
    LOOKING_FILE (on the website, its scheduler asks about everyone's)."""
    at = read_json(path or LOOKING_FILE).get("at")
    return bool(at and (time.time() - at < LOOKING_FOR))


def today(state):
    """Today's poke and friend-request counts, which start again from zero at midnight."""
    day = datetime.now().strftime("%Y-%m-%d")
    if state.get("today", {}).get("day") != day:
        state["today"] = {"day": day, "pokes": 0, "friend_requests": 0}
    return state["today"]


def stamp(path):
    """A file's mark of change (when it was last written and how big), or None if it isn't there."""
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


_SEEN = {}
_SEEN_LOCK = threading.Lock()


def changed(path):
    """Whether a file has changed since the last time this asked about it (the first time: no)."""
    now = stamp(path)
    with _SEEN_LOCK:
        was = _SEEN.setdefault(path, now)
        _SEEN[path] = now
    return now != was


QUEUE_MAX = 9  # Auto makes and quests that can wait in line on the dashboard
JUNK_CUBE_CRAFT = "junk_cube_t1 from @junk + @junk"
TIN_HAMMER_CRAFT = "hammer_t1 from junk_cube_t1 + junk_cube_t1"


def fits_match(m, key, category, tier):
    """Whether an item fits a recipe-book group's "match" rule: its category, its tier (if the rule has one), and not one
    the rule leaves out. Seasonal items are left to the caller."""
    return (category == m["category"] and (m.get("tier") is None or tier == m["tier"])
            and key not in m.get("exclude", []) and not (m.get("exclude_prefix") and key.startswith(m["exclude_prefix"])))
