"""The website (hosted/web.py): anyone not signed in gets the sign-in page; a sign-in that works makes a RemiDex of their
own (or brings a new sign-in into theirs); each person only ever reaches their own dashboard; changes only come from the
site's own pages; sign-ins are limited; signing out and deleting work; the scheduler runs everyone's rounds, a few at a
time; recipe results and the activity feed are shared, news about someone goes to them only (an empty disk in a temp
folder, a stand-in for the sign-in, each person's real dashboard run offline, stand-in rounds: nothing reaches RemiliaNET)."""
import http.client
import io
import json
import os
import shutil
import sys
import threading
import time
import zipfile
import support
web = support.load_site()
ok = support.Checks()
import poke_browser as pb  # noqa: E402
import dashboard  # noqa: E402
from remidex import browser, core, loop, recipes, relay, social  # noqa: E402

DATA = web.DATA
web.DESK_COMMAND = [sys.executable, str(support.ROOT / "tests" / "offline.py"), str(support.ROOT / "dashboard.py")]
web.sessions, web.scheduler = web.Sessions(web.SESSIONS_FILE), web.Scheduler(1)
web.INVITES = {"tester", "other_one", "third"}  # (invite-only: these, and nobody else)
for folder in (web.USERS_DIR, web.SHARED_DIR, web.SIGNING_IN_DIR):
    folder.mkdir(parents=True, exist_ok=True)
server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
SITE = "https://remidex.test"


def ask(path, body=None, cookie=None, host="remidex.test", origin=SITE, address="203.0.113.7", stream=False):
    """One request to the website, as a browser at address sends it through the site's proxies: (status, headers, body)."""
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
    headers = {"Host": host, "X-Forwarded-Proto": "https", "X-Forwarded-For": address, "CF-Connecting-IP": "203.0.113.9",
               **({"Cookie": cookie} if cookie else {})}
    if body is not None:
        headers.update({"Content-Type": "application/json", **({"Origin": origin} if origin else {})})
    connection.request("GET" if body is None else "POST", path, body=None if body is None else json.dumps(body).encode(), headers=headers)
    answer = connection.getresponse()
    if stream:
        return answer.status, answer.headers, answer.read1(200)
    data = answer.read()
    connection.close()
    return answer.status, answer.headers, data


def set_cookies(headers):
    """The cookies an answer sets: {name: (value, the rest)}."""
    found = {}
    for line in headers.get_all("Set-Cookie") or []:
        pair, _, rest = line.partition(";")
        name, _, value = pair.partition("=")
        found[name.strip()] = (value, rest)
    return found


ok(web.client_ip("198.51.100.8", "10.1.1.1, 198.51.100.8", "203.0.113.9") == "198.51.100.8",
   "a direct request cannot choose its address with a Cloudflare header")
ok(web.client_ip("127.0.0.1", "203.0.113.7", "198.51.100.99") == "203.0.113.7",
   "the last forwarded hop is the client when that hop is not Cloudflare")
ok(web.client_ip("10.0.0.4", "10.0.0.1, 104.16.1.2", "203.0.113.50") == "203.0.113.50",
   "Cloudflare's connecting IP is the client when the peer is Cloudflare")
ok(web.client_ip("::1", "2606:4700::1", "2001:db8::5") == "2001:db8::5",
   "a Cloudflare IPv6 peer uses the connecting IP too")

# ---- anyone: the sign-in page, and nothing else
ok(ask("/healthz", host="anything")[0] == 200, "the host's health check is answered, whatever name it uses")
ok(ask("/", host="evil.example")[0] == 403, "the site only answers to its own names")
status, _, page = ask("/")
ok(status == 200 and b"Sign in with your RemiliaNET account to start your own" in page and b"RemiDex keeps the sign-in RemiliaNET gives" in page
   and b"delete" not in page, "anyone not signed in gets the sign-in page, worded for the website")
ok(json.loads(ask("/api/sign-in")[2])["signed_in"] is False, "it says they're not signed in")
ok(ask("/api/status")[0] == 401 and ask("/art/green")[0] == 404, "nobody's dashboard for anyone not signed in")
ok(ask("/api/sign-out", {})[0] == 401, "nothing to sign out of")
ok(ask("/api/sign-in", {"email": "a@b.c", "password": "x"}, origin="https://evil.example")[0] == 403, "another site can't start a sign-in")
ok(ask("/api/sign-in", {"email": "a@b.c", "password": "x"}, origin=None)[0] == 403, "nor can anything that won't say where it's from")


# ---- signing in: the sign-in's own dashboard is a stand-in here (the real one is tested in test_sign_in)
class FakeDesk:
    """Answers as a sign-in's dashboard would: started, then working, then signed in as handle (writing the sign-in)."""

    def __init__(self):
        self.handle, self.asked, self.polls = "Tester", [], 0

    def __call__(self, home, method, path, body=None):
        self.asked.append((method, path))
        if method == "POST" and path == "/api/sign-in":
            return 200, {"started": True, "attempt": 7}
        if method == "POST":
            return 200, {"ok": True}
        self.polls += 1
        if self.polls < 2:
            return 200, {"signed_in": False, "running": True, "step": None, "error": None, "attempt": 7, "handle": None, "hue": 204}
        pb.write_json(home / "cookies.json", {"cookies": [{"name": "session", "value": self.handle}]})
        pb.write_json(home / "overrides.json", {"social": {"pokes": False}})  # (a first sign-in's switches: all off)
        return 200, {"signed_in": True, "running": False, "step": None, "error": None, "attempt": 7, "handle": self.handle, "hue": 204}


fake = FakeDesk()
web.Handler.ask_desk = lambda handler, *asked: fake(*asked)


def sign_in(handle, address="203.0.113.7"):
    """A whole sign-in as the page goes through it: returns the RemiDex cookie it ends with ("remidex=..."), or None."""
    fake.handle, fake.polls = handle, 0
    status, headers, body = ask("/api/sign-in", {"email": "me@example.com", "password": "pw", "handle": handle}, address=address)
    pending = set_cookies(headers).get("remidex_signin", ("",))[0]
    if status != 200:
        return None
    for _ in range(3):
        status, headers, body = ask("/api/sign-in", cookie=f"remidex_signin={pending}")
        if json.loads(body).get("signed_in"):
            return f"remidex={set_cookies(headers)['remidex'][0]}"
    return None


me = sign_in("Tester")
home = web.USERS_DIR / "tester"
ok(me and home.is_dir() and pb.read_json(home / "cookies.json")["cookies"][0]["value"] == "Tester", "a sign-in that works makes their own RemiDex, with their sign-in")
_, headers, _ = ask("/api/sign-in")
ok(not list(web.SIGNING_IN_DIR.iterdir()), "and the sign-in's own folder is gone (it became theirs)")
saved = pb.read_json(web.SESSIONS_FILE)
ok(len(saved) == 1 and me.split("=", 1)[1] not in json.dumps(saved) and list(saved.values())[0]["handle"] == "tester", "RemiDex's own sign-in is kept only as a hash")
fake.polls = 0
status, headers, _ = ask("/api/sign-in", {"email": "me@example.com", "password": "pw", "handle": "tester"}, address="198.51.100.1")
rest = set_cookies(headers)["remidex_signin"][1]
ok("HttpOnly" in rest and "Secure" in rest and "SameSite=Lax" in rest, f"its cookies can't be read by pages, only go over HTTPS, and stay on this site ({rest.strip()})")
with web.signins_lock:
    web.signins.clear()

# ---- their dashboard: theirs, live, and changes only from the site's own pages
status, headers, page = ask("/", cookie=me)
ok(status == 200 and b"<title>RemiDex</title>" in page, f"signed in: the dashboard ({status})")
status, _, body = ask("/api/status", cookie=me)
data = json.loads(body) if status == 200 else {}
ok(data.get("jobs") == {"bot": False}, f"the scheduler isn't running in this test, and the dashboard can tell ({data.get('jobs')})")
ok(ask("/api/switch", {"action": "pokes", "auto": True}, cookie=me)[0] == 200 and pb.read_json(home / "overrides.json")["social"]["pokes"] is True,
   "a switch saved from their page is saved for their bot")
ok(ask("/api/switch", {"action": "pokes", "auto": False}, cookie=me, origin="https://evil.example")[0] == 403, "but never from another site")
status, headers, first = ask("/api/stream", cookie=me, stream=True)
ok(status == 200 and first.startswith(b"retry:"), f"the live connection comes through as it goes ({first[:20]})")
ok(ask("/sign-in", cookie=me)[0] == 303 and json.loads(ask("/api/sign-in", cookie=me)[2])["signed_in"] is True, "signed in, the sign-in page sends them to their dashboard")

# ---- someone else: only ever their own
them = sign_in("other_one", address="192.0.2.50")
status, _, body = ask("/api/me", cookie=them)
ok(them and (web.USERS_DIR / "other_one").is_dir() and status == 200 and json.loads(body).get("handle") is None, "someone else gets their own RemiDex, not yours")
ok(ask("/api/switch", {"action": "view_profiles", "auto": False}, cookie=them)[0] == 200 and "view_profiles" not in json.dumps(pb.read_json(home / "overrides.json")),
   "and their switches are theirs alone")
ok(ask("/api/status", cookie="remidex=made-up")[0] == 401, "a made-up cookie is nobody")

# ---- signed out of RemiliaNET: signing in again brings the new sign-in in, and keeps everything else
pb.write_json(home / "state.json", {"handle": "tester", "needs_login": True, "friends": ["a"]})
status, headers, _ = ask("/", cookie=me)
ok(status == 303 and headers["Location"] == "/sign-in", "their bot signed out: their dashboard sends them to sign in")
ok(json.loads(ask("/api/sign-in", cookie=me)[2])["signed_in"] is False, "and the sign-in page asks")
me = sign_in("Tester")
state = pb.read_json(home / "state.json")
ok(me and "needs_login" not in state and state["friends"] == ["a"] and pb.read_json(home / "overrides.json")["social"]["pokes"] is True,
   "signed in again: back in, with their history and switches as they were")

# ---- invite-only: anyone else is turned away before the password, and isn't kept if they get past that
invite = lambda h: json.loads(ask("/api/invited", {"handle": h})[2])["invited"]  # noqa: E731
ok(invite("~Tester") is True and invite("stranger") is False and invite("") is False, "the page can ask whether a handle is invited")
web.started_from.clear()
ok(ask("/api/sign-in", {"email": "s@example.com", "password": "pw", "handle": "stranger"}, address="192.0.2.77")[0] == 403
   and ask("/api/sign-in", {"email": "s@example.com", "password": "pw"}, address="192.0.2.77")[0] == 403, "no sign-in starts for a handle that isn't invited, or none at all")
before = set(web.SIGNING_IN_DIR.iterdir())
fake.handle, fake.polls = "stranger", 0  # (said they were ~tester, but RemiliaNET says otherwise)
status, headers, _ = ask("/api/sign-in", {"email": "s@example.com", "password": "pw", "handle": "tester"}, address="192.0.2.78")
pending = set_cookies(headers)["remidex_signin"][0]
for _ in range(3):
    said = json.loads(ask("/api/sign-in", cookie=f"remidex_signin={pending}")[2])
    if said.get("error") or said.get("signed_in"):
        break
ok(not said["signed_in"] and "invite-only" in said["error"] and not (web.USERS_DIR / "stranger").exists() and set(web.SIGNING_IN_DIR.iterdir()) <= before,
   f"one who gets that far anyway isn't let in, and their sign-in isn't kept ({said.get('error')})")

