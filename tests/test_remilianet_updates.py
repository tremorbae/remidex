"""Covers new RemiliaNET feature integrations (temp files, offline):
- refresh_cards 24h TTL, season/version changes, missing keys, 429 fallback, and asset invalidation;
- apply_chat_ws (subscribed, deliver, edit, delete, moderation/hash_banned, typing, compaction), sync_chat WS deferral, and chat_view roses_tiers;
- save_streaming, remicast_view, gift_view, _note_game_gift, with_live_pokes snowball events, and remilia_activity."""
import os
import tempfile
import time
from pathlib import Path
import support

os.environ["REMIDEX_NO_FEED_WATCH"] = "1"
pb = support.load()
ok = support.Checks()
import dashboard  # noqa: E402
from remidex import chat as chat_mod, social, state as state_mod  # noqa: E402

tmp = Path(tempfile.mkdtemp())
dash = tmp / "dashboard"
shared = tmp / "shared"
dash.mkdir(parents=True, exist_ok=True)
shared.mkdir(parents=True, exist_ok=True)
(dash / "people").mkdir(parents=True, exist_ok=True)
(dash / "icons").mkdir(parents=True, exist_ok=True)
(dash / "cards").mkdir(parents=True, exist_ok=True)

support.patch(
    DASH_DIR=dash,
    SHARED_DIR=shared,
    GAME_FILE=tmp / "game.json",
    STATE_FILE=tmp / "state.json",
    OVERRIDES_FILE=tmp / "overrides.json",
    STATUS_FILE=tmp / "status.json",
    CRAFT_NOW_FILE=tmp / "craft_now.json",
    CRAFT_STATS_FILE=tmp / "craft_stats.json",
    REMOVED_FILE=tmp / "removed_recipes.json",
    PROFILE_EDIT_FILE=tmp / "profile_edit.json",
    CLAIM_FILE=tmp / "claims.json",
    FEED_US_FILE=tmp / "feed_us.json",
    CHAT_FILE=dash / "chat.json",
    CHAT_OUT_FILE=tmp / "chat_out.json",
    GIFTS_FILE=dash / "gifts.json",
    REMICAST_FILE=shared / "remicast.json",
    REMILIA_FEED_FILE=shared / "remilia_feed.json",
    MY_ACHIEVEMENTS_FILE=tmp / "achievements.json",
    MY_PROFILE_FILE=tmp / "profile.json",
    GALLERY_QUEUE_FILE=tmp / "gallery.json",
    PEOPLE_PICS=dash / "people",
    LOOKING_FILE=tmp / "looking.json",
    log=lambda m: None,
)

# 1. refresh_cards & asset invalidation
now = time.time()
old_cards = {
    "beetle_1": {"icon": "/icon/b1_v1.png", "character": "/char/b1_v1.png", "background": "/bg/b1_v1.png", "category": 1, "beetle_name": "One"},
    "stay": {"icon": "/icon/stay.png", "character": "/char/stay.png", "background": "/bg/stay.png", "category": 1, "beetle_name": "Stay"},
}
pb.write_json(pb.GAME_FILE, {
    "game": {"season": "fall", "version": 1, "inventory": {"beetle_1": 1}, "discovered": ["stay"], "beetles": []},
    "cards": old_cards,
    "cards_fetched_at": now - 100,
    "fetched_at": now - 100,
})
(dash / "icons" / "beetle_1.png").write_bytes(b"old-icon")
(dash / "icons" / "stay.png").write_bytes(b"keep-icon")
(dash / "cards" / "beetle_1.char").write_bytes(b"old-char")
pb.write_json(dash / "missing.json", {"/icon/b1_v1.png": now - 10, "/icon/other.png": now - 10})

calls = []


class _FakeSite:
    def __init__(self, responses):
        self.responses = list(responses)

    def api(self, method, path, body=None):
        calls.append((method, path))
        return self.responses.pop(0) if self.responses else (500, {})

    signed_api = api


game_same = {"season": "fall", "version": 1, "inventory": {"beetle_1": 1}, "discovered": ["stay"], "beetles": []}
c1, at1, ref1 = pb.refresh_cards(_FakeSite([]), game_same)
ok(ref1 is False and not calls and c1 == old_cards and isinstance(at1, float),
   f"refresh_cards skips HTTP fetch when fresh, same season/version, and keys covered ({ref1}, {calls})")

