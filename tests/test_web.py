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
    headers = {"Host": host, "X-Forwarded-Proto": "https", "CF-Connecting-IP": address, **({"Cookie": cookie} if cookie else {})}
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
    ok(st_z == 200 and expected_zip <= set(zf.namelist()),
       f"GET /companion.zip bundles the Chrome extension files ({len(zf.namelist())} entries)")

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

    ch_pw_st = ask("/api/companion/password", {"password": "new-password-99"}, cookie=pw_cookie)[0]
    old_fail = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "password": "secret-password-9"}, address="198.51.100.43")[0]
    new_ok = ask("/api/sign-in", {"mode": "password", "handle": "pw_user", "password": "new-password-99"}, address="198.51.100.44")[0]
    ok(ch_pw_st == 200 and old_fail == 403 and new_ok == 200,
       f"POST /api/companion/password updates RemiDex login password ({ch_pw_st}, {old_fail}, {new_ok})")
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

web.desks.stop_all()
server.shutdown()
ok.done()
