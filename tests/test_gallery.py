"""Offline tests for RemiliaDB Gallery batch image/video uploads, queue/retry logic, dashboard APIs, and loop scheduling."""
import http.client
import http.server
import json
import tempfile
import threading
import types
from pathlib import Path
from urllib.parse import urlparse

import support

pb = support.load()
ok = support.Checks()

import dashboard  # noqa: E402
from remidex import browser, gallery, loop  # noqa: E402

tmp = Path(tempfile.mkdtemp())
clock = {"t": 2_000_000.0}
fake_time = types.SimpleNamespace(
    time=lambda: clock["t"],
    sleep=lambda s: clock.update(t=clock["t"] + s),
    strftime=__import__("time").strftime,
    mktime=__import__("time").mktime,
    gmtime=__import__("time").gmtime,
    localtime=__import__("time").localtime,
)

cookies_file = tmp / "cookies.json"
cookies_file.write_text("{}")

support.patch(
    GALLERY_QUEUE_FILE=tmp / "gallery_queue.json",
    GALLERY_FILES=tmp / "gallery_files",
    STATE_FILE=tmp / "state.json",
    OVERRIDES_FILE=tmp / "overrides.json",
    DASH_DIR=tmp,
    LOOKING_FILE=tmp / "looking.json",
    COOKIES_FILE=cookies_file,
    time=fake_time,
    log=lambda m: None,
)
# Ensure state shows logged-in so gallery endpoints operate normally
pb.write_json(pb.STATE_FILE, {"handle": "me", "needs_login": False})
pb.write_json(pb.DASH_DIR / "look.json", {"userId": 42, "userHandle": "me"})

ask = support.serve(dashboard)


def post(path, body, kind="application/json", origin=None):
    status, _, answer = ask(path, body, kind, origin=origin)
    return status, json.loads(answer) if status == 200 and answer else None


def post_raw(path, body, headers):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("POST", path, body=body, headers={"Host": f"127.0.0.1:{dashboard.PORT}", **headers})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data) if resp.status == 200 and data else None
    finally:
        srv.shutdown()
        srv.server_close()


def get_json(path):
    status, _, answer = ask(path)
    return status, json.loads(answer) if status == 200 and answer else None


# ---- 1. Tag normalization
tags = pb.normalize_gallery_tags("#Milady_Craft, @By_Artist, by:Another Guy, !From_Source, from:Title, %Remilia Chan, depicts:Poko, species:Cat Girl, lore:Cyber, meta:HighRes, image, photograph, -bad, unknown:x", media_type="image", image_type="illustration")
ok(tags[:2] == ["image", "illustration"], f"media/image tags prepended cleanly: {tags}")
ok("milady_craft" in tags and "artist:by_artist" in tags and "artist:another_guy" in tags, f"general/artist prefixes normalized: {tags}")
ok("copyright:from_source" in tags and "copyright:title" in tags and "character:remilia_chan" in tags and "character:poko" in tags, f"copyright/character prefixes normalized: {tags}")
ok("species:cat_girl" in tags and "lore:cyber" in tags and "meta:highres" in tags, f"species/lore/meta preserved: {tags}")
ok(tags.count("image") == 1 and "photograph" not in tags and "-bad" not in tags and "unknown:x" not in tags, f"reserved/invalid tokens filtered: {tags}")

# ---- 2. Staging /gallery/attach validation & auth
png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
jpeg_bytes = b"\xff\xd8\xff\xe0" + b"1" * 32
mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"2" * 32

# Signed-out rejection
pb.write_json(pb.STATE_FILE, {"handle": "me", "needs_login": True})
st, _ = post("/api/gallery/attach", png_bytes, "image/png")
ok(st == 409, f"signed-out upload returns 409 ({st})")
pb.write_json(pb.STATE_FILE, {"handle": "me", "needs_login": False})

