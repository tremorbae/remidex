"""Pokes, friend requests, the activity feed, and looking at profiles."""

import collections
import hashlib
import http.client
import json
import random
import socket
import sqlite3
import threading
import time
import urllib.parse
import urllib.request

import store
from remidex.core import (
    APP_DIR,
    DASH_DIR,
    DELAY,
    FEED_US_FILE,
    ICONS_PER_RUN,
    PEOPLE_PICS,
    REMICAST_FILE,
    SHARED_DIR,
    SITE,
    STATE_FILE,
    USER_AGENT,
    VIEWS_KEPT,
    as_dict,
    editing,
    homes,
    http_error,
    log,
    norm_handle,
    parse_user,
    read_json,
    save_state,
    today,
    user_handle,
    write_json,
)
from remidex.state import read_notes, save_picture


FEED_URL = SITE + "/api/activityFeed"
STREAM_URL = SITE + "/api/streaming/status/stream"
EVERYONE_FILE = APP_DIR / "everyone.json"  # everyone discovered so far, and who has been crawled
PROFILE_EDIT_FILE = APP_DIR / "profile_edit.json"  # a profile change asked for on the dashboard, and how making it went
MY_ACHIEVEMENTS_FILE = DASH_DIR / "remilia_achievements.json"  # your RemiliaNET achievements, as your profile shows them
MY_PROFILE_FILE = DASH_DIR / "profile.json"  # your RemiliaNET bio and top 5 friends, for the dashboard's profile card
ACHIEVEMENT_LIST_FILE = DASH_DIR / "achievement_catalog.json"  # every achievement seen on anyone's profile: the site has no list
VIEWS_CHECK = 5 * 60  # how often to fetch who viewed your profile, for the dashboard
# Notifications kept for the dashboard's activity, besides page views: who poked you, sent you a friend request or accepted yours.
SOCIAL_NOTES = ("poke", "friend_request", "friend_accept")
# The dashboard's all-time counts, from notifications: (file, which kind, the history's counter).
COUNTED = (("views.json", "page_view", "viewed_you"), ("social.json", "poke", "pokes_received"))
COOLDOWN = 24 * 3600
FRIENDS_REFRESH = 3600  # re-fetch the friend list at least this often, to pick up new friends (and see who accepted a request)
FAILED_RETRY = 6 * 3600
UNKNOWN_COOLDOWN_RETRY = 3600
RATE_LIMIT_BACKOFF = 10
MAX_RETRIES = 3
FEED_IDLE_TIMEOUT = 300  # reconnect if the feed sends nothing for this long
FEED_RECONNECT = 10
# One poke at a time, around the clock: friends whose cooldown is up first, then everyone else.
# How far apart they are: see settings.POKE_GAP (in rounds: POKES_PER_SESSION, then SESSION_REST).
MAX_TRIES_PER_SLOT = 5  # people found to be on cooldown don't use up a slot; try this many in a row at most
DISCOVER_BELOW = 50  # look for more people when fewer than this many non-friends are due
CRAWL_PAGES_PER_RUN = 20  # friend-list pages read per look, to find more people
CRAWL_MAX_PAGES_PER_USER = 4  # first 200 friends of each person is plenty to keep discovering
ACCEPT_PER_RUN = 20  # friend requests accepted per look (see accept_requests)
ASK_AGAIN = 24 * 3600  # with pokes on manual, friend requests go out on their own: look at each person once a day at most
REMILIA_FEED_FILE = SHARED_DIR / "remilia_activity.json"  # RemiliaNET's newest activity, for the dashboard (the same for everyone)
FEED_SHOWN = 60  # events kept for it
VIEWS_LOGGED_EVERY = 3600  # the bot's own profile views go in the log as one line this often at most (they were most of it)
_VIEWS = {"n": 0, "since": 0.0}
_DISCOVER_UNTIL = {"at": 0.0}  # cooldown after HTTP 429 in discover()
MAX_EVERYONE = 5000  # cap everyone.json growth