# ---- limits: RemiliaNET's accounts mustn't be guessed at through here
web.started_from.clear()
codes = []
for n in range(8):
    fake.polls = 0
    codes.append(ask("/api/sign-in", {"email": f"x{n}@example.com", "password": "pw", "handle": "tester"}, address="203.0.113.99")[0])
    with web.signins_lock:
        web.signins.clear()
ok(codes[:6] == [200] * 6 and codes[6:] == [429, 429], f"six sign-ins from one address in a while, then no more ({codes})")
codes = [ask("/api/sign-in", {"email": "a@b.c", "password": "pw", "handle": "tester"}, address=f"198.51.100.{n}")[0] for n in range(10, 10 + web.SIGN_INS_MOST + 1)]
ok(codes[-1] == 503 and set(codes[:-1]) == {200}, f"and only {web.SIGN_INS_MOST} at once ({codes})")
with web.signins_lock:
    web.signins.clear()

# ---- the scheduler: everyone's rounds, a few at a time, never for someone signed out
marks = DATA / "rounds.txt"
web.ROUND_COMMAND = [sys.executable, "-c", f"import os, time; open({str(marks)!r}, 'a').write(os.environ['REMIDEX_HOME'] + chr(10)); time.sleep(1.5)"]
pb.write_json(home / "state.json", {"handle": "tester", "next_slot_at": 0})
pb.write_json(web.USERS_DIR / "other_one" / "state.json", {"handle": "other_one", "next_slot_at": 0, "needs_login": True})
web.scheduler.look()
ok(web.scheduler.running(home) and not web.scheduler.running(web.USERS_DIR / "other_one"), "a round for the one whose bot wants one, none for one signed out")
third = web.USERS_DIR / "third"
third.mkdir()
pb.write_json(third / "cookies.json", {"cookies": []})
pb.write_json(third / "state.json", {"handle": "third", "next_slot_at": 0})
web.scheduler.look()
ok(not web.scheduler.running(third), "one at a time here: the next waits its turn")
time.sleep(2)
web.scheduler.look()
web.scheduler.hold(home)
time.sleep(2)
web.scheduler.look()
ok(web.scheduler.running(third) or str(third) in marks.read_text(), "then it gets its round")
ok(pb.read_json(web.SCHEDULER_FILE).get("most") == 1, "and says it's there, for the dashboards' green light")
web.scheduler.hold(home, False)
web.scheduler.stop_all()
ok(set(marks.read_text().split()) <= {str(home), str(third)}, "each round ran in its own person's folder")
web.INVITES.discard("third")
pb.write_json(third / "state.json", {"handle": "third", "next_slot_at": 0})
marks.write_text("")
web.scheduler.look()
ok(not web.scheduler.running(third), "someone taken off the invite list gets no more rounds")
web.scheduler.stop_all()
web.INVITES.discard("other_one")
ok(ask("/api/status", cookie=them)[0] == 401, "and can't get in with the RemiDex sign-in they had")

# ---- shared by everyone: recipe results and the activity feed; news about someone goes to them only
ok(recipes.CRAFT_STATS_FILE.parent == web.SHARED_DIR and recipes.REMOVED_FILE.parent == web.SHARED_DIR, "recipe results are kept for everyone")
pb.write_json(home / "overrides.json", {"make": {"keys": ["x"], "recipe": 5, "set_at": 1.0, "start": 0}})
pb.write_json(third / "overrides.json", {"make_queue": [{"keys": ["y"], "recipe": 9}]})
recipes.remove_recipe(recipes.recipe_label(recipes.recipe_book()[0]["recipes"][3]))
ok(pb.read_json(home / "overrides.json")["make"]["recipe"] == 4 and pb.read_json(third / "overrides.json")["make_queue"][0]["recipe"] == 8,
   "a recipe the game says doesn't exist goes for everyone, and everyone's Auto makes keep pointing at the same recipes")
social._PEOPLE["at"] = 0
event = {"type": "poke", "from": {"userHandle": "someone"}, "to": {"userHandle": "tester"}}
social.share_feed([event, {"type": "join", "user": {"userHandle": "third"}}], time.time(), social.collections.deque(maxlen=5))
ok(len(pb.read_json(home / "feed_us.json").get("events") or []) == 1 and not (web.USERS_DIR / "other_one" / "feed_us.json").exists(), "news about you goes to you only")
ok(len(pb.read_json(web.SHARED_DIR / "remilia_activity.json")["events"]) == 2, "and what RemiliaNET's feed shows is shared")
event_live = {"type": "poke", "from": {"handle": "marblecake", "display_name": "MarbleCake", "profile_pic_url": "/imgproxy/x"}, "to": {"handle": "tester"}}
social.share_feed([event_live], time.time(), social.collections.deque(maxlen=5))
feed_acts = dashboard.remilia_activity()["events"]
ok(len(feed_acts) > 0 and any(a["people"][0]["handle"] == "marblecake" for a in feed_acts), "RemiliaNET activity feed parses handle, display_name and profile_pic_url")
ok(loop.round_wanted(home) is True and not loop.round_wanted(web.USERS_DIR / "other_one"), "news about you: your bot wants a round")

# ---- signing out (the dashboard's Sign out button); there's no deleting your RemiDex from the website
ok(ask("/api/account/delete", {"confirm": "tester"}, cookie=me)[0] != 200 and ask("/account", cookie=me)[0] == 404 and home.is_dir(),
   "no account page, and no deleting")
ok(ask("/api/sign-out", cookie=me)[0] == 405 and ask("/api/status", cookie=me)[0] == 200, "signing out takes the button (a POST), not just a visit")
ok(ask("/api/sign-out", {}, cookie=me, origin="https://evil.example")[0] == 403 and ask("/api/status", cookie=me)[0] == 200, "another site can't sign you out")
status, headers, _ = ask("/api/sign-out", {}, cookie=me)
ok(status == 200 and set_cookies(headers)["remidex"][0] == "" and ask("/api/status", cookie=me)[0] == 401 and home.is_dir(),
   "signing out ends RemiDex's sign-in here; your bot stays")
ok((home / "cookies.json").exists(), "and so does its RemiliaNET sign-in")
orig_db_url = web.DATABASE_URL
orig_upsert = web.Sessions.__dict__["_db_upsert"]
orig_fetch = web.Sessions.__dict__["_db_fetch"]
orig_delete = web.Sessions.__dict__["_db_delete"]
web.DATABASE_URL = "postgres://tombstone"
web.Sessions._db_upsert = staticmethod(lambda *args, **kwargs: False)
web.Sessions._db_delete = staticmethod(lambda keys: False)

def _fetch_during_sign_out(key):
    web.sessions._dead.add(key)
    return {"handle": "tester", "at": time.time(), "seen": time.time()}

web.Sessions._db_fetch = staticmethod(_fetch_during_sign_out)
try:
    tomb = web.sessions.new("tester")
    tomb_key = web.sessions.key(tomb)
    with web.sessions.lock:
        web.sessions.known.pop(tomb_key, None)
    ok(web.sessions.who(tomb) is None and tomb_key not in web.sessions.known,
       "a sign-in loaded from the database during sign-out is not put back")
    web.sessions._dead.discard(tomb_key)
    live = web.sessions.new("tester")
    live_key = web.sessions.key(live)
    web.sessions.drop(token=live)
    ok(live_key in web.sessions._dead and web.sessions.who(live) is None and live_key not in web.sessions.known,
       "a sign-out whose database delete has not committed stays signed out")
finally:
    web.DATABASE_URL = orig_db_url
    web.Sessions._db_upsert, web.Sessions._db_fetch, web.Sessions._db_delete = orig_upsert, orig_fetch, orig_delete
    web.sessions._dead.clear()
# ---- recipe results from before the website (seed/), added to everyone's once, on top of the website's own
book = recipes.recipe_book()[0]["recipes"]
tried, gone = recipes.recipe_label(book[10]), recipes.recipe_label(book[11])
recipes.note_craft({}, None, tried, "x", {"beetle": "made_here"})  # (a craft on the website)
web.SEED_DIR = web.DATA / "seed_test"
web.SEED_DIR.mkdir()
pb.write_json(web.SEED_DIR / "craft_stats.json", {tried: {"n": 5, "outs": {"made_before": 4}, "low": True}, "nonsense": {"n": "x"}})
pb.write_json(web.SEED_DIR / "removed_recipes.json", {"recipes": {gone: {"at": 1.0, "tried": "Smash this + that"}}})
web.add_seed()
web.add_seed()  # (a restart: not added twice)
seen = pb.read_json(recipes.CRAFT_STATS_FILE)[tried]
ok(seen["n"] == 6 and seen["outs"] == {"made_here": 1, "made_before": 4} and seen["low"] is True, f"added to the website's own counts, once ({seen})")
ok("nonsense" not in pb.read_json(recipes.CRAFT_STATS_FILE), "anything that isn't a recipe's counts is left out")
ok(gone in pb.read_json(recipes.REMOVED_FILE)["recipes"] and gone not in map(recipes.recipe_label, recipes.recipe_book()[0]["recipes"]),
   "and recipes the game said don't exist are out of the book")

# ---- invite codes: generated by admin, enter code only, persistent code, removed & re-invited needs new code
st, _, body = ask("/api/invited", {"code": "tester"})
ok(st == 200 and json.loads(body).get("invited") is False, "admin handle cannot be typed as code")
st, _, body = ask("/api/invited", {"code": "~tester"})
ok(st == 200 and json.loads(body).get("invited") is False, "admin handle with tilde cannot be typed as code")
code = web.generate_invite_code("newbie")
ok(code.startswith("REMI-") and len(code) == 11, f"invite code generated ({code})")
st, _, body = ask("/api/invited", {"code": "WRONG_CODE"})
ok(st == 200 and json.loads(body).get("invited") is False, "wrong code rejected")
st, _, body = ask("/api/invited", {"code": code})
ok(st == 200 and json.loads(body).get("invited") is True and json.loads(body).get("handle") == "newbie", "correct code resolves to handle")
st, _, body = ask("/api/invited", {"code": code})
ok(st == 200 and json.loads(body).get("invited") is True and json.loads(body).get("handle") == "newbie", "same code works every time to enter")
web.remove_invite("newbie")
st, _, body = ask("/api/invited", {"code": code})
ok(st == 200 and json.loads(body).get("invited") is False, "removed user code is invalidated")
web.add_invite("newbie")
new_code = web.generate_invite_code("newbie")
ok(new_code != code and new_code.startswith("REMI-"), "re-invited user gets new code")
st, _, body = ask("/api/invited", {"code": code})
ok(st == 200 and json.loads(body).get("invited") is False, "old code no longer works")
st, _, body = ask("/api/invited", {"code": new_code})
ok(st == 200 and json.loads(body).get("invited") is True and json.loads(body).get("handle") == "newbie", "new code works")
web.remove_invite("newbie")

# ---- invite persistence and handle linking with invite code
c = web.generate_invite_code("friend")
ok(web.INVITES_FILE.exists() and "friend" in pb.read_json(web.INVITES_FILE), "invite saved to disk file")
web.refresh_invites()
ok("friend" in web.INVITES and web.INVITE_CODES.get(c) == "friend", "invite and code survive refresh_invites() without Neon")
st, _, body = ask("/api/invited", {"code": c})
ok(st == 200 and json.loads(body).get("invited") is True and json.loads(body).get("handle") == "friend", "invite code still valid after refresh")