# Valid image + bad disguised HTML + unsupported SVG/text + wrong origin
st, img1 = post_raw("/api/gallery/attach", png_bytes, {"Content-Type": "image/png", "X-Filename": "first%20pic.png"})
ok(st == 200 and img1["id"].endswith(".png") and img1["filename"] == "first pic.png" and img1["media_type"] == "image", f"PNG staged cleanly ({img1})")
st, img2 = post("/api/gallery/attach", jpeg_bytes, "image/jpeg")
ok(st == 200 and img2["id"].endswith(".jpg"), f"JPEG staged ({img2})")
st, vid1 = post("/api/gallery/attach", mp4_bytes, "video/mp4")
ok(st == 200 and vid1["media_type"] == "video", f"MP4 staged ({vid1})")

ok(post("/api/gallery/attach", b"<!doctype html><html>hi</html>", "image/png")[0] == 400, "HTML disguised as PNG refused")
ok(post("/api/gallery/attach", b"plain bytes", "image/png")[0] == 400, "non-PNG bytes refused for image/png")
ok(post("/api/gallery/attach", b"<svg></svg>", "image/svg+xml")[0] == 403, "SVG blocked by GALLERY_TYPES")
ok(post("/api/gallery/attach", png_bytes, "image/png", origin="https://evil.example")[0] == 403, "bad Origin blocked")

# Companion 10.8 MB limit enforced in dashboard staging
orig_relay_active = dashboard.relay.active
orig_relay_cap = dashboard.GALLERY_FILE_MAX_RELAY
dashboard.relay.active = lambda: True
dashboard.GALLERY_FILE_MAX_RELAY = 10
ok(post("/api/gallery/attach", png_bytes, "image/png")[0] == 413,
   "Companion relay size cap rejects oversized attachment")
dashboard.GALLERY_FILE_MAX_RELAY = orig_relay_cap
dashboard.relay.active = orig_relay_active

# Serve /gallery-art/<name>
art_st, _, art_body = ask(img1["thumb"])
ok(art_st == 200 and art_body == png_bytes, f"staged image served at {img1['thumb']} ({art_st})")

# ---- 3. Queuing, editing, moving, and control endpoints
ok(post("/api/gallery/queue", {"items": []})[0] == 400, "empty batch refused")
ok(post("/api/gallery/queue", {"items": [{"file": "../secret.png"}]})[0] == 400, "traversal file refused")
ok(post("/api/gallery/queue", {"items": [{"file": img1["id"]}, {"file": img1["id"]}]})[0] == 400, "duplicate staged file in batch refused")

st, q_ans = post("/api/gallery/queue", {
    "items": [
        {"file": img1["id"], "filename": "first pic.png", "rating": "s", "image_type": "illustration", "tags": ["#milady", "@krys"], "source": "https://example.com", "description": "desc1", "list_id": 9},
        {"file": img2["id"], "filename": "second.jpg", "rating": "q", "tags": ["meme_tag"]},
        {"file": vid1["id"], "filename": "clip.mp4", "rating": "s"},
    ],
    "gap": 2,  # clamped to GALLERY_GAP_MIN (5)
    "skip_duplicates": True,
})
ok(st == 200 and q_ans["added"] == 3 and q_ans["gallery"]["config"]["gap"] == 5.0 and len(q_ans["gallery"]["queue"]) == 3, f"batch queued & gap clamped ({q_ans})")

item2_id = q_ans["gallery"]["queue"][1]["id"]
st, ed = post("/api/gallery/item", {"op": "edit", "id": item2_id, "rating": "e", "tags": ["@edited_artist", "foo"], "source": "https://src.test", "list_id": 12})
ok(st == 200 and ed["gallery"]["queue"][1]["rating"] == "e" and "artist:edited_artist" in ed["gallery"]["queue"][1]["tags"] and ed["gallery"]["queue"][1]["list_id"] == 12,
   f"queued item edited cleanly ({ed['gallery']['queue'][1]})")

st, mv = post("/api/gallery/item", {"op": "move", "id": item2_id, "to": "top"})
ok(st == 200 and mv["gallery"]["queue"][0]["id"] == item2_id, "queued item moved to top cleanly")

item3_id = mv["gallery"]["queue"][2]["id"]
st, rm = post("/api/gallery/item", {"op": "remove", "id": item3_id})
ok(st == 200 and len(rm["gallery"]["queue"]) == 2 and not (pb.GALLERY_FILES / vid1["id"]).exists(), "removed queued item and deleted staged file")

