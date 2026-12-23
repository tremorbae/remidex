#!/usr/bin/env python3
"""One person's RemiDex dashboard, which the website (hosted/web.py) runs for each person in their folder
(REMIDEX_HOME) on a port of its own (REMIDEX_PORT), and passes their requests on to.

Mostly read-only: it shows what the bot has saved (its state, the last BeetleBoy snapshot, item icons and the log) and
never uses the sign-in. It downloads, once each: RemiliaNET's public look (fonts, logo and background pattern), so
it can match it, and pictures of items not discovered yet from the BeetleBoy Advance fan project (the game only shows
those once they're found). What it changes (the auto/manual switches, the quest, Auto make and the hammer settings)
it saves to overrides.json for the bot to pick up. It only answers on this server, to the website.
"""
import gzip
import hashlib
import http.client
import json
import os
import posixpath
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ThreadingHTTPServer.request_queue_size = 128

import poke_browser as bot
import quests
import store
from remidex import browser, relay, says, social
from remidex.core import (  # shared helpers and everyone's bot folders (DATA/users/<handle>)
    HANDLE_RE,
    homes,
    looks_like_html,
    norm_handle,
    parse_timestamp,
    read_bytes_safe,
    resolve_relay_handle,
    today,
    write_bytes_atomic,
)
from remidex.settings import sanitize_friend_settings, sanitize_poke_settings