fake.handle, fake.polls = "friend_actual", 0
web.started_from.clear()
st, hdrs, b = ask("/api/sign-in", {"email": "friend@example.com", "password": "pw", "code": c}, address="192.0.2.99")
pending = set_cookies(hdrs)["remidex_signin"][0]
for _ in range(5):
    said = json.loads(ask("/api/sign-in", cookie=f"remidex_signin={pending}")[2])
    if said.get("error") or said.get("signed_in"):
        break
ok(said.get("signed_in") is True and "friend_actual" in web.INVITES and web.INVITE_CODES.get(c) == "friend_actual",
   "actual RemiliaNET handle linked to invite code and admitted")
web.remove_invite("friend")
web.remove_invite("friend_actual")

# ---- normalized user schema parsing (snake_case & camelCase) across social, state, and dashboard
from remidex import browser, state as state_mod  # noqa: E402

ok(pb.parse_user({"handle": "~Alice", "display_name": "Alice A", "profile_pic_url": "/imgproxy/a"}) == ("Alice", "Alice A", "/imgproxy/a")
   and pb.parse_user({"userHandle": "bob", "displayName": "Bob", "pfpUrl": "https://pfp.remilia.net/b"}) == ("bob", "Bob", "https://pfp.remilia.net/b"),
   "parse_user normalizes both snake_case and camelCase user objects")


class MockSchemaSite:
    def __init__(self):
        self.accepted = []
        self.downloaded = []

    def api(self, method, path, body=None):
        if path.startswith("/api/profile/friends/incoming"):
            return 200, {
                "global": {"users": {"99": {"id": 99, "handle": "snake_req", "display_name": "Snake", "profile_pic_url": "/imgproxy/s"}}},
                "friends": [{"userId": 99}, {"user": {"userHandle": "camel_req", "pfpUrl": "/imgproxy/c"}}],
            }
        if path == "/api/friendship/accept":
            self.accepted.append(body["username"])
            return 200, {"ok": True}
        if path.startswith("/api/notifications"):
            return 200, {
                "notifications": [
                    {"_id": "n1", "type": "poke", "createdAt": 1000, "updatedAt": 2000, "state": "unread",
                     "content": {"from": {"handle": "viewer_snake", "display_name": "Viewer S", "profile_pic_url": "/imgproxy/vs"}, "count": 2}},
                    {"_id": "n2", "type": "poke", "createdAt": 1000, "updatedAt": 2000, "state": "read",
                     "content": {"from": {"userHandle": "viewer_camel", "displayName": "Viewer C", "pfpUrl": "/imgproxy/vc"}}},
                ],
                "pagination": {"hasMore": False},
            }
        if path == "/api/profile/whoami":
            return 200, {"id": 42, "handle": "me_snake", "display_name": "Me Snake", "profile_pic_url": "/imgproxy/ms", "color": 120}
        return 404, {}

    def download(self, url):
        self.downloaded.append(url)
        return b"PNGDATA"

    def wait(self, s):
        pass


mock_site = MockSchemaSite()
st_obj = {"accept_check_at": 0, "friend_requested": {"snake_req": 1.0}}
social.accept_requests(mock_site, st_obj)
ok(mock_site.accepted == ["snake_req", "camel_req"] and set(mock_site.downloaded) == {"/imgproxy/s", "/imgproxy/c"}
   and st_obj.get("friends") == ["snake_req", "camel_req"],
   f"accept_requests supports both global.users snake_case and nested camelCase and updates state['friends'] ({mock_site.accepted})")

saved_notes = {}
ok(state_mod.read_notes(mock_site, "poke", saved_notes) is True
   and saved_notes["n1"]["handle"] == "viewer_snake" and saved_notes["n1"]["name"] == "Viewer S" and saved_notes["n1"]["pfpUrl"] == "/imgproxy/vs"
   and saved_notes["n2"]["handle"] == "viewer_camel" and saved_notes["n2"]["name"] == "Viewer C" and saved_notes["n2"]["pfpUrl"] == "/imgproxy/vc",
   "read_notes supports both snake_case and camelCase notifications")

mock_site.downloaded.clear()
social.remember_picture(mock_site, "snake_rem", looked=(200, {"user": {"handle": "snake_rem", "profile_pic_url": "/imgproxy/sr"}}))
ok(mock_site.downloaded == ["/imgproxy/sr"] and (pb.PEOPLE_PICS / "snake_rem").read_bytes() == b"PNGDATA",
   "remember_picture saves picture from profile_pic_url")

dashboard._live["snake_live"] = (time.time(), {"handle": "snake_live", "profile_pic_url": "https://pfp.remilia.net/sl"})
dashboard.remilia_picture = lambda full: b"LIVEDATA" if full == "https://pfp.remilia.net/sl" else None
ok(dashboard.person_picture("snake_live") == b"LIVEDATA", "person_picture reads profile_pic_url from live profile")

b_site = browser.Site.__new__(browser.Site)
b_site.api = mock_site.api
h_who, s_who = b_site.signed_in_handle(wait=0)
ok(h_who == "me_snake" and s_who == 200 and b_site.look["displayName"] == "Me Snake" and b_site.look["pfpUrl"] == "/imgproxy/ms",
   "signed_in_handle accepts snake_case whoami payloads")

# ---- live friends refresh on open/edit when state.json['friends'] is stale or empty
import urllib.request  # noqa: E402


class LiveResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode()

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


pb.write_json(pb.STATE_FILE, {"handle": "me_live_test", "friends": []})
dashboard._live["me_live_test"] = (time.time(), {"handle": "me_live_test", "display_name": "Me", "friendCount": 2, "friendsDisplayed": []})
dashboard._live_friends.clear()
orig_urlopen = urllib.request.urlopen
try:
    def fake_live_open(req, timeout=None):
        if "/api/profile/friends" in req.full_url:
            return LiveResponse({
                "global": {"users": {"1": {"id": 1, "handle": "fresh_a"}, "2": {"id": 2, "handle": "fresh_b"}}},
                "friends": [{"userId": 1}, {"userId": 2}],
                "pagination": {"hasMore": False},
            })
        return LiveResponse({"user": {"handle": "me_live_test", "display_name": "Me", "friendCount": 2, "friendsDisplayed": []}})

    urllib.request.urlopen = fake_live_open
    view = dashboard.me_live(fresh=True)
    ok(view["friends"] == ["fresh_a", "fresh_b"], f"me_live(fresh=True) refreshes friends live ({view['friends']})")
    edit_req = dashboard.profile_request({"friendsDisplayed": ["fresh_b"]})
    ok(edit_req and edit_req["friendsDisplayed"] == ["fresh_b"], "profile_request accepts newly refreshed live friends")
    ok(dashboard.profile_request({"friendsDisplayed": ["stranger"]}) is None, "profile_request still rejects non-friends")
finally:
    urllib.request.urlopen = orig_urlopen
    dashboard._live_friends.clear()
    dashboard._live_friends_cooldown.clear()

# ---- always_on toggle, dashboard JSON backup/restore, and ephemeral folder snapshot roundtrip
me_again = sign_in("Tester")
st, _, sw_body = ask("/api/switch", {"action": "always_on", "auto": True}, cookie=me_again)
ok(st == 200 and json.loads(sw_body)["settings"]["always_on"] is True
   and pb.read_json(home / "overrides.json")["bot"]["always_on"] is True, "always_on toggle persists via /api/switch")

pb.write_json(home / "dashboard_open.json", {"at": 0})
pb.write_json(home / "state.json", {"handle": "tester", "next_slot_at": 0, "friends": ["a"]})
web.scheduler.look()
ok(web.scheduler.running(home), "scheduler runs user round with always_on even when dashboard_open.json expired")
web.scheduler.stop_all()

pb.write_json(home / "overrides.json", {**pb.read_json(home / "overrides.json"), "bot": {"always_on": False}})
web.scheduler.look()
ok(not web.scheduler.running(home), "scheduler stops starting rounds once always_on is off and dashboard closed")
web.scheduler.stop_all()
(home / "dashboard_open.json").unlink(missing_ok=True)

st, _, bkp_raw = ask("/api/backup", cookie=me_again)
bkp = json.loads(bkp_raw)
ok(st == 200 and bkp.get("handle") == "tester" and "cookies" not in bkp and "overrides" in bkp and "state" in bkp,
   "GET /api/backup exports portable JSON without leaking raw cookies")

bkp["overrides"]["bot"] = {"always_on": True}
bkp["daily"] = [{"day": "2026-10-15", "pokes": 12, "hunts": 3}]
bkp["streak"] = 9
bkp["quests"] = {"done": {"first_hunt": 12345.0}}
st, _, res_raw = ask("/api/restore", bkp, cookie=me_again)
ok(st == 200 and json.loads(res_raw).get("ok") is True and json.loads(res_raw)["settings"]["always_on"] is True
   and pb.read_json(home / "dashboard" / "quests.json")["done"]["first_hunt"] == 12345.0,
   "POST /api/restore restores settings, quests, and daily stats")

snap = web.collect_user_snapshot(home)
ephemeral = web.USERS_DIR / "ephemeral_user"
ok(web.apply_user_snapshot(ephemeral, snap) is True
   and (ephemeral / "cookies.json").exists()
   and pb.read_json(ephemeral / "overrides.json")["bot"]["always_on"] is True
   and pb.read_json(ephemeral / "dashboard" / "quests.json")["done"]["first_hunt"] == 12345.0
   and web.store.export_snapshot(ephemeral / "remidex.db")["streak"] == 9,
   "collect_user_snapshot / apply_user_snapshot losslessly restores an ephemeral user folder")

# ---- fetch_friends 429 retry and poke_next graceful fallback
class RateLimitFriendsSite:
    def __init__(self, succeed_on=2):
        self.calls = 0
        self.succeed_on = succeed_on

    def require_sign_in(self):
        return "rl_user"

    def api(self, method, path, body=None):
        if "/api/profile/friends" in path:
            self.calls += 1
            if self.calls < self.succeed_on:
                return 429, {"error": "rate limited"}
            return 200, {"friends": [{"user": {"handle": "pal1"}}], "pagination": {"hasMore": False}}
        return 200, {}

    def wait(self, s):
        pass


rl_site = RateLimitFriendsSite(succeed_on=2)
ok(social.fetch_friends(rl_site, "rl_user") == ["pal1"] and rl_site.calls == 2,
   "fetch_friends retries on HTTP 429 before succeeding")

always_429 = RateLimitFriendsSite(succeed_on=99)
rl_state = {"handle": "rl_user", "friends": ["cached_friend"], "friends_fetched_at": 0}
try:
    social.poke_next(always_429, rl_state, {"pokes": False, "friend_requests": False, "friends_first": False})
    ok(rl_state["friends"] == ["cached_friend"] and rl_state["friends_fetched_at"] > time.time() - social.FRIENDS_REFRESH,
       "poke_next falls back to cached friends and postpones retry on 429 instead of crashing")
except Exception as exc:
    ok(False, f"poke_next crashed on 429: {exc}")

# ---- Batch 1 security & Neon cold-start fixes:
# 1. views_seen in snapshot prevents double-counting after ephemeral restart, even if empty remidex.db pre-exists
web.store.connect(home / "remidex.db").close()
web.store.record_views([("view-1", 4, 1700000000)], column="viewed_you")
# wait: record_views uses REMIDEX_HOME/remidex.db, which points to support.load()'s home; verify directly via remidex_home
pb_views_before = web.store.export_snapshot()["views_seen"]
snap_with_views = web.store.export_snapshot()
restored_db_path = web.DATA / "restored_empty.db"
web.store.connect(restored_db_path).close()  # pre-created empty db should still accept restore
ephemeral2 = web.USERS_DIR / "ephemeral_views"
(ephemeral2 / "remidex.db").parent.mkdir(parents=True, exist_ok=True)
web.store.connect(ephemeral2 / "remidex.db").close()
ok(web.apply_user_snapshot(ephemeral2, snap_with_views) is True
   and web.store.export_snapshot(ephemeral2 / "remidex.db")["views_seen"] == snap_with_views["views_seen"],
   "apply_user_snapshot restores views_seen even when an empty remidex.db already exists")