def cache_profile_views(site, state):
    """Saves, for the dashboard, who has viewed your profile (views.json), and who has poked you, sent you a friend
    request or accepted yours (social.json), from your notifications. Only reads them: nothing is marked as read.
    Also keeps each person's profile picture, and your RemiliaNET achievements, bio and top 5 friends.

    The site starts a new notification when someone comes back later (repeat views soon after just raise its count),
    and reading your notifications on the site touches every one of them. So each notification is kept by its id,
    timed when it started, or when the bot saw its count go up, never by when it was read."""
    if time.time() < state.get("views_check_at", 0):
        return
    state["views_check_at"] = time.time() + VIEWS_CHECK
    fetched = 0
    for kinds, file in ((("page_view",), "views.json"), (SOCIAL_NOTES, "social.json")):
        existing = read_json(DASH_DIR / file)
        saved = {v["id"]: v for v in existing.get("notes", []) if isinstance(v, dict) and v.get("id")}
        seeded = set(existing.get("seeded") or [])
        if existing.get("fetched_at") and not seeded:
            seeded.update(v.get("type", "page_view") for v in saved.values())
        ok_all = True
        for kind in kinds:
            is_first = kind not in seeded and not any(v.get("type", "page_view") == kind for v in saved.values())
            if read_notes(site, kind, saved, first=is_first):
                seeded.add(kind)
            else:
                ok_all = False
        if not ok_all and not saved and not seeded:
            continue
        for counted_file, kind, counter in COUNTED:  # views of your profile and pokes you've received, all time
            if file == counted_file:
                try:
                    store.record_views([(f"{kind} {v['id']}" if kind == "poke" else v["id"], int(v.get("count") or 1), v.get("at"))
                                        for v in saved.values() if v.get("type", "page_view") == kind], counter)
                except sqlite3.Error as e:
                    log(f"History: couldn't count {counter.replace('_', ' ')} ({e}).")
        newest = []
        for kind in kinds:  # the newest of each kind
            newest += sorted((v for v in saved.values() if v.get("type", "page_view") == kind), key=lambda v: -v["at"])[:VIEWS_KEPT]
        for note in sorted(newest, key=lambda v: -v["at"]):
            if fetched >= ICONS_PER_RUN:
                break
            fetched += save_picture(site, note["handle"], note.get("pfpUrl"))
        write_json(DASH_DIR / file, {"notes": newest, "seeded": sorted(seeded), "fetched_at": time.time()})
    status, profile = look_up(site, state["handle"]) if state.get("handle") else (0, None)
    user = (profile or {}).get("user") if status == 200 else None
    if isinstance(user, dict):  # your own achievements, and which you picked to show on your profile, in that order
        write_json(MY_ACHIEVEMENTS_FILE, {"all": user.get("allAchievements") or [], "shown": [as_dict(a).get("id") for a in user.get("achievementsDisplayed") or []],
                                          "friends": user.get("friendCount"), "fetched_at": time.time()})
        top = []
        for f in user.get("friendsDisplayed") or []:
            if info := parse_user(f):
                h, name, pfp = info
                top.append({"handle": h, "name": name, "pfpUrl": pfp})
        top = top[:5]
        write_json(MY_PROFILE_FILE, {"bio": user.get("bio") or "", "name": user.get("display_name") or user.get("displayName"), "fetched_at": time.time(),
                                     "top_friends": [{"handle": f["handle"], "name": f["name"]} for f in top]})
        for f in top:
            save_picture(site, f["handle"], f.get("pfpUrl"))
    save_achievement_list()


def friends_page(body):
    """One page of someone's friend list, as the site answers it: (their handles, whether there's another page).
    Entries of another shape are skipped."""
    body = as_dict(body)
    global_users = as_dict(as_dict(body.get("global")).get("users"))
    handles = []
    for f in body.get("friends") or []:
        if not isinstance(f, dict):
            continue
        u = as_dict(f.get("user")) or as_dict(global_users.get(str(f.get("userId"))))
        if h := user_handle(u):
            handles.append(h)
    return handles, bool(as_dict(body.get("pagination")).get("hasMore"))


def fetch_friends(site, handle):
    friends = []
    call = getattr(site, "signed_api", site.api)
    for page in range(1, 1000):
        if page > 1:
            site.wait(DELAY)
        query = urllib.parse.urlencode({"username": handle, "page": page, "limit": 50})
        status, body = 0, None
        for attempt in range(3):
            status, body = call("GET", f"/api/profile/friends?{query}")
            if status != 429 or attempt == 2:
                break
            site.wait(RATE_LIMIT_BACKOFF)
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"could not load friends page {page} (HTTP {status})")
        handles, more = friends_page(body)
        friends += handles
        if not more or not handles:
            return friends
    raise RuntimeError("friend list never ended")