# Reset gap to 16s for engine tests
st, ctrl = post("/api/gallery/control", {"gap": 16, "paused": False})
ok(st == 200 and ctrl["gallery"]["config"]["gap"] == 16.0, "control gap update applied")

# ---- 4. Tag autocomplete & list proxy endpoints via Site mock
class FakeGalleryMetaSite:
    def __init__(self, *a, **kw):
        pass

    def api_full(self, method, path, body=None, timeout=30):
        if path.startswith("/booru/tag_autocomplete"):
            return 200, {}, [{"name": "remilia", "category": "character", "count": 99}]
        if path.startswith("/booru/lists/by_owner"):
            return 200, {}, [{"id": 9, "title": "My Art", "is_private": False, "post_count": 3}]
        return 404, {}, {}

    def signed_api_full(self, method, path, body=None, timeout=30):
        if method == "POST" and path == "/booru/lists":
            return 201, {}, {"id": 55, "title": body["title"], "is_private": body["is_private"]}
        return 400, {}, {}


orig_dash_site = dashboard.browser.Site
dashboard.browser.Site = FakeGalleryMetaSite
ts_st, ts_body = get_json("/api/gallery/tags?q=rem")
ok(ts_st == 200 and ts_body["tags"][0]["name"] == "remilia", f"tag autocomplete proxied cleanly ({ts_body})")
ls_st, ls_body = get_json("/api/gallery/lists?fresh=1")
ok(ls_st == 200 and ls_body["lists"][0]["id"] == 9, f"lists fetched for owner ({ls_body})")
nl_st, nl_body = post("/api/gallery/list", {"title": "New Coll", "is_private": True})
ok(nl_st == 200 and nl_body["list"]["id"] == 55, f"new collection created ({nl_body})")
dashboard.browser.Site = orig_dash_site

# ---- 5. Engine tests: 3-step pipeline + cooldown + 429 token retention + dup skip + crash/0/muted recovery
class FakeGallerySite:
    def __init__(self):
        self.calls = []
        self.upload_side = lambda file_path, uid: (200, {}, {"token": f"tok_{uid[:6]}", "success": True}, False, None)
        self.api_side = None

    def upload_remiliadb(self, file_path, upload_id):
        self.calls.append(("upload", file_path.name, upload_id))
        return self.upload_side(file_path, upload_id)

    def signed_api_full(self, method, path, body=None, timeout=60):
        self.calls.append((method, path, body))
        if self.api_side:
            res = self.api_side(method, path, body)
            if res is not None:
                return res
        if path == "/booru/posts/dupe_check":
            return 200, {}, None
        if path == "/booru/posts/new":
            return 201, {}, {"post_id": 500 + len(self.calls)}
        if path.startswith("/booru/lists/") and path.endswith("/posts"):
            return 200, {}, {"ok": True}
        return 404, {}, {}


# Step A: first item (item2_id was moved to top) uploads, dupe-checks, posts, adds to list 12, sets 16s cooldown
fsite = FakeGallerySite()
wait = pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(wait == 16.0 and len(doc["queue"]) == 1, f"first item posted & waits 16s before next ({wait}, remaining={len(doc['queue'])})")
ok(doc["results"][item2_id]["ok"] is True and doc["results"][item2_id]["list_id"] == 12 and not (pb.GALLERY_FILES / img2["id"]).exists(),
   f"first result saved with post_id & list_id and staged file deleted ({doc['results'][item2_id]})")

# Step B: while cooldown active, Step 1 DOES pre-upload? No - item[0] has no token yet, wait! Let's verify:
# Right after item 1 posted, upload_remiliadb for item 2 runs on next call OR waits cooldown before posting item 2!
wait2 = pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
rem_id = doc["queue"][0]["id"]
ok(doc["queue"][0].get("upload_token") and doc["queue"][0]["state"] == "cooldown" and 15.0 <= wait2 <= 16.0,
   f"next item pre-uploaded token saved during post cooldown without posting early ({wait2}, state={doc['queue'][0]['state']})")

# Calling again mid-cooldown must NOT re-upload or post!
before_calls = len(fsite.calls)
wait3 = pb.process_gallery(fsite)
ok(len(fsite.calls) == before_calls and wait3 > 10.0, "idle mid-cooldown makes zero network calls")