# 2. Invite code single-claim binding, anti-hijack of admin codes, and anti-bypass via codeless handle
web.ADMINS.add("tester")
try:
    adm_code = web.generate_invite_code("tester")
    fake.handle, fake.polls = "stranger_hijack", 0
    st, hdrs, _ = ask("/api/sign-in", {"email": "x@example.com", "password": "pw", "code": adm_code}, address="192.0.2.101")
    pending = set_cookies(hdrs)["remidex_signin"][0]
    for _ in range(5):
        said = json.loads(ask("/api/sign-in", cookie=f"remidex_signin={pending}")[2])
        if said.get("error") or said.get("signed_in"):
            break
    ok(said.get("signed_in") is False and web.INVITE_CODES.get(adm_code) == "tester" and "stranger_hijack" not in web.INVITES,
       "admin invite code cannot be claimed/hijacked by an uninvited handle")

    # Friend claims a generated code -> stranger cannot claim the same code afterwards
    c_claim = web.generate_invite_code("friend_slot")
    fake.handle, fake.polls = "friend_one", 0
    st, hdrs, _ = ask("/api/sign-in", {"email": "f1@example.com", "password": "pw", "code": c_claim}, address="192.0.2.102")
    pending = set_cookies(hdrs)["remidex_signin"][0]
    for _ in range(5):
        said = json.loads(ask("/api/sign-in", cookie=f"remidex_signin={pending}")[2])
        if said.get("error") or said.get("signed_in"):
            break
    ok(said.get("signed_in") is True and web.INVITE_CODES.get(c_claim) == "friend_one" and "friend_slot" not in web.INVITES,
       "placeholder invite transfers cleanly to claimed RemiliaNET handle")

    fake.handle, fake.polls = "stranger_two", 0
    st, hdrs, _ = ask("/api/sign-in", {"email": "s2@example.com", "password": "pw", "code": c_claim}, address="192.0.2.103")
    pending = set_cookies(hdrs)["remidex_signin"][0]
    for _ in range(5):
        said = json.loads(ask("/api/sign-in", cookie=f"remidex_signin={pending}")[2])
        if said.get("error") or said.get("signed_in"):
            break
    ok(said.get("signed_in") is False and "stranger_two" not in web.INVITES and web.INVITE_CODES.get(c_claim) == "friend_one",
       "already-claimed invite code cannot be reused to enroll another uninvited account")

    # Code-gated user cannot bypass code check by supplying a codeless handle in POST /api/sign-in
    web.add_invite("codeless_friend")
    c_locked = web.generate_invite_code("locked_friend")
    fake.handle, fake.polls = "locked_friend", 0
    st, hdrs, _ = ask("/api/sign-in", {"email": "lf@example.com", "password": "pw", "handle": "codeless_friend"}, address="192.0.2.104")
    pending = set_cookies(hdrs)["remidex_signin"][0]
    for _ in range(5):
        said = json.loads(ask("/api/sign-in", cookie=f"remidex_signin={pending}")[2])
        if said.get("error") or said.get("signed_in"):
            break
    ok(said.get("signed_in") is False and "code" in (said.get("error") or "").lower(),
       "code-required handle cannot bypass its code via another codeless target_handle")
finally:
    web.ADMINS.discard("tester")
    web.remove_invite("friend_one")
    web.remove_invite("locked_friend")
    web.remove_invite("codeless_friend")

# One shared admin code belongs to one admin. The others keep a code of their own, and a saved password stays.
old_admins, old_admin_code = set(web.ADMINS), web.ADMIN_CODE
try:
    web.ADMINS = {"alpha_admin", "beta_admin"}
    web.ADMIN_CODE = "SHARED1"
    web.add_invite("alpha_admin")
    web.add_invite("beta_admin")
    alpha_code = web.generate_invite_code("alpha_admin")
    with web._invites_lock:
        web.INVITE_DETAILS["alpha_admin"]["password_hash"] = "pbkdf2_sha256$200000$abcd$ef"
    web.save_invites_to_disk()
    web.refresh_invites()
    alpha_now = web.INVITE_DETAILS["alpha_admin"]
    beta_now = web.INVITE_DETAILS["beta_admin"]
    ok(alpha_now.get("code") == alpha_code and alpha_now.get("password_hash", "").startswith("pbkdf2_sha256$")
       and beta_now.get("code") == "SHARED1" and web.INVITE_CODES.get("SHARED1") == "beta_admin"
       and web.INVITE_CODES.get(alpha_code) == "alpha_admin",
       f"a shared admin code is not copied onto every admin ({alpha_now.get('code')}, {beta_now.get('code')})")
    web.ADMINS = {"solo_admin"}
    web.ADMIN_CODE = "SOLOCODE"
    web.add_invite("solo_admin")
    web.generate_invite_code("solo_admin")
    web.refresh_invites()
    ok(web.INVITE_DETAILS["solo_admin"].get("code") == "SOLOCODE" and web.INVITE_CODES.get("SOLOCODE") == "solo_admin",
       "one admin still gets the configured admin code")
finally:
    web.ADMINS = old_admins
    web.ADMIN_CODE = old_admin_code
    for gone_admin in ("alpha_admin", "beta_admin", "solo_admin"):
        web.remove_invite(gone_admin)
    web.refresh_invites()

def _same_moment(calls):
    barrier = threading.Barrier(len(calls))
    found = []

    def run(call):
        barrier.wait(timeout=5)
        found.append(call())

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return found

web.add_invite("race_user")
race_code = web.generate_invite_code("race_user")
race_results = _same_moment([
    lambda: ask("/api/sign-in", {"mode": "password", "handle": "race_user", "code": race_code, "password": "password-one"}, address="198.51.100.21")[0],
    lambda: ask("/api/sign-in", {"mode": "password", "handle": "race_user", "code": race_code, "password": "password-two"}, address="198.51.100.22")[0],
])
race_sessions = [entry.get("handle") for entry in web.sessions.known.values()].count("race_user")
ok(sorted(race_results) == [200, 403] and race_sessions == 1 and "race_user" not in web._setup_claims,
   f"two first-time setups with one invite code make one session ({race_results}, sessions={race_sessions})")
web.sessions.drop(handle="race_user")
web.remove_invite("race_user")
shutil.rmtree(web.USERS_DIR / "race_user", ignore_errors=True)

web.INVITES.add("*")
try:
    open_results = _same_moment([
        lambda: ask("/api/sign-in", {"mode": "password", "handle": "open_race", "password": "password-open"}, address="198.51.100.23")[0],
        lambda: ask("/api/sign-in", {"mode": "password", "handle": "open_race", "password": "password-open"}, address="198.51.100.24")[0],
    ])
finally:
    web.INVITES.discard("*")
open_sessions = [entry.get("handle") for entry in web.sessions.known.values()].count("open_race")
ok(sorted(open_results) == [200, 403] and open_sessions == 1 and "open_race" not in web._setup_claims,
   f"two open-invite setups of one new handle make one session ({open_results}, sessions={open_sessions})")
web.sessions.drop(handle="open_race")
web.remove_invite("open_race")
shutil.rmtree(web.USERS_DIR / "open_race", ignore_errors=True)

# 3. ADMINS fallback only promotes the first non-* handle when REMIDEX_ADMINS is unset
ok(web._parse_handles("owner,friend1,friend2")[:1] == ["owner"], "ADMINS fallback takes only the first handle from REMIDEX_INVITES")

# 4. Mock Neon DB: restore_all_from_db restores craft_stats + seeded cleanly before add_seed; remove_invite isn't resurrected on transient DB error
import types  # noqa: E402


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.rows = []
        if self.state.get("fail_delete") and "DELETE FROM invites" in sql:
            raise RuntimeError("transient neon blip")
        if sql.startswith("SELECT handle, code"):
            self.rows = [(h, v.get("code"), v.get("claimed", False)) for h, v in self.state["invites"].items()]
        elif sql.startswith("SELECT handle, created_at, seen_at FROM sessions WHERE token_hash ="):
            row = self.state.setdefault("sessions", {}).get(params[0])
            if row:
                self.rows = [(row["handle"], row["created_at"], row["seen_at"])]
        elif sql.startswith("SELECT token_hash"):
            self.rows = [(k, v["handle"], v["created_at"], v["seen_at"]) for k, v in self.state.setdefault("sessions", {}).items()]
        elif sql.startswith("SELECT payload FROM user_state WHERE handle ="):
            p = self.state.setdefault("users", {}).get(params[0])
            if p is not None:
                self.rows = [(p,)]
        elif sql.startswith("SELECT handle, payload FROM user_state"):
            self.rows = list(self.state.setdefault("users", {}).items())
        elif sql.startswith("SELECT key, payload FROM shared_state"):
            self.rows = list(self.state["shared"].items())
        elif "INSERT INTO sessions" in sql:
            self.state.setdefault("sessions", {})[params[0]] = {"handle": params[1], "created_at": params[2], "seen_at": params[3]}
        elif "DELETE FROM sessions WHERE token_hash = ANY" in sql:
            for k in params[0]:
                self.state.setdefault("sessions", {}).pop(k, None)
        elif "INSERT INTO user_state" in sql:
            self.state.setdefault("users", {})[params[0]] = params[1]
        elif "INSERT INTO invites" in sql:
            h = params[0]
            c = params[1] if len(params) > 1 else None
            cl = params[2] if len(params) > 2 else False
            if "DO NOTHING" not in sql or h not in self.state["invites"]:
                self.state["invites"][h] = {"code": c, "claimed": cl}
        elif "DELETE FROM invites WHERE handle = ANY" in sql:
            for h in params[0]:
                self.state["invites"].pop(h, None)
        elif "DELETE FROM invites WHERE handle =" in sql:
            self.state["invites"].pop(params[0], None)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    def __init__(self, state):
        self.state = state
        self.closed = False

    def cursor(self):
        return FakeCursor(self.state)

    def commit(self):
        self.state["commits"] = self.state.get("commits", 0) + 1

    def rollback(self):
        self.state["rollbacks"] = self.state.get("rollbacks", 0) + 1

    def close(self):
        self.closed = True