# Expired 24h TTL triggers fetch; 429 falls back cleanly to cached cards
pb.write_json(pb.GAME_FILE, {"game": game_same, "cards": old_cards, "cards_fetched_at": now - pb.CARDS_REFRESH - 5})
calls.clear()
c429, at429, ref429 = pb.refresh_cards(_FakeSite([(429, {})]), game_same)
ok(ref429 is False and len(calls) == 1 and c429 == old_cards and at429 == now - pb.CARDS_REFRESH - 5,
   "refresh_cards falls back to cached cards on HTTP 429")

# Season change OR new missing item triggers refresh and save_game invalidates changed card assets + missing.json
new_cards = {
    "beetle_1": {"icon": "/icon/b1_v2.png", "character": "/char/b1_v2.png", "background": "/bg/b1_v1.png", "category": 1, "beetle_name": "One v2"},
    "stay": old_cards["stay"],
    "snow_beetle": {"icon": "/icon/snow.png", "category": 1, "beetle_name": "Snow Beetle"},
}
pb.write_json(pb.GAME_FILE, {"game": game_same, "cards": old_cards, "cards_fetched_at": now - 60})
calls.clear()
game_winter = {"season": "winter", "version": 1, "inventory": {"beetle_1": 1}, "discovered": ["stay", "snow_beetle"], "beetles": ["snow_beetle"]}
c2, at2, ref2 = pb.refresh_cards(_FakeSite([(200, new_cards)]), game_winter)
ok(ref2 is True and len(calls) == 1 and "snow_beetle" in c2,
   "refresh_cards fetches new cards when season/discovered item changes")
state_mod.save_game(game_winter, c2, cards_fetched_at=at2)
saved_missing = pb.read_json(dash / "missing.json")
ok(not (dash / "icons" / "beetle_1.png").exists() and (dash / "icons" / "stay.png").exists()
   and not (dash / "cards" / "beetle_1.char").exists() and "/icon/b1_v1.png" not in saved_missing and "/icon/other.png" in saved_missing,
   "save_game unlinks changed icon/art caches and clears missing.json for updated asset paths")

# Fresh cache with missing inventory/discovered key alone still forces refresh
pb.write_json(pb.GAME_FILE, {"game": game_winter, "cards": new_cards, "cards_fetched_at": time.time()})
calls.clear()
game_brand_new = {**game_winter, "inventory": {"brand_new_egg": 1}}
c3, _, ref3 = pb.refresh_cards(_FakeSite([(200, {**new_cards, "brand_new_egg": {"category": 2, "beetle_name": "Egg"}})]), game_brand_new)
ok(ref3 is True and "brand_new_egg" in c3 and len(calls) == 1,
   "refresh_cards detects uncached inventory item key even inside 24h TTL")

# 2. Global Chat WebSocket framing + Roses tiers + hash_banned + typing + compaction
chat_mod._CHATTED["at"] = 0
pb.write_json(dash / "look.json", {"userId": 99})
t0 = time.time()
ok_ws = chat_mod.apply_chat_ws([
    {"type": "subscribed", "payload": {"chat_id": 1, "global": {
        "messages": {
            "10": {"id": 10, "chat_id": 1, "author_id": 1, "body": "rose msg", "created_at": 1700000010000, "images": [], "reactions": []},
            "11": {"id": 11, "chat_id": 1, "author_id": 2, "body": "to remove", "created_at": 1700000011000, "images": [], "reactions": []},
            "12": {"id": 12, "chat_id": 1, "author_id": 3, "body": "badimg.png", "created_at": 1700000012000, "images": [{"url": "https://img.example/x.png", "width": 100, "height": 100}], "reactions": []},
        },
        "users": {
            "1": {"id": 1, "handle": "roseuser", "display_name": "Rose User", "color": 120},
            "2": {"id": 2, "handle": "deleter", "display_name": "Deleter"},
            "3": {"id": 3, "handle": "bannedimg", "display_name": "BannedImg"},
            "4": {"id": 4, "handle": "typer", "display_name": "Typer"},
            "99": {"id": 99, "handle": "me", "display_name": "Me"},
        },
        "roses_tiers": {"1": "gold", "2": "none"},
    }}},
    {"type": "message_delete", "payload": {"chat_id": 1, "message_id": 11}},
    {"type": "moderation", "payload": {"chat_id": 1, "action_type": 2, "target_message_id": 12, "hash_banned": True}},
    {"type": "moderation", "payload": {"chat_id": 1, "action_type": 1, "expires_at": int((t0 + 600) * 1000)}},
    {"type": "typing", "payload": {"chat_id": 1, "user_id": 4, "is_typing": True}},
    {"type": "typing", "payload": {"chat_id": 1, "user_id": 99, "is_typing": True}},
], now=t0)
cv = dashboard.chat_view()
msgs_by_id = {m["id"]: m for m in cv["messages"]}
ok(ok_ws is True and cv["ws"] is True and isinstance(cv["muted_until"], (int, float))
   and 10 in msgs_by_id and msgs_by_id[10]["roses"] == "gold"
   and 11 not in msgs_by_id
   and 12 in msgs_by_id and msgs_by_id[12].get("hash_banned") is True and msgs_by_id[12]["text"] == "" and msgs_by_id[12]["images"] == []
   and cv["typing"] == ["typer"],
   f"apply_chat_ws + chat_view surface roses, deletions, hash_banned tombstones, mute window, and non-self typing ({cv})")