# Step C: cooldown expires -> hits 429 Retry-After on POST /booru/posts/new, preserves upload_token!
clock["t"] += 16.5
upload_calls_before = sum(1 for c in fsite.calls if c[0] == "upload")
fsite.api_side = lambda m, p, b: (429, {"retry-after": "22"}, {"limit": "create_remiliadb_post_15sec", "retry_after_seconds": 22}) if p == "/booru/posts/new" else None
wait4 = pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(abs(wait4 - 22.0) < 0.01 and doc["queue"][0]["state"] == "cooldown" and doc["queue"][0].get("upload_token"),
   f"429 post cooldown preserves token and honors retry_after_seconds ({wait4}, state={doc['queue'][0]['state']})")

# After 22s, retry posts WITHOUT re-uploading bytes
clock["t"] += 22.5
fsite.api_side = None
wait5 = pb.process_gallery(fsite)
upload_calls_after = sum(1 for c in fsite.calls if c[0] == "upload")
doc = pb.load_gallery_queue()
ok(upload_calls_after == upload_calls_before and not doc["queue"] and doc["results"][rem_id]["ok"] is True,
   f"retried post after 429 reused cached upload_token with zero re-upload ({upload_calls_after} == {upload_calls_before})")

# Step D: duplicate skip does NOT trigger post cooldown
clock["t"] += 20.0
st, dup_up = post("/api/gallery/attach", png_bytes, "image/png")
post("/api/gallery/queue", {"items": [{"file": dup_up["id"]}], "skip_duplicates": True})
fsite.calls.clear()
fsite.api_side = lambda m, p, b: (200, {}, {"post_id": 777}) if p == "/booru/posts/dupe_check" else None
wait_dup = pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(wait_dup == 0.0 and not doc["queue"] and any(r.get("duplicate") and r.get("post_id") == 777 for r in doc["results"].values()),
   f"duplicate detected by dupe_check skips posts/new & cooldown ({wait_dup}, results={doc['results']})")
ok(not any(c[1] == "/booru/posts/new" for c in fsite.calls if c[0] == "POST"), "posts/new never called for duplicate")

# Step E: HTTP 0 uncertain response keeps file and never auto-retries; dashboard retry re-queues it
clock["t"] += 20.0
st, u_img = post("/api/gallery/attach", jpeg_bytes, "image/jpeg")
_, uq = post("/api/gallery/queue", {"items": [{"file": u_img["id"]}]})
uid_q = uq["gallery"]["queue"][0]["id"]
fsite.api_side = lambda m, p, b: (0, {}, {"error": "connection reset"}) if p == "/booru/posts/new" else None
pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(not doc["queue"] and doc["results"][uid_q]["ok"] is None and (pb.GALLERY_FILES / u_img["id"]).is_file(),
   f"status 0 keeps file for manual retry and stops auto-retrying ({doc['results'][uid_q]})")
st, ret = post("/api/gallery/item", {"op": "retry", "id": uid_q})
ok(st == 200 and len(ret["gallery"]["queue"]) == 1, "manual retry re-queues uncertain/failed item from retained file")

# Step F: Crash recovery when item was left in state="posting" -> re-runs dupe_check!
doc = pb.load_gallery_queue()
crashed_id = doc["queue"][0]["id"]
doc["queue"][0].update(state="posting", upload_token="tok_crash", dupe_checked=True)
doc["next_post_at"] = 0.0
pb.write_json(pb.GALLERY_QUEUE_FILE, doc)
fsite.calls.clear()
fsite.api_side = lambda m, p, b: (200, {}, {"post_id": 888}) if p == "/booru/posts/dupe_check" else None
pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(any(c[1] == "/booru/posts/dupe_check" for c in fsite.calls) and not any(c[1] == "/booru/posts/new" for c in fsite.calls),
   f"crashed posting state forced fresh dupe_check before retrying posts/new ({fsite.calls})")

# Step G: 403 muted pauses batch; 429 daily limit with retry_after_seconds=0 pauses batch
st, m_img = post("/api/gallery/attach", png_bytes, "image/png")
_, mq = post("/api/gallery/queue", {"items": [{"file": m_img["id"]}]})
fsite.api_side = lambda m, p, b: (403, {"hx-trigger": "booru:muted"}, {"error": "muted"}) if p == "/booru/posts/new" else (200, {}, None)
wait_muted = pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(wait_muted is None and doc["config"]["paused"] is True and "muted" in (doc["paused_reason"] or "").lower(),
   f"403 muted pauses entire batch safely ({doc['paused_reason']})")