fake_db_state = {
    "invites": {"keep_me": {"code": "REMI-111111", "claimed": False}, "drop_me": {"code": "REMI-222222", "claimed": False}},
    "shared": {
        "craft_stats": json.dumps({"recipe_a": {"n": 42, "outs": {"green": 10}}}),
        "seeded": json.dumps({"added": ["seedmark1"]}),
    },
    "fail_delete": True,
}
orig_db_url = web.DATABASE_URL
orig_psycopg2 = sys.modules.get("psycopg2")
fake_psycopg2 = types.SimpleNamespace(connect=lambda url: FakeConn(fake_db_state))
try:
    sys.modules["psycopg2"] = fake_psycopg2
    web.DATABASE_URL = "postgres://fake"
    web._reset_db()
    recipes.CRAFT_STATS_FILE.unlink(missing_ok=True)
    web.SEEDED_FILE.unlink(missing_ok=True)
    web.restore_all_from_db()
    ok(pb.read_json(recipes.CRAFT_STATS_FILE).get("recipe_a", {}).get("n") == 42
       and pb.read_json(web.SEEDED_FILE).get("added") == ["seedmark1"],
       "restore_all_from_db restores craft_stats and seeded marker from Neon before add_seed")
    web.refresh_invites()
    web.remove_invite("drop_me")
    web.refresh_invites()
    ok("drop_me" not in web.INVITES and "drop_me" in web._pending_invite_deletes,
       "remove_invite stays removed across refresh_invites even when Neon DELETE fails")
    fake_db_state["fail_delete"] = False
    web.refresh_invites()
    ok("drop_me" not in fake_db_state["invites"] and "drop_me" not in web._pending_invite_deletes,
       "queued Neon invite delete flushes automatically once Neon reconnects")
    commits_before = fake_db_state.get("commits", 0)
    db_details = web.load_invites_from_db()
    ok(isinstance(db_details, dict) and fake_db_state.get("commits", 0) > commits_before,
       "read-only load_invites_from_db commits cleanly instead of leaving an open transaction")
    web.add_invite("neon_ci_user")
    gen_code = web.generate_invite_code("neon_ci_user")
    ok("neon_ci_user" in fake_db_state["invites"] and fake_db_state["invites"]["neon_ci_user"]["code"] == gen_code,
       "add_invite + generate_invite_code persist to Neon cleanly")

    # Lazy DB recovery: if local sessions cache and user folder are wiped, Handler.session restores both from Neon on demand
    ci_home = web.USERS_DIR / "neon_ci_user"
    ci_home.mkdir(parents=True, exist_ok=True)
    pb.write_json(ci_home / "cookies.json", {"cookies": [{"name": "session", "value": "neon_ci_user"}]})
    pb.write_json(ci_home / "state.json", {"handle": "neon_ci_user"})
    web.sync_user_to_db(ci_home)
    ci_tok = web.sessions.new("neon_ci_user")
    ci_cookie = f"bad=\"broken; remidex={ci_tok}"
    with web.sessions.lock:
        web.sessions.known.clear()
        web.sessions.save()
    shutil.rmtree(ci_home)
    rec_status = ask("/api/status", cookie=ci_cookie)[0]
    ok(rec_status == 200 and ci_home.is_dir(),
       f"Handler.session lazily restores session + user folder from Neon even alongside a malformed sibling cookie ({rec_status})")

    # Returning authenticated user with needs_login skips the Invite code prompt
    pb.write_json(ci_home / "state.json", {"handle": "neon_ci_user", "needs_login": True})
    reauth_info = json.loads(ask("/api/sign-in", cookie=f"remidex={ci_tok}")[2])
    ok(reauth_info.get("signed_in") is False and reauth_info.get("handle") == "neon_ci_user" and reauth_info.get("needs_code") is False,
       f"GET /api/sign-in identifies already-signed-in RemiDex user instead of re-prompting for invite code ({reauth_info})")
    fake.handle, fake.polls = "neon_ci_user", 0
    web.started_from.clear()
    re_st, re_hdrs, _ = ask("/api/sign-in", {"email": "ci@example.com", "password": "pw", "handle": "neon_ci_user"}, cookie=f"remidex={ci_tok}")
    re_pend = set_cookies(re_hdrs)["remidex_signin"][0]
    for _ in range(5):
        re_said = json.loads(ask("/api/sign-in", cookie=f"remidex={ci_tok}; remidex_signin={re_pend}")[2])
        if re_said.get("error") or re_said.get("signed_in"):
            break
    ok(re_st == 200 and re_said.get("signed_in") is True,
       f"authenticated user with needs_login can re-sign in without re-entering invite code ({re_said})")

    web.desks.stop(ci_home)
    shutil.rmtree(ci_home, ignore_errors=True)
    web.remove_invite("neon_ci_user")
finally:
    web._reset_db()
    web.DATABASE_URL = orig_db_url
    if orig_psycopg2 is None:
        sys.modules.pop("psycopg2", None)
    else:
        sys.modules["psycopg2"] = orig_psycopg2
    web.remove_invite("keep_me")
    web.remove_invite("drop_me")

# 5b. cache_profile_views marks empty notification categories as seeded so subsequent runs fetch 1 page instead of 6
class EmptyNotesSite:
    def __init__(self):
        self.pages = []

    def api(self, method, path, body=None):
        self.pages.append(path)
        return 200, {"notifications": [], "pagination": {"hasMore": True}}


empty_site = EmptyNotesSite()
empty_state = {"views_check_at": 0}
(pb.DASH_DIR / "views.json").unlink(missing_ok=True)
(pb.DASH_DIR / "social.json").unlink(missing_ok=True)
social.cache_profile_views(empty_site, empty_state)
first_pages = len(empty_site.pages)
empty_site.pages.clear()
empty_state["views_check_at"] = 0
social.cache_profile_views(empty_site, empty_state)
second_pages = len(empty_site.pages)
ok(first_pages > second_pages and second_pages == 1 + len(social.SOCIAL_NOTES),
   f"empty notification kinds seed once ({first_pages} GETs) then poll 1 page per kind ({second_pages} GETs)")

# 5. Desks.port sets REMIDEX_NO_FEED_WATCH=1 and evicts idle desks past DESKS_MOST
orig_desk_cmd, orig_desks_most = web.DESK_COMMAND, web.DESKS_MOST
local_desks = web.Desks()
try:
    web.DESKS_MOST = 1
    web.DESK_COMMAND = [
        sys.executable, "-c",
        "import os, pathlib, socket, time; "
        "pathlib.Path(os.environ['REMIDEX_HOME'], 'no_feed.txt').write_text(os.environ.get('REMIDEX_NO_FEED_WATCH', '')); "
        "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
        "s.bind(('127.0.0.1', int(os.environ['REMIDEX_PORT']))); s.listen(1); time.sleep(30)",
    ]
    h1, h2 = web.USERS_DIR / "_desk1", web.USERS_DIR / "_desk2"
    h1.mkdir(parents=True, exist_ok=True); h2.mkdir(parents=True, exist_ok=True)
    local_desks.port(h1)
    ok((h1 / "no_feed.txt").read_text() == "1", "Desks.port sets REMIDEX_NO_FEED_WATCH=1 on spawned dashboards")
    local_desks.port(h2)
    ok(h1 not in local_desks.desks and h2 in local_desks.desks, "Desks.port evicts idle desks past DESKS_MOST")
finally:
    local_desks.stop_all()
    web.DESK_COMMAND, web.DESKS_MOST = orig_desk_cmd, orig_desks_most

# 6. Password auth, companion extension bundle, and RelayHub SSE request/CF roundtrip
EXT_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"