# Deliver clears sender typing indicator; sync_chat skips REST while ws_at < WS_STALE
chat_mod.apply_chat_ws([
    {"type": "deliver", "payload": {"chat_id": 1, "message_id": 13, "global": {
        "messages": {"13": {"id": 13, "chat_id": 1, "author_id": 4, "body": "sent!", "created_at": 1700000013000, "images": [], "reactions": []}},
        "users": {"4": {"id": 4, "handle": "typer", "display_name": "Typer"}},
    }}},
], now=time.time())
cv2 = dashboard.chat_view()
ok(cv2["typing"] == [] and any(m["id"] == 13 and m["text"] == "sent!" for m in cv2["messages"]),
   "deliver adds new message and clears author's typing indicator")

pb.write_json(tmp / "looking.json", {"at": time.time()})
rest_calls = []


class _ChatSite:
    def signed_api(self, method, path):
        rest_calls.append((method, path))
        return 200, {}


chat_mod.sync_chat(_ChatSite())
ok(not rest_calls, "sync_chat skips REST /api/chats/1/messages polling while companion WebSocket frames are fresh")

# Compaction bounds message_ids to CHAT_KEEP
big_msgs = {str(100 + i): {"id": 100 + i, "chat_id": 1, "author_id": 1, "body": f"m{i}"} for i in range(chat_mod.CHAT_KEEP + 20)}
chat_mod.apply_chat_ws([{"type": "subscribed", "payload": {"chat_id": 1, "global": {"messages": big_msgs, "users": {"1": {"id": 1, "handle": "roseuser"}}}}}], now=time.time())
compacted = pb.read_json(pb.CHAT_FILE)
ok(len((compacted.get("chat") or {}).get("message_ids") or []) == chat_mod.CHAT_KEEP,
   f"apply_chat_ws compacts message_ids to CHAT_KEEP={chat_mod.CHAT_KEEP}")

# 3. RemiCast, Gift prompt preservation, and Snowball events
bad_cast = social.save_streaming({"is_active": True, "channel_name": "bad", "embed_url": "javascript:alert(1)"}, now=time.time())
ok(bad_cast["url"] == "", "save_streaming strips non-https RemiCast embed URLs")
good_cast = social.save_streaming({"is_active": True, "channel_name": "remicast", "embed_url": "https://www.remilia.net/cast"}, now=time.time())
rv = dashboard.remicast_view()
ok(rv and rv["active"] is True and rv["channel"] == "remicast" and rv["url"] == "https://www.remilia.net/cast",
   f"remicast_view exposes active stream metadata ({rv})")

# Companion gift takes precedence over game fallback within 120s, and _note_game_gift works when absent
pb.write_json(pb.GIFTS_FILE, {"gift": {"present": True, "ready": True, "label": "Companion Gift", "url": "https://www.remilia.net/home"}, "source": "companion", "at": time.time()})
state_mod._note_game_gift({"gift": {"opened": True}})
ok((dashboard.gift_view() or {}).get("label") == "Companion Gift",
   "_note_game_gift respects fresh companion DOM gift status")