HOST, PORT = "127.0.0.1", int(os.environ.get("REMIDEX_PORT") or 8642)  # (each person's dashboard has a port of its own)
NAMES = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}  # what the dashboard answers to: this server, as the website asks it
SCHEDULER_FILE = bot.SHARED_DIR / "scheduler.json"  # the website's scheduler, which runs everyone's rounds, says it's there
ITEM_KEY = re.compile(r"^[a-z0-9_]{1,60}\Z")
MAX_LOCKED = 300  # items that can be switched off at once
PAGE = Path(__file__).with_name("dashboard.html")
SIGN_IN_PAGE = Path(__file__).with_name("signin.html")  # shown instead while the bot's signed out
LOG_FILE = bot.LOG_FILE
LOG_TAIL_BYTES = 600_000  # enough for today's lines without reading the whole log
LOG_LINES = 1500  # the page shows the newest 250 for whichever tab is open
# The site's public look, fetched once and kept in bot.DASH_DIR / "public".
PUBLIC = {
    "Hei.ttf": ("/fonts/Hei.ttf", "font/ttf"),
    "RemiliaPixel.ttf": ("/fonts/RemiliaPixel.ttf", "font/ttf"),
    "DS-Digital.ttf": ("/fonts/DS-DIGII.TTF", "font/ttf"),
    "logo.svg": ("/images/logos/remilianet-logo.svg", "image/svg+xml"),
    "pluses.png": ("/images/backgrounds/pluses.png", "image/png"),
    "cheeseman.png": ("/images/beetle/cheeseman.png", "image/png"),
}
ART = re.compile(r"^/art/([a-z0-9_]{1,60})$")  # (item keys are short: a long one would only make a file name too long)
CARD = re.compile(r"^/card/([a-z0-9_]{1,60})/(char|bg)$")
ACHIEVEMENT = re.compile(r"^/achievement/(\d{1,4})$")
VIEWER = re.compile(r"^/viewer/([A-Za-z0-9_]{1,40})$")
PIC = re.compile(r"^/rpic\?u=([^&]+)$")
MEDIA = re.compile(r"^/rmedia/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")  # a video from RemiliaNET's chat
GALLERY_ART = re.compile(r"^/gallery-art/([0-9a-f]{24}\.(?:jpg|png|gif|webp|mp4|webm|mov))\Z")
GALLERY_TAGS_REQ = re.compile(r"^/api/gallery/tags\?q=([^&]*)$")
MENTION = re.compile(r"^/api/mention\?q=([A-Za-z0-9_]{1,24})$")  # what's typed after a "~" in the chat box
SITE_MEDIA = re.compile(r"^/media/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
TROPHY_ICON = re.compile(r"^/trophy/(\d{1,7})$")
SHELF_TEXTURE = re.compile(r"^/trophy-shelf/([a-z0-9_]{1,40})$")
TROPHY_PATH = "/api/beetle/trophy/~"  # where the site keeps its public pictures of trophies and shelves
# On every page and answer: nobody can frame the dashboard (to trick a click), and the page can load from and talk to
# only this dashboard, nothing else.
SAFE_HEADERS = (
    ("X-Frame-Options", "DENY"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
    ("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
     "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
)
LIVE_FOR = 20  # a public profile read from RemiliaNET is reused this many seconds
FRIENDS_LIVE_FOR = 300  # a public friend list read from RemiliaNET is reused this many seconds unless fresh=True
COMPRESSED = ("application/json", "text/html", "image/svg+xml")
STREAM_LOOK = 0.4  # how often the live connection looks for a change (seconds)
NO_PICTURE_FOR = 3600  # someone whose picture couldn't be had isn't asked about again for this long
# Every item in the game, from community data (catalog.json); the game's own names and tiers win where it has them.
CATALOG = json.loads(Path(__file__).with_name("catalog.json").read_text()).get("items", {})
FAN_ART = "https://raw.githubusercontent.com/sneedragon/beetleboy-advance/HEAD/"
WIKI = "https://wiki.remilia.org/images/"  # card scenes the fan project doesn't have
EXTRA_ART = {"trophy_green": "icons/trophies/trophy_green.webp"}  # stands for "a pinned beetle" in the recipe book
NO_ART = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect x="10" y="10" width="44" height="44" rx="8" fill="none" '
          b'stroke="#9aa3ad" stroke-width="3" stroke-dasharray="6 5"/><text x="32" y="41" font-size="24" font-family="sans-serif" '
          b'text-anchor="middle" fill="#9aa3ad">?</text></svg>')  # for an item with no picture anywhere
CATEGORY_ORDER = {1: 0, 2: 1, 5: 2, 6: 3, 4: 4, 7: 5, 8: 6, 9: 7, 3: 8, 10: 9}
SWITCHES = {**{action: "beetleboy" for action in bot.BEETLE_SETTINGS}, **{action: "social" for action in bot.SOCIAL_SETTINGS},
            "junk_cubes": "crafting", "tin_hammer": "crafting", "always_on": "bot"}
POKED = re.compile(r"^~([A-Za-z0-9_]+) \(")  # "~handle (friend): poked." and friend-request lines
# What a poke or friend-request line says about a friend request: one sent, theirs accepted, or ours declined.
FRIEND_EVENTS = (("accepted their friend request", "accepted"), ("accepted your friend request", "accepted_yours"),
                 ("declined our friend request", "declined"), ("friend request sent", "sent"))
# Recommended: one thing worth making in each of these (Chinese label, name, which items, or the order to go in).
RECOMMEND = [
    ("甲虫", "Beetle", lambda i: i["category"] == 2, None),
    ("花", "Flower", lambda i: i["category"] == 5 and not i["key"].startswith("pollen"), None),
    ("花粉", "Pollen", lambda i: i["key"].startswith("pollen"), None),
    ("锤子", "Hammer", None, bot.HAMMERS),  # the next upgrade
    ("特殊", "Special", lambda i: i["category"] in (6, 7), None),
    ("奖杯", "Trophy", None, ["trophy_" + t for t in quests.TRINKET_ORDER]),  # the next trophy down the trinket tree
]
REACH = 8  # about this many crafts away still counts as "within reach" for Recommended
HUNTED = 2  # for Recommended, count each thing only hunts and claims bring (like loose junk) as about two crafts' worth
_console = {"for": None}  # the craft console's plan, for one game snapshot and pick
_recommended = {"for": None, "rows": []}


def level_size_guess(level):
    """Roughly how much XP a level takes, for when there's nothing better (see level_progress)."""
    return 50 * level + 525


def _relay_handle():
    return resolve_relay_handle(
        os.environ.get("REMIDEX_HANDLE"),
        bot.read_json(bot.STATE_FILE).get("handle"),
        Path(bot.STATE_FILE).resolve().parent.name,
        Path(bot.APP_DIR).name,
    )


def _fetch_bytes(url, timeout=8, headers=None):
    """Fetches raw bytes from url, routing RemiliaNET origins through the Browser Relay when active."""
    if relay.active() and relay.is_remilia_url(url):
        h = _relay_handle()
        if h:
            st, resp_hdrs, raw, cf, err = relay.request(h, "GET", url, headers=headers, timeout=timeout)
            if cf or err or st == 429 or st >= 500 or st < 200:
                raise OSError(err or ("cf_challenge" if cf else f"HTTP {st}"))
            if st >= 400:
                raise urllib.error.HTTPError(url, st, f"HTTP {st}", resp_hdrs, None)
            return raw, st, resp_hdrs
    req_headers = {"User-Agent": bot.USER_AGENT, **(headers or {})}
    with urllib.request.urlopen(urllib.request.Request(url, headers=req_headers), timeout=timeout) as r:
        try:
            raw = r.read(20 * 1024 * 1024)
        except TypeError:
            raw = r.read()
        hdrs = getattr(r, "headers", None)
        return raw, getattr(r, "status", 200), (dict(hdrs) if hdrs else {})


def _fetch_json(url, timeout=8):
    raw, _, _ = _fetch_bytes(url, timeout=timeout, headers={"Accept": "application/json"})
    return json.loads(raw.decode("utf-8", "replace")) if raw else None


def fetch_once(url, local):
    """The file kept at local, downloaded from url the first time (up to 20 MB). Returns its bytes, or None if unavailable."""
    if not local.exists():
        try:
            data, _, _ = _fetch_bytes(url, timeout=4)
            if not data or looks_like_html(data):
                return None
        except (OSError, http.client.HTTPException, ValueError):
            return None
        try:
            write_bytes_atomic(local, data)
        except OSError:
            pass
        return data
    return read_bytes_safe(local)


_live, _no_picture, _live_friends, _live_friends_cooldown = {}, {}, {}, {}  # handle -> (when, profile); handle -> when pic missing; handle -> (when, [friends]); handle -> retry_at
_live_lock, _live_friends_lock, _cache_lock, _picture_turns = threading.Lock(), threading.Lock(), threading.Lock(), threading.Semaphore(8)  # up to 8 pictures fetched from RemiliaNET at a time


def live_friends(handle, fresh=False):
    """Someone's friend handles, read live from RemiliaNET's public friend list (reused for FRIENDS_LIVE_FOR
    seconds unless fresh=True). None if it couldn't be read."""
    if not handle:
        return None
    with _live_friends_lock:
        if time.time() < _live_friends_cooldown.get(handle, 0):
            return None
        hit = _live_friends.get(handle)
    if not fresh and hit and time.time() - hit[0] < FRIENDS_LIVE_FOR:
        return hit[1]
    handles = []
    for page in range(1, 41):
        if page > 1:
            time.sleep(0.2)
        query = urllib.parse.urlencode({"username": handle, "page": page, "limit": 50})
        try:
            body = _fetch_json(f"{bot.SITE}/api/profile/friends?{query}", timeout=4)
        except (OSError, http.client.HTTPException, ValueError, AttributeError):
            with _live_friends_lock:
                if len(_live_friends_cooldown) > 200:
                    _live_friends_cooldown.clear()
                _live_friends_cooldown[handle] = time.time() + 180
            return None
        if not isinstance(body, dict):
            return None
        page_handles, more = social.friends_page(body)
        handles.extend(page_handles)
        if not more:
            result = sorted(set(handles))
            with _live_friends_lock:
                if len(_live_friends) > 200:
                    _live_friends.clear()
                _live_friends[handle] = (time.time(), result)
            return result
    result = sorted(set(handles))
    with _live_friends_lock:
        if len(_live_friends) > 200:
            _live_friends.clear()
        _live_friends[handle] = (time.time(), result)
    return result


def _live_profile_checked(handle):
    with _live_lock:
        hit = _live.get(handle)
    if hit and time.time() - hit[0] < LIVE_FOR:
        return hit[1], False
    try:
        body = _fetch_json(f"{bot.SITE}/api/profile/~{urllib.parse.quote(handle, safe='')}", timeout=4)
        user = (body or {}).get("user") if isinstance(body, dict) else None
    except urllib.error.HTTPError as e:
        if e.code not in (404, 410):
            return None, True
        user = None
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return None, True
    user = user if isinstance(user, dict) else None
    with _live_lock:
        if len(_live) > 500:
            _live.clear()
        _live[handle] = (time.time(), user)
    return user, False


def live_profile(handle):
    """Someone's public RemiliaNET profile ("user"), read live from the site (no sign-in needed), reused for LIVE_FOR
    seconds. None if it can't be had."""
    return _live_profile_checked(handle)[0]


PIC_PREFIXES = ("/imgproxy/", "/img/pfp/")


def pic_source(url):
    """The full address of a RemiliaNET profile picture (relative "/imgproxy/..." or "/img/pfp/..." paths), or None if it isn't one of the site's."""
    full = bot.SITE + url if isinstance(url, str) and url.startswith(PIC_PREFIXES) else url
    if not isinstance(full, str) or any(ord(c) < 32 or ord(c) > 126 for c in full):
        return None
    parts = urllib.parse.urlsplit(full)
    site_parts = urllib.parse.urlsplit(bot.SITE)
    if parts.scheme != "https":
        return None
    if parts.netloc == "pfp.remilia.net":
        return full
    if parts.netloc == site_parts.netloc and posixpath.normpath(parts.path).startswith(PIC_PREFIXES):
        return full
    return None


def pic_link(url):
    """A RemiliaNET profile picture's address as the dashboard serves it (see remilia_picture), or None."""
    return "/rpic?u=" + urllib.parse.quote(full, safe="") if (full := pic_source(url)) else None


def remilia_picture(full):
    """A profile picture from RemiliaNET, downloaded once and kept by its address (a new picture has a new address)."""
    if not pic_source(full):
        return None
    parent = (bot.SHARED_DIR / "rpic") if hasattr(bot, "SHARED_DIR") and bot.SHARED_DIR.exists() else (bot.DASH_DIR / "rpic")
    target = parent / hashlib.sha1(full.encode()).hexdigest()[:24]
    with _picture_turns:
        data = fetch_once(full, target)
    return data if data and image_type(data) in ("image/webp", "image/png", "image/gif", "image/jpeg") else None


def person_picture(handle):
    """Someone's profile picture: the one the bot saved, else straight from their public profile (and then kept)."""
    local = bot.PEOPLE_PICS / handle
    if local.exists():
        if data := read_bytes_safe(local):
            return data
    with _cache_lock:
        missed_at = _no_picture.get(handle, 0)
    if time.time() - missed_at < NO_PICTURE_FOR:
        return None
    user, transient = _live_profile_checked(handle)
    if transient:
        return None
    _, _, pic_url = bot.parse_user(user, handle) or (None, None, None)
    full = pic_source(pic_url)
    data = remilia_picture(full) if full else None
    if data:
        try:
            write_bytes_atomic(local, data)
        except OSError:
            pass
    elif not full:
        with _cache_lock:
            if len(_no_picture) > 1000:
                _no_picture.clear()
            _no_picture[handle] = time.time()
    return data


def my_profile(fresh=False):
    """(your handle, your public profile live from RemiliaNET or None). fresh: read it again now (just after a change)."""
    handle = bot.read_json(bot.STATE_FILE).get("handle")
    if fresh and handle:
        with _live_lock:
            _live.pop(handle, None)
    return handle, (live_profile(handle) if handle else None)


def texture_name(case):
    """The shelf texture a trophy case uses, as a safe name ("graphite_slate")."""
    return re.sub(r"[^a-z0-9_]", "", str((case or {}).get("texture") or "").lower())[:40]


CHAT_STALE = 60  # seconds: an older read of the chat is shown with when it's from
# What a chat message can carry, as on RemiliaNET: pictures (4 at most) or one video, each at most this many MB.
CHAT_TYPES = dict(bot.GALLERY_TYPES)  # shallow copy so tests can override CHAT_TYPES without mutating GALLERY_TYPES
CHAT_TEXT_MAX = 4000
CHAT_FILES_MAX = 40  # attachments waiting to be sent, at most
CHAT_QUEUE_MAX = 10  # messages waiting to be sent, at most
CHAT_FILE_KEPT = 86400  # an attachment never sent is thrown away after this long


def chat_view():
    """RemiliaNET's global chat as the bot last read it (it reads it every few seconds while the dashboard is open: reading
    it needs your sign-in): the newest messages, oldest first, each with who wrote it, any pictures, what it answers and
    its reactions."""
    saved = bot.read_json(bot.CHAT_FILE)
    my_id = bot.read_json(bot.DASH_DIR / "look.json").get("userId")  # (which reactions are yours)

    def _video(video, resolve_pic):
        clip = SITE_MEDIA.match(video.get("url")) if isinstance(video.get("url"), str) else None
        if not clip:
            return None
        return {"src": f"/rmedia/{clip[1]}", "poster": resolve_pic(video.get("thumbnail_url")),
                "w": video.get("width"), "h": video.get("height"), "animated": video.get("is_animated") is True}

    snap = bot.format_chat_view(saved, my_id=my_id, pic_fn=pic_link, video_fn=_video, stale_after=CHAT_STALE, limit=50)
    return {**snap, "outbox": chat_outbox(), "remicast": remicast_view()}


def chat_outbox():
    """What you wrote here: waiting for the bot to send it, and how sending went for the last ten minutes."""
    out, now = bot.read_json(bot.CHAT_OUT_FILE), time.time()
    waiting = [{"id": q["id"], "kind": q.get("kind") or "message", "text": q.get("text") or "", "files": len(listed(q.get("files"))),
                "message_id": q.get("message_id"), "emoji": q.get("emoji"), "on": q.get("on")}
               for q in listed(out.get("queue")) if isinstance(q, dict) and isinstance(q.get("id"), str)]
    results = {}
    for key, r in bot.as_dict(out.get("results")).items():
        if isinstance(r, dict) and isinstance(r.get("at"), (int, float)) and now - r["at"] < 600:
            stuck = r.get("sending") and now - r["at"] > 90  # the bot stopped mid-send
            results[key] = {"ok": None, "error": "the bot stopped while sending it"} if stuck else {k: r.get(k) for k in ("ok", "sending", "error")}
    return {"waiting": waiting, "results": results}


def react_request(request):
    """A reaction from the page: {"message_id", "emoji"} (one of RemiliaNET's). Added, or taken off if it's already yours,
    as on the site. Returns what to save for the bot to send, or None."""
    message_id, emoji = request.get("message_id"), request.get("emoji")
    if not (type(message_id) is int and message_id > 0 and emoji in bot.REACTIONS):
        return None
    shown = next((m for m in chat_view()["messages"] if m["id"] == message_id), None)
    mine = bool(shown) and any(r["emoji"] == emoji and r["mine"] for r in shown["reactions"])
    return {"id": secrets.token_hex(8), "kind": "react", "message_id": message_id, "emoji": emoji, "on": not mine, "asked_at": time.time()}


def chat_request(request):
    """A chat message from the page, checked: its text, its pictures (4 at most) or video (one), already attached (see
    Handler.chat_attach), and the message it answers. Returns what to save for the bot to send, or None."""
    text, files, reply_to = request.get("text", ""), request.get("attachments", []), request.get("reply_to")
    if not (isinstance(text, str) and len(text) <= CHAT_TEXT_MAX and isinstance(files, list) and (reply_to is None or type(reply_to) is int and reply_to > 0)):
        return None
    names = [f for f in files if isinstance(f, str) and bot.ATTACHMENT_NAME.match(f) and (bot.CHAT_FILES / f).is_file()]
    videos = [n for n in names if n.endswith((".mp4", ".webm", ".mov"))]
    if len(names) != len(files) or len(set(names)) != len(names) or len(names) > 4 or (videos and len(names) > 1) or not (text.strip() or names):
        return None
    return {"id": secrets.token_hex(8), "text": text.strip(), "reply_to": reply_to, "asked_at": time.time(),
            "files": [{"name": n, "label": "the video" if n in videos else "a picture"} for n in names]}


GALLERY_TYPES = bot.GALLERY_TYPES
GALLERY_EXT_MIME = {ext: mime for mime, (ext, _) in GALLERY_TYPES.items()}
GALLERY_FILE_MAX_RELAY = bot.GALLERY_FILE_MAX_RELAY


def _unlink_unreferenced_gallery_file(doc, filename):
    if not (isinstance(filename, str) and bot.GALLERY_FILE_NAME.match(filename)):
        return
    if any(q.get("file") == filename for q in doc.get("queue") or []):
        return
    if any(r.get("file") == filename for r in (doc.get("results") or {}).values()):
        return
    (bot.GALLERY_FILES / filename).unlink(missing_ok=True)


def _sanitize_gallery_tags(raw, media_type="image", image_type=""):
    if isinstance(raw, list):
        return bot.normalize_gallery_tags([str(x)[:120] for x in raw[:100] if isinstance(x, str)], media_type=media_type, image_type=image_type)
    if isinstance(raw, str):
        return bot.normalize_gallery_tags(raw[:4000], media_type=media_type, image_type=image_type)
    return bot.normalize_gallery_tags([], media_type=media_type, image_type=image_type)


def _sanitize_gallery_item(raw, default_skip=True):
    if not isinstance(raw, dict):
        return None
    f = raw.get("file")
    if not (isinstance(f, str) and bot.GALLERY_FILE_NAME.match(f) and (bot.GALLERY_FILES / f).is_file()):
        return None
    media_type = "video" if f.endswith((".mp4", ".webm", ".mov")) else "image"
    image_type = raw.get("image_type") if (media_type == "image" and raw.get("image_type") in bot.VALID_IMAGE_TYPES) else ""
    rating = raw.get("rating") if raw.get("rating") in bot.VALID_RATINGS else "s"
    source = str(raw.get("source") or "").strip()[:500]
    desc = str(raw.get("description") or "").strip()[:2000]
    filename = Path(str(raw.get("filename") or f)).name.strip()[:180] or f
    raw_list_id = raw.get("list_id")
    list_id = raw_list_id if (type(raw_list_id) is int and raw_list_id > 0) else None
    skip_dups = raw.get("skip_duplicates")
    if not isinstance(skip_dups, bool):
        skip_dups = bool(default_skip)
    tags = _sanitize_gallery_tags(raw.get("tags"), media_type=media_type, image_type=image_type)
    return {
        "id": secrets.token_hex(8),
        "file": f,
        "filename": filename,
        "media_type": media_type,
        "image_type": image_type,
        "rating": rating,
        "tags": tags,
        "source": source,
        "description": desc,
        "list_id": list_id,
        "skip_duplicates": skip_dups,
        "upload_id": str(uuid.uuid4()),
        "upload_token": None,
        "dupe_checked": False,
        "state": "queued",
        "attempts": 0,
        "retry_at": 0.0,
        "error": None,
        "added_at": time.time(),
    }


def gallery_view():
    """Returns current RemiliaDB Gallery batch queue, cooldown state, and recent results for the dashboard."""
    doc = bot.load_gallery_queue()
    companion = relay.active()
    queue = [{
        "id": q["id"],
        "filename": q.get("filename") or q["file"],
        "file": q["file"],
        "thumb": f"/gallery-art/{q['file']}" if bot.GALLERY_FILE_NAME.match(q.get("file") or "") else None,
        "media_type": q.get("media_type") or "image",
        "image_type": q.get("image_type") or "",
        "rating": q.get("rating") if q.get("rating") in bot.VALID_RATINGS else "s",
        "tags": list(q.get("tags") or []),
        "source": q.get("source") or "",
        "description": q.get("description") or "",
        "list_id": q.get("list_id"),
        "skip_duplicates": bool(q.get("skip_duplicates", doc["config"]["skip_duplicates"])),
        "state": q.get("state") or "queued",
        "error": q.get("error"),
        "retry_at": q.get("retry_at") or 0.0,
        "has_token": bool(q.get("upload_token")),
        "added_at": q.get("added_at") or 0.0,
    } for q in doc["queue"]]
    results = []
    for r in reversed(list(doc["results"].values())[-200:]):
        fname = r.get("file")
        kept = bool(isinstance(fname, str) and bot.GALLERY_FILE_NAME.match(fname) and (bot.GALLERY_FILES / fname).is_file())
        results.append({
            "id": r.get("id") or "",
            "filename": r.get("filename") or fname or "item",
            "file": fname if kept else None,
            "thumb": f"/gallery-art/{fname}" if kept else None,
            "can_retry": kept and r.get("ok") is not True,
            "media_type": r.get("media_type") or "image",
            "image_type": r.get("image_type") or "",
            "rating": r.get("rating") or "s",
            "tags": list(r.get("tags") or []),
            "source": r.get("source") or "",
            "description": r.get("description") or "",
            "ok": r.get("ok"),
            "duplicate": bool(r.get("duplicate")),
            "post_id": r.get("post_id"),
            "list_id": r.get("list_id"),
            "error": r.get("error"),
            "at": r.get("at") or 0.0,
        })
    return {
        "config": doc["config"],
        "next_post_at": doc["next_post_at"],
        "upload_retry_at": doc["upload_retry_at"],
        "due_in": bot.gallery_due_in(),
        "paused_reason": doc["paused_reason"],
        "companion_active": companion,
        "max_upload_bytes": GALLERY_FILE_MAX_RELAY if companion else 100 * 1024 * 1024,
        "max_image_bytes": 10 * 1024 * 1024,
        "queue": queue,
        "results": results,
    }


def gallery_art(name):
    """Serves a staged image or video thumbnail from GALLERY_FILES safely."""
    if not bot.GALLERY_FILE_NAME.match(name):
        return None
    data = read_bytes_safe(bot.GALLERY_FILES / name)
    if not data or looks_like_html(data):
        return None
    ext = Path(name).suffix.lower()
    kind = image_type(data) or GALLERY_EXT_MIME.get(ext)
    if kind == "image/svg+xml":
        return None
    return (data, kind) if kind else None


def _gallery_owner_id():
    uid = bot.read_json(bot.DASH_DIR / "look.json").get("userId")
    if isinstance(uid, (str, int)) and str(uid).strip():
        return str(uid).strip()
    _, user = my_profile()
    if isinstance(user, dict):
        for k in ("id", "userId", "user_id"):
            v = user.get(k)
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v).strip()
    return None


def gallery_tags_search(prefix):
    """Searches RemiliaDB Gallery tag autocomplete for prefix (cached 60s)."""
    q = re.sub(r"\s+", "_", str(prefix or "").strip().lstrip("#@!%"))[:64]
    if not q or browser.signed_out():
        return []
    key = q.lower()
    with _cache_lock:
        hit = _gallery_tags_cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    query = urllib.parse.urlencode({"prefix": q, "post_id": 0, "exclude": ""})
    st, _, data = browser.Site().api_full("GET", f"/booru/tag_autocomplete?{query}", timeout=10)
    if st != 200:
        return []
    raw_list = data if isinstance(data, list) else (data.get("tags") or data.get("result") or [] if isinstance(data, dict) else [])
    tags = []
    for t in listed(raw_list):
        if isinstance(t, dict):
            name = t.get("name") or t.get("tag") or t.get("tag_name") or t.get("label")
            if isinstance(name, str) and name.strip():
                tags.append({"name": name.strip(), "category": t.get("category") or "general", "count": t.get("count")})
        elif isinstance(t, str) and t.strip():
            tags.append({"name": t.strip(), "category": "general", "count": None})
        if len(tags) >= 20:
            break
    with _cache_lock:
        if len(_gallery_tags_cache) > 300:
            _gallery_tags_cache.clear()
        _gallery_tags_cache[key] = (time.time(), tags)
    return tags


def gallery_lists(fresh=False):
    """Fetches the signed-in user's RemiliaDB Gallery lists (cached 60s unless fresh)."""
    owner_id = _gallery_owner_id()
    if browser.signed_out():
        return {"lists": [], "error": "Sign in to load your Gallery lists"}
    if not owner_id:
        return {"lists": [], "error": None}
    with _cache_lock:
        hit = None if fresh else _gallery_lists_cache.get(owner_id)
    if hit and time.time() - hit[0] < 60:
        return {"lists": hit[1], "error": None}
    query = urllib.parse.urlencode({"owner_id": owner_id})
    st, _, data = browser.Site().api_full("GET", f"/booru/lists/by_owner?{query}", timeout=10)
    if st != 200:
        return {"lists": [], "error": "Could not load Gallery lists"}
    raw_lists = data if isinstance(data, list) else (data.get("lists") or data.get("result") or [] if isinstance(data, dict) else [])
    out = []
    for item in listed(raw_lists):
        if isinstance(item, dict) and type(item.get("id")) is int and isinstance(item.get("title"), str):
            out.append({
                "id": item["id"],
                "title": item["title"],
                "is_private": bool(item.get("is_private")),
                "post_count": item.get("post_count"),
            })
    with _cache_lock:
        if len(_gallery_lists_cache) > 50:
            _gallery_lists_cache.clear()
        _gallery_lists_cache[owner_id] = (time.time(), out)
    return {"lists": out, "error": None}


_mentions = {}  # what was typed -> (when, the base people found): RemiliaNET's user search, reused for a minute


def _social_index(state=None):
    """Normalized lookup tables for poke cooldowns and friend state from state.json."""
    st = state if isinstance(state, dict) else bot.read_json(bot.STATE_FILE)
    friends = {h for f in listed(st.get("friends")) if (h := norm_handle(f))}
    requested = {h for k in bot.as_dict(st.get("friend_requested")) if (h := norm_handle(k))}
    declined = {h for k in bot.as_dict(st.get("friend_declined")) if (h := norm_handle(k))}
    poke_at = {}
    for k, v in bot.as_dict(st.get("next_poke_at")).items():
        if (h := norm_handle(k)) and bot.is_number(v):
            poke_at[h] = max(poke_at.get(h, 0), float(v))
    return {"me": norm_handle(st.get("handle")), "friends": friends, "requested": requested, "declined": declined, "poke_at": poke_at}


def _viewer_hint(user):
    """Optional poke/friend status hints if a search payload includes viewerContext."""
    vc = bot.as_dict(user.get("viewerContext") or user.get("viewer_context")) if isinstance(user, dict) else {}
    return vc if vc else None


def _user_social_status(handle, idx, now=None, viewer=None):
    """Computes {is_self, can_poke, poke_ready_at, friend_state} for one handle."""
    now = time.time() if now is None else now
    hl = norm_handle(handle)
    is_self = bool(idx["me"] and hl == idx["me"])
    ready_at = idx["poke_at"].get(hl, 0)
    can_poke = (not is_self) and ready_at <= now
    if viewer:
        if viewer.get("canPoke") is False:
            can_poke = False
            rem = viewer.get("pokeCooldownSeconds")
            if bot.is_number(rem) and rem > 0:
                ready_at = max(ready_at, now + min(float(rem), social.COOLDOWN))
    if is_self:
        friend_state = "self"
    elif (viewer and viewer.get("areFriends") is True) or hl in idx["friends"]:
        friend_state = "friends"
    elif (viewer and viewer.get("pendingRequestTo") is True) or hl in idx["requested"]:
        friend_state = "pending"
    elif viewer and viewer.get("pendingRequestFrom") is True:
        friend_state = "incoming"
    elif hl in idx["declined"]:
        friend_state = "declined"
    else:
        friend_state = "none"
    return {
        "is_self": is_self,
        "can_poke": can_poke,
        "poke_ready_at": ready_at if (not can_poke and not is_self and ready_at > now) else 0,
        "friend_state": friend_state,
    }


def _attach_social_status(people, state=None):
    """Returns copies of user rows enriched with fresh poke/friend status from state.json."""
    idx = _social_index(state)
    now = time.time()
    out = []
    for p in people:
        if not isinstance(p, dict) or not p.get("handle"):
            continue
        viewer = p.get("_viewer")
        row = {k: v for k, v in p.items() if k != "_viewer"}
        row.update(_user_social_status(row["handle"], idx, now=now, viewer=viewer))
        out.append(row)
    return out


def _local_people_matches(typed, seen, limit=10):
    """Finds matching RemiliaNET users from local friends, chat users, and discovered handles."""
    needle = typed.lower()
    candidates = {}

    def add(handle, name=None, pic=None, is_friend=False):
        h = norm_handle(handle)
        if not h or h in seen or not HANDLE_RE.fullmatch(h):
            return
        disp = name if isinstance(name, str) and name.strip() else h
        if needle not in h and needle not in disp.lower():
            return
        prev = candidates.get(h)
        if prev is None or (not prev[2] and pic) or (is_friend and not prev[3]):
            candidates[h] = (h, disp, pic or (prev[2] if prev else None), is_friend or (prev[3] if prev else False))

    st = bot.read_json(bot.STATE_FILE)
    friends = [f for f in listed(st.get("friends")) if isinstance(f, str)]
    friends_set = {norm_handle(f) for f in friends}
    for f in friends:
        add(f, is_friend=True)

    chat_users = bot.as_dict(bot.as_dict(bot.as_dict(bot.read_json(bot.CHAT_FILE).get("chat")).get("global")).get("users"))
    for u in chat_users.values():
        if info := bot.parse_user(u):
            h, name, pic = info
            add(h, name, pic, is_friend=(h.lower() in friends_set))

    for h in listed(bot.read_json(social.EVERYONE_FILE).get("known")):
        add(h, is_friend=(norm_handle(h) in friends_set))

    ranked = sorted(
        candidates.values(),
        key=lambda row: (
            0 if row[0].startswith(needle) else (1 if row[1].lower().startswith(needle) else 2),
            0 if row[3] else 1,
            row[0],
        ),
    )
    return [{"handle": h, "name": name, "pic": pic_link(pic)} for h, name, pic, _ in ranked[:limit]]


def mention_search(typed):
    """The people a ~mention or ~search could be: RemiliaNET's live search merged with known friends/chat users,
    enriched with fresh poke/friend status from state.json."""
    key = typed.lower()
    with _cache_lock:
        hit = _mentions.get(key)
    if hit and time.time() - hit[0] < 60:
        return _attach_social_status(hit[1])
    query = urllib.parse.urlencode({"q": typed, "limit": 6})
    live_ok, found = False, []
    try:
        raw = _fetch_json(f"{bot.SITE}/api/profile/search?{query}", timeout=8)
        if isinstance(raw, dict):
            found = raw.get("result") or raw.get("users") or raw.get("profiles") or raw.get("data") or []
            live_ok = True
        elif isinstance(raw, list):
            found = raw
            live_ok = True
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        found = []
    people, seen = [], set()
    for u in listed(found):
        if info := bot.parse_user(u):
            h, name, pic = info
            hl = h.lower()
            if hl in seen:
                continue
            seen.add(hl)
            row = {"handle": h, "name": name, "pic": pic_link(pic)}
            if vc := _viewer_hint(u):
                row["_viewer"] = vc
            people.append(row)
            if len(people) >= 10:
                break
    if len(people) < 10:
        people.extend(_local_people_matches(typed, seen, limit=10 - len(people)))
    if live_ok:
        with _cache_lock:
            if len(_mentions) > 300:
                _mentions.clear()
            _mentions[key] = (time.time(), people)
    return _attach_social_status(people)


_users = {}  # (when, the people found): everyone this dashboard's server knows about, reused for a minute


def users_view():
    """The people this dashboard can find: everyone with a RemiDex folder here, read from their saved state
    (handle, name and their picture), enriched with fresh poke/friend status from state.json."""
    state = bot.read_json(bot.STATE_FILE)
    mine = norm_handle(state.get("handle"))
    now = time.time()
    with _cache_lock:
        hit = _users.get("all")
    if hit and now - hit[0] < 60:
        return _attach_social_status(hit[1], state)
    people = []
    for home in homes():
        saved = bot.read_json(home / bot.STATE_FILE.name)
        handle = saved.get("handle") if isinstance(saved, dict) else None
        clean = norm_handle(handle)
        if not clean or clean == mine:
            continue
        people.append({"handle": clean, "name": clean, "pic": f"/viewer/{clean}"})
    people.sort(key=lambda p: p["handle"])
    with _cache_lock:
        if len(_users) > 50:
            _users.clear()
        _users["all"] = (now, people)
    return _attach_social_status(people, state)


def diagnostics_view():
    """Secret-free runtime diagnostics for troubleshooting Companion, sign-in, and round errors."""
    state = bot.read_json(bot.STATE_FILE)
    handle = _relay_handle()
    comp = relay.status(handle) if (relay.active() and handle) else None
    now = time.time()
    comp_out = None
    if isinstance(comp, dict):
        seen_at = comp.get("seen_at")
        comp_out = {
            "connected": bool(comp.get("connected")),
            "tab_open": bool(comp.get("tab_open")),
            "cf_blocked": bool(comp.get("cf_blocked")),
            "remilia_handle": comp.get("remilia_handle"),
            "seen_age_s": round(max(0.0, now - seen_at), 1) if bot.is_number(seen_at) else None,
            "ext_version": comp.get("ext_version"),
            "ext_build": comp.get("ext_build"),
            "latest_ext_version": comp.get("latest_ext_version"),
            "latest_ext_build": comp.get("latest_ext_build"),
            "ext_outdated": bool(comp.get("ext_outdated")),
        }
    lines = log_lines()
    entries = log_entries(lines, set())
    problems = [{"at": e["at"], "text": e["text"], "quiet": bool(e.get("quiet"))} for e in entries if e["kind"] == "problem"][-25:]
    recent = [{"at": when, "text": text, "kind": kind_of(text)} for when, text in lines[-25:]]
    rest_until = state.get("rest_until")
    return {
        "at": now,
        "handle": state.get("handle"),
        "relay_active": relay.active(),
        "companion": comp_out,
        "health": {
            "needs_login": bool(state.get("needs_login")),
            "rounds_failed": state.get("rounds_failed", 0),
            "rest_until": rest_until if bot.is_number(rest_until) else 0,
            "rest_in_s": round(max(0.0, rest_until - now), 1) if bot.is_number(rest_until) and rest_until > now else 0,
            "bot_status": bot.read_json(bot.STATUS_FILE),
        },
        "recent_problems": problems,
        "last_log_lines": recent,
    }


_feed_started = False
_feed_start_lock = threading.Lock()


def ensure_feed_watcher():
    """Ensure background activity feed and RemiCast stream watchers are running when standalone."""
    global _feed_started
    if os.environ.get("REMIDEX_NO_FEED_WATCH") == "1":
        return
    with _feed_start_lock:
        if not _feed_started:
            _feed_started = True
            threading.Thread(target=social.watch_feed, daemon=True).start()
            threading.Thread(target=social.watch_streaming, daemon=True).start()


def remicast_view():
    """RemiCast livestream status cached from /api/streaming/status/stream."""
    doc = bot.read_json(bot.REMICAST_FILE)
    at = doc.get("at")
    if not doc or not isinstance(at, (int, float)) or isinstance(at, bool) or time.time() - at > 86400:
        return None
    if not doc.get("active"):
        return {"active": False, "channel": "", "url": "", "at": at}
    raw_url = doc.get("url")
    url = raw_url if isinstance(raw_url, str) and raw_url.startswith("https://") else ""
    return {"active": True, "channel": str(doc.get("channel") or "").strip(), "url": url, "at": at}


def gift_view():
    """Holiday gift prompt status reported by Companion DOM observer or BeetleBoy snapshot."""
    doc = bot.read_json(bot.GIFTS_FILE)
    gift = bot.as_dict(doc.get("gift"))
    at = doc.get("at")
    if not gift.get("present") or not isinstance(at, (int, float)) or isinstance(at, bool) or time.time() - at > 86400:
        return None
    url = gift.get("url") if isinstance(gift.get("url"), str) and gift["url"].startswith("https://www.remilia.net/") else "https://www.remilia.net/home"
    return {"present": True, "ready": bool(gift.get("ready")), "label": str(gift.get("label") or "Holiday Gift"),
            "description": str(gift.get("description") or ""), "url": url, "at": at}


def remilia_activity():
    """RemiliaNET's activity feed, as the feed watcher last saved it (while the dashboard is open): the newest events,
    oldest first, with everyone in them and their pictures."""
    ensure_feed_watcher()
    shown = []
    for e in listed(bot.read_json(bot.REMILIA_FEED_FILE).get("events")):
        e = bot.as_dict(e)
        raw_people = [e.get("from"), e.get("to"), *listed(e.get("users")), e.get("user")]
        people = [{"handle": h, "name": name, "pic": pic_link(pic)}
                  for p in raw_people if (info := bot.parse_user(p)) for h, name, pic in (info,)]
        if people and isinstance(e.get("type"), str):
            at = e.get("seen_at")
            if not isinstance(at, (int, float)):
                at = parse_timestamp(e.get("timestamp"))
            shown.append({"at": at, "type": e["type"], "people": people})
    return {"events": shown, "remicast": remicast_view()}


def trophy_case(fresh=False):
    """Your trophy case as RemiliaNET shows it, live from your public profile: which trophy is in each of the 15 places
    (3 shelves of 5), the shelf's look, and how many you have. None if the site can't be reached. The pictures are served
    by trophy_picture and shelf_texture."""
    handle, user = my_profile(fresh)
    if not handle:
        h = Path(bot.APP_DIR).name
        if h and h != "site" and re.match(r"^[a-z0-9_]{1,40}$", h.lower()):
            handle = h.lower()
            user = live_profile(handle)
    case = user.get("trophyCase") if user else None
    if not (user and isinstance(user.get("trophyShelves"), list) and isinstance(case, dict)):
        return None
    owned = {t["id"]: t for t in user.get("allTrophies") or [] if isinstance(t, dict) and isinstance(t.get("id"), int)}
    places = [i if isinstance(i, int) else 0 for i in user["trophyShelves"]]
    places = (places + [0] * 15)[:15]
    view = lambda i: ({"id": i, "key": owned[i].get("beetle"), "name": owned[i].get("beetle_name") or "Trophy",  # noqa: E731
                       "img": f"/trophy/{i}" if str(owned[i].get("icon")).startswith(TROPHY_PATH) else None} if i in owned else None)
    texture = texture_name(case)
    offset = lambda v: round(v * 60, 2) if isinstance(v, (int, float)) else 0  # noqa: E731  (the site's own scaling, in percent)
    return {"owner": (bot.parse_user(user, handle) or (handle, handle, None))[1], "total": len(owned), "shelves": [[view(i) for i in places[n * 5:n * 5 + 5]] for n in range(3)], "owned": [view(i) for i in owned],
            "case": {"name": case.get("displayName") or "Trophy", "category": re.sub(r"[^a-z]", "", str(case.get("category") or "")), "texture": texture,
                     "x": offset(case.get("offsetX")), "y": offset(case.get("offsetY")), "image": f"/trophy-shelf/{texture}" if texture else None}}


def trophy_picture(trophy_id):
    """The picture of one of your trophies, as the site shows it on the shelf: downloaded once, from the site's public
    trophy pictures only. None if it isn't one of yours."""
    handle, user = my_profile()
    if not user:
        h = handle or Path(bot.APP_DIR).name
        if h and h != "site" and re.match(r"^[a-z0-9_]{1,40}$", h.lower()):
            user = live_profile(h.lower())
    icon = next((t.get("icon") for t in (user or {}).get("allTrophies") or [] if isinstance(t, dict) and t.get("id") == trophy_id), None)
    if not (isinstance(icon, str) and icon.startswith(TROPHY_PATH) and ".." not in icon):
        return None
    local = (bot.SHARED_DIR / "trophies" / f"{trophy_id}-{hashlib.sha1(icon.encode()).hexdigest()[:10]}") if hasattr(bot, "SHARED_DIR") and bot.SHARED_DIR.exists() else (bot.DASH_DIR / "trophies" / f"{trophy_id}-{hashlib.sha1(icon.encode()).hexdigest()[:10]}")
    with _picture_turns:
        return fetch_once(bot.SITE + icon, local)


def shelf_texture(name):
    """The picture the site draws your shelf from (it's the one for the case you have now: name says which)."""
    handle, user = my_profile()
    h = handle or Path(bot.APP_DIR).name
    if not user and h and h != "site" and re.match(r"^[a-z0-9_]{1,40}$", h.lower()):
        user = live_profile(h.lower())
    if not h or texture_name((user or {}).get("trophyCase")) != name:
        return None
    local = (bot.SHARED_DIR / "trophies" / f"shelf-{name}") if hasattr(bot, "SHARED_DIR") and bot.SHARED_DIR.exists() else (bot.DASH_DIR / "trophies" / f"shelf-{name}")
    with _picture_turns:
        return fetch_once(f"{bot.SITE}{TROPHY_PATH}{urllib.parse.quote(h, safe='')}/shelf", local)


def me_live(fresh=False):
    """Your profile card, live from RemiliaNET: name, bio, picture and top 5 friends (with their pictures), and your
    friends' handles to pick top friends from. Falls back to what the bot saved a few minutes ago if the site can't
    be reached. fresh: don't reuse a profile read in the last LIVE_FOR seconds (just after a change)."""
    friends = sorted(bot.read_json(bot.STATE_FILE).get("friends") or [])
    handle, user = my_profile(fresh)
    if user:
        if fresh or (not friends and (user.get("friendCount") or 0) > 0):
            fetched = live_friends(handle, fresh=fresh)
        else:
            with _live_friends_lock:
                hit = _live_friends.get(handle)
            fetched = hit[1] if hit and time.time() - hit[0] < FRIENDS_LIVE_FOR else None
        if fetched is not None:
            friends = fetched
        top = []
        for f in user.get("friendsDisplayed") or []:
            if info := bot.parse_user(f):
                h, name, pic_url = info
                top.append({"handle": h, "name": name, "pfp": pic_link(pic_url) or f"/viewer/{h}"})
        top = top[:5]
        _, name, pic_url = bot.parse_user(user, handle)
        pfp = pic_link(pic_url) or "/pfp"
        return {"live": True, "handle": handle, "name": name, "bio": user.get("bio") or "", "pfp": pfp, "friends": friends,
                "top": top}
    saved = bot.read_json(bot.MY_PROFILE_FILE)
    pfp = "/pfp" if (bot.DASH_DIR / "pfp").exists() else ""  # none yet, for someone new, until the bot saves it
    return {"live": False, "handle": handle, "name": saved.get("name") or handle, "bio": saved.get("bio") or "", "pfp": pfp, "fetched_at": saved.get("fetched_at"), "friends": friends,
            "top": [{**f, "pfp": f"/viewer/{f['handle']}"} for f in (saved.get("top_friends") if isinstance(saved.get("top_friends"), list) else [])
                    if isinstance(f, dict) and isinstance(f.get("handle"), str)]}


PROFILE_LIMITS = {"displayName": 24, "bio": 244, "friendsDisplayed": 5, "achievementsDisplayed": 7}  # RemiliaNET's own, from its edit forms


def profile_request(request):
    """A profile change from the page, checked against RemiliaNET's limits: any of display name, bio, top 5 friends
    (among your friends), achievements shown (among yours, up to 7, in order) and the trophy shelf (15 places, with
    trophies of yours). Returns what to save for the bot to make on RemiliaNET, or None."""
    state = bot.read_json(bot.STATE_FILE)
    friends = set(state.get("friends") or [])
    handle = state.get("handle")
    if handle:
        with _live_friends_lock:
            hit = _live_friends.get(handle)
        if hit and time.time() - hit[0] < FRIENDS_LIVE_FOR:
            friends |= set(hit[1])
    wanted_friends = request.get("friendsDisplayed")
    if handle and isinstance(wanted_friends, list) and any(h not in friends for h in wanted_friends if isinstance(h, str)):
        if fetched := live_friends(handle, fresh=True):
            friends |= set(fetched)
    mine = {a.get("id") for a in bot.read_json(bot.MY_ACHIEVEMENTS_FILE).get("all") or [] if isinstance(a, dict)}
    own_trophies = lambda: {t.get("id") for t in (my_profile()[1] or {}).get("allTrophies") or [] if isinstance(t, dict)}  # noqa: E731
    checks = {"displayName": lambda v: isinstance(v, str) and 0 < len(v.strip()) <= PROFILE_LIMITS["displayName"],
              "bio": lambda v: isinstance(v, str) and len(v) <= PROFILE_LIMITS["bio"],
              "friendsDisplayed": lambda v: (isinstance(v, list) and len(v) <= PROFILE_LIMITS["friendsDisplayed"]
                                             and all(isinstance(h, str) and h in friends for h in v) and len(set(v)) == len(v)),
              "achievementsDisplayed": lambda v: (isinstance(v, list) and len(v) <= PROFILE_LIMITS["achievementsDisplayed"]
                                                  and all(type(i) is int and i in mine for i in v) and len(set(v)) == len(v))}
    checks["shelves"] = lambda v: (isinstance(v, list) and len(v) == 15 and all(type(i) is int for i in v) and len({i for i in v if i}) == sum(1 for i in v if i)  # 15 places, none twice,
                                   and {i for i in v if i} <= own_trophies())  # and only trophies you have
    edit = {k: request[k] for k in checks if k in request}
    if not edit or not all(checks[k](v) for k, v in edit.items()):
        return None
    if "displayName" in edit:
        edit["displayName"] = edit["displayName"].strip()
    return {**edit, "asked_at": time.time()}


def public_asset(name):
    """One of the site's public files (see PUBLIC), fetched once. None if unavailable."""
    return fetch_once(bot.SITE + PUBLIC[name][0], bot.DASH_DIR / "public" / name)


_logo = {}


def logo_fill(shape, sheet):
    """The colour one of the logo's shapes is filled with: its own, or its class's in the logo's style sheet. None if
    neither says."""
    if own := re.search(r'\bfill="(#[0-9a-fA-F]{3,8})"', shape):
        return own[1]
    names = {f".{c}" for c in (re.search(r'\bclass="([^"]*)"', shape) or ["", ""])[1].split()}
    return next((fill[1] for selectors, rules in re.findall(r"([^{}]+)\{([^}]*)\}", sheet)
                 if names & {s.strip() for s in selectors.split(",")} and (fill := re.search(r"(?<![-\w])fill:\s*(#[0-9a-fA-F]{3,8})", rules))), None)


def logo_flower():
    """RemiliaNET's flower, as it is in the site's own logo, 42 wide and 40 high: the shapes that start at its left, where
    the flower is (it's about as wide as the logo is high; the letters run on to the right), in the logo's own colours
    (its style sheet, if it has one). Whatever size the site draws its logo at. Empty if the logo can't be had. Notes the
    colours of the logo's first and last letters too, for ours (see remidex_logo)."""
    with _cache_lock:
        cached = _logo.get("flower")
        tried = _logo.get("tried_at", 0)
    if cached or (cached == "" and time.time() - tried < 60):
        return cached or ""
    original = (public_asset("logo.svg") or b"").decode("utf-8", "replace")
    box = re.search(r'viewBox="[-\d.]+[ ,]+[-\d.]+[ ,]+[\d.]+[ ,]+([\d.]+)"', original)
    height = float(box[1]) if box else 40.0
    paths = re.findall(r"<path[^>]*/>", original)
    shapes = [p for p in paths if (start := re.search(r'\bd="\s*[Mm]\s*(-?\d*\.?\d+)', p)) and float(start[1]) <= height * 1.05]
    letters = [p for p in paths if p not in shapes]
    style = re.search(r"<style[^>]*>(.*?)</style>", original, re.S)
    blue = (letters and logo_fill(letters[0], style[1] if style else "")) or "#1C2788"
    silver = (letters and logo_fill(letters[-1], style[1] if style else "")) or "#BEBEBE"
    flower = f'<svg width="42" height="40" viewBox="0 0 {height * 1.05:g} {height:g}">{style[0] if style else ""}{"".join(shapes)}</svg>' if shapes else ""
    with _cache_lock:
        _logo.update(blue=blue, silver=silver, flower=flower, tried_at=time.time())
    return flower


def remidex_logo():
    """Our logo: the flower with "REMIDEX" beside it in the logo's blue (REMI) and silver (DEX), in place of
    "REMILIANET". None if the site's logo can't be had."""
    word = 'font-family="\'Times New Roman\', Times, serif" font-size="41" lengthAdjust="spacingAndGlyphs"'
    flower = logo_flower()
    if not flower:
        return None
    with _cache_lock:
        blue, silver = _logo.get("blue", "#1C2788"), _logo.get("silver", "#BEBEBE")
    return (f'<svg width="150" height="40" viewBox="0 0 150 40" fill="none" xmlns="http://www.w3.org/2000/svg">{flower}'
            f'<text x="44" y="34" {word} textLength="58" fill="{blue}">REMI</text>'
            f'<text x="104" y="34" {word} textLength="44" fill="{silver}">DEX</text></svg>').encode()


def remidex_icon():
    """The browser tab's icon: the flower on its own."""
    flower = logo_flower()
    return f'<svg width="42" height="42" viewBox="-0.5 -1 42 42" fill="none" xmlns="http://www.w3.org/2000/svg">{flower}</svg>'.encode() if flower else None


def fan_file(path, folder, base=FAN_ART):
    """A file from the fan project (or a full URL, with base ''), fetched once into fan-art/<folder>. Returns its bytes or None."""
    target_name = path.rsplit("/", 1)[1]
    shared = (bot.SHARED_DIR / "fan-art" / folder / target_name) if hasattr(bot, "SHARED_DIR") and bot.SHARED_DIR.exists() else None
    if shared and shared.exists():
        if data := read_bytes_safe(shared):
            return data
    shared_flat = (bot.SHARED_DIR / "fan-art" / target_name) if hasattr(bot, "SHARED_DIR") and bot.SHARED_DIR.exists() else None
    if shared_flat and shared_flat.exists():
        if data := read_bytes_safe(shared_flat):
            return data
    local = shared if shared else (bot.DASH_DIR / "fan-art" / folder / target_name)
    return fetch_once(base + path, local)


def image_type(data):
    if not data or looks_like_html(data):
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:3] == b"GIF":
        return "image/gif"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b"<svg" in data[:256].lower():
        return "image/svg+xml"
    return None