def ask_ext(path, token, body=None, origin=EXT_ORIGIN, stream=False):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    headers = {"Host": "remidex.test", "X-Forwarded-Proto": "https"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if origin is not None:
        headers["Origin"] = origin
    if body is not None:
        headers["Content-Type"] = "application/json"
    connection.request("GET" if body is None else "POST", path, body=None if body is None else json.dumps(body).encode(), headers=headers)
    answer = connection.getresponse()
    if stream:
        return connection, answer
    raw = answer.read()
    connection.close()
    return answer.status, answer.headers, raw


orig_relay_url = os.environ.get("REMIDEX_RELAY_URL")
orig_relay_secret = os.environ.get("REMIDEX_RELAY_SECRET")
orig_remidex_home = os.environ.get("REMIDEX_HOME")
orig_remidex_handle = os.environ.get("REMIDEX_HANDLE")
orig_cookies = core.COOKIES_FILE
orig_state = core.STATE_FILE
pw_home = web.USERS_DIR / "pw_user"
web.add_invite("pw_user")
pw_code = web.generate_invite_code("pw_user")
web.add_invite("uninit_user")
uninit_code = web.generate_invite_code("uninit_user")
sse_conn = None
sse_thread = None
try:
    st_z, _, zip_bytes = ask("/companion.zip")
    zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    expected_zip = {f"remidex-companion/{name}" for name in ("manifest.json", "background.js", "remilia.js", "remidex_bridge.js", "popup.html", "popup.js", "icons/icon128.png")}
    manifest_data = json.loads(zf.read("remidex-companion/manifest.json").decode("utf-8"))
    ok(st_z == 200 and expected_zip <= set(zf.namelist())
       and {"storage", "tabs", "alarms", "cookies", "scripting"} <= set(manifest_data.get("permissions") or []),
       f"GET /companion.zip bundles the Chrome extension files and manifest permissions ({len(zf.namelist())} entries)")

    inv_before = json.loads(ask("/api/invited", {"code": pw_code})[2])
    ok(inv_before.get("invited") is True and inv_before.get("handle") == "pw_user" and inv_before.get("has_password") is False,
       f"POST /api/invited reports has_password=False before password setup ({inv_before})")

    bad_short = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "code": pw_code, "password": "short"}, address="198.51.100.40")[0]
    bad_uninit = ask("/api/sign-in", {"mode": "password", "handle": "uninit_user", "password": "secret-password-9"}, address="198.51.100.40")[0]
    ok(bad_short in (400, 403) and bad_uninit == 403,
       f"password setup rejects <8 char password ({bad_short}) and uninitialized handle without code ({bad_uninit})")

    st_pw, hdr_pw, body_pw = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "code": pw_code, "password": "secret-password-9"}, address="198.51.100.41")
    pw_res = json.loads(body_pw)
    pw_cookie = f"remidex={set_cookies(hdr_pw)['remidex'][0]}"
    ok(st_pw == 200 and pw_res.get("signed_in") is True and pw_res.get("handle") == "pw_user" and pw_home.is_dir(),
       f"invite code + password creates user account and session ({st_pw}, {pw_res})")

    inv_after = json.loads(ask("/api/invited", {"handle": "pw_user"})[2])
    bad_wrong = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "password": "wrong-password-1"}, address="198.51.100.41")[0]
    st_ret, hdr_ret, body_ret = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "password": "secret-password-9"}, address="198.51.100.42")
    ok(inv_after.get("has_password") is True and bad_wrong == 403 and st_ret == 200 and json.loads(body_ret).get("signed_in") is True,
       f"returning user signs in with handle + password while wrong password is rejected ({inv_after}, {bad_wrong}, {st_ret})")
    pw_cookie = f"remidex={set_cookies(hdr_ret)['remidex'][0]}"

    tok_info = json.loads(ask("/api/companion/token", cookie=pw_cookie)[2])
    tok1 = tok_info.get("token", "")
    rot_info = json.loads(ask("/api/companion/token", {}, cookie=pw_cookie)[2])
    tok2 = rot_info.get("token", "")
    ok(tok1 and tok2 and tok1 != tok2, "companion token can be fetched and rotated by signed-in user")

    victim = web.USERS_DIR / "feed_victim"
    victim.mkdir(exist_ok=True)
    pb.write_json(victim / "state.json", {"handle": "feed_victim"})
    pb.write_json(victim / "feed_us.json", {"events": [{"id": "keep"}]})
    social._PEOPLE["at"] = 0
    bad_feed = ask_ext("/api/companion/feed", tok2, {"events": [
        {"type": "poke", "from": {"handle": "attacker"}, "to": {"handle": "feed_victim"}},
        {"id": True, "type": "poke", "to": {"handle": "feed_victim"}},
    ]})
    good_feed = ask_ext("/api/companion/feed", tok2, {"events": [
        {"id": "n1", "type": "poke", "from": {"handle": "attacker"}, "to": {"handle": "feed_victim"}},
    ]})
    victim_news = pb.read_json(victim / "feed_us.json").get("events")
    shared_news = pb.read_json(social.REMILIA_FEED_FILE).get("events") or []
    ok(json.loads(bad_feed[2]).get("count") == 0 and json.loads(good_feed[2]).get("count") == 1
       and victim_news == [{"id": "keep"}] and any(ev.get("id") == "n1" for ev in shared_news),
       "a companion feed post does not write another person's news, and an event needs an id")
    shutil.rmtree(victim, ignore_errors=True)

    evil_reply = ask_ext("/api/companion/reply", tok2, {"id": "x", "status": 200, "body": "{}"}, origin="https://evil.example")[0]
    bad_tok_reply = ask_ext("/api/companion/reply", tok1, {"id": "x", "status": 200, "body": "{}"})[0]
    ok(evil_reply == 403 and bad_tok_reply in (401, 403),
       f"companion endpoint blocks untrusted web origin ({evil_reply}) and old token ({bad_tok_reply})")

    hub_url = web.relay_hub.start()
    os.environ["REMIDEX_RELAY_URL"] = hub_url
    os.environ["REMIDEX_RELAY_SECRET"] = web.relay_hub.secret
    os.environ["REMIDEX_HOME"] = str(pw_home)
    os.environ["REMIDEX_HANDLE"] = "pw_user"
    support.patch(COOKIES_FILE=pw_home / "cookies.json", STATE_FILE=pw_home / "state.json")

    sse_conn, sse_resp = ask_ext("/api/companion/stream", tok2, stream=True)
    ok(sse_resp.status == 200, f"extension opens authenticated SSE stream ({sse_resp.status})")
    hello_st = ask_ext("/api/companion/hello", tok2, {"tab_open": True, "cf_blocked": False, "remilia_handle": "pw_user"})[0]
    comp_st = json.loads(ask("/api/companion/status", cookie=pw_cookie)[2])
    ok(hello_st == 200 and comp_st.get("connected") is True and comp_st.get("tab_open") is True and web.relay_hub.can_run("pw_user"),
       f"hello marks companion connected and runnable ({hello_st}, {comp_st})")

    seen_calls = []
    stop_sse = threading.Event()

    def sse_worker():
        event_name = ""
        while not stop_sse.is_set():
            try:
                line_bytes = sse_resp.readline()
            except Exception:
                break
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8", "replace").strip()
            if line.startswith("event:"):
                event_name = line.partition(":")[2].strip()
            elif line.startswith("data:") and event_name == "call":
                call = json.loads(line.partition(":")[2].strip())
                seen_calls.append(call)
                url = call.get("url", "")
                if "/api/profile/whoami" in url:
                    ask_ext("/api/companion/reply", tok2, {
                        "id": call["id"],
                        "status": 403,
                        "cf_challenge": True,
                        "headers": {"content-type": "text/html"},
                        "text": "<html><title>Just a moment...</title><script src='https://challenges.cloudflare.com/turnstile'></script></html>",
                    })
                elif "/api/profile/me" in url:
                    ask_ext("/api/companion/reply", tok2, {
                        "id": call["id"],
                        "status": 200,
                        "headers": {"content-type": "application/json"},
                        "text": json.dumps({"handle": "pw_user", "display_name": "PW User"}),
                    })
                else:
                    ask_ext("/api/companion/reply", tok2, {
                        "id": call["id"],
                        "status": 200,
                        "headers": {"content-type": "application/json"},
                        "text": json.dumps({"beetles": 42}),
                    })
                event_name = ""

    sse_thread = threading.Thread(target=sse_worker, daemon=True)
    sse_thread.start()

    relay_site = browser.Site(cookies_file=pw_home / "cookies.json")
    api_st, api_data = relay_site.api("GET", "/api/beetle/user")
    dash_data = dashboard._fetch_json(f"{pb.SITE}/api/profile/me")
    ok(api_st == 200 and api_data == {"beetles": 42} and (dash_data or {}).get("handle") == "pw_user",
       f"Site.api and dashboard._fetch_json proxy through RelayHub SSE ({api_st} {api_data}, {dash_data})")

    # Cloudflare 403 from extension pauses rounds without logging user out
    cf_raised = None
    try:
        relay_site.require_sign_in()
    except Exception as exc:
        cf_raised = exc
    pb.write_json(pw_home / "state.json", {"handle": "pw_user", "next_slot_at": 0})
    orig_round_cmd = web.ROUND_COMMAND
    web.ROUND_COMMAND = [sys.executable, "-c", "import time; time.sleep(5)"]
    try:
        web.scheduler.look()
        sched_blocked = not web.scheduler.running(pw_home)
    finally:
        web.scheduler.stop_all()
        web.ROUND_COMMAND = orig_round_cmd
    ok(isinstance(cf_raised, RuntimeError) and not isinstance(cf_raised, browser.NeedsLogin)
       and web.signed_in(pw_home) and not web.relay_hub.can_run("pw_user") and sched_blocked
       and not pb.read_json(pw_home / "state.json").get("needs_login"),
       f"Cloudflare challenge pauses scheduler cleanly without setting needs_login ({type(cf_raised).__name__})")

    stop_sse.set()
    try:
        if sse_conn.sock:
            sse_conn.sock.close()
    except Exception:
        pass
    sse_conn.close()
    sse_conn = None

    # Security regressions: cookie auth blocked on companion stream, rotation disconnects active SSE, dummy/hijack/overwrite blocked
    cookie_stream_st = ask("/api/companion/stream", cookie=pw_cookie)[0]
    ok(cookie_stream_st == 401, f"GET /api/companion/stream requires Bearer companion token, not web cookie ({cookie_stream_st})")

    sse_conn2, sse_resp2 = ask_ext("/api/companion/stream", tok2, stream=True)
    sse_conn2.settimeout if hasattr(sse_conn2, "settimeout") else None
    hello_line = sse_resp2.readline()
    rot_res = json.loads(ask("/api/companion/token", {}, cookie=pw_cookie)[2])
    tok3 = rot_res.get("token", "")
    eof_after_rotate = False
    while True:
        chunk = sse_resp2.readline()
        if not chunk:
            eof_after_rotate = True
            break
    try:
        sse_conn2.close()
    except Exception:
        pass
    ok(tok3 and tok3 != tok2 and b"hello" in hello_line and eof_after_rotate,
       "rotating companion token closes previously active SSE stream")

    # pfp.remilia.net 200 reply must not clear cf_blocked triggered by www.remilia.net
    sse_conn3, sse_resp3 = ask_ext("/api/companion/stream", tok3, stream=True)
    stop_sse3 = threading.Event()

    def sse_worker3():
        ev_n = ""
        while not stop_sse3.is_set():
            try:
                lb = sse_resp3.readline()
            except Exception:
                break
            if not lb:
                break
            ln = lb.decode("utf-8", "replace").strip()
            if ln.startswith("event:"):
                ev_n = ln.partition(":")[2].strip()
            elif ln.startswith("data:") and ev_n == "call":
                call = json.loads(ln.partition(":")[2].strip())
                u = call.get("url", "")
                if "pfp.remilia.net" in u:
                    ask_ext("/api/companion/reply", tok3, {"id": call["id"], "status": 200, "headers": {"content-type": "image/png"}, "body_b64": "iVBORw0KGgo="})
                elif "/api/profile/whoami" in u:
                    ask_ext("/api/companion/reply", tok3, {"id": call["id"], "status": 403, "cf_challenge": True, "headers": {}, "text": "<title>Just a moment...</title>"})
                elif "/api/chats/1/messages" in u:
                    sent_chat_calls.append(call)
                    ask_ext("/api/companion/reply", tok3, {"id": call["id"], "status": 201, "headers": {}, "text": "{}"})
                else:
                    ask_ext("/api/companion/reply", tok3, {"id": call["id"], "status": 200, "headers": {}, "text": "{}"})
                ev_n = ""

    sent_chat_calls = []
    t3 = threading.Thread(target=sse_worker3, daemon=True)
    t3.start()
    relay.request("pw_user", "GET", "https://www.remilia.net/api/profile/whoami")
    cf_on = web.relay_hub.status("pw_user").get("cf_blocked")
    relay.request("pw_user", "GET", "https://pfp.remilia.net/u/avatar.png")
    cf_still_on = web.relay_hub.status("pw_user").get("cf_blocked")
    relay.request("pw_user", "GET", "https://www.remilia.net/api/beetle/user")
    cf_cleared = not web.relay_hub.status("pw_user").get("cf_blocked")
    live_send_st, _, live_send_body = ask_ext("/api/companion/chat/send", tok3, {"text": "  hello from companion  ", "reply_to": 101}, origin=None)
    stop_sse3.set()
    try:
        if sse_conn3.sock:
            sse_conn3.sock.close()
        sse_conn3.close()
    except Exception:
        pass
    t3.join(timeout=1)
    ok(cf_on is True and cf_still_on is True and cf_cleared is True,
       f"pfp.remilia.net replies never clear main-site cf_blocked while www.remilia.net 200 clears it ({cf_on}, {cf_still_on}, {cf_cleared})")
    ok(live_send_st == 200 and json.loads(live_send_body).get("mode") == "companion" and len(sent_chat_calls) == 1
       and sent_chat_calls[0].get("body") == {"text": "hello from companion", "in_reply_to_id": 101},
       f"POST /api/companion/chat/send relays directly through live Companion ({live_send_st}, {live_send_body}, {sent_chat_calls})")

    cookie_send_st = ask("/api/companion/chat/send", {"text": "hi"}, cookie=pw_cookie)[0]
    bad_send_st = ask_ext("/api/companion/chat/send", tok3, {"text": "   "}, origin=None)[0]
    web.relay_hub.disconnect("pw_user")
    (pw_home / "cookies.json").unlink(missing_ok=True)
    off_send_st = ask_ext("/api/companion/chat/send", tok3, {"text": "hi"}, origin=None)[0]
    (pw_home / "cookies.json").write_text("[]")
    q_send_st, _, q_send_body = ask_ext("/api/companion/chat/send", tok3, {"text": "queued hi"}, origin=None)
    q_doc = pb.read_json(pw_home / "chat_out.json")
    (pw_home / "cookies.json").unlink(missing_ok=True)
    (pw_home / "chat_out.json").unlink(missing_ok=True)
    ok(cookie_send_st == 401 and bad_send_st == 400 and off_send_st == 503
       and q_send_st == 202 and json.loads(q_send_body).get("mode") == "queued"
       and len(q_doc.get("queue") or []) == 1 and q_doc["queue"][0]["text"] == "queued hi",
       f"POST /api/companion/chat/send validates auth/body and handles offline/queued modes ({cookie_send_st}, {bad_send_st}, {off_send_st}, {q_send_st}, {q_doc})")

    # Companion gift status in /hello + /api/companion/chat + /api/companion/streaming
    gift_hello = ask_ext("/api/companion/hello", tok3, {
        "tab_open": True,
        "cf_blocked": False,
        "remilia_handle": "pw_user",
        "gift": {"present": True, "ready": False, "label": "Christmas Gift", "description": "Not yet!", "url": "https://www.remilia.net/home"},
    })
    saved_gift = pb.read_json(pw_home / "dashboard" / "gifts.json")
    ok(gift_hello[0] == 200 and saved_gift.get("source") == "companion" and saved_gift.get("gift", {}).get("present") is True
       and saved_gift.get("gift", {}).get("ready") is False and saved_gift.get("gift", {}).get("label") == "Christmas Gift",
       f"/api/companion/hello persists holiday gift metadata ({gift_hello[0]}, {saved_gift})")

    cookie_chat_st = ask("/api/companion/chat", {"events": []}, cookie=pw_cookie)[0]
    chat_res = ask_ext("/api/companion/chat", tok3, {"events": [
        {"type": "subscribed", "payload": {"chat_id": 1, "global": {
            "messages": {"101": {"id": 101, "chat_id": 1, "author_id": 7, "body": "gm web", "created_at": 1700000001000, "images": [], "reactions": []}},
            "users": {"7": {"id": 7, "handle": "alice", "display_name": "Alice"}},
            "roses_tiers": {"7": "silver"},
        }}},
        {"type": "typing", "payload": {"chat_id": 1, "user_id": 7, "is_typing": True}},
        {"type": "deliver", "payload": {"chat_id": 99, "message_id": 999, "global": {"messages": {"999": {"id": 999, "chat_id": 99, "author_id": 8, "body": "dm"}}}}},
    ]})
    saved_chat = pb.read_json(pw_home / "dashboard" / "chat.json")
    ok(cookie_chat_st == 401 and chat_res[0] == 200 and json.loads(chat_res[2]).get("count") == 2
       and 101 in (saved_chat.get("chat") or {}).get("message_ids", [])
       and 999 not in (saved_chat.get("chat") or {}).get("message_ids", [])
       and (saved_chat.get("chat") or {}).get("global", {}).get("roses_tiers", {}).get("7") == "silver",
       f"/api/companion/chat requires Bearer, filters non-global chat_ids, and merges WS events ({cookie_chat_st}, {chat_res[0]}, {saved_chat.get('chat', {}).get('message_ids')})")

    cookie_stream_post = ask("/api/companion/streaming", {"is_active": True}, cookie=pw_cookie)[0]
    bad_stream_st = ask_ext("/api/companion/streaming", tok3, ["bad"])[0]
    good_stream = ask_ext("/api/companion/streaming", tok3, {"is_active": True, "channel_name": "remicast", "embed_url": "https://www.remilia.net/stream/remicast"})
    saved_stream = pb.read_json(social.REMICAST_FILE)
    ok(cookie_stream_post == 401 and bad_stream_st == 400 and good_stream[0] == 200
       and saved_stream.get("active") is True and saved_stream.get("channel") == "remicast"
       and saved_stream.get("url") == "https://www.remilia.net/stream/remicast",
       f"/api/companion/streaming requires Bearer, rejects bad payloads, and stores RemiCast status ({cookie_stream_post}, {bad_stream_st}, {good_stream[0]}, {saved_stream})")

    cookie_chat_get = ask("/api/companion/chat", cookie=pw_cookie)[0]
    get_chat = ask_ext("/api/companion/chat", tok3, origin=None)
    get_since = ask_ext("/api/companion/chat?since=101", tok3, origin=None)
    chat_body = json.loads(get_chat[2]) if get_chat[0] == 200 else {}
    since_body = json.loads(get_since[2]) if get_since[0] == 200 else {}
    ok(cookie_chat_get == 401 and get_chat[0] == 200 and chat_body.get("ok") is True and chat_body.get("handle") == "pw_user"
       and len(chat_body.get("messages") or []) == 1 and chat_body["messages"][0]["id"] == 101
       and chat_body["messages"][0]["roses"] == "silver" and (chat_body.get("remicast") or {}).get("channel") == "remicast"
       and get_since[0] == 200 and since_body.get("messages") == [],
       f"GET /api/companion/chat requires Bearer, returns formatted chat + remicast, and honors ?since= ({cookie_chat_get}, {get_chat[0]}, {chat_body}, {since_body})")

    # Security regressions on invite claiming & password setup
    web.add_invite("codeless_pw")
    web.add_invite("slot_hijack")
    slot_code = web.generate_invite_code("slot_hijack")
    web.add_invite("victim_pw")
    web.generate_invite_code("victim_pw")
    dummy_st = ask("/api/sign-in", {"mode": "password", "handle": "codeless_pw", "code": "FAKE-CODE", "password": "attacker-password"}, address="198.51.100.70")[0]
    hijack_st = ask("/api/sign-in", {"mode": "password", "handle": "victim_pw", "code": slot_code, "password": "attacker-password"}, address="198.51.100.71")[0]
    slot_still_unclaimed = json.loads(ask("/api/invited", {"code": slot_code}, address="198.51.100.72")[2]).get("handle") == "slot_hijack"
    overwrite_st = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "code": pw_code, "password": "overwrite-attempt-9"}, address="198.51.100.73")[0]
    ok(dummy_st == 403 and hijack_st == 403 and slot_still_unclaimed and overwrite_st == 403,
       f"blocks codeless dummy-code bypass ({dummy_st}), placeholder cross-account hijack ({hijack_st}, intact={slot_still_unclaimed}), and static-code password overwrite ({overwrite_st})")
    web.remove_invite("codeless_pw")
    web.remove_invite("slot_hijack")
    web.remove_invite("victim_pw")

    # Rate limit on POST /api/invited
    inv_codes = [ask("/api/invited", {"code": "WRONG"}, address="198.51.100.88")[0] for _ in range(31)]
    ok(inv_codes[:30] == [200] * 30 and inv_codes[30] == 429, f"POST /api/invited rate-limits after 30 checks/5m ({inv_codes[-3:]})")

    # Password login succeeds even alongside a stale remidex_signin cookie
    ch_pw_st = ask("/api/companion/password", {"password": "new-password-99"}, cookie=pw_cookie)[0]
    old_fail = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "password": "secret-password-9"}, address="198.51.100.43")[0]
    new_ok = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "password": "new-password-99"}, cookie="remidex_signin=stale-token", address="198.51.100.44")[0]
    ok(ch_pw_st == 200 and old_fail == 403 and new_ok == 200,
       f"POST /api/companion/password updates RemiDex login password even with stale pending cookie ({ch_pw_st}, {old_fail}, {new_ok})")

    # Malformed Content-Length on Handler.relay rejects 400 cleanly
    bad_conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    bad_conn.request("POST", "/api/switch", body=b"{}", headers={"Host": "remidex.test", "X-Forwarded-Proto": "https", "Origin": SITE, "Cookie": pw_cookie, "Content-Length": "bad"})
    bad_st = bad_conn.getresponse().status
    bad_conn.close()
    ok(bad_st == 400, f"Handler.relay rejects malformed Content-Length cleanly with 400 ({bad_st})")

    # Cold-start DB overwrite guard: sync skips overwriting Neon while restore failed
    orig_restored, orig_att = web._db_restored, web._db_restore_attempted
    web._db_restored, web._db_restore_attempted = False, True
    try:
        web.sync_shared_to_db()
        web.sync_user_to_db(pw_home)
    finally:
        web._db_restored, web._db_restore_attempted = orig_restored, orig_att

    # ---- Batch 3 regression checks ----
    # 1. relay URL validation, malformed status / corrupt base64, and text fallback on empty body_b64
    ok(not relay.is_remilia_url("//evil.example/a") and not relay.is_remilia_url("ftp://remilia.net/a")
       and relay.is_remilia_url("/api/beetle/user"),
       "relay.is_remilia_url blocks protocol-relative // and non-HTTP schemes")
    orig_urlopen = relay.urllib.request.urlopen
    orig_relay_env = os.environ.get("REMIDEX_RELAY_URL")
    os.environ["REMIDEX_RELAY_URL"] = "http://127.0.0.1:9/relay"

    class _MockRelayResp:
        def __init__(self, payload):
            self._data = json.dumps(payload).encode()

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    try:
        relay.urllib.request.urlopen = lambda req, timeout=30: _MockRelayResp({"status": 200, "body_b64": "", "text": '{"ok": 1}'})
        st_txt, _, bytes_txt, _, err_txt = relay.request("pw_user", "GET", "/api/x")
        relay.urllib.request.urlopen = lambda req, timeout=30: _MockRelayResp({"status": "nan", "body_b64": "AAAA"})
        st_bad, _, _, _, err_bad = relay.request("pw_user", "GET", "/api/x")
        relay.urllib.request.urlopen = lambda req, timeout=30: _MockRelayResp({"status": 200, "body_b64": "not-valid-b64!!!"})
        st_b64, _, _, _, err_b64 = relay.request("pw_user", "GET", "/api/x")
    finally:
        relay.urllib.request.urlopen = orig_urlopen
        if orig_relay_env is None:
            os.environ.pop("REMIDEX_RELAY_URL", None)
        else:
            os.environ["REMIDEX_RELAY_URL"] = orig_relay_env
    ok(st_txt == 200 and bytes_txt == b'{"ok": 1}' and err_txt is None
       and st_bad == 0 and err_bad == "bad_relay_payload" and err_b64 == "bad_relay_payload",
       f"relay.request falls back to text on empty body_b64 and rejects corrupt status/base64 ({err_txt}, {err_bad}, {err_b64})")

    # 2. dashboard validation (no HTTP 500 on unhashable profile fields, bad backup fields, null next_slot_at/make)
    ok(dashboard.profile_request({"friendsDisplayed": [{"bad": 1}]}) is None, "profile_request rejects unhashable friend entry cleanly")
    ok(not dashboard._valid_backup_overrides({"make_queue": [{"keys": ["green"], "recipe": -1}]})
       and not dashboard._valid_backup_overrides({"beetleboy": {"catchBeetle": "yes"}}),
       "_valid_backup_overrides validates nested dict and make_queue recipe bounds")
    pb.write_json(pw_home / "state.json", {"handle": "pw_user", "next_slot_at": None})
    pb.write_json(pw_home / "overrides.json", {"social": None, "make": "corrupt"})
    ok(ask("/api/switch", {"action": "pokes", "auto": True}, cookie=pw_cookie, origin=SITE)[0] == 200
       and ask("/api/pause", {"task": "make", "paused": True}, cookie=pw_cookie, origin=SITE)[0] == 400,
       "dashboard endpoints handle null next_slot_at and malformed overrides without HTTP 500")
    ok(dashboard.image_type(b"\xff\xd8\xff\xe0jpeg") == "image/jpeg"
       and dashboard.image_type(b"<html>cf</html>") is None,
       "image_type validates JPEG magic bytes and rejects HTML")

    # 3. state_mod.cache_for_dashboard preserves pfpUrl on failure and skips missing.json on transient error
    orig_dash_dir, orig_game_file = state_mod.DASH_DIR, state_mod.GAME_FILE
    state_tmp = DATA / "batch3_state"
    state_tmp.mkdir(parents=True, exist_ok=True)
    state_mod.DASH_DIR = state_tmp / "dash"
    state_mod.GAME_FILE = state_tmp / "game.json"
    try:
        (state_mod.DASH_DIR).mkdir(parents=True, exist_ok=True)
        (state_mod.DASH_DIR / "pfp").write_bytes(b"\x89PNG\r\n\x1a\nold")
        pb.write_json(state_mod.DASH_DIR / "look.json", {"profile_pic_url": "/imgproxy/old"})
        pb.write_json(state_mod.GAME_FILE, {"cards": {"green": {"icon": "/icon/transient.png"}, "ladybug": {"icon": "/icon/404.png"}}})

        class _StateSite:
            look = {"profile_pic_url": "/imgproxy/new"}

            def download(self, p):
                return None

            def download_checked(self, p):
                return (None, 503) if "transient" in p else (None, 404)

        state_mod.cache_for_dashboard(_StateSite())
        saved_look = pb.read_json(state_mod.DASH_DIR / "look.json")
        saved_missing = pb.read_json(state_mod.DASH_DIR / "missing.json")
        ok(saved_look.get("profile_pic_url") == "/imgproxy/old"
           and "/icon/transient.png" not in saved_missing and "/icon/404.png" in saved_missing,
           f"cache_for_dashboard keeps old pfpUrl when download fails and skips transient 503 from missing.json ({saved_look}, {list(saved_missing)})")
    finally:
        state_mod.DASH_DIR = orig_dash_dir
        state_mod.GAME_FILE = orig_game_file
        shutil.rmtree(state_tmp, ignore_errors=True)

    # 4. settings NaN / negative recipe guards + recipes Bag.owns_hammer / trophy finish / _advance_queues priority
    ok(pb.is_number(float("nan")) is False and not pb.valid_make({"keys": ["green"], "recipe": -1, "set_at": 1.0, "start": 0}),
       "settings rejects NaN and negative recipe indices")
    bag_raw = pb.Bag({"inventory": {"hammer_t1": 1, "junk_cube_t1": 2}, "hammers": [{"hammer": "hammer_t1", "break_rate": 5}]}, {})
    bag_locked = bag_raw.without({"hammer_t1"})
    ok(bag_locked.owns_hammer("hammer_t1") and "hammer_t1" not in bag_locked.hammers(),
       "Bag.without preserves owns_hammer so Planner knows account already owns locked Tin Hammer")
    trophy_bag = pb.Bag({"inventory": {}}, {"trophy_mokia": {"beetle_name": "Mokia"}})
    ok(recipes.make_finished(trophy_bag, {"keys": ["trophy_mokia"], "start": 0, "set_at": 1.0}, recipes.recipe_book()[0]),
       "make_finished recognizes trophy completion from discovered bag.cards")
    adv_ovr = recipes.OVERRIDES_FILE
    orig_ovr_snapshot = pb.read_json(adv_ovr) if adv_ovr.exists() else None
    try:
        pb.write_json(adv_ovr, {
            "make": {"keys": ["green"], "recipe": None, "set_at": 1.0, "start": 100, "paused": False},
            "goal": None,
            "goal_queue": [{"quest": "junk_cube", "again": False}],
        })
        adv_book = recipes.recipe_book()[0]
        recipes.advance_queues(bag_raw, False, adv_book)
        after_adv = pb.read_json(adv_ovr)
        ok(after_adv["make"]["paused"] is False and after_adv.get("goal") == "junk_cube" and after_adv.get("goal_paused") is True,
           f"_advance_queues promotes queued quest as paused while active Auto make runs ({after_adv})")
    finally:
        if orig_ovr_snapshot is not None:
            pb.write_json(adv_ovr, orig_ovr_snapshot)
        else:
            adv_ovr.unlink(missing_ok=True)

    # 5. craft.beetlecraft 403 does not disable PURPLE_OFF; social.poke 0/CF 403 does not 6h-ban friend; share_feed deduplicates id
    from remidex import craft as _craft_mod  # noqa: E402
    _cf_state_file, _cf_game_file = core.STATE_FILE, state_mod.GAME_FILE
    orig_cf_state = _cf_state_file.read_bytes() if _cf_state_file.exists() else None
    orig_cf_game = _cf_game_file.read_bytes() if _cf_game_file.exists() else None
    orig_craft_gap = _craft_mod.CRAFT_GAP
    _craft_mod.CRAFT_GAP = 0
    try:
        class _CfCraftSite:
            def api(self, m, p, b=None):
                if p == "/api/beetle/user":
                    return 200, {"inventory": {"purple": 2, "pinecone": 1, "pond": 1, "hammer_t1": 1},
                                 "hammers": [{"hammer": "hammer_t1", "break_rate": 0, "base_break_rate": 0}],
                                 "crafting_slot3_unlocked": True}
                if p == "/api/beetle/cards":
                    return 200, {"purple": {"category": 2, "rarity": 2, "beetle_name": "Purple Beetle"},
                                 "pinecone": {"category": 6, "rarity": 4, "beetle_name": "Pinecone"},
                                 "pond": {"category": 2, "rarity": 4, "beetle_name": "Pond Beetle"},
                                 "hammer_t1": {"category": 4, "rarity": 2, "beetle_name": "Tin Hammer"}}
                return 404, {}
            def signed_api(self, m, p, b=None):
                return 403, {"error": "Cloudflare check required", "cf_challenge": True}
            def wait(self, s):
                pass
        cf_st = {"craft_off": {}, "craft_check_at": 0}
        cf_set = {
            **pb.load_settings(), "goal": None, "junk_cubes": False, "tin_hammer": False, "sacrifice": pb.PURPLE,
            "make": {"keys": ["goliath"], "recipe": None, "set_at": 1.0, "start": 0, "paused": False},
        }
        _craft_mod.beetlecraft(_CfCraftSite(), cf_st, cf_set)
        ok(_craft_mod.PURPLE_OFF not in cf_st.get("craft_off", {}),
           f"beetlecraft HTTP 403 CF does not disable Purple sacrifice ({cf_st.get('craft_off')})")
    finally:
        _craft_mod.CRAFT_GAP = orig_craft_gap
        if orig_cf_state is not None:
            _cf_state_file.write_bytes(orig_cf_state)
        else:
            _cf_state_file.unlink(missing_ok=True)
        if orig_cf_game is not None:
            _cf_game_file.write_bytes(orig_cf_game)
        else:
            _cf_game_file.unlink(missing_ok=True)

    social._PEOPLE["at"] = 0
    seen_pokes = {}
    class _NetFailSite:
        def api(self, m, p, b=None):
            return 0, {"error": "companion_offline"}
        def wait(self, s):
            pass
    res_net = social.poke(_NetFailSite(), "pal_offline", seen_pokes)
    ok(res_net == "failed" and "pal_offline" not in seen_pokes,
       f"poke HTTP 0 does not lock friend out for FAILED_RETRY ({seen_pokes})")
    dup_q = social.collections.deque(maxlen=10)
    ev_dup = {"id": "dup-evt-1", "type": "poke", "from": {"handle": "alice"}, "to": {"handle": "tester"}}
    pb.write_json(home / "feed_us.json", {"events": []})
    social.share_feed([ev_dup, ev_dup], time.time(), dup_q)
    ok(len(dup_q) == 1 and len(pb.read_json(home / "feed_us.json").get("events") or []) == 1,
       "share_feed deduplicates repeat event ids before notifying")
