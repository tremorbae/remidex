"""What the bot writes down for the dashboard: the game state, the history, pictures and notes."""

import os
import sqlite3
import tempfile
import threading
import time
import urllib.request

import quests
import store
from remidex import relay
from remidex.core import (
    DASH_DIR,
    GAME_FILE,
    ICONS_PER_RUN,
    LOG_FILE,
    PEOPLE_PICS,
    USER_AGENT,
    VIEWS_KEPT,
    as_dict,
    log,
    parse_user,
    read_json,
    write_json,
)
from remidex.recipes import note_outside_crafts


LEVELS_FILE = DASH_DIR / "levels.json"  # the lowest and highest XP seen at each level, to learn how much XP a level takes
ART_RETRY = 24 * 3600  # a picture the site doesn't have is asked for again only this often


def quest_title(quest_id):
    return next((q[2] for q in quests.QUESTS if q[1] == quest_id), quest_id)


def save_game(game, cards=None, outside=False):
    """Keeps the latest BeetleBoy state (and item cards, when known) for the dashboard, and notes level-ups.
    outside: what changed since the last one wasn't done by the bot (it's a fresh read of the game), so crafts you made
    on RemiliaNET yourself are worked out from it (see note_outside_crafts)."""
    if not isinstance(game, dict):
        return
    saved = read_json(GAME_FILE)
    if outside and isinstance(saved.get("game"), dict):
        try:
            note_outside_crafts(saved["game"], game, {**(saved.get("cards") or {}), **(cards if isinstance(cards, dict) else {})})
        except Exception as e:  # a guess must never get in the way of saving the game
            log(f"BeetleCraft: couldn't work out what you made on RemiliaNET ({e}).")
    write_json(GAME_FILE, {"game": game, "fetched_at": time.time(), "cards": cards if isinstance(cards, dict) else saved.get("cards", {})})
    level, xp, before = game.get("level"), game.get("xp"), (saved.get("game") or {}).get("level")
    if not (isinstance(level, int) and isinstance(xp, int)):
        return
    if isinstance(before, int) and level > before:
        log(f"Level up! You're now level {level}.")
    note_level(game)


def note_level(game):
    """Notes the XP seen at this level. The game only reports your level and total XP, not how much a level takes; the
    XP seen either side of each level-up tells the dashboard's EXP bar, so the closer together those two looks are (the
    bot looks after every action, not just once a run), the better it knows where a level began."""
    level, xp = game.get("level"), game.get("xp")
    if not (isinstance(level, int) and isinstance(xp, int)):
        return
    seen = read_json(LEVELS_FILE).get("seen", {})
    low, high = seen.get(str(level), [xp, xp])
    if [min(low, xp), max(high, xp)] != seen.get(str(level)):
        seen[str(level)] = [min(low, xp), max(high, xp)]
        write_json(LEVELS_FILE, {"seen": seen})


_HISTORY = {"at": 0}


def keep_history():
    """Reads what's new in the log into the history (see store.ingest_log), at most every 30 seconds, and keeps the log
    from growing for ever (see store.trim_log)."""
    if time.time() - _HISTORY["at"] < 30:
        return
    _HISTORY["at"] = time.time()
    try:
        store.ingest_log(LOG_FILE)
        store.trim_log(LOG_FILE)
    except (sqlite3.Error, OSError) as e:
        log(f"History: couldn't read the log ({e}).")