def card_art(key, part):
    """An item's card: its character art ("char") or the scene behind it ("bg"). The game's own, if the bot has saved
    it, else the fan project's. Returns (bytes, content type) or None."""
    own = bot.DASH_DIR / "cards" / f"{key}.{part}"
    data = read_bytes_safe(own) if own.exists() else None
    known = CATALOG.get(key) or {}
    if not data and (path := known.get("card" if part == "char" else "card_bg")):
        data = fan_file(path, "card" if part == "char" else "card-bg")
    if not data and part == "bg" and str(known.get("bg", "")).startswith(WIKI):  # else the scene from the Remilia wiki
        data = fan_file(known["bg"], "card-bg", base="")
    return (data, image_type(data) or "image/jpeg") if data and not looks_like_html(data) else None


def item_art(key):
    """An item's picture: the game's own icon if the bot has saved it, else the fan project's (fetched once).
    Returns (bytes, content type) or None."""
    own = bot.DASH_DIR / "icons" / f"{key}.png"
    if own.exists() and (data := read_bytes_safe(own)):
        return data, "image/png"
    shared = (bot.SHARED_DIR / "icons" / f"{key}.png") if hasattr(bot, "SHARED_DIR") and bot.SHARED_DIR.exists() else None
    if shared and shared.exists() and (data := read_bytes_safe(shared)):
        return data, "image/png"
    path = (CATALOG.get(key) or {}).get("art") or EXTRA_ART.get(key)
    data = fan_file(path, "") if path else None
    return (data, image_type(data) or "image/jpeg") if data and not looks_like_html(data) else None


def all_items(bag, cards):
    """Every item in the game, owned or not: what the catalog lists plus anything the game has shown you."""
    keys = set(CATALOG) | set(cards) | set(bag.items)
    items = []
    for key in keys:
        known, card = CATALOG.get(key) or {}, cards.get(key) or {}
        items.append({"key": key, "name": card.get("beetle_name") or known.get("name") or key.replace("_", " ").title(),
                      "category": card.get("category") or known.get("category") or 3, "tier": card.get("rarity") or known.get("tier") or 1,
                      "count": bag.count(key), "discovered": key in cards,
                      "desc": card.get("species") or known.get("desc"), "latin": card.get("species_latin") or known.get("latin"),
                      "season": known.get("season"), "girl": card.get("girl_name"),
                      "card": bool(known.get("card") or (bot.DASH_DIR / "cards" / f"{key}.char").exists()),
                      "card_own": (bot.DASH_DIR / "cards" / f"{key}.char").exists(),
                      "art": (bot.DASH_DIR / "icons" / f"{key}.png").exists() or bool(known.get("art") or EXTRA_ART.get(key))})
    return sorted(items, key=lambda i: (i["tier"], CATEGORY_ORDER.get(i["category"], 9), i["name"]))


def running_jobs():
    """Whether the bot's running: the website's scheduler, which runs everyone's rounds, has said it's there lately."""
    return {"bot": time.time() - (bot.read_json(SCHEDULER_FILE).get("at") or 0) < 60}


QUIET = ("Browser:", "Network:")  # hiccups the bot gets over on its own (see bot.hiccup): in the Console, but calm


def log_lines():
    """The newest log lines as (time, text), oldest first. The bot's own profile views are left out: the page doesn't show
    them (the Views tab is who viewed you), and they'd crowd out what it does show."""
    try:
        with LOG_FILE.open("rb") as f:
            f.seek(max(0, LOG_FILE.stat().st_size - LOG_TAIL_BYTES))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = []
    for raw in text.splitlines():
        if (match := store.LINE.match(raw)) and not match[2].startswith("Profile views from the activity feed"):
            lines.append((match[1], match[2]))
    return lines


_ingested = {"size": None, "mtime": None}
_ingest_lock = threading.Lock()