finally:
    web.relay_hub.stop()
    if sse_conn is not None:
        try:
            if sse_conn.sock:
                sse_conn.sock.close()
            sse_conn.close()
        except Exception:
            pass
    if sse_thread is not None:
        sse_thread.join(timeout=1)
    for key, val in (("REMIDEX_RELAY_URL", orig_relay_url), ("REMIDEX_RELAY_SECRET", orig_relay_secret),
                     ("REMIDEX_HOME", orig_remidex_home), ("REMIDEX_HANDLE", orig_remidex_handle)):
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    support.patch(COOKIES_FILE=orig_cookies, STATE_FILE=orig_state)
    shutil.rmtree(pw_home, ignore_errors=True)
    web.remove_invite("pw_user")
    web.remove_invite("uninit_user")

web._invite_checks["203.0.113.77"] = [time.time() - web.INVITE_CHECK_WINDOW - 5]
web._invite_checks["203.0.113.78"] = [time.time()]
web.tidy_sign_ins()
ok("203.0.113.77" not in web._invite_checks and web._invite_checks.get("203.0.113.78"),
   "invite checks older than the window are forgotten")
ok("bot.read_json" not in (support.ROOT / "hosted" / "web.py").read_text(),
   "saved RemiliaNET activity is loaded with read_json")