post("/api/gallery/control", {"paused": False})
fsite.api_side = lambda m, p, b: (429, {}, {"limit": "create_remiliadb_post_day", "retry_after_seconds": 0}) if p == "/booru/posts/new" else (200, {}, None)
wait_day = pb.process_gallery(fsite)
doc = pb.load_gallery_queue()
ok(wait_day is None and doc["config"]["paused"] is True and "Daily" in (doc["paused_reason"] or ""),
   f"daily limit retry_after_seconds=0 pauses batch cleanly ({doc['paused_reason']})")

# Step H: Loop scheduling (gallery_waiting + next_tasks)
post("/api/gallery/control", {"paused": False})
doc = pb.load_gallery_queue()
doc["next_post_at"] = 0.0
doc["queue"][0]["retry_at"] = 0.0
pb.write_json(pb.GALLERY_QUEUE_FILE, doc)
ok(pb.gallery_waiting() is True and pb.gallery_due_in() == 0.0, "loop helpers detect active due gallery queue")
nt = loop.next_tasks({"handle": "me"}, {"pokes": False, "friend_requests": False})
ok("gallery" in nt and abs(nt["gallery"] - clock["t"]) < 1.0, f"next_tasks schedules active gallery upload ({nt})")

# Step I: clean_orphaned_gallery_files keeps referenced files and removes aged orphans
orphan = pb.GALLERY_FILES / ("f" * 24 + ".png")
orphan.write_bytes(png_bytes)
__import__("os").utime(orphan, (clock["t"] - 90000, clock["t"] - 90000))
pb.clean_orphaned_gallery_files()
ok(not orphan.exists() and (pb.GALLERY_FILES / m_img["id"]).exists(), "orphan cleaner prunes >24h unreferenced files while keeping queued media")

# Step J: Unlimited batch staging & queuing (>200 files without hitting 150/200 caps)
post("/api/gallery/control", {"op": "clear_queue"})
big_ids = []
for i in range(220):
    st_b, b_res = post("/api/gallery/attach", png_bytes, "image/png")
    if st_b != 200:
        ok(False, f"unlimited batch attach stopped early at {i}: HTTP {st_b}")
        break
    big_ids.append({"file": b_res["id"], "filename": f"img_{i}.png"})
ok(len(big_ids) == 220, f"attached 220 files with zero count cap ({len(big_ids)})")
st_q, q_big = post("/api/gallery/queue", {"items": big_ids})
ok(st_q == 200 and q_big["added"] == 220 and len(q_big["gallery"]["queue"]) == 220,
   f"queued 220 files in one batch with zero queue limit (st={st_q}, len={len(q_big['gallery']['queue']) if q_big else None})")
post("/api/gallery/control", {"op": "clear_queue"})

# Step K: Delete uploaded post from RemiliaNET (direct DELETE, privacy fallback, muted/refusal, and dashboard route)
class FakeDeleteSite:
    mode = "direct"
    seen = []

    def __init__(self, *a, **kw):
        pass

    def signed_api_full(self, method, path, body=None, timeout=30):
        FakeDeleteSite.seen.append((method, path, body))
        if FakeDeleteSite.mode == "direct":
            return (204, {}, None) if method == "DELETE" else (404, {}, {})
        if FakeDeleteSite.mode == "privatize":
            if method == "DELETE" and len([c for c in FakeDeleteSite.seen if c[0] == "DELETE"]) == 1:
                return 403, {}, {"error": "only private posts can be deleted"}
            if method == "POST" and path.endswith("/privacy") and body == {"is_private": True}:
                return 204, {}, None
            if method == "DELETE":
                return 200, {}, None
        if FakeDeleteSite.mode == "muted":
            return 403, {"hx-trigger": "booru:muted"}, {"error": "muted"}
        if FakeDeleteSite.mode == "not_found":
            return 404, {}, {"error": "not found"}
        return 500, {}, {"error": "server error"}