def keep_history():
    """Reads anything new in the log into the history database (the bot does this too; whoever gets there first), when
    the log has changed since last time: the status asks several times, and each read takes the database's write lock."""
    with _ingest_lock:
        try:
            st = LOG_FILE.stat()
            if (st.st_size, st.st_mtime_ns) != (_ingested["size"], _ingested["mtime"]):
                store.ingest_log(LOG_FILE)
                st2 = LOG_FILE.stat()
                if (st2.st_size, st2.st_mtime_ns) == (st.st_size, st.st_mtime_ns):
                    _ingested.update(size=st.st_size, mtime=st.st_mtime_ns)
        except (sqlite3.Error, OSError):
            pass


def all_time():
    """Every poke, friend request, hunt and craft the bot has logged since it started: the game doesn't report totals.
    Kept in the history database (see store.py), which reads the log once, in order."""
    keep_history()
    try:
        return store.totals()
    except sqlite3.Error:
        return dict.fromkeys(store.COUNTERS, 0)


def kind_of(text):
    """Which part of the bot a log line is about, for the dashboard's filters."""
    # What happens inside a craft (an unlucky smash, a shattered hammer, NOTHING HAPPENED) is crafting; "problem" (the Console tab)
    # is the app's own trouble: errors, a paused bot, refused requests.
    if text.startswith("BeetleCraft") and re.search(r"NOTHING HAPPENED|shattered|smash failed", text):
        return "craft"
    if re.search(r"Error|Paused|couldn't|refused|failed with HTTP|failed \((?!sacrificing)", text) or text.startswith(("feed:", *QUIET)):
        return "problem"
    if text.startswith(("BeetleCraft", "Shelf:")):
        return "craft"
    if text.startswith("Cheeseman"):
        return "cheeseman"  # his own tab: what he hands out, and what he says about it
    if text.startswith(("Hunt:", "Free beetle", "Daily cheese", "BeetleBoy", "Level up")):
        return "beetle"
    if text.startswith("~") and ": poked" not in text and friend_of(text):
        return "friend"  # a friend request with pokes on manual
    return "poke"


def log_entries(lines, pics):
    """The activity feed's entries, oldest first: each log line as {at, ts, text, kind}, with who it's about for pokes and
    friend requests, and "say": what RemiliaNET's own screens say about it (the catch and hunt screen, the Cheeseman, the
    craft screen). A craft the bot made has its exact words in the lines that follow it in the log (says.SCREEN); those
    become part of its entry, not entries of their own. Older ones are worked out from the line itself (see says.from_log)."""
    entries, exact = [], set()
    for when, text in lines:
        if text.startswith(says.SCREEN):
            mine = next((e for e in reversed(entries[-6:]) if e["text"].startswith(("BeetleCraft: Assemble", "BeetleCraft: Smash")) and abs(e["ts"] - store.log_time(when)) <= 10), None)
            if mine is not None:
                if id(mine) not in exact:
                    exact.add(id(mine))
                    mine["say"] = []
                mine["say"].append(text[len(says.SCREEN):])
            continue
        entry = {"at": when, "ts": store.log_time(when), "text": text, "kind": kind_of(text), **({"quiet": True} if text.startswith(QUIET) else {})}
        if (who := POKED.match(text)):
            entry.update(who=who[1], pic=who[1] in pics, friend=friend_of(text))
        if (say := says.from_log(text)):
            entry["say"] = say
        entries.append(entry)
    return entries


def today_counts():
    """Today's numbers from the history database (see store.ingest_log and store.record_views)."""
    try:
        return store.day_counts(["crafts", "junk_cubes", "hunts", "viewed_you"])
    except sqlite3.Error:
        return {}


def older_cheeseman(window, pics):
    """The Cheeseman's lines from before the feed's window of the log, kept in the history database, for his tab."""
    keep_history()
    return log_entries(store.cheeseman(before=window[0][0] if window else None), pics)


def friend_of(text):
    """"sent", "accepted" (theirs), "accepted_yours" or "declined" for a line about a friend request (see FRIEND_EVENTS), else None."""
    return next((what for words, what in FRIEND_EVENTS if words in text), None) if text.startswith("~") else None


WATCHED = 300  # XP: a level the bot saw begin within this is known closely
RECENT_LEVELS = 8  # how many of the latest levels' sizes the trend goes by


def watched_starts(seen):
    """Where each level began, for the levels the bot saw begin closely: {level: (XP, how far off it could be)}. A level
    starts above the last XP seen at the level before, and at or below the first seen at it."""
    return {k: ((seen[k - 1][1] + low) / 2, (low - seen[k - 1][1]) / 2) for k, (low, _) in seen.items()
            if k - 1 in seen and 0 <= low - seen[k - 1][1] <= WATCHED}


def level_sizes(starts):
    """How much XP a level takes, as the game doesn't say: a straight line through the sizes of the levels between those the
    bot saw begin (they grow steadily, more at higher levels: so the most recent ones). (per level, at level 0, how far
    off one level's size is typically), or None with fewer than two such levels."""
    known = sorted(starts)
    points = [(m, (starts[j][0] - starts[i][0]) / (j - i)) for i, j in zip(known, known[1:]) for m in range(i, j)][-RECENT_LEVELS:]
    if len({m for m, _ in points}) < 2:
        return None
    n, mx, my = len(points), sum(m for m, _ in points) / len(points), sum(v for _, v in points) / len(points)
    slope = sum((m - mx) * (v - my) for m, v in points) / sum((m - mx) ** 2 for m, _ in points)
    off = (sum((v - (my + slope * (m - mx))) ** 2 for m, v in points) / n) ** .5
    return slope, my - slope * mx, off


def level_progress(level, xp):
    """For the EXP bar. The game reports only your level and total XP. When the bot watched this level begin ("watched"),
    the bar starts there. When it came in one big jump (a daily claim gives a couple of thousand XP), where it began is
    worked out from the last level it watched begin and the sizes of the levels since (see level_sizes), kept within what
    it does know. "slack": how far off that could be. How big the level is is always an estimate. "known" is False only
    when there's nothing to go on."""
    seen = {int(k): v for k, v in bot.read_json(bot.LEVELS_FILE).get("seen", {}).items()
            if k.isdigit() and isinstance(v, list) and len(v) == 2 and all(isinstance(n, (int, float)) for n in v)}
    starts, after = watched_starts(seen), seen[level - 1][1] if level - 1 in seen else None  # it began above after...
    upto = min(seen[level][0], xp) if level in seen else xp  # ...and at or below this
    fit, below = level_sizes(starts), max((k for k in starts if k < level), default=None)
    size_of = (lambda m: max(1, fit[0] * m + fit[1])) if fit else None
    if level in starts:
        start, slack = starts[level]
    elif fit and below is not None:  # the last level it watched begin, and the levels since
        start = starts[below][0] + sum(size_of(m) for m in range(below, level))
        slack = fit[2] * (level - below)
        if after is not None:
            start, slack = min(max(start, after + 1), upto), min(slack, (upto - after) / 2)
    elif after is not None:
        start, slack = (after + upto) / 2, (upto - after) / 2
    else:
        return {"level": level, "xp": xp, "known": False}
    sizes = [starts[k + 1][0] - starts[k][0] for k in sorted(starts) if k + 1 in starts]  # whole levels it watched
    size = round(size_of(level)) if fit else round(sizes[-1]) if sizes else level_size_guess(level)
    if xp - start >= size:  # (you're still on this level, so it's longer than that, or began later: some of each)
        over = xp - start - size + 1
        start, size = start + over / 2, size + round(over / 2) + 1
    return {"level": level, "xp": xp, "into": round(min(max(xp - start, 0), size)), "size": size, "slack": round(slack),
            "known": True, "watched": level in starts}


def one_of_a_kind_owned(item, bag, slot3):
    """Things you can only have one of, already yours: a hammer of that tier, a trophy, the key once slot 3 is open."""
    key = item["key"]
    return (item["category"] == 4 and (bag.count(key) > 0 or key in bag.hammers())
            or item["category"] == 9 and (item["discovered"] or item["count"] > 0)
            or key == bot.KEY and (slot3 or item["count"] > 0))


def recommended(bag, slot3, items, fetched_at, settings=None):
    """One thing worth making in each category, with the craft that starts it or what it's waiting on. Hammers and
    trophies: the next one up. Others: the rarest you haven't found that's a handful of crafts away from what you have,
    else the nearest. Worked out once per game snapshot. settings: Auto Tin Hammer and Crafting Beetles, as Auto make uses them."""
    if _recommended["for"] == fetched_at:
        return _recommended["rows"]
    book, catalog = bot.recipe_book()
    by_key, rows, memo = {i["key"]: i for i in items}, [], {}
    for zh, group, wanted, order in RECOMMEND if book else []:
        best = None
        candidates = [by_key[k] for k in order if k in by_key] if order else [i for i in items if wanted(i)]
        for n, item in enumerate(candidates):
            if one_of_a_kind_owned(item, bag, slot3) or not bot.recipes_for(item["key"], book, catalog)[0]:
                continue
            crafts = bot.craft_cost(item["key"], bag, book, catalog, slot3, item["count"] + 1, memo=memo, basic=HUNTED)
            found, near = item["discovered"] or item["count"] > 0, crafts is not None and crafts <= REACH
            rank = (n,) if order else (found, crafts is None, not near, item["count"] > 0,  # within reach: the rarest first; further off: the nearest
                                       -item["tier"] if near else crafts or 0, (crafts or 0) if near else -item["tier"], item["name"])
            if best is None or rank < best[0]:
                best = (rank, item, crafts)
        if best:
            _, item, crafts = best
            if settings is None:
                sacrifice, forge = bot.SACRIFICE, True
            else:
                sacrifice, forge = bot.sacrifice_kept(settings), bool(settings.get("tin_hammer"))
            plan = bot.Planner(bag, book, catalog, slot3, protect=[item["key"]], hunted=HUNTED, sacrifice=sacrifice, forge=forge)
            plan.obtain(item["key"], new=True)
            stuck = {spec for s in plan.steps for spec, f in zip(s["items"], s["from"]) if f == "wait"}  # what hunts and claims must bring first
            first = None if stuck else next(plan.ready(), None)
            rows.append({"zh": zh, "group": group, "key": item["key"], "name": item["name"], "tier": item["tier"], "count": item["count"],
                         "new": not (item["discovered"] or item["count"] > 0), "crafts": crafts,
                         "next": bot.describe_craft(bag, first[1], first[2], None)[0] if first else None,
                         "needs": sorted(re.sub(r"^(Any|An?) ", "", bot.label_of(k, bag, book)) for k in stuck)})
    _recommended.update({"for": fetched_at, "rows": rows})
    return rows


PLAN_STEPS = 400  # planned steps sent to the page at most


def step_view(s):
    """A planned step (see bot.Planner) as the page shows it."""
    return {"recipe": s["recipe"], "label": s["label"], "mode": "smash" if s["mode"] == bot.SMASH else "assemble", "in": s["items"], "from": s["from"], "out": s["out"],
            "tries": round(s["tries"], 1) if s["tries"] > 1.05 else None, "low": s["low"]}


def held_plans(steps, bag, slot3, book, catalog):
    """For the plan's recipe tree to show the whole recipe, not just what's left: how each thing the plan takes from what
    you hold is made, the planner's own way from nothing ({key: steps}). Those parts are done. What hunts and claims
    bring (loose junk, Green Beetles) has none."""
    empty, out = bot.Bag({**bag.game, "inventory": {}}, bag.cards), {}
    for key in sorted({k for s in steps if not s.get("unlock") for k, f in zip(s["items"], s["from"]) if f is None}):
        made = bot.Planner(empty, book, catalog, slot3)
        made.obtain(key)
        if made.steps:
            out[key] = [step_view(s) for s in made.steps]
    return out


