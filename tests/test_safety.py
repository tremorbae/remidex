"""A change is never sent to RemiliaNET twice, the bot and the dashboard can't undo each other's changes, and every answer
to a craft goes through the whole crafting code without a crash (fake page and site, temp files, no network)."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
import support
pb = support.load()
ok = support.Checks()
import dashboard  # noqa: E402
from remidex import browser, core, relay  # noqa: E402

tmp = Path(tempfile.mkdtemp())
support.patch(OVERRIDES_FILE=tmp / "overrides.json", PROFILE_EDIT_FILE=tmp / "edit.json", STATE_FILE=tmp / "state.json",
              MY_ACHIEVEMENTS_FILE=tmp / "achievements.json")


# ---- a request cut off by a connection error: a read is asked again, a change never is
class FakeResponse:
    def __init__(self, body, status=200):
        self._body = json.dumps(body).encode()
        self.status = status
        self.headers = None

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


real_urlopen = urllib.request.urlopen
real_sleep = browser.time.sleep
browser.time.sleep = lambda s: None
try:
    site = browser.Site(cookies_file=tmp / "cookies.json")
    calls = [0]

    def flaky_open(req, timeout=None):
        calls[0] += 1
        if calls[0] == 1:
            raise OSError("connection reset")
        return FakeResponse({"ok": True})

    urllib.request.urlopen = flaky_open
    ok(site.api("GET", "/api/beetle/user") == (200, {"ok": True}) and calls[0] == 2, "a read cut off by a connection error is asked again")
    calls[0] = 0
    ok(site.api("POST", "/api/beetle/action/craft", {}) == (0, None) and calls[0] == 1, "a craft cut off by a connection error is never sent again")
finally:
    urllib.request.urlopen = real_urlopen
    browser.time.sleep = real_sleep

# ---- a profile save doesn't touch overrides.json, so it can't undo a change the bot makes meanwhile
pb.write_json(pb.STATE_FILE, {"handle": "me", "friends": []})
pb.write_json(pb.OVERRIDES_FILE, {"make_queue": [{"keys": ["a"]}]})
original = dashboard.profile_request


def slow_request(request):  # the bot moves the queue on while the dashboard is busy with the save
    pb.write_json(pb.OVERRIDES_FILE, {"make_queue": []})
    return original(request)


dashboard.profile_request = slow_request
ask = support.serve(dashboard)
status, _, answer = ask("/api/profile", {"bio": "hi"})
ok(status == 200 and "settings" in json.loads(answer), "the save is answered with the settings, as before")
ok(pb.read_json(pb.PROFILE_EDIT_FILE).get("bio") == "hi", "the edit is saved for the bot")
ok(pb.read_json(pb.OVERRIDES_FILE) == {"make_queue": []}, "and what the bot changed meanwhile stays")
dashboard.profile_request = original

# ---- the dashboard answers to this server's own names (the website asks it as 127.0.0.1), and to nothing else
asked = lambda host, path, origin=None, body=None: ask(path, body, host=host, origin=origin)[0]  # noqa: E731
port = dashboard.PORT
ok(asked(f"127.0.0.1:{port}", "/favicon.ico") in (200, 404) and asked(f"localhost:{port}", "/favicon.ico") in (200, 404), "127.0.0.1 and localhost both reach it")
ok(asked(f"evil.example:{port}", "/favicon.ico") == 403 and asked(f"remidex.localhost:{port}", "/favicon.ico") == 403
   and asked(f"127.0.0.1.evil.example:{port}", "/favicon.ico") == 403, "any other name is refused")
ok(asked(f"127.0.0.1:{port}", "/api/looking", f"http://127.0.0.1:{port}", b"{}") == 204, "a change from its own page goes through")
ok(asked(f"127.0.0.1:{port}", "/api/looking", "http://evil.example", b"{}") == 403, "one from another site doesn't")

# ---- the bot (its own process) moves the queue on while you switch an item off: both changes stay
bot_side = subprocess.Popen([sys.executable, "-c", f"""import sys, time
sys.path.insert(0, {str(support.ROOT / 'tests')!r})
import support
from pathlib import Path
pb = support.load()
path = Path({str(pb.OVERRIDES_FILE)!r})
with pb.editing(path):
    overrides = pb.read_json(path)
    print("reading", flush=True)
    time.sleep(1)  # (the bot working out what's next)
    overrides["make_queue"] = []
    pb.write_json(path, overrides)