def _write_bytes_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def cache_for_dashboard(site):
    """Saves what the dashboard shows but can't fetch itself, since it needs your sign-in: your theme and profile
    picture, and the icon and card art of each item you've found. Only fetches what's new or missing."""
    look = getattr(site, "look", None)
    if not look:
        return
    DASH_DIR.mkdir(parents=True, exist_ok=True)
    saved = read_json(DASH_DIR / "look.json")
    pfp_url = look.get("profile_pic_url") or look.get("pfpUrl")
    if pfp_url and (pfp_url != (saved.get("profile_pic_url") or saved.get("pfpUrl")) or not (DASH_DIR / "pfp").exists()):
        picture = site.download(pfp_url)
        if picture:
            _write_bytes_atomic(DASH_DIR / "pfp", picture)
    if look != saved:
        write_json(DASH_DIR / "look.json", look)

    snapshot = read_json(GAME_FILE)
    icons, art = DASH_DIR / "icons", DASH_DIR / "cards"
    icons.mkdir(exist_ok=True)
    art.mkdir(exist_ok=True)
    missing = read_json(DASH_DIR / "missing.json")  # pictures the site didn't have: {path: when it last said so}
    fetched, before = 0, dict(missing)
    for key, card in (snapshot.get("cards") or {}).items():
        if not key.replace("_", "").isalnum():
            continue
        # The icon, and for its card: the character art and the scene behind it.
        for field, local in (("icon", icons / f"{key}.png"), ("character", art / f"{key}.char"), ("background", art / f"{key}.bg")):
            path = (card or {}).get(field)
            if (fetched >= ICONS_PER_RUN or not isinstance(path, str) or not path.startswith("/") or local.exists()
                    or time.time() - missing.get(path, 0) < ART_RETRY):
                continue
            picture = site.download(path)
            fetched += 1
            if picture:
                _write_bytes_atomic(local, picture)
                missing.pop(path, None)
            else:
                missing[path] = time.time()
    if missing != before:
        write_json(DASH_DIR / "missing.json", missing)


def save_picture(site, handle, url):
    """Keeps someone's profile picture for the dashboard, refreshing after 7 days. Returns whether it had to try downloading it."""
    if not isinstance(handle, str) or not handle.replace("_", "").isalnum() or not isinstance(url, str):
        return False
    local = PEOPLE_PICS / handle
    try:
        if local.exists() and time.time() - local.stat().st_mtime < 7 * 86400:
            return False
    except OSError:
        pass
    if url.startswith("/") or (relay.active() and relay.is_remilia_url(url)):
        picture = site.download(url)
    elif url.startswith("https://pfp.remilia.net/"):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=20) as r:
                picture = r.read(10 * 1024 * 1024)
        except OSError:
            picture = None
    else:
        return False
    if picture:
        _write_bytes_atomic(local, picture)
    return True


def read_notes(site, kind, saved, first=None):
    """Adds one kind of notification to saved (by id), reading back far enough to fill the list the first time and
    just the newest page after that. Returns whether the site answered. (The site doesn't filter every kind: asked
    for friend_accept it sends all kinds, so each notification's own type is checked.)"""
    if first is None:
        first = not any(v.get("type", "page_view") == kind for v in saved.values())
    for page in range(1, (VIEWS_KEPT // 50 if first else 1) + 1):
        status, body = site.api("GET", f"/api/notifications?type={kind}&page={page}&limit=50")
        if status != 200 or not isinstance(body, dict):
            return page > 1
        for note in body.get("notifications") or []:
            if not isinstance(note, dict) or note.get("type") != kind:
                continue
            content = as_dict(note.get("content"))
            person, note_id = as_dict(content.get("from")), note.get("_id")
            info = parse_user(person)
            if not info or not note_id:
                continue
            handle, name, pfp = info
            count = content.get("count") or 1
            started, touched = (note.get("createdAt") or 0) / 1000, min((note.get("updatedAt") or 0) / 1000, time.time())
            old = saved.get(note_id)
            if old and old["count"] == count:
                at = old["at"]  # nothing new, even if reading it on the site touched it
            elif old or note.get("state") != "read":
                at = max(touched, started)  # something new: the last of it is when the notification last changed
            else:
                at = started  # first seen, already read: when it started (reading it changed the last-touched time)
            saved[note_id] = {"id": note_id, "type": kind, "handle": handle, "name": name,
                              "count": count, "at": at, "state": note.get("state"), "mutual": content.get("mutualFriends"),
                              "pfpUrl": pfp}
        if not as_dict(body.get("pagination")).get("hasMore"):
            break
    return True