def craft_console(bag, slot3, settings, state, step, titles):
    """The craft console and plan: the Auto make or quest being worked on, the crafts done toward it, the one the bot
    does next, and the whole plan (each step with where its items come from: what you hold, an earlier step or hunts),
    with how each thing you hold for it is made. Worked out once per game snapshot and pick."""
    book, catalog = bot.recipe_book()
    focus, _ = bot.craft_focus(bag, slot3, settings, book)
    kind = focus if focus in ("make", "goal") else "make" if bot.active_make(bag, settings, book) else "goal" if focus == "paused" else None
    if not kind:
        return None
    task = bot.task_id(kind, settings)
    record = bot.task_record(state, task) or (bot.task_record(state, bot.finished_key(task, settings["make"])) if kind == "make" and task else {})  # (a finished one: put away)
    name = lambda k: bot.label_of(k, bag, book)  # noqa: E731
    spare = bot.usable(bag, settings)  # the plan only uses what isn't switched off
    now = None
    if step and focus == kind:
        label, mode, items, hammer, sacrifice, aim, source = step
        if not bot.side_craft(settings, label):
            what, how = bot.describe_craft(bag, mode, items, hammer, sacrifice)
            now = {"what": what, "out": name(aim), "how": how.strip(" ()"), "side": False,
                   "waiting": source == 2}  # (made for a waiting step: see bot.ready_crafts)
    key = json.dumps([bag.items, slot3, task, settings.get("make"), settings.get("goal_again"), step and [*step[:3], step[6]], bot.craft_stats() and bot._STATS["at"], bot._REMOVED["at"],
                      settings.get("locked"), settings.get("hammer_off"), settings.get("sacrifice"), settings.get("junk_cubes"), settings.get("tin_hammer"), sorted(bag.cards), int(time.time() // 600)], sort_keys=True, default=str)
    if _console["for"] != key:
        build = (lambda hunted: bot.plan_make(spare, slot3, settings["make"], book, catalog, hunted, sacrifice=bot.sacrifice_kept(settings),
                                                  forge=settings["tin_hammer"])) if kind == "make" else \
            (lambda hunted: bot.plan_goal(bag, slot3, settings, book, catalog, hunted))
        plan = build(bot.HUNTED_COST)
        steps, mark = [], step if now else None
        for s in plan.steps:
            if s.get("unlock"):
                steps.append({"unlock": True})
                continue
            here = bool(mark and s["label"] == mark[0] and s["items"] == mark[2])
            mark = None if here else mark
            steps.append({**step_view(s), "now": here, "long": bot.long_shot(book["recipes"][s["recipe"]])})  # (done after the sure steps)
        _console.update({"for": key, "steps": steps[:PLAN_STEPS], "more": max(0, len(steps) - PLAN_STEPS), "held": held_plans(plan.steps, spare, slot3, book, catalog)})
    raw_done = aimed(record.get("done", []), bag, book, catalog)
    skip_made = set()
    if settings.get("junk_cubes"):
        skip_made.add(name("junk_cube_t1"))
    if settings.get("tin_hammer", True):
        skip_made.add(name("hammer_t1"))
    shown_done = [entry for entry in raw_done if not (len(entry) > 2 and entry[2] in skip_made)] if skip_made else raw_done
    dropped = len(raw_done) - len(shown_done)
    shown_count = max(len(shown_done), record.get("count", 0) - dropped)
    return {"task": kind, "title": titles[kind], "paused": focus != kind, "done": shown_done, "count": shown_count, "made": bot.made_count(record) if record else 0,
            "now": now, "steps": _console["steps"], "more": _console["more"], "held": _console["held"]}


_AIMS = {}  # an older failed smash's words -> what its recipe makes


def aimed(done, bag, book, catalog):
    """A task's crafts as recorded (see bot.note_craft). Older ones didn't keep what they aimed for, so a failed smash among
    them gets what its recipe makes, worked out from the items it used (what the plan wanted from it wasn't kept)."""
    keys, out = None, []
    for entry in done:
        if isinstance(entry, list) and len(entry) == 3 and entry[2] is None and isinstance(entry[1], str) and entry[1].startswith("Smash "):
            if entry[1] not in _AIMS:
                keys = keys or bag.keys_by_name()
                items = [keys.get(n) for n in entry[1][len("Smash "):].split(" + ")]
                fit = None not in items and bot.craft_specs("smash", items, None, book, catalog)
                _AIMS[entry[1]] = " or ".join(bot.label_of(k, bag, book) for k in fit[0]["out"]) if fit else None
            entry = [*entry, _AIMS[entry[1]], None]
        out.append(entry)
    return out


def recipe_check():
    """What your own crafts on remilia.net have shown about each recipe in the book, by its index: "works" (it made
    something it makes) or "real" (the game knows it, but it hasn't worked yet: unlucky smashes, or something else came
    out). Recipes not tried yet aren't listed, and ones the game said don't exist are gone from the book."""
    book, stats, check = bot.recipe_book()[0], bot.craft_stats(), {}
    for index, r in enumerate(book["recipes"] if book else []):
        if seen := stats.get(bot.recipe_label(r)):
            worked, came_out = bot.times_worked(r, seen), sum(seen["outs"].values())
            check[index] = {"state": "works" if worked else "real", "tries": seen["n"], "worked": worked,
                            "unlucky": seen["n"] - came_out, "other": came_out - worked}
    return check


ACHIEVEMENT_ART = "https://www.remilia.net/images/achievements/pfp-{:03d}.png"  # public, like the site's fonts
# What a locked achievement asks for, where the dashboard can tell how far along you are.
ACHIEVEMENT_PROGRESS = [(re.compile(r"Accrue (\d+) friends"), "friends"), (re.compile(r"Cheese claim streak of (\d+) days"), "streak")]


def remilia_achievements():
    """Your RemiliaNET achievements (saved by the bot from your profile), in the order you picked to show them, then
    the rest; and every other achievement the bot has seen on anyone's profile, which you don't have yet, with how far
    along you are where that can be told (friends, and the daily cheese streak)."""
    mine = bot.read_json(bot.MY_ACHIEVEMENTS_FILE)
    if not mine:
        return None
    shown = listed(mine.get("shown"))
    owned = {a["id"]: a for a in listed(mine.get("all")) if isinstance(a, dict) and "id" in a}
    keep_history()
    progress = {"friends": mine.get("friends"), "streak": store.streak()}
    order = [i for i in shown if i in owned] + sorted((i for i in owned if i not in shown), key=lambda i: owned[i].get("grantedAt") or "", reverse=True)
    locked = []
    ach_map = bot.read_json(bot.ACHIEVEMENT_LIST_FILE).get("achievements")
    for key, a in (ach_map if isinstance(ach_map, dict) else {}).items():
        if not isinstance(a, dict) or not str(key).isdigit() or int(key) in owned:
            continue
        have = need = None
        desc = a.get("description") if isinstance(a.get("description"), str) else ""
        for pattern, what in ACHIEVEMENT_PROGRESS:
            if (m := pattern.search(desc)) and progress.get(what) is not None:
                have, need = progress[what], int(m[1])
        locked.append({**a, "have": have, "need": need})
    num = lambda v: v if bot.is_number(v) else 0  # noqa: E731
    locked.sort(key=lambda a: (-num(a.get("season")), -num(a.get("ownershipPercentage"))))
    return {"mine": [{**owned[i], "shown": i in shown} for i in order], "locked": locked}


def settings_view(settings):
    """The settings the page shows and changes."""
    return {"beetleboy": settings["beetleboy"], **{k: settings[k] for k in ("pokes", "friend_requests", "view_profiles", "junk_cubes", "tin_hammer", "always_on")},
            "poke_settings": settings["poke_settings"], "friend_settings": settings["friend_settings"],
            "hammer_timing": settings["hammer_timing"], "locked": settings["locked"], "sacrifice": settings["sacrifice"],
            "steps": {k: v for k, v in step_picks_now(settings).items() if k != "task"}}


def export_backup():
    """Exports portable RemiDex settings, state, quests, and daily stats as JSON (no credentials)."""
    state = bot.read_json(bot.STATE_FILE)
    snap = store.export_snapshot()
    return {
        "version": 1,
        "handle": state.get("handle") or Path(bot.APP_DIR).name,
        "exported_at": time.time(),
        "overrides": bot.read_json(bot.OVERRIDES_FILE),
        "state": {k: v for k, v in state.items() if k not in ("needs_login",)},
        "quests": bot.read_json(bot.DASH_DIR / "quests.json"),
        "daily": snap.get("daily") or [],
        "streak": snap.get("streak"),
    }


def _valid_backup_overrides(ov):
    for k in ("beetleboy", "social", "crafting", "bot"):
        if k in ov and ov[k] is not None:
            if not isinstance(ov[k], dict) or not all(isinstance(v, bool) for v in ov[k].values()):
                return False
    if "hammers" in ov and ov["hammers"] is not None:
        h = ov["hammers"]
        if not isinstance(h, dict):
            return False
        if "order" in h and h["order"] is not None and (not isinstance(h["order"], list) or not all(x in bot.HAMMERS for x in h["order"])):
            return False
        if "limits" in h and h["limits"] is not None and (not isinstance(h["limits"], dict) or not all(k in bot.HAMMERS and bot.is_number(v) and v >= 0 for k, v in h["limits"].items())):
            return False
        if "timing" in h and h["timing"] is not None and not isinstance(h["timing"], bool):
            return False
        if "off" in h and h["off"] is not None and (not isinstance(h["off"], list) or not all(x in bot.HAMMERS for x in h["off"])):
            return False
    for b in ("goal_again", "goal_paused", "always_on", "layer3"):
        if b in ov and ov[b] is not None and not isinstance(ov[b], bool):
            return False
    if "goal" in ov and ov["goal"] is not None and not isinstance(ov["goal"], str):
        return False
    if "goal_set_at" in ov and ov["goal_set_at"] is not None and not bot.is_number(ov["goal_set_at"]):
        return False
    if "sacrifice" in ov and ov["sacrifice"] is not None and ov["sacrifice"] not in (bot.SACRIFICE, "auto", bot.PURPLE):
        return False
    if "locked" in ov and ov["locked"] is not None:
        if not isinstance(ov["locked"], list) or not all(isinstance(x, str) for x in ov["locked"]):
            return False
    if "make" in ov and ov["make"] is not None and not bot.valid_make(ov["make"]):
        return False
    if "steps" in ov and ov["steps"] is not None and bot.valid_steps(ov["steps"]) is None:
        return False
    if "make_queue" in ov and ov["make_queue"] is not None:
        if not isinstance(ov["make_queue"], list) or not all(
            isinstance(m, dict) and isinstance(m.get("keys"), list) and bool(m["keys"]) and all(isinstance(x, str) for x in m["keys"])
            and (m.get("recipe") is None or (type(m.get("recipe")) is int and m["recipe"] >= 0))
            for m in ov["make_queue"]
        ):
            return False
    if "goal_queue" in ov and ov["goal_queue"] is not None:
        if not isinstance(ov["goal_queue"], list) or not all(
            isinstance(g, dict) and isinstance(g.get("quest"), str) and g["quest"] in quests.GOALS and isinstance(g.get("again", False), bool)
            for g in ov["goal_queue"]
        ):
            return False
    return True


def _valid_backup_state(st):
    for k in ("craft_off", "next_poke_at", "task_logs", "beetle_retry_at"):
        if k in st and st[k] is not None and not isinstance(st[k], dict):
            return False
    if "friends" in st and st["friends"] is not None and not isinstance(st["friends"], list):
        return False
    for k in ("next_slot_at", "craft_check_at"):
        if k in st and st[k] is not None and not isinstance(st[k], (int, float)):
            return False
    return True


def restore_backup(payload):
    """Restores RemiDex settings, state, quests, and daily stats from a backup dict. Returns error or None."""
    if not isinstance(payload, dict) or not any(k in payload for k in ("overrides", "state", "quests", "daily", "streak")):
        return "Invalid backup file"
    ov = payload.get("overrides")
    if ov is not None and (not isinstance(ov, dict) or not _valid_backup_overrides(ov)):
        return "Invalid overrides in backup file"
    st = payload.get("state")
    if st is not None and (not isinstance(st, dict) or not _valid_backup_state(st)):
        return "Invalid state in backup file"
    if isinstance(ov, dict):
        with bot.editing(bot.OVERRIDES_FILE):
            bot.write_json(bot.OVERRIDES_FILE, ov)
    if isinstance(st, dict):
        with bot.editing(bot.STATE_FILE):
            curr = bot.read_json(bot.STATE_FILE)
            restored_state = {**st}
            if curr.get("handle"):
                restored_state["handle"] = curr["handle"]
            if curr.get("needs_login"):
                restored_state["needs_login"] = True
            else:
                restored_state.pop("needs_login", None)
            bot.write_json(bot.STATE_FILE, restored_state)
    if isinstance(payload.get("quests"), dict):
        done = payload["quests"].get("done")
        if isinstance(done, dict):
            done_file = bot.DASH_DIR / "quests.json"
            with bot.editing(done_file):
                bot.write_json(done_file, {"done": {k: v for k, v in done.items() if isinstance(k, str) and isinstance(v, (int, float))}})
    if "daily" in payload or "streak" in payload or "views_seen" in payload:
        store.import_snapshot(payload)
    with _status_lock:
        _next["for"] = None
        _console["for"] = None
        _recommended["for"] = None
        _activity["for"] = None
        _status_cache["at"] = 0
    return None


def step_picks_now(settings):
    """What's picked for the steps of the Auto make or quest they were picked for (see bot.step_picks)."""
    picks = bot.step_picks("make", settings)
    return picks if picks["task"] else bot.step_picks("goal", settings)


def hammer_rack(bag, cards, settings):
    """All five hammers in the order the bot uses them, with their limits, and wear for the ones you own."""
    stats, owned, rack = bag.hammer_stats(), bag.hammers(), []
    for key in settings["hammer_order"]:
        known, st = CATALOG.get(key) or {}, stats.get(key) or {}
        rack.append({"key": key, "name": (cards.get(key) or {}).get("beetle_name") or known.get("name") or key,
                     "tier": (cards.get(key) or {}).get("rarity") or known.get("tier") or 2, "owned": key in owned,
                     "wear": owned[key][1] if key in owned else None, "limit": settings["hammer_limits"][key], "smash": key not in settings["hammer_off"],
                     "bonus": st.get("craft_bonus")})
    return rack


_next = {"for": None, "step": None, "wait": None}  # the craft the bot does next (or why it waits), for one game snapshot and pick
_next_lock = threading.Lock()
_status_cache = {"at": 0.0, "body": b"", "gen": 0}
_status_meta_lock = threading.Lock()
_status_lock = threading.Lock()


SIGN_IN_TIMEOUT = 150 + browser.CODE_WAIT  # the most a sign-in from the dashboard takes (it's usually half a minute, plus typing a code)
CODE = re.compile(r"\d{4,10}")  # a two-factor code (RemiliaNET's are 6 digits)
_sign_in = {"running": False, "step": None, "error": None, "attempt": None, "stopped": False, "proc": None, "at": 0.0, "handle": None}  # the last one
_sign_in_lock = threading.Lock()
_sign_in_pipe_lock = threading.Lock()
_chat_attach_lock = threading.Lock()
_gallery_attach_lock = threading.Lock()
_gallery_tags_cache = {}
_gallery_lists_cache = {}


def _invalidate_status():
    with _status_meta_lock:
        _status_cache["at"] = 0.0
        _status_cache["gen"] += 1


def _touch_looking(tab_id="default", alive=True, grace=0.0):
    """Updates dashboard_open.json for tab_id without letting one tab reload/close clobber other open tabs."""
    now = time.time()
    key = str(tab_id or "default")[:64]
    with bot.editing(bot.LOOKING_FILE):
        cur = bot.read_json(bot.LOOKING_FILE)
        raw_tabs = cur.get("tabs") if isinstance(cur.get("tabs"), dict) else {}
        tabs = {k: v for k, v in raw_tabs.items() if isinstance(k, str) and isinstance(v, (int, float)) and now - v < bot.LOOKING_FOR}
        if alive:
            tabs[key] = now
            at = max(tabs.values())
        else:
            tabs.pop(key, None)
            if tabs:
                at = max(tabs.values())
            else:
                curr_at = cur.get("at") if isinstance(cur.get("at"), (int, float)) else 0
                at = min(curr_at, now - bot.LOOKING_FOR + grace) if (grace and curr_at > now - bot.LOOKING_FOR) else 0
        bot.write_json(bot.LOOKING_FILE, {"at": at, "tabs": tabs})


def run_sign_in(email, password):
    """Signs the bot in with the email and password from the sign-in page: the bot's own --sign-in, given them on its
    input (other programs on this computer can read a command line, not that), and then a two-factor code if RemiliaNET
    wants one (see send_code). Keeps how it's going for the page, and passes the bot's own log lines to its log."""
    error, timed_out = "RemiDex couldn't finish signing in. Try again", []
    with _sign_in_lock:
        if _sign_in["stopped"]:
            _sign_in.update(running=False, step=None, proc=None, error=None, at=time.time())
            _invalidate_status()
            return
    try:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("poke_browser.py")), "--sign-in"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    except OSError:
        proc = None
    if proc:
        watchdog = threading.Timer(SIGN_IN_TIMEOUT, lambda: (timed_out.append(True), proc.kill()))
        watchdog.start()
        with _sign_in_lock:
            _sign_in["proc"] = proc
            stopped_already = _sign_in["stopped"]
        result = {}
        try:
            if stopped_already:
                proc.kill()
            else:
                with _sign_in_pipe_lock:
                    proc.stdin.write(json.dumps({"email": email, "password": password}) + "\n")
                    proc.stdin.flush()
                for line in proc.stdout:
                    line = line.strip()
                    try:
                        said = json.loads(line) if line.startswith("{") else None
                    except ValueError:
                        said = None
                    if not isinstance(said, dict):
                        if line:
                            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
                            with LOG_FILE.open("a") as log:  # (the activity feed shows the bot's log)
                                log.write(line + "\n")
                    elif said.get("step") == "code":
                        with _sign_in_lock:
                            if not _sign_in["stopped"]:  # (a "start over" already sent stops it at this question)
                                _sign_in.update(step="code", error=said.get("error"), at=time.time())
                    elif "ok" in said:
                        result = said
            proc.wait(timeout=30)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        watchdog.cancel()
        error = None if result.get("ok") is True else str(result.get("error") or ("Signing in took too long. Try again" if timed_out else error))[:300]
        _sign_in["handle"] = result.get("handle") if result.get("ok") is True and isinstance(result.get("handle"), str) else None
    with _sign_in_lock:
        _sign_in.update(running=False, step=None, proc=None, error=None if _sign_in["stopped"] else error, at=time.time())
    _invalidate_status()


def tell_sign_in(message):
    """Sends the running sign-in a line ({"code"} or {"stop": true}). Returns whether it could."""
    proc = _sign_in["proc"]
    try:
        with _sign_in_pipe_lock:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
        return True
    except (AttributeError, OSError, ValueError):
        return False


def sign_in_view():
    """GET /api/sign-in, for the sign-in page: whether the bot's signed in; how a sign-in from it is going ("step": "code"
    while it waits for your two-factor code, "checking" once sent; "attempt" says which sign-in, so a page only shows its
    own errors; "handle": who the last one signed in as, for the website); and your profile's colour (for the page's
    colour theme)."""
    hue = bot.read_json(bot.DASH_DIR / "look.json").get("color")
    with _sign_in_lock:
        return {"signed_in": not browser.signed_out(), "running": _sign_in["running"], "step": _sign_in["step"], "error": _sign_in["error"],
                "attempt": _sign_in["attempt"], "handle": _sign_in["handle"], "needs_code": False,
                "hue": hue if isinstance(hue, (int, float)) else 204}


def status_body():
    """The status as JSON, worked out at most once a second (so a few open tabs, or a burst of changes, don't each cost
    a full rebuild); callers wait for the one being built."""
    with _status_meta_lock:
        if _status_cache["body"] and time.time() - _status_cache["at"] < 1.0:
            return _status_cache["body"]
    comp_handle = _relay_handle()
    comp = (relay.status(comp_handle) if comp_handle else None) or {"companion_mode": False}
    with _status_lock:
        with _status_meta_lock:
            if _status_cache["body"] and time.time() - _status_cache["at"] < 1.0:
                return _status_cache["body"]
            gen = _status_cache["gen"]
        encoded = json.dumps(status(_companion=comp)).encode()
        with _status_meta_lock:
            _status_cache["body"] = encoded
            _status_cache["at"] = time.time() if _status_cache["gen"] == gen else 0.0
        return encoded


def live_version():
    """A mark of everything the dashboard shows (the log, the game, settings, who's poked you...): it changes whenever any
    of that does, so the page can update the moment something happens."""
    files = [LOG_FILE, bot.GAME_FILE, bot.STATE_FILE, bot.OVERRIDES_FILE, bot.STATUS_FILE, bot.CRAFT_NOW_FILE, bot.FEED_US_FILE, bot.CRAFT_STATS_FILE, bot.REMOVED_FILE,
             bot.PROFILE_EDIT_FILE, bot.CLAIM_FILE, bot.MY_ACHIEVEMENTS_FILE, bot.MY_PROFILE_FILE, bot.REMILIA_FEED_FILE, bot.REMICAST_FILE, bot.GIFTS_FILE, bot.CHAT_FILE, bot.CHAT_OUT_FILE,
             bot.GALLERY_QUEUE_FILE, bot.DASH_DIR / "look.json", bot.DASH_DIR / "social.json", bot.DASH_DIR / "views.json", bot.DASH_DIR / "quests.json"]
    return tuple(bot.stamp(f) for f in files)


def claims_view():
    """The cards clicked on the dashboard, for the page: {action: {"waiting": true}} until the bot's done it, then
    {"done_at", "error"} (error None: it worked)."""
    waiting, view = bot.claims_waiting(), {}
    for action, c in bot.read_json(bot.CLAIM_FILE).items():
        if action in waiting:
            view[action] = {"waiting": True}
        elif action in bot.CLAIMS and isinstance(c, dict) and type(c.get("done_at")) in (int, float):
            view[action] = {"done_at": c["done_at"], "error": c["error"] if isinstance(c.get("error"), str) else None}
    return view


def with_live_pokes(social, pics):
    """Adds pokes to you the activity feed has shown in the last half hour, which RemiliaNET's notifications don't have
    yet (they're read every few minutes): shown at once, and left out once the notification arrives."""
    now, have = time.time(), {}
    for n in social:
        if n["type"] in ("poke", "snowball", "snowballed"):
            have[n["handle"]] = max(have.get(n["handle"], 0), n["at"] or 0)
    extra = []
    for e in bot.read_json(bot.FEED_US_FILE).get("events") or []:
        at = e.get("seen_at") or 0
        info = bot.parse_user(e.get("from"))
        etype = e.get("type")
        if etype not in ("poke", "snowball", "snowballed") or not info:
            continue
        handle, name, _ = info
        if now - at > 1800 or have.get(handle, 0) >= at - 60:
            continue
        have[handle] = at
        kind = "snowball" if etype in ("snowball", "snowballed") else "poke"
        extra.append({"id": f"feed-{e.get('id')}", "type": kind, "handle": handle, "name": name, "count": 1, "at": at, "state": "unread",
                      "mutual": None, "pic": handle in pics})
    return social + extra


_activity = {"for": None, "parts": {}}


def activity(pics):
    """The activity feed's entries and the Cheeseman's older lines (see log_entries and older_cheeseman), read again only
    when the log or the saved pictures of people change."""
    key = (bot.stamp(LOG_FILE), tuple(sorted(pics)))
    if _activity["for"] != key:
        lines = log_lines()[-LOG_LINES:]
        try:
            older = older_cheeseman(lines, pics)
            _activity.update({"for": key, "parts": {"log": log_entries(lines, pics), "older_cheeseman": older}})
        except sqlite3.Error:
            return {"log": log_entries(lines, pics), "older_cheeseman": (_activity.get("parts") or {}).get("older_cheeseman", [])}
    return _activity["parts"]


def status(_companion=None):
    now = time.time()
    state = bot.read_json(bot.STATE_FILE)
    settings = bot.load_settings()

    look = bot.read_json(bot.DASH_DIR / "look.json")
    pics = set(os.listdir(bot.PEOPLE_PICS)) if bot.PEOPLE_PICS.is_dir() else set()
    saved_views = bot.read_json(bot.DASH_DIR / "views.json")
    viewers = [{"id": v.get("id") or f"{v['handle']} {v.get('at')}", **{k: v.get(k) for k in ("handle", "name", "count", "at")},
                "pic": v["handle"] in pics}
               for v in listed(saved_views.get("notes")) if isinstance(v, dict) and v.get("handle")]
    comp_handle = state.get("handle") or _relay_handle()
    comp = _companion if isinstance(_companion, dict) else ((relay.status(comp_handle) if comp_handle else None) or {"companion_mode": False})
    result = {
        "now": now,
        "look": {"hue": look.get("color") if bot.is_number(look.get("color")) else 204,
                 "name": look.get("display_name") or look.get("displayName"), "pfp": (bot.DASH_DIR / "pfp").exists()},
        "jobs": running_jobs(),
        "needs_login": bool(state.get("needs_login")) or (not relay.active() and not browser.COOKIES_FILE.exists()),
        "companion": comp,
        "remicast": remicast_view(),
        "gift": gift_view(),
        "handle": state.get("handle"),
        "pokes": {"next_at": state.get("next_slot_at"), "friends": len(listed(state.get("friends")))},
        "today": today_counts(),
        "totals": all_time(),
        "settings": settings_view(settings),
        **activity(pics),
        "names": {v["name"]: k for k, v in CATALOG.items()},  # for icons in the activity log; the game's own names are added below
        "viewers": viewers,
        "achievements": remilia_achievements(),
        "profile_edit": {k: v for k, v in bot.read_json(bot.PROFILE_EDIT_FILE).items() if k in ("asked_at", "done_at", "ok", "error", "field")} or None,
        "claims": claims_view(),
        "social": with_live_pokes([{**{k: n.get(k) for k in ("id", "type", "handle", "name", "count", "at", "state", "mutual")}, "pic": n["handle"] in pics}
                                   for n in listed(bot.read_json(bot.DASH_DIR / "social.json").get("notes")) if isinstance(n, dict) and n.get("handle") and n.get("id")], pics),
        "bot": bot.read_json(bot.STATUS_FILE) or None,  # what the bot says it's doing and what's next (see report in remidex/loop.py)
        "crafting": bot.read_json(bot.CRAFT_NOW_FILE) or None,  # what crafting is doing this moment (see crafting_now in remidex/craft.py)
        "craft_check_at": state.get("craft_check_at"),  # when the bot next looks at crafting
        "craft_error": state.get("craft_error"),  # last craft failure details, if any
        "rest_until": state.get("rest_until"),  # when the next bot round can start
        "rounds_failed": state.get("rounds_failed", 0),  # consecutive failed rounds
    }

    saved = bot.read_json(bot.GAME_FILE)
    game, fetched = saved.get("game"), saved.get("fetched_at")
    if isinstance(game, dict):
        bag = bot.Bag(game, saved.get("cards"))
        cards = bag.cards  # (only real cards: see Bag)
        number = bot.is_number
        cooldowns = game.get("cooldowns") if isinstance(game.get("cooldowns"), dict) else {}
        timer = lambda action: fetched + cooldowns[action] / 1000 if number(fetched) and number(cooldowns.get(action)) else None  # noqa: E731
        used = number(game.get("beetleHuntsUsed")) and game.get("beetleHuntsUsed") or 0
        unlock = ((game.get("lastBeetleHuntDate") if number(game.get("lastBeetleHuntDate")) else 0) / 1000 + bot.HUNT_RECHARGE) if used >= bot.HUNTS_PER_CYCLE else None
        slot3 = bool(game.get("crafting_slot3_unlocked"))
        off = state.get("craft_off") if isinstance(state.get("craft_off"), dict) else {}
        book = bot.recipe_book()[0]
        stats = bot.craft_stats()
        key = json.dumps([fetched, game.get("hammers"), bag.items, slot3, settings, off, bot._STATS["at"], bot._REMOVED["at"],
                          int(now // 60)], sort_keys=True, default=str)
        with _next_lock:
            if _next["for"] != key:  # (planning it is most of the work: only again when something it depends on changes)
                step = bot.next_craft(bag, slot3, settings, off, include_side=False)
                _next.update({"for": key, "step": step, "wait": bot.craft_wait(bag, slot3, settings, off) if not step else None})
            step, next_wait = _next["step"], _next["wait"]
        result["game"] = {
            "level": game.get("level"), "xp": game.get("xp"),
            "xp_bar": level_progress(game["level"], game["xp"]) if isinstance(game.get("level"), int) and isinstance(game.get("xp"), int) else None,
            "cheese": bag.count("cheese"), "beetles": game.get("beetle_count"), "streak": store.streak(),
            "slot3": slot3,
            "timers": {"catchBeetle": timer("catchBeetle"), "claimUBC": timer("claimUBC"), "junkFaucet": timer("junkFaucet")},
            "hunts": {"used": used, "unlock_at": unlock if unlock and unlock > now else None},
            "items": all_items(bag, cards),
            "rack": hammer_rack(bag, cards, settings),
            "next_craft": " ".join(bot.describe_craft(bag, *step[1:5])).replace(" (", "\n(") if step else None,
            "wait": next_wait,
            "tin_made": (stats.get(bot.TIN_HAMMER_CRAFT) or {}).get("n", 0),  # Tin Hammers made, by the bot and by you on the site
            "craft_off": sorted(label for label, until in off.items() if number(until) and now < until < now + bot.FOR_GOOD / 2),  # not the removed ones
            "discovered": len(cards),
        }
        result["names"].update((n, k) for n, k in bag.keys_by_name().items() if n)
        items = result["game"]["items"]
        rows, marks = quests.craftable(book, items, game) if book else ([], set())
        result["game"]["craftable"] = rows
        result["game"]["recommended"] = recommended(bot.usable(bag, settings), slot3, items,
                                                    (fetched, tuple(settings["locked"]), tuple(settings["hammer_off"]), bot._REMOVED["at"], bot._STATS["at"],
                                                     bool(settings.get("tin_hammer")), settings.get("sacrifice")),
                                                    settings)
        result["recipe_check"] = recipe_check()
        result["recipes_removed"] = len(bot.read_json(bot.REMOVED_FILE).get("recipes") or {})  # the page reloads the book when this changes
        for item in items:
            item["can"] = item["key"] in marks
            item["locked"] = item["key"] in settings["locked"]
            item["only_one"] = one_of_a_kind_owned(item, bag, slot3)  # you can't make another
        done_file = bot.DASH_DIR / "quests.json"
        raw_done = bot.read_json(done_file).get("done")
        done = raw_done if isinstance(raw_done, dict) else {}
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        viewers_today = len({v["handle"] for v in viewers if number(v.get("at")) and v["at"] >= midnight})
        result["quests"], changed = quests.check(items, game, state, viewers_today, done, {**result["totals"], "streak": result["game"]["streak"]})
        found = {i["key"] for i in items if i["discovered"] or i["count"] > 0}
        owned = {i["key"] for i in items if i["count"] > 0}
        beetles = {i["key"] for i in items if i["category"] == 2}
        for q in result["quests"]:
            q["workable"] = q["id"] in quests.GOALS
            q["completed"] = bool(q["done_at"]) and quests.completed(q["id"], found, owned, slot3, beetles) is True
        make = settings.get("make")
        if make and book:
            result["make"] = {"keys": make["keys"], "recipe": make.get("recipe"), "title": bot.make_title(make["keys"], bag, book),
                              "done": bot.make_finished(bag, make, book), "paused": bool(make.get("paused"))}
        overrides = bot.read_json(bot.OVERRIDES_FILE)
        titles = {q["id"]: q["title"] for q in result["quests"]}
        if book:
            result["make_queue"] = [{"keys": m["keys"], "recipe": m.get("recipe"), "title": bot.make_title(m["keys"], bag, book)}
                                    for m in listed(overrides.get("make_queue")) if isinstance(m, dict) and isinstance(m.get("keys"), list) and m["keys"]]
        result["goal_queue"] = [{"id": g["quest"], "again": g.get("again"), "title": titles.get(g["quest"], g["quest"])}
                                for g in listed(overrides.get("goal_queue")) if isinstance(g, dict) and isinstance(g.get("quest"), str)]
        goal = settings.get("goal")
        if goal in quests.GOALS:
            title = next((q["title"] for q in result["quests"] if q["id"] == goal), goal)
            result["goal"] = {"id": goal, "title": title, "again": settings.get("goal_again"),
                              "left": len(quests.goal_needs(goal, found, owned, slot3, beetles, settings.get("goal_again"))),
                              "paused": settings.get("goal_paused"),  # pending: waiting while an Auto make goes first
                              "pending": bool(result.get("make")) and not result["make"]["done"] and not result["make"]["paused"]}
        if book:
            titles = {kind: (result.get(kind) or {}).get("title") for kind in ("make", "goal")}
            result["console"] = craft_console(bag, slot3, settings, state, step, titles)
        if changed:
            with bot.editing(done_file):
                bot.write_json(done_file, {"done": done})
    return result


def listed(value):
    """value if it's a list, else none: for what's saved in files, which may be from an older version or cut short."""
    return value if isinstance(value, list) else []


def make_request(keys, recipe):
    """An Auto make from the page, checked: what to make (1-3 item keys or "@group"s a recipe makes) and, optionally,
    the recipe to make it by. Returns what to save, with how many you hold now (it's made once you hold more), or None."""
    book, catalog = bot.recipe_book()
    saved = bot.read_json(bot.GAME_FILE)
    if not book or not isinstance(saved.get("game"), dict) or not isinstance(keys, list) or not 1 <= len(keys) <= 3:
        return None
    if recipe is not None and not (type(recipe) is int and 0 <= recipe < len(book["recipes"]) and not book["recipes"][recipe].get("gamble")):
        return None
    made = {o for r in book["recipes"] if not r.get("gamble") for o in r["out"]}
    for key in keys:
        groups = [o[1:] for o in made if o.startswith("@")] if recipe is None else [o[1:] for o in book["recipes"][recipe]["out"] if o.startswith("@")]
        outputs = made if recipe is None else set(book["recipes"][recipe]["out"])
        if not isinstance(key, str) or not (key in outputs or any(bot.in_group(key, g, book, catalog) for g in groups)):
            return None
    return bot.new_make(keys, recipe, bot.Bag(saved["game"], saved.get("cards") or {}), book)


MAX_PICKED = 40  # steps with something picked, at most


def pick_for_step(overrides, request):
    """Picks something for a step of the Auto make or quest being worked on, from the step's options. Steps are known by
    their recipe ("label"), and what's picked lasts while that Auto make or quest does. One of: "skip": true (done last)
    or false (back in order); "first": true (worked on first, with the steps it needs; one step at a time) or false; and
    for a smash, "sacrifice": "green" or "purple", or "hammer": one of yours, either null for the bot's own choice.
    Returns False if the request doesn't make sense."""
    task, label = request.get("task"), request.get("label")
    tid = bot.task_id(task, bot.load_settings()) if task in ("make", "goal") else None
    recipe = bot.recipe_named(label) if isinstance(label, str) else None
    if not (tid and recipe):
        return False
    kept = bot.valid_steps(overrides.get("steps"))
    picks = kept if kept and kept["task"] == tid else {"task": tid, "skipped": [], "first": None, "sacrifice": {}, "hammer": {}}
    smash, choice = recipe["mode"] == "smash", lambda key, allowed: key in request and request[key] in (None, *allowed)  # noqa: E731
    if isinstance(request.get("skip"), bool):
        picks["skipped"] = [k for k in picks["skipped"] if k != label] + ([label] if request["skip"] else [])
        picks["first"] = None if request["skip"] and picks["first"] == label else picks["first"]
    elif isinstance(request.get("first"), bool):
        picks["first"] = label if request["first"] else None if picks["first"] == label else picks["first"]
        picks["skipped"] = [k for k in picks["skipped"] if not (request["first"] and k == label)]  # (worked on first: not skipped)
    elif smash and (choice("sacrifice", (bot.SACRIFICE, bot.PURPLE)) or choice("hammer", bot.HAMMERS)):
        key = "sacrifice" if "sacrifice" in request else "hammer"
        picks[key] = {k: v for k, v in picks[key].items() if k != label} | ({label: request[key]} if request[key] else {})
    else:
        return False
    if len(set(picks["skipped"]) | set(picks["sacrifice"]) | set(picks["hammer"])) > MAX_PICKED:
        return False
    overrides["steps"] = picks
    return True


def set_goal(overrides, quest, again=False):
    """Makes quest (or None) the current quest, newly picked and playing."""
    overrides.update(goal=quest, goal_again=again is True, goal_set_at=time.time(), goal_paused=False)


def pause_other(overrides, task):
    """Only one plays at a time: pauses the quest when it's the Auto make's turn ("make"), and the other way round."""
    if task == "make" and overrides.get("goal"):
        overrides["goal_paused"] = True
    elif task == "quest" and isinstance(overrides.get("make"), dict):
        overrides["make"]["paused"] = True


def start_task(overrides, task, what):
    """Makes this the current Auto make or quest, and pauses the other one so only this one is worked on."""
    if task == "make":
        overrides["make"] = what
    else:
        set_goal(overrides, what["quest"], what.get("again"))
    pause_other(overrides, task)


def next_in_line(overrides, task):
    """After a stop: the first one queued becomes the current Auto make or quest."""
    if task == "make":
        while overrides.get("make_queue") and "make" not in overrides:
            nxt = overrides["make_queue"].pop(0)
            if made := make_request(nxt.get("keys"), nxt.get("recipe")):
                start_task(overrides, "make", made)
    elif overrides.get("goal_queue"):
        start_task(overrides, "quest", overrides["goal_queue"].pop(0))


def reorder(overrides, task, queue, order):
    """Puts the current Auto make or quest and its queue in a new order (order: their old positions, the current one
    being 0). Whatever ends up first becomes the current one, playing or paused as the current one was."""
    if task == "make":
        current = overrides.get("make") if isinstance(overrides.get("make"), dict) else None
    else:
        current = {"quest": overrides["goal"], "again": overrides.get("goal_again") is True} if overrides.get("goal") else None
    items = ([current] if current else []) + queue
    if not isinstance(order, list) or sorted(o for o in order if type(o) is int) != list(range(len(items))) or len(order) != len(items):
        return False
    items = [items[i] for i in order]
    if current and items[0] is not current:
        top = items[0]
        if task == "make":
            made = make_request(top.get("keys"), top.get("recipe"))
            if not made:
                return False
            overrides["make"] = {**made, "paused": bool(current.get("paused"))}
        else:
            overrides.update(goal=top["quest"], goal_again=top.get("again") is True, goal_set_at=time.time())
    elif not current:
        items.insert(0, None)  # nothing current: it's only the queue's order
    rest = items[1:]
    queue[:] = [{"keys": m["keys"], "recipe": m.get("recipe")} for m in rest] if task == "make" else [{"quest": g["quest"], "again": g.get("again") is True} for g in rest]
    return True


def edit_queue(overrides, request):
    """Adds to, removes from or reorders the Auto make or quest queue. With nothing current, an added one starts now.
    Returns False if the request doesn't make sense."""
    task, op, index = request.get("task"), request.get("op"), request.get("index")
    field = {"make": "make_queue", "quest": "goal_queue"}.get(task) if isinstance(task, str) else None
    if not field:
        return False
    queue = overrides.setdefault(field, [])
    if op == "remove":
        if type(index) is not int or not 0 <= index < len(queue):
            return False
        queue.pop(index)
        return True
    if op == "order":
        return reorder(overrides, task, queue, request.get("order"))
    if op != "add":
        return False
    if task == "make":
        made = make_request(request.get("keys"), request.get("recipe"))
        if not made:
            return False
        if not overrides.get("make"):
            start_task(overrides, "make", made)
            return True
        entry = {"keys": made["keys"], "recipe": made["recipe"]}
    else:
        quest, again = request.get("quest"), request.get("again", False)
        if not isinstance(quest, str) or quest not in quests.GOALS or not isinstance(again, bool):
            return False
        if not overrides.get("goal"):
            start_task(overrides, "quest", {"quest": quest, "again": again})
            return True
        entry = {"quest": quest, "again": again}
    if len(queue) >= bot.QUEUE_MAX or entry in queue:
        return False
    queue.append(entry)
    return True


class Handler(BaseHTTPRequestHandler):
    def local_only(self):
        """Whether the request was addressed to this dashboard by one of its names (NAMES) on our port. A web page can make a
        browser send requests to this server under another name (DNS rebinding) to read what's here; those are refused."""
        return self.headers.get("Host") in NAMES

    def end_with_safe_headers(self):
        for name, value in SAFE_HEADERS:
            self.send_header(name, value)
        self.end_headers()

    def do_GET(self):
        if not self.local_only():
            self.send_error(403)
            return
        body, kind, cache = None, None, "no-store"
        name, art = self.path.removeprefix("/public/"), ART.match(self.path)
        if self.path == "/api/stream":
            self.stream()
            return
        if self.path in ("/", "/index.html", "/sign-in") and (self.path == "/sign-in") != browser.signed_out():
            self.go_to("/sign-in" if browser.signed_out() else "/")  # signed out: the sign-in page; signed in: the dashboard
            return
        if self.path == "/api/status":
            body, kind = status_body(), "application/json"
        elif self.path in ("/", "/index.html"):
            body, kind = PAGE.read_bytes(), "text/html; charset=utf-8"
        elif self.path == "/sign-in":
            body, kind = SIGN_IN_PAGE.read_bytes(), "text/html; charset=utf-8"
        elif self.path == "/api/sign-in":
            body, kind = json.dumps(sign_in_view()).encode(), "application/json"
        elif self.path == "/logo.svg" and (body := remidex_logo()):
            kind, cache = "image/svg+xml", "max-age=86400"
        elif self.path == "/icon.svg" and (body := remidex_icon()):
            kind, cache = "image/svg+xml", "max-age=86400"
        elif self.path.startswith("/public/") and name in PUBLIC:
            body, kind, cache = public_asset(name), PUBLIC[name][1], "max-age=86400"
        elif (card := CARD.match(self.path)) and (found := card_art(card[1], card[2])):
            (body, kind), cache = found, "max-age=3600"
        elif art and (found := item_art(art[1])):
            (body, kind), cache = found, "max-age=3600"
        elif (badge := ACHIEVEMENT.match(self.path)) and (body := fetch_once(ACHIEVEMENT_ART.format(int(badge[1])), bot.DASH_DIR / "achievements" / f"{int(badge[1]):03d}.png")):
            kind, cache = image_type(body) or "image/png", "max-age=86400"
        elif art:  # no picture anywhere yet: a plain stand-in rather than an error
            body, kind, cache = NO_ART, "image/svg+xml", "max-age=600"
        elif self.path == "/favicon.ico" and (found := item_art("green")):
            (body, kind), cache = found, "max-age=86400"
        elif self.path == "/recipes.json":
            with bot._BOOK_LOCK:
                if book := bot.recipe_book()[0]:  # without the recipes the game said don't exist
                    body = json.dumps({**book, "recipes": [{k: v for k, v in r.items() if k != "_label"} for r in book["recipes"]]}).encode()
                    kind, cache = "application/json", "no-cache"
        elif self.path == "/api/me" or self.path == "/api/me?fresh=1":
            body, kind = json.dumps(me_live(fresh=self.path.endswith("fresh=1"))).encode(), "application/json"
        elif self.path == "/api/users":
            body, kind = json.dumps(users_view()).encode(), "application/json"
        elif self.path == "/api/backup":
            body, kind = json.dumps(export_backup(), indent=2).encode(), "application/json"
        elif self.path == "/api/chat":
            body, kind = json.dumps(chat_view()).encode(), "application/json"
        elif self.path == "/api/gallery":
            body, kind = json.dumps(gallery_view()).encode(), "application/json"
        elif gtag := GALLERY_TAGS_REQ.match(self.path):
            body, kind = json.dumps({"tags": gallery_tags_search(urllib.parse.unquote(gtag[1]))}).encode(), "application/json"
        elif self.path in ("/api/gallery/lists", "/api/gallery/lists?fresh=1"):
            body, kind = json.dumps(gallery_lists(fresh=self.path.endswith("fresh=1"))).encode(), "application/json"
        elif (gart := GALLERY_ART.match(self.path)) and (found := gallery_art(gart[1])):
            (body, kind), cache = found, "max-age=3600"
        elif media := MEDIA.match(self.path):
            self.relay_media(media[1])
            return
        elif asked := MENTION.match(self.path):
            body, kind = json.dumps(mention_search(asked[1])).encode(), "application/json"
        elif self.path == "/api/remilia-activity":
            body, kind = json.dumps(remilia_activity()).encode(), "application/json"
        elif self.path == "/api/companion/status":
            comp_h = _relay_handle()
            body, kind = json.dumps((relay.status(comp_h) if comp_h else None) or {"companion_mode": False}).encode(), "application/json"
        elif self.path == "/api/diagnostics":
            body, kind = json.dumps(diagnostics_view()).encode(), "application/json"
        elif self.path in ("/api/trophies", "/api/trophies?fresh=1"):
            body, kind = json.dumps(trophy_case(fresh=self.path.endswith("fresh=1"))).encode(), "application/json"
        elif (trophy := TROPHY_ICON.match(self.path)) and (body := trophy_picture(int(trophy[1]))):
            kind, cache = image_type(body) or "image/webp", "max-age=3600"
        elif (shelf := SHELF_TEXTURE.match(self.path)) and (body := shelf_texture(shelf[1])):
            kind, cache = image_type(body) or "image/webp", "max-age=3600"
        elif (viewer := VIEWER.match(self.path)) and (body := person_picture(viewer[1])):
            kind, cache = image_type(body) or "application/octet-stream", "max-age=3600"
        elif (pic := PIC.match(self.path)) and (body := remilia_picture(urllib.parse.unquote(pic[1]))):
            kind, cache = image_type(body), "max-age=86400"
        elif self.path == "/pfp" and (body := read_bytes_safe(bot.DASH_DIR / "pfp")):
            kind = image_type(body) or "application/octet-stream"
        if body is None or not kind:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", cache)
        if len(body) > 1024 and kind.split(";")[0] in COMPRESSED and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 4)  # the status is about half a megabyte of text: a tenth of that, compressed
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.end_with_safe_headers()
        self.wfile.write(body)

    def go_to(self, where):
        """Sends the browser to another page of the dashboard."""
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_with_safe_headers()

    def stream(self):
        """GET /api/stream: a live connection that says "changed" the moment anything the dashboard shows changes, so the
        page can update straight away instead of on a timer. A quiet line every 15 seconds keeps it open."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_with_safe_headers()
        stream_id = f"sse-{secrets.token_hex(6)}"
        try:
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            _touch_looking(stream_id, alive=True)
            last, quiet, last_look = live_version(), 0.0, time.time()
            while True:
                time.sleep(STREAM_LOOK)
                now = time.time()
                if now - last_look >= 10.0:
                    last_look = now
                    _touch_looking(stream_id, alive=True)
                version = live_version()
                quiet += STREAM_LOOK
                if version != last:
                    last, quiet = version, 0.0
                    self.wfile.write(b"data: changed\n\n")
                elif quiet >= 15:
                    quiet = 0.0
                    self.wfile.write(b": still here\n\n")
                else:
                    continue
                self.wfile.flush()
        except (OSError, ValueError):
            _touch_looking(stream_id, alive=False)
            return  # the page closed or went away

    def do_POST(self):
        """What the dashboard can change, all saved to overrides.json for the bot:
            POST /api/switch {"action": "catchBeetle", "auto": true}     a BeetleBoy task, pokes or friend requests: auto or manual
            POST /api/goal {"quest": "mars_rhino"} (or null)             the quest the bot crafts toward
            POST /api/make {"keys": ["camellia"], "recipe": 12 or null}  Auto make: craft this (by this recipe) first; keys null stops it
            POST /api/hammers {"order": [...], "limits": {...}, "off": [...]}  which hammer goes first, each one's break-chance limit,
                                                                          and which are never smashed with (still upgraded)
            POST /api/pause {"task": "make" or "quest", "paused": true}  hold the Auto make or quest, or carry on with it
            POST /api/queue {"task": "make" or "quest", "op": "add", ...}  line one up (keys and recipe, or quest and again),
                 "op": "remove" with "index", or "op": "order" with the new "order"; stopping the current one starts the next
            POST /api/profile {"displayName", "bio", "friendsDisplayed": [handles], "achievementsDisplayed": [ids], "shelves": [15 trophy ids, 0 = empty]}
                                                                          change your RemiliaNET profile or trophy shelf (the bot makes it)
            POST /api/lock {"key": "pollen_tin", "locked": true}          switch an item off: the bot never uses it in a craft (or false: back on)
            POST /api/sacrifice {"beetle": "green", "auto" or "purple"}   Crafting Beetles: what every smash sacrifices (a step's own pick wins)
            POST /api/step {"task": "make" or "goal", "label": a recipe, "skip": true}  a step's options: do it last (or false: back
                 in order); or "first": true (work on it first) or false; or "sacrifice" or "hammer" for it (null: the bot's choice)
            POST /api/looking {}                                          the page is open and visible: the bot keeps the game up to date
            POST /api/claim {"action": "catchBeetle"}                     a card on manual clicked: the bot does it once, now (see claim)
            POST /api/chat/attach (a picture or video, sent as its own type)  kept for a chat message: answers {"id"}
            POST /api/chat/send {"text", "attachments": [ids], "reply_to": a message id or null}  a message for the global chat
            POST /api/sign-in {"email", "password"}                       while the bot's signed out: sign it back in (see sign_in)
            POST /api/sign-in/code {"code"}                               its two-factor code, when it asks; POST /api/sign-in/stop {}: start over
        Only the dashboard's own page may do this: other sites in your browser can't send the JSON header without
        permission, and requests addressed to any other host name are refused."""
        origin = self.headers.get("Origin")
        origin_parts = urllib.parse.urlsplit(origin) if origin else None
        origin_ok = not origin or (origin_parts.scheme in ("http", "https") and origin_parts.netloc.lower() in {n.lower() for n in NAMES})
        attaching = self.path in ("/api/chat/attach", "/api/gallery/attach")
        ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        allowed_attach = ct in (GALLERY_TYPES if self.path == "/api/gallery/attach" else CHAT_TYPES)
        if (self.path not in ("/api/switch", "/api/social-settings", "/api/goal", "/api/make", "/api/hammers", "/api/pause", "/api/queue", "/api/profile", "/api/lock", "/api/sacrifice", "/api/step", "/api/looking", "/api/leaving",
                              "/api/claim", "/api/retry-now", "/api/restore", "/api/user-action", "/api/chat/attach", "/api/chat/send", "/api/chat/react",
                              "/api/gallery/attach", "/api/gallery/queue", "/api/gallery/item", "/api/gallery/control", "/api/gallery/list",
                              "/api/sign-in", "/api/sign-in/code", "/api/sign-in/stop") or not self.local_only()
                or (not allowed_attach if attaching else ct != "application/json") or not origin_ok):
            self.send_error(403)
            return
        if attaching:
            if self.path == "/api/gallery/attach":
                self.gallery_attach()
            else:
                self.chat_attach()
            return
        try:  # (a bio can be 244 emoji, a chat message 4,000 characters, a backup up to 2 MB, a gallery batch up to 10 MB)
            if self.path == "/api/restore":
                limit = 2_000_000
            elif self.path == "/api/gallery/queue":
                limit = 10_000_000
            elif self.path in ("/api/chat/send", "/api/gallery/item"):
                limit = 60000
            else:
                limit = 4000
            size = int(self.headers.get("Content-Length") or 0)
            if size < 0 or size > limit:
                self.send_error(413 if size > limit else 400)
                return
            request = json.loads(self.rfile.read(size))
        except ValueError:
            self.send_error(400)
            return
        request = request if isinstance(request, dict) else {}
        if self.path == "/api/restore":
            err = restore_backup(request)
            if err:
                self.send_error(400, err)
            else:
                self.answer_json({"ok": True, "settings": settings_view(bot.load_settings())})
            return
        if self.path == "/api/looking":  # nothing to save in overrides: just that someone's looking right now
            _touch_looking(request.get("tab"), alive=True)
            self.send_response(204)
            self.end_with_safe_headers()
            return
        if self.path == "/api/leaving":  # browser tab closed or reloading
            _touch_looking(request.get("tab"), alive=False, grace=5.0)
            self.send_response(204)
            self.end_with_safe_headers()
            return
        if self.path == "/api/profile":  # (its own file, not your settings, and it reads your live profile first: not behind the lock)
            self.save_change(request)
            return
        if self.path in ("/api/chat/send", "/api/chat/react"):
            self.chat_send(request)
            return
        if self.path.startswith("/api/gallery/"):
            self.gallery_post(request)
            return
        if self.path in ("/api/sign-in", "/api/sign-in/code", "/api/sign-in/stop"):
            self.sign_in(request)
            return
        if self.path == "/api/claim":
            self.claim(request)
            return
        if self.path == "/api/retry-now":
            self.retry_now()
            return
        if self.path == "/api/user-action":
            self.user_action(request)
            return
        with bot.editing(bot.OVERRIDES_FILE):  # one change at a time, the bot's included, so none undoes another
            self.save_change(request)

    def user_action(self, request):
        """POST /api/user-action {"handle": "alice", "action": "poke" | "friend"}: pokes or sends/accepts a friend
        request from the user search dropdown, updates state.json, and returns the refreshed status."""
        target = norm_handle(request.get("handle"))
        action = request.get("action")
        if not target or not HANDLE_RE.fullmatch(target) or action not in ("poke", "friend"):
            self.send_error(400)
            return
        st = bot.read_json(bot.STATE_FILE)
        if st.get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
            self.send_error(409)
            return
        idx = _social_index(st)
        now = time.time()
        if idx["me"] and target == idx["me"]:
            self.answer_json({"ok": False, "outcome": "self", "message": "Can't do that to yourself.", "status": _user_social_status(target, idx, now)}, 400)
            return
        site = browser.Site()
        if action == "poke":
            cur_status = _user_social_status(target, idx, now)
            if not cur_status["can_poke"]:
                self.answer_json({"ok": False, "outcome": "cooldown", "message": f"Can't poke ~{target} right now.", "status": cur_status})
                return
            poke_map = {}
            outcome = social.poke(site, target, poke_map)
            with bot.editing(bot.STATE_FILE):
                cur = bot.read_json(bot.STATE_FILE)
                if target in poke_map:
                    cur.setdefault("next_poke_at", {})[target] = poke_map[target]
                if outcome == "poked":
                    today(cur)["pokes"] += 1
                bot.write_json(bot.STATE_FILE, cur)
            messages = {
                "poked": f"Poked ~{target}.",
                "cooldown": f"Can't poke ~{target} right now (on cooldown).",
                "failed": f"Couldn't poke ~{target} right now.",
            }
            self.answer_json({"ok": outcome == "poked", "outcome": outcome, "message": messages.get(outcome, outcome),
                              "status": _user_social_status(target, _social_index(cur), time.time())})
            return
        cur_status = _user_social_status(target, idx, now)
        if cur_status["friend_state"] in ("friends", "pending", "declined"):
            messages = {
                "friends": f"Already friends with ~{target}.",
                "pending": f"Awaiting friend request from ~{target}.",
                "declined": f"~{target} declined a previous friend request.",
            }
            self.answer_json({"ok": False, "outcome": cur_status["friend_state"], "message": messages[cur_status["friend_state"]], "status": cur_status})
            return
        work_state = {
            "handle": st.get("handle"),
            "friends": list(listed(st.get("friends"))),
            "friend_requested": dict(bot.as_dict(st.get("friend_requested"))),
            "friend_declined": dict(bot.as_dict(st.get("friend_declined"))),
        }
        outcome = social.befriend(site, target, work_state)
        with bot.editing(bot.STATE_FILE):
            cur = bot.read_json(bot.STATE_FILE)
            cur_friends = list(listed(cur.get("friends")))
            cur_friends_low = {norm_handle(f) for f in cur_friends}
            for f in work_state.get("friends") or []:
                if (fh := norm_handle(f)) and fh not in cur_friends_low:
                    cur_friends.append(f)
                    cur_friends_low.add(fh)
            cur["friends"] = cur_friends
            cur_req = dict(bot.as_dict(cur.get("friend_requested")))
            cur_dec = dict(bot.as_dict(cur.get("friend_declined")))
            if target in (work_state.get("friend_requested") or {}):
                cur_req[target] = work_state["friend_requested"][target]
            else:
                for k in [k for k in cur_req if norm_handle(k) == target]:
                    cur_req.pop(k, None)
            if target in (work_state.get("friend_declined") or {}):
                cur_dec[target] = work_state["friend_declined"][target]
            cur["friend_requested"], cur["friend_declined"] = cur_req, cur_dec
            if outcome == "friend request sent":
                today(cur)["friend_requests"] += 1
            bot.write_json(bot.STATE_FILE, cur)
        ok = outcome in ("friend request sent", "accepted their friend request")
        self.answer_json({"ok": ok, "outcome": outcome, "message": f"~{target}: {outcome}.",
                          "status": _user_social_status(target, _social_index(cur), time.time())})

    def retry_now(self):
        """POST /api/retry-now {}: clears round/craft error backoff so crafting runs right away
        (still respecting the 5-second CRAFT_GAP between crafts and leaving poke timers intact)."""
        if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
            self.send_error(409)
            return
        with bot.editing(bot.STATE_FILE):
            st = bot.read_json(bot.STATE_FILE)
            st["craft_check_at"] = 0
            st["rest_until"] = 0
            st.pop("rounds_failed", None)
            st.pop("craft_error", None)
            st.pop("craft_failures", None)
            bot.write_json(bot.STATE_FILE, st)
        _invalidate_status()
        self.answer_json({"ok": True})

    def claim(self, request):
        """POST /api/claim {"action": "catchBeetle", "claimUBC", "junkFaucet" or "beetleHunt"}: its card, on manual, was
        clicked, so the bot does it once, within seconds (see bot.claim_now): a hunt is one hunt. Clicking again before
        it's done changes nothing. Answers {"claims"} (see claims_view); 409 while the bot's signed out."""
        action = request.get("action")
        if action not in bot.CLAIMS:
            self.send_error(400)
            return
        if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
            self.send_error(409)
            return
        with bot.editing(bot.CLAIM_FILE):
            if action not in bot.claims_waiting():
                bot.write_json(bot.CLAIM_FILE, {**bot.read_json(bot.CLAIM_FILE), action: {"asked_at": time.time()}})
        _invalidate_status()  # (the page's next look must show it waiting, not a second-old copy from before the click)
        self.answer_json({"claims": claims_view()})

    def save_change(self, request):
        """Makes the change a POST asks for (see do_POST), and answers with the settings as they are now."""
        if self.path == "/api/profile":
            if not (edit := profile_request(request)):
                self.send_error(400)
                return
            with bot.editing(bot.PROFILE_EDIT_FILE):
                bot.write_json(bot.PROFILE_EDIT_FILE, edit)  # the bot makes it on RemiliaNET within seconds (see bot.apply_profile_edit)
            self.answer_settings()
            return
        overrides = bot.read_json(bot.OVERRIDES_FILE)
        if self.path == "/api/social-settings":
            kind = request.get("kind")
            if kind == "poke":
                bot.write_json(bot.OVERRIDES_FILE, {**overrides, "poke_settings": sanitize_poke_settings(request)})
                self.answer_settings()
                return
            if kind == "friend":
                bot.write_json(bot.OVERRIDES_FILE, {**overrides, "friend_settings": sanitize_friend_settings(request)})
                with bot.editing(bot.STATE_FILE):
                    st = bot.read_json(bot.STATE_FILE)
                    if st.get("accept_check_at"):
                        st["accept_check_at"] = 0
                        bot.write_json(bot.STATE_FILE, st)
                self.answer_settings()
                return
            self.send_error(400)
            return
        if self.path == "/api/switch":
            action, auto = request.get("action"), request.get("auto")
            if not isinstance(action, str) or action not in SWITCHES or not isinstance(auto, bool):
                self.send_error(400)
                return
            grp = SWITCHES[action]
            if not isinstance(overrides.get(grp), dict):
                overrides[grp] = {}
            overrides[grp][action] = auto
            if action == "pokes" and auto:
                with bot.editing(bot.STATE_FILE):
                    st = bot.read_json(bot.STATE_FILE)
                    st.pop("rest_until", None)
                    cur_slot = st.get("next_slot_at")
                    st["next_slot_at"] = min(cur_slot, time.time()) if bot.is_number(cur_slot) else time.time()
                    bot.write_json(bot.STATE_FILE, st)
            elif action == "friend_requests" and auto:
                with bot.editing(bot.STATE_FILE):
                    st = bot.read_json(bot.STATE_FILE)
                    st.pop("rest_until", None)
                    st["accept_check_at"] = 0
                    pokes_on = (overrides.get("social") or {}).get("pokes") is not False
                    if not pokes_on:
                        cur_slot = st.get("next_slot_at")
                        st["next_slot_at"] = min(cur_slot, time.time()) if bot.is_number(cur_slot) else time.time()
                    bot.write_json(bot.STATE_FILE, st)
        elif self.path == "/api/hammers":
            order, limits, timing, off = request.get("order"), request.get("limits"), request.get("timing", True), request.get("off", [])
            if (not isinstance(order, list) or sorted(map(str, order)) != sorted(bot.HAMMERS) or not isinstance(limits, dict)
                    or set(limits) - set(bot.HAMMERS) or not all(type(v) is int and 5 <= v <= 95 for v in limits.values()) or not isinstance(timing, bool)
                    or not isinstance(off, list) or not set(map(str, off)) <= set(bot.HAMMERS)):
                self.send_error(400)
                return
            overrides["hammers"] = {"order": order, "limits": limits, "timing": timing, "off": sorted(set(off))}
        elif self.path == "/api/pause":
            task, paused = request.get("task"), request.get("paused")
            has_task = isinstance(overrides.get("make"), dict) if task == "make" else bool(overrides.get("goal"))
            if task not in ("make", "quest") or not isinstance(paused, bool) or not has_task:
                self.send_error(400)
                return
            if task == "make":
                overrides["make"]["paused"] = paused
            else:
                overrides["goal_paused"] = paused
            if not paused:
                pause_other(overrides, task)
        elif self.path == "/api/lock":
            key, locked = request.get("key"), request.get("locked")
            kept = [k for k in overrides.get("locked") or [] if isinstance(k, str) and k != key]
            if not (isinstance(key, str) and ITEM_KEY.match(key) and isinstance(locked, bool)) or (locked and len(kept) >= MAX_LOCKED):
                self.send_error(400)
                return
            overrides["locked"] = kept + [key] if locked else kept
        elif self.path == "/api/sacrifice":
            beetle = request.get("beetle")
            if beetle not in (bot.SACRIFICE, "auto", bot.PURPLE):
                self.send_error(400)
                return
            if beetle == "auto":
                overrides.pop("sacrifice", None)
            else:
                overrides["sacrifice"] = beetle
        elif self.path == "/api/step":
            if not pick_for_step(overrides, request):
                self.send_error(400)
                return
        elif self.path == "/api/queue":
            if not edit_queue(overrides, request):
                self.send_error(400)
                return
        elif self.path == "/api/make":
            keys, recipe = request.get("keys"), request.get("recipe")
            if keys is None:
                overrides.pop("make", None)
                next_in_line(overrides, "make")
            else:
                make = make_request(keys, recipe)
                if not make:
                    self.send_error(400)
                    return
                start_task(overrides, "make", make)
        else:
            quest, again = request.get("quest"), request.get("again", False)
            if quest is not None and (not isinstance(quest, str) or quest not in quests.GOALS) or not isinstance(again, bool):
                self.send_error(400)
                return
            if quest is None:
                set_goal(overrides, None)
                next_in_line(overrides, "quest")
            else:
                start_task(overrides, "quest", {"quest": quest, "again": again})
        bot.write_json(bot.OVERRIDES_FILE, overrides)
        craft_switch = self.path == "/api/switch" and request.get("action") in ("junk_cubes", "tin_hammer")
        if craft_switch or self.path in ("/api/hammers", "/api/pause", "/api/lock", "/api/sacrifice", "/api/step", "/api/queue", "/api/make", "/api/goal"):
            with bot.editing(bot.STATE_FILE):
                st = bot.read_json(bot.STATE_FILE)
                changed_state = False
                if isinstance(st.get("craft_check_at"), (int, float)) and st["craft_check_at"] > time.time():
                    st["craft_check_at"] = 0
                    changed_state = True
                if st.pop("craft_error", None) is not None or st.pop("craft_failures", None) is not None:
                    changed_state = True
                if st.pop("rounds_failed", None) is not None or (isinstance(st.get("rest_until"), (int, float)) and st["rest_until"] > time.time()):
                    st["rest_until"] = 0
                    changed_state = True
                if changed_state:
                    bot.write_json(bot.STATE_FILE, st)
        self.answer_settings()

    def _stream_upload(self, dest, name, size, check_head=None):
        """Streams size bytes from self.rfile into a .part file and atomically renames it into dest/name."""
        part = dest / f"{name}.part"
        part.touch()
        left = size
        head = bytearray()
        try:
            with open(part, "wb") as f:
                while left and (chunk := self.rfile.read(min(left, 1 << 20))):
                    if check_head is not None and len(head) < 512:
                        head.extend(chunk[: 512 - len(head)])
                    f.write(chunk)
                    left -= len(chunk)
            if left or (check_head is not None and not check_head(bytes(head))):
                part.unlink(missing_ok=True)
                self.send_error(400)
                return False
            part.rename(dest / name)
            return True
        except Exception:
            part.unlink(missing_ok=True)
            raise

    def chat_attach(self):
        """POST /api/chat/attach, with a picture or video as the body (sent as its type: image/png, video/mp4...): kept for a
        chat message until the bot sends it. Answers {"id"}, for /api/chat/send."""
        ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext, most = CHAT_TYPES[ct]
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = 0
        if not 0 < size <= most * 1024 * 1024:
            self.send_error(413 if size else 400)
            return
        bot.CHAT_FILES.mkdir(parents=True, exist_ok=True)
        with _chat_attach_lock:
            waiting = list(bot.CHAT_FILES.iterdir())
            for old in waiting:
                try:
                    if time.time() - old.stat().st_mtime > CHAT_FILE_KEPT:  # attached, but never sent
                        old.unlink(missing_ok=True)
                except OSError:
                    pass
            if sum(1 for _ in bot.CHAT_FILES.iterdir()) >= CHAT_FILES_MAX:
                self.send_error(429)
                return
            name = secrets.token_hex(12) + ext
            (bot.CHAT_FILES / f"{name}.part").touch()
        if not self._stream_upload(bot.CHAT_FILES, name, size):
            return
        self.answer_json({"id": name})

    def chat_send(self, request):
        """POST /api/chat/send {"text", "attachments": [ids from /api/chat/attach], "reply_to": a message id or null}: a
        message for the global chat, which the bot sends within seconds (see chat.send_chat). Answers {"id"}."""
        item = react_request(request) if self.path == "/api/chat/react" else chat_request(request)
        if not item:
            self.send_error(400)
            return
        if not bot.enqueue_message(item, path=bot.CHAT_OUT_FILE, queue_max=CHAT_QUEUE_MAX):
            self.send_error(429)
            return
        self.answer_json({"id": item["id"]})

    def gallery_attach(self):
        """POST /api/gallery/attach with raw image/video bytes; stores in GALLERY_FILES and returns {"id", "media_type", "size", "thumb"}."""
        if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
            self.send_error(409)
            return
        ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext, most = GALLERY_TYPES[ct]
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = 0
        if not 0 < size <= most * 1024 * 1024:
            self.send_error(413 if size else 400)
            return
        if relay.active() and size > GALLERY_FILE_MAX_RELAY:
            self.send_error(413, "Companion mode currently supports uploads up to 10.8 MB")
            return
        bot.clean_orphaned_gallery_files()
        bot.GALLERY_FILES.mkdir(parents=True, exist_ok=True)
        with _gallery_attach_lock:
            now = time.time()
            for existing in list(bot.GALLERY_FILES.iterdir()):
                try:
                    st = existing.stat()
                    if existing.name.endswith(".part") and now - st.st_mtime > 3600:
                        existing.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                free_bytes = shutil.disk_usage(bot.GALLERY_FILES).free
                if free_bytes < size + getattr(bot, "GALLERY_DISK_FREE_MIN", 100 * 1024 * 1024):
                    self.send_error(429)
                    return
            except OSError:
                pass
            name = secrets.token_hex(12) + ext
            (bot.GALLERY_FILES / f"{name}.part").touch()

        def _check_gallery_head(head):
            if looks_like_html(head):
                return False
            if ct.startswith("image/") and image_type(head) not in bot.GALLERY_IMAGE_TYPES:
                return False
            return True

        if not self._stream_upload(bot.GALLERY_FILES, name, size, check_head=_check_gallery_head):
            return
        raw_fn = urllib.parse.unquote(self.headers.get("X-Filename") or "").strip()
        filename = Path(raw_fn).name[:180] if raw_fn else name
        self.answer_json({
            "id": name,
            "filename": filename,
            "media_type": "video" if ct.startswith("video/") else "image",
            "size": size,
            "thumb": f"/gallery-art/{name}",
        })

    def gallery_post(self, request):
        """Handles Gallery batch queue creation, per-item edits/retries/removals, batch controls, and list creation."""
        if self.path == "/api/gallery/list":
            if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
                self.send_error(409)
                return
            title = str(request.get("title") or "").strip()
            is_private = request.get("is_private")
            if not (1 <= len(title) <= 100) or (is_private is not None and not isinstance(is_private, bool)):
                self.send_error(400)
                return
            st, _, data = browser.Site().signed_api_full("POST", "/booru/lists", {"title": title, "is_private": bool(is_private)}, timeout=20)
            if st not in (200, 201) or not isinstance(data, dict):
                self.send_error(st if 400 <= st < 500 else 502)
                return
            with _cache_lock:
                _gallery_lists_cache.clear()
            list_id = data.get("id") or data.get("list_id")
            if list_id is None and isinstance(data.get("list"), dict):
                list_id = data["list"].get("id")
            self.answer_json({
                "ok": True,
                "list": {"id": list_id, "title": title, "is_private": bool(is_private)},
                "lists": gallery_lists(fresh=True)["lists"],
            })
            return

        if self.path == "/api/gallery/queue":
            if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
                self.send_error(409)
                return
            raw_items = request.get("items")
            if not isinstance(raw_items, list) or len(raw_items) < 1:
                self.send_error(400)
                return
            if bot.GALLERY_QUEUE_MAX is not None and len(raw_items) > bot.GALLERY_QUEUE_MAX:
                self.send_error(400)
                return
            with bot.editing(bot.GALLERY_QUEUE_FILE):
                doc = bot.load_gallery_queue()
                if "gap" in request:
                    raw_gap = request.get("gap")
                    if not isinstance(raw_gap, (int, float)) or isinstance(raw_gap, bool):
                        self.send_error(400)
                        return
                    doc["config"]["gap"] = bot.clamp_gap(raw_gap)
                if "skip_duplicates" in request:
                    if not isinstance(request.get("skip_duplicates"), bool):
                        self.send_error(400)
                        return
                    doc["config"]["skip_duplicates"] = request["skip_duplicates"]
                existing_files = {q.get("file") for q in doc["queue"]}
                added = []
                for raw in raw_items:
                    item = _sanitize_gallery_item(raw, default_skip=doc["config"]["skip_duplicates"])
                    if not item or item["file"] in existing_files:
                        self.send_error(400)
                        return
                    existing_files.add(item["file"])
                    added.append(item)
                if bot.GALLERY_QUEUE_MAX is not None and len(doc["queue"]) + len(added) > bot.GALLERY_QUEUE_MAX:
                    self.send_error(429)
                    return
                doc["queue"].extend(added)
                if isinstance(request.get("paused"), bool):
                    doc["config"]["paused"] = request["paused"]
                elif request.get("unpause", True):
                    doc["config"]["paused"] = False
                    doc["paused_reason"] = None
                bot.write_json(bot.GALLERY_QUEUE_FILE, doc)
            _invalidate_status()
            self.answer_json({"ok": True, "added": len(added), "gallery": gallery_view()})
            return

        if self.path == "/api/gallery/item":
            op, item_id = request.get("op"), request.get("id")
            if op not in ("edit", "remove", "retry", "move") or not isinstance(item_id, str) or not item_id:
                self.send_error(400)
                return
            with bot.editing(bot.GALLERY_QUEUE_FILE):
                doc = bot.load_gallery_queue()
                q_idx = next((i for i, q in enumerate(doc["queue"]) if q.get("id") == item_id), None)
                if op == "remove":
                    if q_idx is not None:
                        if doc["queue"][q_idx].get("state") == "posting":
                            self.send_error(409)
                            return
                        removed = doc["queue"].pop(q_idx)
                        _unlink_unreferenced_gallery_file(doc, removed.get("file"))
                    elif item_id in doc["results"]:
                        removed = doc["results"].pop(item_id)
                        _unlink_unreferenced_gallery_file(doc, removed.get("file"))
                    else:
                        self.send_error(404)
                        return
                elif op == "edit":
                    if q_idx is None:
                        self.send_error(404)
                        return
                    cur = doc["queue"][q_idx]
                    if cur.get("state") in ("uploading", "posting"):
                        self.send_error(409)
                        return
                    mtype = cur.get("media_type") or "image"
                    itype = request.get("image_type") if ("image_type" in request and mtype == "image") else cur.get("image_type", "")
                    if mtype == "image" and itype not in bot.VALID_IMAGE_TYPES:
                        self.send_error(400)
                        return
                    rating = request.get("rating", cur.get("rating", "s"))
                    if rating not in bot.VALID_RATINGS:
                        self.send_error(400)
                        return
                    if "list_id" in request:
                        lid = request["list_id"]
                        if lid is not None and not (type(lid) is int and lid > 0):
                            self.send_error(400)
                            return
                        cur["list_id"] = lid
                    if "source" in request:
                        cur["source"] = str(request["source"] or "").strip()[:500]
                    if "description" in request:
                        cur["description"] = str(request["description"] or "").strip()[:2000]
                    cur["image_type"] = itype if mtype == "image" else ""
                    cur["rating"] = rating
                    if "tags" in request or "image_type" in request:
                        cur["tags"] = _sanitize_gallery_tags(request.get("tags", cur.get("tags")), media_type=mtype, image_type=cur["image_type"])
                elif op == "retry":
                    if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
                        self.send_error(409)
                        return
                    res = doc["results"].get(item_id)
                    if not res or not res.get("file") or not (bot.GALLERY_FILES / res["file"]).is_file():
                        self.send_error(404)
                        return
                    if bot.GALLERY_QUEUE_MAX is not None and len(doc["queue"]) >= bot.GALLERY_QUEUE_MAX:
                        self.send_error(429)
                        return
                    doc["results"].pop(item_id, None)
                    requeued = _sanitize_gallery_item({
                        "file": res["file"],
                        "filename": res.get("filename"),
                        "image_type": res.get("image_type") or "",
                        "rating": res.get("rating") or "s",
                        "tags": res.get("tags") or [],
                        "source": res.get("source") or "",
                        "description": res.get("description") or "",
                        "list_id": res.get("list_id"),
                    }, default_skip=doc["config"]["skip_duplicates"])
                    if not requeued:
                        self.send_error(404)
                        return
                    doc["queue"].append(requeued)
                    doc["config"]["paused"] = False
                    doc["paused_reason"] = None
                elif op == "move":
                    if q_idx is None:
                        self.send_error(404)
                        return
                    direction = request.get("to")
                    active_head = bool(doc["queue"] and doc["queue"][0].get("state") in ("uploading", "posting"))
                    min_idx = 1 if active_head else 0
                    if q_idx < min_idx:
                        self.send_error(409)
                        return
                    if direction == "top":
                        target_idx = min_idx
                    elif direction == "up":
                        target_idx = max(min_idx, q_idx - 1)
                    elif direction == "down":
                        target_idx = min(len(doc["queue"]) - 1, q_idx + 1)
                    else:
                        self.send_error(400)
                        return
                    item = doc["queue"].pop(q_idx)
                    doc["queue"].insert(target_idx, item)
                bot.write_json(bot.GALLERY_QUEUE_FILE, doc)
            _invalidate_status()
            self.answer_json({"ok": True, "gallery": gallery_view()})
            return

        if self.path == "/api/gallery/control":
            op = request.get("op")
            with bot.editing(bot.GALLERY_QUEUE_FILE):
                doc = bot.load_gallery_queue()
                if "gap" in request:
                    raw_gap = request.get("gap")
                    if not isinstance(raw_gap, (int, float)) or isinstance(raw_gap, bool):
                        self.send_error(400)
                        return
                    doc["config"]["gap"] = bot.clamp_gap(raw_gap)
                if "skip_duplicates" in request:
                    if not isinstance(request.get("skip_duplicates"), bool):
                        self.send_error(400)
                        return
                    doc["config"]["skip_duplicates"] = request["skip_duplicates"]
                if "paused" in request:
                    if not isinstance(request.get("paused"), bool):
                        self.send_error(400)
                        return
                    paused = request["paused"]
                    doc["config"]["paused"] = paused
                    if not paused:
                        doc["paused_reason"] = None
                        for q in doc["queue"]:
                            if q.get("state") == "paused":
                                q["state"] = "cooldown" if q.get("upload_token") else "queued"
                                q["error"] = None
                if op == "retry_failed":
                    if bot.read_json(bot.STATE_FILE).get("needs_login") or (not relay.active() and not browser.COOKIES_FILE.exists()):
                        self.send_error(409)
                        return
                    failed_ids = [rid for rid, r in list(doc["results"].items()) if r.get("ok") is not True and r.get("file") and (bot.GALLERY_FILES / r["file"]).is_file()]
                    existing_files = {q.get("file") for q in doc["queue"]}
                    for rid in failed_ids:
                        if bot.GALLERY_QUEUE_MAX is not None and len(doc["queue"]) >= bot.GALLERY_QUEUE_MAX:
                            break
                        res = doc["results"][rid]
                        if res["file"] in existing_files:
                            doc["results"].pop(rid, None)
                            continue
                        requeued = _sanitize_gallery_item(res, default_skip=doc["config"]["skip_duplicates"])
                        if requeued:
                            doc["results"].pop(rid, None)
                            existing_files.add(res["file"])
                            doc["queue"].append(requeued)
                    doc["config"]["paused"] = False
                    doc["paused_reason"] = None
                elif op == "clear_done":
                    for rid in [rid for rid, r in doc["results"].items() if r.get("ok") is True]:
                        removed = doc["results"].pop(rid)
                        _unlink_unreferenced_gallery_file(doc, removed.get("file"))
                elif op == "clear_results":
                    old_res = list(doc["results"].values())
                    doc["results"] = {}
                    for r in old_res:
                        _unlink_unreferenced_gallery_file(doc, r.get("file"))
                elif op == "clear_queue":
                    kept = [q for q in doc["queue"] if q.get("state") == "posting"]
                    dropped = [q for q in doc["queue"] if q.get("state") != "posting"]
                    doc["queue"] = kept
                    for q in dropped:
                        _unlink_unreferenced_gallery_file(doc, q.get("file"))
                    if not doc["queue"]:
                        doc["paused_reason"] = None
                elif op is not None:
                    self.send_error(400)
                    return
                bot.write_json(bot.GALLERY_QUEUE_FILE, doc)
            _invalidate_status()
            self.answer_json({"ok": True, "gallery": gallery_view()})
            return

    def sign_in(self, request):
        """From the sign-in page, while the bot's signed out (it leaves its browser alone then):
            POST /api/sign-in {"email", "password"}   signs the bot in to RemiliaNET, in the background (about half a
                                                      minute); answers {"started": true, "attempt"}. GET /api/sign-in says how it's going.
            POST /api/sign-in/code {"code"}           the two-factor code, once it says "step": "code"
            POST /api/sign-in/stop {}                 stops it (to start over)
        The password and code go straight to the bot's browser, and are never saved. 409: not now (signed in already, a
        sign-in's under way, or it isn't waiting for a code)."""
        if self.path == "/api/sign-in/code":
            code = re.sub(r"[\s-]", "", str(request.get("code") or ""))
            if not CODE.fullmatch(code):
                self.send_error(400)
                return
            with _sign_in_lock:
                if not (_sign_in["running"] and _sign_in["step"] == "code") or not tell_sign_in({"code": code}):
                    self.send_error(409)
                    return
                _sign_in.update(step="checking", error=None, at=time.time())
            self.answer_json({"ok": True})
            return
        if self.path == "/api/sign-in/stop":
            with _sign_in_lock:
                if _sign_in["running"]:
                    _sign_in.update(stopped=True, step=None, error=None, at=time.time())
                    tell_sign_in({"stop": True})
            self.answer_json({"ok": True})
            return
        email, password = request.get("email"), request.get("password")
        if not (isinstance(email, str) and 0 < len(email.strip()) <= 254 and isinstance(password, str) and 0 < len(password) <= 1024):
            self.send_error(400)
            return
        with _sign_in_lock:
            if _sign_in["running"] or not browser.signed_out():
                self.send_error(409)
                return
            attempt = int(time.time() * 1000)
            _sign_in.update(running=True, step=None, error=None, attempt=attempt, stopped=False, at=time.time())
        threading.Thread(target=run_sign_in, args=(email.strip(), password), daemon=True).start()
        _invalidate_status()
        self.answer_json({"started": True, "attempt": attempt})

    def relay_media(self, media_id):
        """GET /rmedia/<id>: a video from RemiliaNET's chat (they're public), passed through as it comes, a part at a time
        when the page's player asks for one, so it plays and skips ahead without being kept here."""
        asked = self.headers.get("Range")
        headers = {"User-Agent": bot.USER_AGENT, **({"Range": asked} if asked and re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", asked) else {})}
        started = False
        if relay.active() and (h := _relay_handle()):
            st, resp_hdrs, raw, cf, err = relay.request(h, "GET", f"{bot.SITE}/media/{media_id}", headers=headers, timeout=20)
            if cf or err or st not in (200, 206):
                self.send_error(416 if st == 416 else 404 if st == 404 else 502)
                return
            lower_hdrs = {str(k).lower(): v for k, v in resp_hdrs.items()}
            kind = str(lower_hdrs.get("content-type") or "").split(";")[0].strip().lower()
            if not (kind.startswith("video/") or kind == "application/octet-stream"):
                self.send_error(404)
                return
            self.send_response(st)
            self.send_header("Content-Type", kind if kind.startswith("video/") else "video/mp4")
            self.send_header("Content-Length", str(len(raw)))
            for name in ("Content-Range", "Accept-Ranges"):
                if lower_hdrs.get(name.lower()):
                    self.send_header(name, lower_hdrs[name.lower()])
            self.send_header("Cache-Control", "max-age=86400")
            self.end_with_safe_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{bot.SITE}/media/{media_id}", headers=headers), timeout=20) as r:
                kind = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if not (kind.startswith("video/") or kind == "application/octet-stream"):  # (some come as a plain file: still a video)
                    self.send_error(404)
                    return
                self.send_response(r.status)
                started = True
                self.send_header("Content-Type", kind if kind.startswith("video/") else "video/mp4")  # (the player works out which kind from the file)
                for name in ("Content-Length", "Content-Range", "Accept-Ranges"):
                    if r.headers.get(name):
                        self.send_header(name, r.headers[name])
                self.send_header("Cache-Control", "max-age=86400")
                self.end_with_safe_headers()
                while chunk := r.read(1 << 16):
                    self.wfile.write(chunk)
        except urllib.error.HTTPError as e:
            self.send_error(416 if e.code == 416 else 404)
        except (OSError, http.client.HTTPException, ValueError):
            if not started:
                self.send_error(502)  # RemiliaNET didn't answer
            # (else the page stopped watching part way: nothing more to send)

    def answer_json(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_with_safe_headers()
        self.wfile.write(body)

    def answer_settings(self):
        """After a change: the settings as they are now."""
        _invalidate_status()  # the page asks for the status straight after: it must show this change, not a second-old copy
        self.answer_json({"settings": settings_view(bot.load_settings())})

    def log_message(self, *args):
        pass  # keep the log for the bot


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"RemiDex dashboard: port {PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