def poke(site, friend, next_poke_at):
    """Returns "poked", "cooldown" or "failed", and records when the friend can next be poked."""
    quoted = urllib.parse.quote(friend, safe="")
    for attempt in range(MAX_RETRIES + 1):
        status, body = site.api("POST", f"/api/users/{quoted}/poke")
        if 200 <= status < 300:
            soft_err = isinstance(body, dict) and (
                body.get("success") is False
                or body.get("ok") is False
                or (isinstance(body.get("error"), str) and bool(body["error"].strip()))
            )
            if soft_err:
                log(f"~{friend}: failed with soft error ({http_error(status, body)})")
                return "failed"
            next_poke_at[friend] = time.time() + COOLDOWN + 5
            return "poked"

        if status == 401 and attempt < MAX_RETRIES:
            site._check_reason = f"poke({friend}) HTTP 401"
            try:
                site.restore_sign_in()
            finally:
                site._check_reason = None
            continue
        if status == 429:
            # Either this friend's 24h cooldown or a general rate limit; check once without amplifying 429s.
            profile_status, profile = look_up(site, friend)
            viewer = as_dict(as_dict(profile).get("viewerContext"))
            if profile_status == 200 and viewer.get("canPoke") is False:
                remaining = viewer.get("pokeCooldownSeconds") or 0
                next_poke_at[friend] = time.time() + (min(remaining, COOLDOWN) + 5 if remaining > 0 else UNKNOWN_COOLDOWN_RETRY)
                return "cooldown"
            if profile_status not in (0, 403, 429) and attempt == 0:
                site.wait(RATE_LIMIT_BACKOFF)
                continue
            log(f"~{friend}: rate limited (HTTP 429); backing off. [{http_error(status, body)}]")
            next_poke_at[friend] = time.time() + 300
            return "failed"

        diag = getattr(site, "last_diag", None)
        extra = f" via={diag['via']} auth={diag.get('auth_src') or 'none'}{'(expired)' if diag.get('auth_expired') else ''}" if isinstance(diag, dict) and diag.get("via") else ""
        log(f"~{friend}: failed with {http_error(status, body)}{extra}")
        cf_hit = status == 403 and isinstance(body, dict) and bool(body.get("cf_challenge"))
        if status != 0 and not cf_hit:
            next_poke_at[friend] = time.time() + FAILED_RETRY
        return "failed"


def look_up(site, handle):
    """Their profile: (HTTP status, body, or None if the answer isn't a profile). Notes the achievements on it (see
    note_achievements)."""
    status, profile = site.api("GET", f"/api/profile/~{urllib.parse.quote(handle, safe='')}")
    profile = profile if isinstance(profile, dict) else None
    if status == 200:
        note_achievements(profile)
    return status, profile


_ACHIEVEMENTS = {"list": None, "changed": False}


def note_achievements(profile):
    """Adds the achievements on a profile to the list of every achievement seen (RemiliaNET publishes no list of them),
    for the dashboard to show which you don't have yet. Saved by save_achievement_list."""
    if _ACHIEVEMENTS["list"] is None:
        _ACHIEVEMENTS["list"] = read_json(ACHIEVEMENT_LIST_FILE).get("achievements", {})
    user = profile.get("user") if isinstance(profile, dict) else None
    for a in (user.get("allAchievements") if isinstance(user, dict) else None) or []:
        if isinstance(a, dict) and isinstance(a.get("id"), int):
            entry = {k: a.get(k) for k in ("id", "title", "description", "grantMessage", "season", "ownershipPercentage", "type")}
            if _ACHIEVEMENTS["list"].get(str(a["id"])) != entry:
                _ACHIEVEMENTS["list"][str(a["id"])] = entry
                _ACHIEVEMENTS["changed"] = True


def save_achievement_list():
    if _ACHIEVEMENTS["changed"]:
        write_json(ACHIEVEMENT_LIST_FILE, {"achievements": _ACHIEVEMENTS["list"]})
        _ACHIEVEMENTS["changed"] = False


def profile_edit_waiting(path=None):
    """Whether a profile change from the dashboard is waiting to be made (path: another bot's PROFILE_EDIT_FILE)."""
    edit = read_json(path or PROFILE_EDIT_FILE)
    return bool(edit) and not edit.get("done_at")