known = {f"u{i:04d}" for i in range(6000)}
friends, crawled = {"u0001", "u5999"}, {"u0002", "u0100"}
kept = social._trim_known(known, crawled, friends, limit=5000)
ok(len(kept) == 5000 and friends <= kept and crawled <= kept and kept == social._trim_known(known, crawled, friends, limit=5000),
   "discovery keeps friends and crawled handles, and the same people next time")

book, catalog = pb.recipe_book()
recommend_key = next(k for k, v in catalog.items() if v.get("category") == 2 and pb.recipes_for(k, book, catalog)[0])
recommend_item = {"key": recommend_key, "name": "X", "tier": 1, "count": 0, "discovered": False, "category": 2}
recommend_bag = pb.Bag({"inventory": {}}, {})
seen_plans = []
orig_planner = pb.Planner

class _PlannerSpy(orig_planner):
    def __init__(self, *args, **kwargs):
        seen_plans.append((kwargs.get("forge", "missing"), kwargs.get("sacrifice", "missing")))
        super().__init__(*args, **kwargs)

pb.Planner = _PlannerSpy
dashboard._recommended["for"] = None
try:
    dashboard.recommended(recommend_bag, True, [recommend_item], ("recommend-test",), {"tin_hammer": False, "sacrifice": pb.PURPLE})
finally:
    pb.Planner = orig_planner
    dashboard._recommended["for"] = None
ok(seen_plans and all(forge is False and sacrifice == pb.PURPLE for forge, sacrifice in seen_plans),
   f"recommended follows Auto Tin Hammer and Crafting Beetles ({seen_plans[:2]})")

import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
slot_dir = Path(tempfile.mkdtemp())
slot_state, slot_over, slot_game = slot_dir / "state.json", slot_dir / "overrides.json", slot_dir / "game.json"
far = time.time() + 10000
pb.write_json(slot_state, {"handle": "me", "next_slot_at": far, "rest_until": far})
slot_over.write_text('{"layer3": false}')
slot_game.write_text("{}")
old_slot = (core.STATE_FILE, core.OVERRIDES_FILE, core.GAME_FILE)
support.patch(STATE_FILE=slot_state, OVERRIDES_FILE=slot_over, GAME_FILE=slot_game)
try:
    dashboard.status()
    after_slot = pb.read_json(slot_state)
    ok(after_slot.get("next_slot_at") == far and after_slot.get("rest_until") == far,
       "an open dashboard leaves a poke backoff where the bot put it")
finally:
    support.patch(STATE_FILE=old_slot[0], OVERRIDES_FILE=old_slot[1], GAME_FILE=old_slot[2])
    shutil.rmtree(slot_dir, ignore_errors=True)

# ---- Companion extension version/build detection and GET /api/companion/version
ext_info = web.extension_info()
ok(isinstance(ext_info.get("version"), str) and isinstance(ext_info.get("build"), str) and len(ext_info["build"]) == 12,
   f"extension_info returns version and 12-char build hash ({ext_info})")
v_code, _, v_raw = ask("/api/companion/version")
v_body = json.loads(v_raw) if v_code == 200 else {}
ok(v_code == 200 and v_body.get("build") == ext_info["build"] and v_body.get("version") == ext_info["version"] and v_body.get("download_url") == "/companion.zip",
   f"GET /api/companion/version matches extension_info ({v_code}, {v_body})")
sid_ext, _ = web.relay_hub.register("ext_ver_test")
try:
    web.relay_hub.hello("ext_ver_test", {"tab_open": True})
    st_missing = web.relay_hub.status("ext_ver_test")
    ok(st_missing["ext_outdated"] is True, "connected extension without ext_build is marked outdated")
    web.relay_hub.hello("ext_ver_test", {"ext_version": "1.0.0", "ext_build": "000000000000"})
    st_old = web.relay_hub.status("ext_ver_test")
    ok(st_old["ext_outdated"] is True and st_old["ext_version"] == "1.0.0", "mismatched ext_build is marked outdated")
    web.relay_hub.hello("ext_ver_test", {"ext_version": ext_info["version"], "ext_build": ext_info["build"]})
    st_ok = web.relay_hub.status("ext_ver_test")
    ok(st_ok["ext_outdated"] is False and st_ok["latest_ext_build"] == ext_info["build"], "matching ext_build clears outdated flag")
finally:
    web.relay_hub.unregister("ext_ver_test", sid_ext)

web.desks.stop_all()
server.shutdown()
ok.done()