"""], stdout=subprocess.PIPE, text=True)
pb.write_json(pb.OVERRIDES_FILE, {"make_queue": [{"keys": ["a"]}]})
bot_side.stdout.readline()  # it has read the file and is about to change it
started = time.time()
ok(ask("/api/lock", {"key": "pond", "locked": True})[0] == 200, "the switch is saved")
bot_side.wait(timeout=10)
saved = pb.read_json(pb.OVERRIDES_FILE)
ok(saved.get("locked") == ["pond"] and saved.get("make_queue") == [] and time.time() - started > 0.5,
   f"the dashboard waits for the bot's change and keeps it, and the bot's write keeps yours ({saved})")


# ---- you ask for another profile change while the bot is saving the last one: the newer one isn't marked done
class ProfileSite:
    def api(self, method, path, body=None):
        return 200, {"user": {"username": "me", "bio": "old", "pfp": "p"}}

    def signed_api(self, method, path, body=None):
        pb.write_json(pb.PROFILE_EDIT_FILE, {"bio": "newer", "asked_at": 2.0})  # sent from the dashboard meanwhile
        return 200, {}


pb.write_json(pb.PROFILE_EDIT_FILE, {"bio": "first", "asked_at": 1.0})
support.patch(log=lambda m: None)
pb.apply_profile_edit(ProfileSite(), {"handle": "me"})
saved = pb.read_json(pb.PROFILE_EDIT_FILE)
ok(saved.get("bio") == "newer" and not saved.get("done_at") and pb.profile_edit_waiting(), f"the newer change waits its turn ({saved})")

# ---- each answer the game gives a craft runs right through: the craft is noted, nothing crashes
logs = []
support.patch(CRAFT_STATS_FILE=tmp / "stats.json", GAME_FILE=tmp / "game.json", LEVELS_FILE=tmp / "levels.json", REMOVED_FILE=tmp / "removed.json",
              LOG_FILE=tmp / "log.txt", log=logs.append, alert=lambda *a, **k: None)
book, catalog = pb.recipe_book()
cards = support.cards(catalog)
moss = "pinecone or moss or gunpowder from @beetle_4 + pollen_rare"


class CraftSite:
    def __init__(self, answer):
        self.answer, self.greens, self.crafts = answer, 3, 0

    def game(self):
        return {"inventory": {"pond": 1, "pollen_rare": 1, "green": self.greens, "hammer_t1": 1}, "crafting_slot3_unlocked": True,
                "hammers": [{"hammer": "hammer_t1", "break_rate": 0, "base_break_rate": 0, "craft_count": 0}]}

    def api(self, method, path, body=None):
        return (200, self.game()) if path == "/api/beetle/user" else (200, cards) if path == "/api/beetle/cards" else (200, {})

    def signed_api(self, method, path, body=None):
        self.crafts += 1
        self.greens -= 1  # each smash sacrifices one, so the run ends
        made = {"beetle": "moss", "beetle_name": "Moss"} if self.answer == "SUCCESS" else {}
        return 200, {"message": self.answer, "result": made, "user": self.game()}

    def wait(self, s):
        pass


for answer in ("UNLUCKY_ROLL", "SUCCESS", "INVALID_RECIPE", "ALREADY_OWNED"):
    pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.CRAFT_STATS_FILE, {}); pb.write_json(pb.REMOVED_FILE, {}); pb._REMOVED["checked"] = 0
    state, site = {"handle": "me"}, CraftSite(answer)
    settings = {"junk_cubes": False, "goal": None, "goal_again": False, "goal_paused": False, "goal_set_at": None, "locked": [],
                "make": {"keys": ["moss"], "recipe": None, "set_at": 1.0, "start": 0, "paused": False},
                "hammer_order": ["hammer_t1"], "hammer_limits": {"hammer_t1": 95}, "max_break_chance": 25, "hammer_timing": False}
    try:
        pb.beetlecraft(site, state, settings)
        crashed = None
    except Exception as e:  # what used to happen to every failed smash: note_craft was called the wrong way
        crashed = e
    seen = pb.read_json(pb.CRAFT_STATS_FILE).get(moss) or {}
    ok(crashed is None and site.crafts >= 1, f"{answer}: the craft runs through ({crashed or f'{site.crafts} crafts'})")
    if answer in ("UNLUCKY_ROLL", "SUCCESS"):
        ok(seen.get("n") == site.crafts, f"{answer}: each try is counted for the odds the planner learns ({seen})")


# ---- a pause pressed on the dashboard mid-run: not one more craft with what was picked before
class PausedSite(CraftSite):
    def signed_api(self, method, path, body=None):
        pb.write_json(pb.OVERRIDES_FILE, {"make": {**settings["make"], "paused": True}})  # pressed while this craft was going
        return super().signed_api(method, path, body)


class CountdownSite(CraftSite):  # pressed during the countdown before the first craft
    def wait(self, s):
        self.waits = getattr(self, "waits", 0) + 1
        pb.write_json(pb.OVERRIDES_FILE, {"make": {**settings["make"], "paused": True}})


class Watched(CraftSite):  # what the craft screen's little screen is told, each time
    def __init__(self, answer):
        super().__init__(answer)
        self.told, self.waits = [], 0

    def wait(self, s):
        self.waits += 1
        self.told.append(pb.read_json(pb.CRAFT_NOW_FILE).get("doing"))

    def signed_api(self, method, path, body=None):
        self.told.append(pb.read_json(pb.CRAFT_NOW_FILE).get("doing"))
        return super().signed_api(method, path, body)


for site, paused in ((CraftSite("UNLUCKY_ROLL"), False), (PausedSite("UNLUCKY_ROLL"), True), (CountdownSite("UNLUCKY_ROLL"), True)):
    pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.OVERRIDES_FILE, {})
    state = {"handle": "me"}
    pb.beetlecraft(site, state, settings)
    if isinstance(site, CountdownSite):
        ok(site.crafts == 0 and site.waits == 1 and state["craft_check_at"] == 0, f"paused in the countdown: that craft never goes ({site.crafts} crafts)")
    elif paused:
        ok(site.crafts == 1 and state["craft_check_at"] == 0, f"paused mid-run: it stops before the next craft and looks again at once ({site.crafts} crafts)")
    else:
        ok(site.crafts > 1, f"not paused: the run goes on ({site.crafts} crafts)")
    ok(pb.read_json(pb.CRAFT_NOW_FILE).get("doing") == "done", "the little screen is told the run is over")

pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.OVERRIDES_FILE, {})
site = Watched("UNLUCKY_ROLL")
pb.beetlecraft(site, {"handle": "me"}, settings)
ok(site.waits == 5 * site.crafts and site.told == (["next"] * 5 + ["crafting"]) * site.crafts,
   f"a 5-second countdown before each craft, then crafting ({site.crafts} crafts, {site.waits} seconds)")

# ---- someone's first sign-in: every switch on the dashboard starts off; nobody who's been here is changed
support.patch(COOKIES_FILE=tmp / "new_cookies.json", STATE_FILE=tmp / "new_state.json", OVERRIDES_FILE=tmp / "new_overrides.json")
ok(browser.first_sign_in_defaults(), "a first sign-in sets the defaults")
fresh = pb.load_settings()
ok(not any(fresh["beetleboy"].values()) and not any(fresh[k] for k in ("pokes", "friend_requests", "view_profiles", "junk_cubes", "tin_hammer")),
   f"claims, hunts, pokes, friend requests, profile views, junk cubes and the Tin Hammer all start off ({fresh['beetleboy']})")
ok(not browser.first_sign_in_defaults() and pb.read_json(pb.OVERRIDES_FILE) and not fresh["beetleboy"]["beetleHunt"], "someone who's been here keeps what they set")
support.patch(OVERRIDES_FILE=tmp / "nothing_picked.json")
ok(all(pb.load_settings()[k] for k in ("pokes", "view_profiles", "tin_hammer")), "with nothing picked (someone from before the switches started off), they stay on")
# ---- craft retries & wakeups: transient 429 doesn't freeze crafting for 15 minutes
class RateLimitedCraftSite(CraftSite):
    def signed_api(self, method, path, body=None):
        self.crafts += 1
        return 429, {"error": "Too many requests"}


class Cards429Site(CraftSite):
    def api(self, method, path, body=None):
        if path == "/api/beetle/cards":
            return 429, {"error": "rate limited"}
        return super().api(method, path, body)


class User429Site(CraftSite):
    def api(self, method, path, body=None):
        return (429, {"error": "rate limited"}) if path == "/api/beetle/user" else super().api(method, path, body)


pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.OVERRIDES_FILE, {}); pb.write_json(pb.STATE_FILE, {})
rl_state = {"handle": "me"}
now0 = time.time()
pb.beetlecraft(RateLimitedCraftSite("SUCCESS"), rl_state, settings)
ok(now0 < rl_state["craft_check_at"] <= now0 + pb.CRAFT_RETRY + 5,
   f"429 during craft retries in ~{pb.CRAFT_RETRY}s instead of 15 minutes ({rl_state['craft_check_at'] - now0:.1f}s)")

pb.write_json(pb.GAME_FILE, {"game": {}, "cards": cards})
pb.write_json(pb.STATE_FILE, {})
cached_site = Cards429Site("SUCCESS")
pb.beetlecraft(cached_site, {"handle": "me"}, settings)
ok(cached_site.crafts >= 1, f"429 on /api/beetle/cards falls back to cached cards ({cached_site.crafts} crafts)")

u429_state = {"handle": "me"}
now1 = time.time()
pb.beetlecraft(User429Site("SUCCESS"), u429_state, settings)
ok(now1 < u429_state["craft_check_at"] <= now1 + pb.CRAFT_RETRY + 5
   and pb.read_json(pb.STATE_FILE).get("craft_check_at") == u429_state["craft_check_at"],
   f"429 on /api/beetle/user retries in ~{pb.CRAFT_RETRY}s and saves state ({u429_state['craft_check_at'] - now1:.1f}s)")

# ---- changing locked or hammer_timing wakes up crafting right away instead of waiting out craft_check_at
pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.OVERRIDES_FILE, {})
wake_state = {"handle": "me"}
pb.beetlecraft(CraftSite("UNLUCKY_ROLL"), wake_state, {**settings, "locked": ["pollen_rare"]})
wake_state["craft_check_at"] = time.time() + 900
unlock_site = CraftSite("SUCCESS")
pb.beetlecraft(unlock_site, wake_state, {**settings, "locked": []})
ok(unlock_site.crafts >= 1, f"unlocking an item wakes crafting immediately ({unlock_site.crafts} crafts)")

# ---- HTTP 400 / unknown errors back off progressively instead of 15 minutes immediately, and record craft_error
class BadRequestCraftSite(CraftSite):
    def __init__(self, error="Craft cooldown active"):
        super().__init__("SUCCESS")
        self.error = error

    def signed_api(self, method, path, body=None):
        self.crafts += 1
        return 400, {"error": self.error}


pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.OVERRIDES_FILE, {}); pb.write_json(pb.STATE_FILE, {})
bad_state = {"handle": "me"}
t0 = time.time()
pb.beetlecraft(BadRequestCraftSite("Wait before crafting"), bad_state, settings)
ok(t0 < bad_state["craft_check_at"] <= t0 + pb.CRAFT_RETRY + 5
   and bad_state.get("craft_error", {}).get("why") == "Wait before crafting",
   f"first 400 error retries in ~{pb.CRAFT_RETRY}s and records craft_error ({bad_state.get('craft_error')})")

pb.write_json(pb.GAME_FILE, {}); pb.write_json(pb.OVERRIDES_FILE, {}); pb.write_json(pb.STATE_FILE, {})
e_state = {"handle": "me"}
delays = []
for _ in range(4):
    e_state["craft_check_at"] = 0
    t1 = time.time()
    pb.beetlecraft(BadRequestCraftSite("Bad craft payload"), e_state, settings)
    delays.append(round(e_state["craft_check_at"] - t1))
ok(delays[0] <= 35 and delays[1] <= 65 and delays[2] <= 185 and delays[3] >= 850,
   f"repeated 400 errors back off progressively ({delays})")
e_state["craft_check_at"] = 0
pb.beetlecraft(CraftSite("SUCCESS"), e_state, settings)
ok("craft_error" not in e_state and "craft_failures" not in e_state,
   "a successful craft clears craft_error and craft_failures")

# ---- Medium severity security & dashboard hardening
# 1. Site.download only attaches Cookie / Authorization for SITE's origin
seen_reqs = []
real_dl_open = browser.urllib.request.urlopen


def capture_dl_open(req, timeout=None):
    seen_reqs.append(req)
    class _RawResp:
        status = 200
        def read(self, n=None):
            return b"ok"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
    return _RawResp()


browser.urllib.request.urlopen = capture_dl_open
try:
    dl_site = browser.Site(cookies_file=tmp / "dl_cookies.json")
    dl_site.cookies = {"authToken": "secret-jwt", "session": "abc"}
    dl_site.download("/pfp.png")
    dl_site.download("https://cdn.example.com/pfp.png")
finally:
    browser.urllib.request.urlopen = real_dl_open
ok(len(seen_reqs) == 2
   and seen_reqs[0].get_header("Authorization") == "Bearer secret-jwt"
   and seen_reqs[0].get_header("Cookie") is not None
   and seen_reqs[1].get_header("Authorization") is None
   and seen_reqs[1].get_header("Cookie") is None,
   "Site.download strips Cookie and Authorization for non-SITE origins")

# 2. Negative Content-Length returns 400; multi-tab /api/looking + /api/leaving preserves sibling tabs; /api/lock allows unlocking at MAX_LOCKED; restore_backup validates types
orig_ovr, orig_state, orig_look = pb.OVERRIDES_FILE, pb.STATE_FILE, pb.LOOKING_FILE
dash_ovr, dash_state, dash_look = tmp / "dash_overrides.json", tmp / "dash_state.json", tmp / "dash_looking.json"
support.patch(OVERRIDES_FILE=dash_ovr, STATE_FILE=dash_state, LOOKING_FILE=dash_look)
try:
    import http.client as _hc
    import http.server as _hs
    import threading as _th
    neg_srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    _th.Thread(target=neg_srv.serve_forever, daemon=True).start()
    try:
        conn = _hc.HTTPConnection("127.0.0.1", neg_srv.server_address[1], timeout=5)
        conn.request("POST", "/api/looking", headers={
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "Content-Length": "-5",
        })
        neg_status = conn.getresponse().status
        conn.close()
        ok(neg_status == 400, f"negative Content-Length rejected with 400 ({neg_status})")
    finally:
        neg_srv.shutdown()

    # /api/lock allows unlocking when already at MAX_LOCKED
    max_locked = [f"item_{i}" for i in range(dashboard.MAX_LOCKED)]
    pb.write_json(dash_ovr, {"locked": list(max_locked)})
    unlock_status, _, _ = ask("/api/lock", {"key": "item_0", "locked": False}, origin=f"http://127.0.0.1:{port}")
    ok(unlock_status == 200 and "item_0" not in pb.read_json(dash_ovr).get("locked", []),
       f"/api/lock permits unlocking when at MAX_LOCKED ({unlock_status})")

    # Multi-tab /api/looking + /api/leaving preserves sibling tabs
    pb.write_json(dash_look, {})
    s1 = ask("/api/looking", {"tab": "tabA"}, origin=f"http://127.0.0.1:{port}")[0]
    s2 = ask("/api/looking", {"tab": "tabB"}, origin=f"http://127.0.0.1:{port}")[0]
    s3 = ask("/api/leaving", {"tab": "tabA"}, origin=f"http://127.0.0.1:{port}")[0]
    look_doc = pb.read_json(dash_look)
    ok(s1 == 204 and s2 == 204 and s3 == 204
       and "tabA" not in look_doc.get("tabs", {})
       and "tabB" in look_doc.get("tabs", {})
       and look_doc.get("at", 0) > 0,
       f"closing one tab preserves other open tabs ({look_doc})")

    # restore_backup rejects malformed overrides and preserves needs_login
    pb.write_json(dash_state, {"needs_login": True})
    bad_err = None
    try:
        bad_err = dashboard.restore_backup({"overrides": {"goal_paused": "nope"}})
        bad_rejected = bool(bad_err)
    except ValueError as e:
        bad_err = str(e)
        bad_rejected = True
    ok(bad_rejected, f"restore_backup rejects non-bool overrides fields ({bad_err})")
    dashboard.restore_backup({"overrides": {"goal_paused": False}, "state": {"needs_login": False}})
    ok(pb.read_json(dash_state).get("needs_login") is True,
       "restore_backup preserves server-controlled needs_login flag")

    # 3. Site.require_sign_in refreshes expired authToken via refreshToken on 401 before raising NeedsLogin
    refresh_calls = []
    rt_cookies = tmp / "rt_cookies.json"
    pb.write_json(rt_cookies, {"cookies": [{"name": "authToken", "value": "expired"}, {"name": "refreshToken", "value": "rt-1"}]})
    real_rt_open = browser.urllib.request.urlopen

    def rt_urlopen(req, timeout=None):
        url = req.full_url
        if "/oidc/" in url:
            refresh_calls.append(url)
            if req.headers.get("X-Fail") or getattr(rt_urlopen, "fail_refresh", False):
                raise urllib.error.HTTPError(url, 400, "Bad", {}, None)
            return FakeResponse({"access_token": "fresh-jwt", "refresh_token": "rt-2"}, status=200)
        auth = req.get_header("Authorization")
        if "/api/profile/whoami" in url:
            if auth == "Bearer fresh-jwt":
                return FakeResponse({"handle": "rt_user"}, status=200)
            return FakeResponse({"error": "expired"}, status=401)
        return FakeResponse({}, status=404)

    browser.urllib.request.urlopen = rt_urlopen
    try:
        rt_site = browser.Site(cookies_file=rt_cookies)
        got_handle = rt_site.require_sign_in()
        ok(got_handle == "rt_user" and len(refresh_calls) == 1 and rt_site.cookies.get("refreshToken") == "rt-2",
           f"require_sign_in auto-refreshes expired authToken via refreshToken ({got_handle}, {len(refresh_calls)})")
        rt_site.cookies["authToken"] = "expired2"
        rt_urlopen.fail_refresh = True
        try:
            rt_site.require_sign_in()
            raised_login = False
        except browser.NeedsLogin:
            raised_login = True
        ok(raised_login, "require_sign_in raises NeedsLogin when refreshToken also fails")
    finally:
        browser.urllib.request.urlopen = real_rt_open

    # 4. Browser Relay helpers: origin matching, Cloudflare detection, signed_out(), and relay routing
    ok(relay.is_remilia_url("https://www.remilia.net/api/beetle/user")
       and relay.is_remilia_url("https://pfp.remilia.net/u/a.png")
       and not relay.is_remilia_url("https://evil.example/api/beetle/user"),
       "relay.is_remilia_url matches only RemiliaNET hosts")
    ok(relay.has_cf_challenge(403, {"CF-Mitigated": "challenge"}, b"")
       and relay.has_cf_challenge(403, {}, "<html><title>Just a moment...</title><script src='https://challenges.cloudflare.com/'></script></html>")
       and not relay.has_cf_challenge(403, {}, '{"error":"forbidden"}'),
       "relay.has_cf_challenge detects Cloudflare headers/HTML without false-positiving normal 403 JSON")

    orig_r_url = os.environ.get("REMIDEX_RELAY_URL")
    orig_r_req = relay.request
    relay_home = tmp / "relay_home"
    relay_home.mkdir(exist_ok=True)
    orig_cookies = core.COOKIES_FILE
    support.patch(COOKIES_FILE=relay_home / "cookies.json")
    try:
        os.environ["REMIDEX_RELAY_URL"] = "http://127.0.0.1:9"
        pb.write_json(dash_state, {})
        ok(browser.signed_out(), "browser.signed_out() returns True in relay mode when neither cookies.json nor handle exists")
        pb.write_json(dash_state, {"handle": "rel_user"})
        ok(not browser.signed_out(), "browser.signed_out() returns False in relay mode with bound handle and no cookies.json")
        pb.write_json(dash_state, {"handle": "rel_user", "needs_login": True})
        ok(browser.signed_out(), "browser.signed_out() returns True in relay mode when needs_login is set")

        routed = []

        def fake_relay_request(handle, method, target, body=None, binary_body=None, headers=None, timeout=35):
            routed.append((handle, method, target))
            return 200, {"content-type": "application/json"}, b'{"via":"relay"}', False, None

        relay.request = fake_relay_request
        r_site = browser.Site(cookies_file=relay_home / "cookies.json")
        st_r, body_r = r_site.api("GET", "/api/beetle/state")
        ok(st_r == 200 and body_r == {"via": "relay"} and routed == [("rel_user", "GET", f"{pb.SITE}/api/beetle/state")],
           f"Site.api routes RemiliaNET requests via remidex.relay when active ({routed}, {body_r})")
        d_site = browser.Site(cookies_file=relay_home / "cookies.json", direct=True)
        ok(not d_site._use_relay("/api/beetle/state"), "Site(direct=True) bypasses Browser Relay for OIDC verification")
    finally:
        relay.request = orig_r_req
        support.patch(COOKIES_FILE=orig_cookies)
        if orig_r_url is None:
            os.environ.pop("REMIDEX_RELAY_URL", None)
        else:
            os.environ["REMIDEX_RELAY_URL"] = orig_r_url
finally:
    support.patch(OVERRIDES_FILE=orig_ovr, STATE_FILE=orig_state, LOOKING_FILE=orig_look)
ok.done()