# Seed two posted results in gallery_queue.json
doc = pb.load_gallery_queue()
doc["results"]["res_del1"] = {"id": "res_del1", "filename": "a.png", "file": None, "ok": True, "duplicate": False, "post_id": 9101, "tags": ["image"], "at": clock["t"]}
doc["results"]["res_del2"] = {"id": "res_del2", "filename": "b.png", "file": None, "ok": True, "duplicate": False, "post_id": 9102, "tags": ["image"], "at": clock["t"]}
pb.write_json(pb.GALLERY_QUEUE_FILE, doc)

dashboard.browser.Site = FakeDeleteSite
try:
    ok(post("/api/gallery/delete-post", {"post_id": "bad"})[0] == 400, "invalid post_id rejected")
    pb.write_json(pb.STATE_FILE, {"handle": "me", "needs_login": True})
    ok(post("/api/gallery/delete-post", {"post_id": 9101})[0] == 409, "signed-out delete returns 409")
    pb.write_json(pb.STATE_FILE, {"handle": "me", "needs_login": False})

    # 1) Direct DELETE 204 succeeds and removes matching result
    FakeDeleteSite.mode = "direct"
    FakeDeleteSite.seen.clear()
    st_d, ans_d = post("/api/gallery/delete-post", {"post_id": "https://www.remilia.net/db/posts/9101", "result_id": "res_del1"})
    ok(st_d == 200 and ans_d["ok"] is True and ans_d["post_id"] == 9101 and ("DELETE", "/booru/posts/9101", None) in FakeDeleteSite.seen,
       f"direct DELETE removes post on RemiliaNET ({ans_d})")
    ok("res_del1" not in pb.load_gallery_queue()["results"], "deleted post removed from RemiDex results")

    # 2) Public post requiring privatization fallback (POST /privacy -> DELETE)
    FakeDeleteSite.mode = "privatize"
    FakeDeleteSite.seen.clear()
    st_d2, ans_d2 = post("/api/gallery/delete-post", {"post_id": "#9102", "result_id": "res_del2"})
    ok(st_d2 == 200 and ans_d2["ok"] is True and ans_d2["privatized"] is True, f"privacy fallback + DELETE succeeds ({ans_d2})")
    ok(FakeDeleteSite.seen == [
        ("DELETE", "/booru/posts/9102", None),
        ("POST", "/booru/posts/9102/privacy", {"is_private": True}),
        ("DELETE", "/booru/posts/9102", None),
    ], f"fallback sequence matched RemiliaDB contract: {FakeDeleteSite.seen}")
    ok("res_del2" not in pb.load_gallery_queue()["results"], "privatized+deleted post removed from RemiDex results")

    # 3) Muted / 404 keeps result intact with error instead of falsely succeeding
    doc = pb.load_gallery_queue()
    doc["results"]["res_keep"] = {"id": "res_keep", "filename": "c.png", "file": None, "ok": True, "duplicate": False, "post_id": 9103, "tags": ["image"], "at": clock["t"]}
    pb.write_json(pb.GALLERY_QUEUE_FILE, doc)
    FakeDeleteSite.mode = "muted"
    FakeDeleteSite.seen.clear()
    st_m, ans_m = post("/api/gallery/delete-post", {"post_id": 9103, "result_id": "res_keep"})
    ok(st_m == 200 and ans_m["ok"] is False and ans_m.get("muted") is True and "muted" in ans_m["error"].lower(),
       f"muted refusal surfaces cleanly without privatization ({ans_m}, seen={FakeDeleteSite.seen})")
    ok(len(FakeDeleteSite.seen) == 1 and "res_keep" in pb.load_gallery_queue()["results"], "muted delete did not retry privacy or drop result")

    FakeDeleteSite.mode = "not_found"
    st_nf, ans_nf = post("/api/gallery/delete-post", {"post_id": 9103, "result_id": "res_keep"})
    ok(st_nf == 200 and ans_nf["ok"] is False and ans_nf["status"] == 404 and "res_keep" in pb.load_gallery_queue()["results"],
       f"404 reports failure and keeps result intact ({ans_nf})")
finally:
    dashboard.browser.Site = orig_dash_site

ok.done()