pb.GIFTS_FILE.unlink()
state_mod._note_game_gift({"gift": {"opened": False, "canOpen": True, "label": "Holiday Box"}})
gv = dashboard.gift_view()
ok(gv and gv["present"] is True and gv["ready"] is True and gv["label"] == "Holiday Box",
   f"_note_game_gift populates Holiday Gift badge when /api/beetle/user provides gift info ({gv})")

# Snowball event promotion in with_live_pokes + remilia_activity people extraction
pb.write_json(pb.FEED_US_FILE, {"events": [
    {"id": "sb-1", "type": "snowballed", "from": {"handle": "frosty", "display_name": "Frosty"}, "seen_at": time.time()},
]})
live = dashboard.with_live_pokes([], set())
ok(len(live) == 1 and live[0]["type"] == "snowball" and live[0]["handle"] == "frosty",
   f"with_live_pokes promotes snowball activity events ({live})")

pb.write_json(pb.REMILIA_FEED_FILE, {"events": [
    {"id": "rf-1", "type": "snowball", "from": {"handle": "alice"}, "to": {"handle": "bob"}, "seen_at": time.time()},
]})
ra = dashboard.remilia_activity()
ra_events = ra.get("events") or []
ok(len(ra_events) == 1 and ra_events[0]["type"] == "snowball" and [p["handle"] for p in ra_events[0]["people"]] == ["alice", "bob"]
   and (ra.get("remicast") or {}).get("channel") == "remicast",
   f"remilia_activity preserves sender and recipient handles on snowball events and includes remicast ({ra})")

# Full dashboard.status() integrates remicast and gift keys cleanly
st = dashboard.status()
ok((st.get("remicast") or {}).get("active") is True and (st.get("gift") or {}).get("ready") is True,
   "dashboard.status() surfaces remicast and gift state")

# pic_source accepts new /img/pfp/ NFT avatars and rejects traversal/external paths
ok(dashboard.pic_source("/img/pfp/abc/remilio/3825/64.webp") == "https://www.remilia.net/img/pfp/abc/remilio/3825/64.webp"
   and dashboard.pic_source("/img/pfp/../admin/secret") is None
   and dashboard.pic_source("https://evil.example/img/pfp/x.webp") is None,
   "pic_source allows RemiliaNET /img/pfp/ paths while blocking traversal and external hosts")

# Site.signed_in_handle unwraps {"user": {...}} and require_sign_in distinguishes 401 vs HTTP 502 in companion mode
from remidex import browser as browser_mod, relay as relay_mod  # noqa: E402
site_wrap = browser_mod.Site(direct=False)
site_wrap.api = lambda method, path, body=None, _retry_auth=True: (200, {"user": {"handle": "wrapped_u", "id": 77, "display_name": "Wrapped", "color": 0}})
h_wrap, st_wrap = site_wrap.signed_in_handle(wait=0)
ok(h_wrap == "wrapped_u" and st_wrap == 200 and site_wrap.look["userId"] == 77 and site_wrap.look["color"] == 0,
   f"signed_in_handle unwraps nested user object and preserves color=0 ({h_wrap}, {site_wrap.look})")

orig_relay_active, orig_relay_status = relay_mod.active, relay_mod.status
try:
    relay_mod.active = lambda: True
    relay_mod.status = lambda _h: {"connected": True, "cf_blocked": False}
    site_502 = browser_mod.Site(direct=False)
    site_502.api = lambda method, path, body=None, _retry_auth=True: (502, {})
    try:
        site_502.require_sign_in()
        err_502 = ""
    except RuntimeError as exc:
        err_502 = str(exc)
    site_401 = browser_mod.Site(direct=False)
    site_401.api = lambda method, path, body=None, _retry_auth=True: (401, {})
    try:
        site_401.require_sign_in()
        err_401 = ""
    except RuntimeError as exc:
        err_401 = str(exc)
    ok("HTTP 502" in err_502 and "Sign in to www.remilia.net" in err_401,
       f"require_sign_in only asks to sign in on 401 and reports real HTTP status otherwise ({err_502!r}, {err_401!r})")
finally:
    relay_mod.active, relay_mod.status = orig_relay_active, orig_relay_status

ok.done()