def apply_profile_edit(site, state):
    """Makes the profile change asked for on the dashboard (display name, bio, top 5 friends, achievements shown) on RemiliaNET, the way
    the site's own edit forms do: your whole profile as it is now, with just those parts changed, so the rest (your
    picture, achievements shown, location) stays as it is. Notes how it went, for the dashboard."""
    edit = read_json(PROFILE_EDIT_FILE)
    if not edit or edit.get("done_at"):
        return
    ok, status, body, what = True, 200, {}, []
    if any(k in edit for k in ("displayName", "bio", "friendsDisplayed", "achievementsDisplayed")):
        what.append("Profile")
        status, profile = look_up(site, state["handle"]) if state.get("handle") else (0, None)
        user = (profile or {}).get("user") if status == 200 else None
        if isinstance(user, dict):
            existing_friends = []
            for f in user.get("friendsDisplayed") or []:
                if fh := (f if isinstance(f, str) else user_handle(f)):
                    existing_friends.append(fh)
            payload = {"pfp": user.get("pfp"), "bio": user.get("bio"), "displayName": user.get("displayName") or user.get("display_name"), "userHandle": user.get("username") or user_handle(user),
                       "achievementsDisplayed": [as_dict(a).get("id") for a in user.get("achievementsDisplayed") or []],
                       "friendsDisplayed": existing_friends, "location": user.get("location")}
            payload.update({k: edit[k] for k in ("displayName", "bio", "friendsDisplayed", "achievementsDisplayed") if k in edit})
            status, body = site.signed_api("POST", "/api/profile/updateProfile", payload)
        else:
            body = profile
        ok = user is not None and 200 <= status < 300
    if "shelves" in edit and ok:  # the trophy shelf has its own request on the site
        what.append("Shelf")
        status, body = site.signed_api("POST", "/api/profile/updateProfile/shelf", {"shelves": edit["shelves"]})
        ok = 200 <= status < 300
    said = body if isinstance(body, dict) else {}  # RemiliaNET says why it refused: {"field": "pfp", "message": "you do not own this profile picture"}
    with editing(PROFILE_EDIT_FILE):
        if read_json(PROFILE_EDIT_FILE).get("asked_at") == edit.get("asked_at"):  # (a newer change asked for meanwhile is next, not done)
            write_json(PROFILE_EDIT_FILE, {**edit, "done_at": time.time(), "ok": ok, "error": None if ok else said.get("message") or http_error(status, body),
                                           "field": None if ok else said.get("field")})
    log(f"{what[-1]}: saved your changes on RemiliaNET." if ok else f"{what[-1]}: couldn't save your changes on RemiliaNET ({http_error(status, body)}).")
    if ok:
        state["views_check_at"] = 0  # and save the new profile for the dashboard straight away


def remember_picture(site, handle, looked=None):
    """Keeps the profile picture of someone just poked or asked, for the dashboard (looked: their profile, if fetched)."""
    if (PEOPLE_PICS / handle).exists() or not handle.replace("_", "").isalnum():
        return
    status, profile = looked or look_up(site, handle)
    if status == 200 and isinstance(profile, dict):
        if info := parse_user(profile.get("user"), handle):
            save_picture(site, handle, info[2])


def _record_friend(state, handle):
    """Keep state['friends'] up to date immediately when a friend is accepted or confirmed."""
    if not handle:
        return
    friends = state.setdefault("friends", [])
    if handle not in friends:
        friends.append(handle)


