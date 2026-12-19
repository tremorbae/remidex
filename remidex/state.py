"""What the bot writes down for the dashboard: the game state, the history, pictures and notes."""

import http.client
import os
import sqlite3
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone

import quests
import store
from remidex import relay
from remidex.core import (
    CARDS_REFRESH,
    DASH_DIR,
    GAME_FILE,
    GIFTS_FILE,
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


def _game_item_keys(game):
    """Item/beetle slugs referenced by a BeetleBoy /api/beetle/user payload."""
    if not isinstance(game, dict):
        return set()
    inv = game.get("inventory")
    keys = {k for k in inv if isinstance(k, str) and k} if isinstance(inv, dict) else set()
    for field in ("discovered", "beetles"):
        val = game.get(field)
        if isinstance(val, dict):
            keys.update(k for k in val if isinstance(k, str) and k)
        elif isinstance(val, list):
            keys.update(k for k in val if isinstance(k, str) and k)
    return keys


def _invalidate_changed_card_assets(old_cards, new_cards):
    """Removes cached icon/art files when RemiliaNET updates an existing card's asset paths."""
    if not (isinstance(old_cards, dict) and isinstance(new_cards, dict)):
        return
    icons, art = DASH_DIR / "icons", DASH_DIR / "cards"
    missing_file = DASH_DIR / "missing.json"
    missing = read_json(missing_file)
    missing_changed = False
    for key, card in new_cards.items():
        if not isinstance(key, str) or not key.replace("_", "").isalnum() or not isinstance(card, dict):
            continue
        prev = old_cards.get(key)
        if not isinstance(prev, dict):
            continue
        for field, local in (("icon", icons / f"{key}.png"), ("character", art / f"{key}.char"), ("background", art / f"{key}.bg")):
            new_path, old_path = card.get(field), prev.get(field)
            if isinstance(new_path, str) and new_path != old_path:
                try:
                    local.unlink(missing_ok=True)
                except OSError:
                    pass
                for p in (old_path, new_path):
                    if isinstance(p, str) and p in missing:
                        missing.pop(p, None)
                        missing_changed = True
    if missing_changed:
        write_json(missing_file, missing)


def _note_game_gift(game):
    """Records seasonal gift metadata from /api/beetle/user if present without overwriting fresh companion DOM state."""
    if not isinstance(game, dict):
        return
    raw = game.get("gift") if "gift" in game else game.get("present")
    if not isinstance(raw, (dict, bool)):
        return
    cur = read_json(GIFTS_FILE)
    if cur.get("source") == "companion" and time.time() - (cur.get("at") or 0) < 120:
        return
    if isinstance(raw, bool):
        gift = {"present": raw, "ready": False, "label": "Christmas Gift", "description": "Not yet!"} if raw else {"present": False, "ready": False}
    else:
        opened = bool(raw.get("opened") or raw.get("unwrapped"))
        ready = bool(raw.get("canOpen") or raw.get("ready") or raw.get("openable")) and not opened
        gift = {
            "present": not opened,
            "ready": ready,
            "label": str(raw.get("label") or raw.get("name") or "Holiday Gift")[:80],
            "description": str(raw.get("description") or raw.get("status") or ("" if ready else "Not yet!"))[:160],
            "url": "https://www.remilia.net/home",
        }
    write_json(GIFTS_FILE, {"gift": gift, "source": "game", "at": time.time()})


def refresh_cards(site, game, saved=None, call=None, force=False):
    """Refreshes /api/beetle/cards when empty, older than CARDS_REFRESH (24h), when season/version changes,
    or when the game references items/beetles not present in the cached cards.
    Returns (cards_dict_or_None, cards_fetched_at_or_None, refreshed_bool)."""
    saved = saved if isinstance(saved, dict) else read_json(GAME_FILE)
    cached = saved.get("cards") if isinstance(saved.get("cards"), dict) else {}
    cards_at = saved.get("cards_fetched_at")
    cards_at = cards_at if isinstance(cards_at, (int, float)) and not isinstance(cards_at, bool) else 0
    prev_game = saved.get("game") if isinstance(saved.get("game"), dict) else {}
    now = time.time()
    stale = not cached or not cards_at or now - cards_at >= CARDS_REFRESH
    season_changed = isinstance(game, dict) and (game.get("season") != prev_game.get("season") or game.get("version") != prev_game.get("version"))
    missing_item = any(k not in cached for k in _game_item_keys(game))
    if not (force or stale or season_changed or missing_item):
        return cached, cards_at, False
    api_call = call or getattr(site, "signed_api", site.api)
    status, fresh = api_call("GET", "/api/beetle/cards")
    if 200 <= status < 300 and isinstance(fresh, dict) and (fresh or not cached):
        return fresh, time.time(), True
    return (cached if cached else None), (cards_at or None), False


def save_game(game, cards=None, outside=False, cards_fetched_at=None):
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
    if isinstance(cards, dict) and isinstance(saved.get("cards"), dict):
        _invalidate_changed_card_assets(saved.get("cards"), cards)
    next_cards = cards if isinstance(cards, dict) else saved.get("cards", {})
    prev_cards_at = saved.get("cards_fetched_at")
    if isinstance(cards_fetched_at, (int, float)) and not isinstance(cards_fetched_at, bool):
        next_cards_at = cards_fetched_at
    elif isinstance(prev_cards_at, (int, float)) and not isinstance(prev_cards_at, bool):
        next_cards_at = prev_cards_at
    elif isinstance(cards, dict) and cards:
        next_cards_at = time.time()
    else:
        next_cards_at = None
    payload = {"game": game, "fetched_at": time.time(), "cards": next_cards}
    if next_cards_at is not None:
        payload["cards_fetched_at"] = next_cards_at
    write_json(GAME_FILE, payload)
    _note_game_gift(game)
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


def _looks_like_html(data):
    return isinstance(data, (bytes, bytearray)) and data.lstrip()[:16].lower().startswith((b"<!doctype", b"<html"))


def _note_ts(val):
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return (val / 1000.0) if val > 1e11 else float(val)
    if isinstance(val, str):
        try:
            s = val.rstrip("Z")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def cache_for_dashboard(site):
    """Saves what the dashboard shows but can't fetch itself, since it needs your sign-in: your theme and profile
    picture, and the icon and card art of each item you've found. Only fetches what's new or missing."""
    look = getattr(site, "look", None)
    if not look:
        return
    DASH_DIR.mkdir(parents=True, exist_ok=True)
    saved = read_json(DASH_DIR / "look.json")
    pfp_url = look.get("profile_pic_url") or look.get("pfpUrl")
    saved_pfp = saved.get("profile_pic_url") or saved.get("pfpUrl")
    look_to_save = dict(look)
    if pfp_url and (pfp_url != saved_pfp or not (DASH_DIR / "pfp").exists()):
        picture = site.download(pfp_url)
        if picture and not _looks_like_html(picture):
            _write_bytes_atomic(DASH_DIR / "pfp", picture)
        elif (DASH_DIR / "pfp").exists() and saved_pfp:
            # Keep previous pfpUrl in look.json so the next run retries fetching the updated avatar.
            look_to_save.pop("profile_pic_url", None)
            look_to_save.pop("pfpUrl", None)
            if "profile_pic_url" in saved:
                look_to_save["profile_pic_url"] = saved["profile_pic_url"]
            elif "pfpUrl" in saved:
                look_to_save["pfpUrl"] = saved["pfpUrl"]
    if look_to_save != saved:
        write_json(DASH_DIR / "look.json", look_to_save)

    snapshot = read_json(GAME_FILE)
    icons, art = DASH_DIR / "icons", DASH_DIR / "cards"
    icons.mkdir(exist_ok=True)
    art.mkdir(exist_ok=True)
    missing = read_json(DASH_DIR / "missing.json")  # pictures the site didn't have: {path: when it last said so}
    fetched, before = 0, dict(missing)
    download_checked = getattr(site, "download_checked", None)
    for key, card in (snapshot.get("cards") or {}).items():
        if not key.replace("_", "").isalnum():
            continue
        # The icon, and for its card: the character art and the scene behind it.
        for field, local in (("icon", icons / f"{key}.png"), ("character", art / f"{key}.char"), ("background", art / f"{key}.bg")):
            path = (card or {}).get(field)
            if (fetched >= ICONS_PER_RUN or not isinstance(path, str) or not path.startswith("/") or local.exists()
                    or time.time() - missing.get(path, 0) < ART_RETRY):
                continue
            if callable(download_checked):
                picture, dl_status = download_checked(path)
            else:
                picture, dl_status = site.download(path), None
            fetched += 1
            if picture and not _looks_like_html(picture):
                _write_bytes_atomic(local, picture)
                missing.pop(path, None)
            elif dl_status is None or dl_status in (404, 410):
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
        except (OSError, http.client.HTTPException, ValueError):
            picture = None
    else:
        return False
    if picture and not _looks_like_html(picture):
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
            if not info or not isinstance(note_id, (str, int)) or isinstance(note_id, bool) or not note_id:
                continue
            handle, name, pfp = info
            raw_count = content.get("count")
            count = raw_count if type(raw_count) is int and raw_count > 0 else 1
            started, touched = _note_ts(note.get("createdAt")), min(_note_ts(note.get("updatedAt")), time.time())
            old = saved.get(note_id)
            if isinstance(old, dict) and old.get("count") == count and isinstance(old.get("at"), (int, float)):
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