def accept_requests(site, state, settings=None):
    """Accepts the friend requests people have sent you (with Auto Add Friend on), up to accept_per_run at a time,
    and keeps their profile pictures for the dashboard. Looks every accept_interval minutes (default VIEWS_CHECK)."""
    if time.time() < state.get("accept_check_at", 0):
        return
    fcfg = (settings or {}).get("friend_settings") or {}
    interval = max(60, int(fcfg.get("accept_interval") or (VIEWS_CHECK // 60)) * 60)
    per_run = max(1, min(50, int(fcfg.get("accept_per_run") or ACCEPT_PER_RUN)))
    state["accept_check_at"] = time.time() + interval
    call = getattr(site, "signed_api", site.api)
    status, body = call("GET", "/api/profile/friends/incoming?page=1&limit=50")
    if status == 429:
        log("Friends: rate limited while checking incoming friend requests; trying again later.")
        save_state(state)
        return
    if status != 200 or not isinstance(body, dict):
        return
    global_users = as_dict(as_dict(body.get("global")).get("users"))
    for entry in (body.get("friends") or [])[:per_run]:
        if not isinstance(entry, dict):
            continue
        person = as_dict(entry.get("user")) or as_dict(global_users.get(str(entry.get("userId")))) or entry
        info = parse_user(person)
        if not info:
            continue
        handle, _, pfp = info
        status, answer = call("POST", "/api/friendship/accept", {"username": handle})
        if 200 <= status < 300:
            state.setdefault("friend_requested", {}).pop(handle, None)
            _record_friend(state, handle)
            log(f"~{handle} (friend): accepted their friend request.")
            save_picture(site, handle, pfp)
        elif status == 429:
            log("Friends: rate limited while accepting requests; pausing until next check.")
            break
        else:
            log(f"~{handle} (other): couldn't accept their friend request ({http_error(status, answer)}).")
        site.wait(DELAY)
    save_state(state)


def befriend(site, handle, state, looked=None):
    """After poking someone who isn't a friend: sends them a friend request, or accepts theirs. Returns what happened.
    looked: their profile, if it was just fetched.

    Each request sent is remembered. If that person later shows as neither a friend nor pending, they declined,
    and they're never asked again."""
    requested = state.setdefault("friend_requested", {})
    declined = state.setdefault("friend_declined", {})
    if handle in declined:
        return "declined a friend request before, not asking again"
    status, profile = looked or look_up(site, handle)
    viewer = as_dict(as_dict(profile).get("viewerContext"))
    if status != 200:
        return f"couldn't check friendship (HTTP {status})"
    if viewer.get("areFriends"):
        requested.pop(handle, None)
        _record_friend(state, handle)
        return "already friends"
    if viewer.get("pendingRequestTo"):
        return "friend request still pending"
    if viewer.get("pendingRequestFrom"):
        status, body = site.api("POST", "/api/friendship/accept", {"username": handle})
        if 200 <= status < 300:
            _record_friend(state, handle)
            return "accepted their friend request"
        return f"couldn't accept their friend request ({http_error(status, body)})"
    if handle in requested:
        declined[handle] = time.time()
        del requested[handle]
        return "declined our friend request, won't ask again"
    status, body = site.api("POST", "/api/friendship/request", {"username": handle})
    if 200 <= status < 300:
        requested[handle] = time.time()
        return "friend request sent"
    return f"friend request failed ({http_error(status, body)})"


def poke_next(site, state, settings):
    """Pokes one person: the friend whose cooldown ended longest ago, or else someone else who is due
    (or, with friends_first off, anyone due at random).
    Returns when the poke was sent (with pokes on manual: the friend request), or None if nobody was poked."""
    site._check_reason = "poke_next"
    try:
        handle = norm_handle(site.require_sign_in())
    finally:
        site._check_reason = None
    if norm_handle(state.get("handle")) != handle:
        # First run, or signed in as someone else: start a fresh schedule.
        state.clear()
        state["handle"] = handle
    elif state.get("handle") != handle:
        state["handle"] = handle
    state.pop("needs_login", None)
    next_poke_at = state.setdefault("next_poke_at", {})

    now = time.time()
    for h in [k for k, v in next_poke_at.items() if not isinstance(v, (int, float)) or v <= now]:
        del next_poke_at[h]

    friends = [h for h in (state.get("friends") or []) if isinstance(h, str)]
    fetched_at = state.get("friends_fetched_at", 0)
    friends_refresh = max(600, int(((settings or {}).get("friend_settings") or {}).get("friends_refresh") or (FRIENDS_REFRESH // 60)) * 60)
    if (not friends and not fetched_at) or now - fetched_at >= friends_refresh:
        try:
            friends = fetch_friends(site, handle)
            state["friends"], state["friends_fetched_at"] = friends, time.time()
            requested = state.setdefault("friend_requested", {})
            friends_lower = {f.lower() for f in friends}
            for who in [h for h in requested if h.lower() in friends_lower]:  # the site doesn't say when someone accepts, but here they are
                del requested[who]
                log(f"~{who} (friend): accepted your friend request.")
        except RuntimeError as e:
            log(f"Friends: {e}; trying again in a few minutes.")
            state["friends_fetched_at"] = time.time() - friends_refresh + 180
            save_state(state)
            if not friends and not read_json(EVERYONE_FILE).get("known"):
                return None
    save_state(state)

    counts = today(state)

    def due(people):
        """Who in people can be poked now, longest-waiting first (ties, like never-poked, in random order)."""
        now = time.time()
        return [h for _, _, h in sorted((next_poke_at.get(h, 0), random.random(), h) for h in people if next_poke_at.get(h, 0) <= now)]

    friends_lower = {f.lower() for f in friends}
    not_others = friends_lower | {handle}
    known_raw = [h for h in (read_json(EVERYONE_FILE).get("known") or []) if isinstance(h, str)]
    others = {h for h in known_raw if h.lower() not in not_others}
    if (settings["pokes"] or settings["friend_requests"]) and len(due(others)) < DISCOVER_BELOW and time.time() >= _DISCOVER_UNTIL["at"]:  # nothing to find them for otherwise
        others = {h for h in discover(site, state) if h.lower() not in not_others}
    friends_due, others_due = due(friends), due(others)
    queue = friends_due + others_due
    if not settings["friends_first"]:
        random.shuffle(queue)
    if not settings["pokes"]:
        return ask_next(site, state, others_due, counts) if settings["friend_requests"] else None

    for target in queue[:MAX_TRIES_PER_SLOT]:
        poked_at = time.time()
        result = poke(site, target, next_poke_at)
        state["failures_in_a_row"] = state.get("failures_in_a_row", 0) + 1 if result == "failed" else 0
        save_state(state)
        if result != "cooldown":
            kind = "friend" if target.lower() in friends_lower else "other"
            if result == "poked":
                counts["pokes"] += 1
                if kind == "other" and settings["friend_requests"]:
                    result += "; " + ask_friend(site, target, state, counts)
                else:
                    save_state(state)
                    remember_picture(site, target)
            log(f"~{target} ({kind}): {result}. Today: {counts['pokes']} pokes, {counts['friend_requests']} friend requests. "
                f"Still due: {len(due(friends))} friends, {len(due(others))} others.")
            return poked_at
        site.wait(DELAY)


def ask_friend(site, handle, state, counts):
    """Looks them up, sends a friend request or accepts theirs (see befriend), counts it, and keeps their picture.
    Returns what happened."""
    looked = look_up(site, handle)
    outcome = befriend(site, handle, state, looked)
    counts["friend_requests"] += outcome == "friend request sent"
    save_state(state)
    remember_picture(site, handle, looked)
    return outcome


def ask_next(site, state, others_due, counts):
    """With pokes on manual but friend requests on auto: sends a friend request to the next person who'd have been
    poked (anyone already asked, or who declined, is skipped; each person is looked at once a day at most). Returns when
    it did, or None if there was nobody to ask."""
    asked = state.setdefault("asked_at", {})
    now = time.time()
    for handle in [h for h, t in asked.items() if now - t >= ASK_AGAIN]:
        del asked[handle]
    skip = set(asked) | set(state.get("friend_requested") or {}) | set(state.get("friend_declined") or {})
    target = next((h for h in others_due if h not in skip), None)
    if not target:
        return None
    asked[target] = now
    outcome = ask_friend(site, target, state, counts)
    if outcome.startswith(("couldn't check friendship", "couldn't accept")) or any(code in outcome for code in ("HTTP 429", "HTTP 0", "cf_challenge")):
        asked.pop(target, None)
        save_state(state)
    log(f"~{target} (other): {outcome} (pokes are on manual). Today: {counts['pokes']} pokes, {counts['friend_requests']} friend requests.")
    return now


def feed_handles(event):
    """Everyone an activity-feed event mentions (from/to on pokes, users on friendships, user on joins, ...)."""
    if isinstance(event, dict):
        if h := user_handle(event):
            yield h.lower()
        for value in event.values():
            yield from feed_handles(value)
    elif isinstance(event, list):
        for value in event:
            yield from feed_handles(value)


def _trim_known(known, crawled, friends, limit=MAX_EVERYONE):
    """Caps who is remembered. Friends stay, then lists already read, then a stable mix of the rest (not the end of the alphabet)."""
    if len(known) <= limit:
        return set(known)

    def rank(handle):
        return hashlib.sha256(handle.encode()).digest()

    friends = {h for h in friends if h in known}
    if len(friends) > limit:
        return set(sorted(friends, key=rank)[:limit])
    keep = set(friends)
    crawled_extra = sorted((h for h in crawled if h in known and h not in keep), key=rank)
    keep.update(crawled_extra[:limit - len(keep)])
    rest = sorted((h for h in known if h not in keep), key=rank)
    keep.update(rest[:limit - len(keep)])
    return keep


def discover(site, state):
    """Finds more people by reading public friend lists, starting from your friends and anyone the activity feed shows."""
    me = norm_handle(state.get("handle"))
    everyone = read_json(EVERYONE_FILE)
    known = {h.lower() for h in (everyone.get("known") or []) if isinstance(h, str)}
    crawled = {h.lower() for h in (everyone.get("crawled") or []) if isinstance(h, str)}
    friends_lower = {h.lower() for h in (state.get("friends") or []) if isinstance(h, str)}
    known |= friends_lower | {h.lower() for h in store.feed_recent() if isinstance(h, str)}
    known.discard(me)
    pages = 0
    for handle in sorted(known - crawled, key=lambda h: (h not in friends_lower, random.random())):
        if pages >= CRAWL_PAGES_PER_RUN:
            break
        quoted = urllib.parse.quote(handle, safe="")
        for page in range(1, CRAWL_MAX_PAGES_PER_USER + 1):
            status, body = site.api("GET", f"/api/profile/friends?username={quoted}&page={page}&limit=50")
            pages += 1
            site.wait(DELAY)
            if status == 429:
                _DISCOVER_UNTIL["at"] = time.time() + 300
                known.discard(me)
                if len(known) > MAX_EVERYONE:
                    known = _trim_known(known, crawled, friends_lower)
                crawled &= known
                write_json(EVERYONE_FILE, {"known": sorted(known), "crawled": sorted(crawled)})
                log("Discover: rate limited (HTTP 429); trying again in 5 minutes.")
                return known
            if status != 200:
                break
            handles, more = friends_page(body)
            known |= {h.lower() for h in handles}
            if not more or not handles or pages >= CRAWL_PAGES_PER_RUN:
                break
        crawled.add(handle)
    known.discard(me)
    if len(known) > MAX_EVERYONE:
        known = _trim_known(known, crawled, friends_lower)
    crawled &= known
    write_json(EVERYONE_FILE, {"known": sorted(known), "crawled": sorted(crawled)})
    return known


_PEOPLE = {"at": 0.0, "files": {}}
_PEOPLE_LOCK = threading.Lock()
_SHARE_LOCK = threading.Lock()
_RECENT_IDS = collections.deque(maxlen=256)


def news_files():
    """Where news about each bot's person goes: {their RemiliaNET handle: their FEED_US_FILE}, for everyone. Looked at
    again every minute (someone new signs up, say)."""
    with _PEOPLE_LOCK:
        if time.time() - _PEOPLE["at"] > 60:
            files = {}
            for home in homes():
                raw = read_json(home / STATE_FILE.name).get("handle")
                if clean := norm_handle(raw):
                    files[clean] = home / FEED_US_FILE.name
            _PEOPLE.update(at=time.time(), files=files)
        return dict(_PEOPLE["files"])


def share_feed(events, now, recent, fanout=True):
    """What one message from the activity feed means: who it shows (lately active, for profile views and finding people),
    RemiliaNET's newest activity for the dashboards (recent: the newest events), and news for each person it's about
    (not what they did themselves), for their bot to look at right away and their dashboard to show.
    fanout False keeps the shared activity list and does not write anyone's own feed."""
    with _SHARE_LOCK:
        deduped = []
        for e in events:
            if not isinstance(e, dict):
                continue
            eid = e.get("id")
            if isinstance(eid, (str, int)) and not isinstance(eid, bool):
                if eid in _RECENT_IDS:
                    continue
                _RECENT_IDS.append(eid)
            deduped.append(e)
        if not deduped:
            return
        recent.extend({**e, "seen_at": now} for e in deduped)
        write_json(REMILIA_FEED_FILE, {"events": list(recent), "at": now})
    if not fanout:
        return
    try:
        store.feed_touch(set(feed_handles(deduped)))
    except sqlite3.Error as e:
        log(f"History: couldn't note who the feed showed ({e}).")
    for handle, path in news_files().items():
        theirs = []
        for e in deduped:
            if handle not in set(feed_handles(e)):
                continue
            sender_h = (user_handle(e.get("from")) or "").lower()
            if sender_h != handle:
                theirs.append(e)
        if theirs:
            with editing(path):
                existing = read_json(path).get("events") or []
                seen_ids = {ev.get("id") for ev in existing if isinstance(ev, dict) and isinstance(ev.get("id"), (str, int)) and not isinstance(ev.get("id"), bool)}
                fresh = [{**e, "seen_at": now} for e in theirs if not (isinstance(e.get("id"), (str, int)) and e.get("id") in seen_ids)]
                news = existing + fresh
                write_json(path, {"events": news[-40:], "at": now})


_feed_lock = threading.Lock()
_feed_running = False
_stream_lock = threading.Lock()
_stream_running = False
_STREAM_COMPARE_KEYS = ("active", "channel", "url")


def save_streaming(info, now=None):
    """Stores sanitized RemiCast livestream status in REMICAST_FILE. Returns the saved dict or None."""
    if not isinstance(info, dict):
        return None
    ts = float(now if isinstance(now, (int, float)) else time.time())
    active = bool(info.get("is_active") if "is_active" in info else info.get("active"))
    raw_ch = info.get("channel_name") if "channel_name" in info else info.get("channel")
    channel = str(raw_ch).strip()[:120] if isinstance(raw_ch, str) else ""
    raw_url = info.get("embed_url") if "embed_url" in info else info.get("url")
    url = ""
    if isinstance(raw_url, str) and raw_url.strip():
        cand = raw_url.strip()[:512]
        if urllib.parse.urlsplit(cand).scheme == "https":
            url = cand
    doc = {"active": active, "channel": channel, "url": url, "at": ts}
    prev = read_json(REMICAST_FILE)
    same = all(prev.get(k) == doc[k] for k in _STREAM_COMPARE_KEYS)
    if same and isinstance(prev.get("at"), (int, float)) and ts - prev["at"] < 120:
        return prev
    write_json(REMICAST_FILE, doc)
    return doc


def _read_sse_loop(url, timeout, on_events, stop_flag_getter, stop_flag_clearer, label="feed", quiet_codes=()):
    """Shared SSE reader loop for /api/activityFeed and /api/streaming/status/stream."""
    drops = 0
    try:
        while stop_flag_getter():
            try:
                request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/event-stream"})
                with urllib.request.urlopen(request, timeout=timeout) as stream:
                    drops = 0
                    for raw in stream:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        try:
                            payload = json.loads(line[5:])
                        except ValueError:
                            continue
                        on_events(payload)
            except socket.timeout:
                time.sleep(FEED_RECONNECT)
                continue
            except (OSError, http.client.HTTPException, ValueError) as e:
                drops += 1
                code = getattr(e, "code", None)
                wait = min(300, FEED_RECONNECT * (2 ** min(drops - 1, 5))) if (code in (429, 500, 502, 503, 504) or drops > 1) else FEED_RECONNECT
                if code not in quiet_codes and (drops > 1 or not isinstance(e, ConnectionResetError)):
                    log(f"{label}: disconnected ({e}), reconnecting in {wait}s")
                time.sleep(wait)
    finally:
        stop_flag_clearer()


def watch_feed():
    """Runs forever: notes what the public activity feed shows (see share_feed). On the website, one watches for everyone.

    Sightings older than a day are dropped (see store.FEED_KEEP)."""
    global _feed_running
    with _feed_lock:
        if _feed_running:
            return
        _feed_running = True
    recent = collections.deque(maxlen=FEED_SHOWN)  # the newest events, for the dashboard's RemiliaNET Activity
    try:
        existing = read_json(REMILIA_FEED_FILE).get("events") or []
        if isinstance(existing, list):
            recent.extend(e for e in existing if isinstance(e, dict))
    except Exception:
        pass
    def _clear():
        global _feed_running
        with _feed_lock:
            _feed_running = False
    _read_sse_loop(
        FEED_URL,
        FEED_IDLE_TIMEOUT,
        lambda payload: share_feed(payload if isinstance(payload, list) else [payload], time.time(), recent),
        lambda: _feed_running,
        _clear,
        label="feed",
    )


def watch_streaming():
    """Runs in the background to mirror /api/streaming/status/stream into REMICAST_FILE."""
    global _stream_running
    with _stream_lock:
        if _stream_running:
            return
        _stream_running = True
    def _clear():
        global _stream_running
        with _stream_lock:
            _stream_running = False
    _read_sse_loop(
        STREAM_URL,
        FEED_IDLE_TIMEOUT,
        lambda payload: save_streaming(payload[-1] if isinstance(payload, list) and payload else payload),
        lambda: _stream_running,
        _clear,
        label="remicast",
        quiet_codes=(403, 404),
    )


def view_profile(site, handle):
    """Opens their profile the way the website does (the profile data, then the page itself). Returns the HTTP status."""
    if not handle:
        return 400
    status, profile = site.signed_api("GET", f"/api/profile/~{urllib.parse.quote(str(handle), safe='')}")
    if status == 200:
        note_achievements(profile)
        site.api("HEAD", f"/~{urllib.parse.quote(handle, safe='')}")
    return status


def view_feed_users(site, state, until=None):
    """Views everyone the feed has shown since their last view, newest first; you and your friends are skipped.
    Stops at until (a time), so views fill the wait before the next poke without delaying it."""
    already = {a.lower() for a in store.viewed_lately() if isinstance(a, str)}
    skip = {h.lower() for h in (state.get("friends") or []) if isinstance(h, str)} | {(state.get("handle") or "").lower()}
    todo = [h for h in store.feed_recent() if isinstance(h, str) and h.lower() not in skip and h.lower() not in already]  # newest first
    if not todo:
        return 0

    viewed = 0
    for handle in todo:
        if until is not None and time.time() >= until:
            break
        if profile_edit_waiting():  # one from the dashboard goes first
            apply_profile_edit(site, state)
        status = view_profile(site, handle)
        if status in (200, 404):  # a 404 is a deleted account: nothing to retry
            store.mark_viewed(handle)
            viewed += status == 200
        elif status in (0, 403, 429):
            if status == 429:
                log("Rate limited while viewing profiles; the rest wait for the next run.")
            break
        else:
            log(f"~{handle}: profile view failed with HTTP {status}")
        site.wait(DELAY)
    save_achievement_list()
    note_views(viewed)
    return viewed


def note_views(viewed):
    """Counts profile views, and logs how many once an hour at most."""
    now = time.time()
    if viewed and not _VIEWS["n"]:
        _VIEWS["since"] = now
    _VIEWS["n"] += viewed
    if _VIEWS["n"] and now - _VIEWS["since"] >= VIEWS_LOGGED_EVERY:
        log(f"Profile views from the activity feed: {_VIEWS['n']} since {time.strftime('%H:%M', time.localtime(_VIEWS['since']))}.")
        _VIEWS.update(n=0, since=now)
