"""RemiliaNET's global chat, for the dashboard: reading it while the dashboard is open, and sending what you write there
(with any pictures or video), the way the site's own chat box does."""

import re
import time

from remidex.core import APP_DIR, DASH_DIR, as_dict, editing, log, parse_user, read_json, someone_looking, write_json


CHAT_FILE = DASH_DIR / "chat.json"  # the newest messages in RemiliaNET's global chat, for the dashboard
GLOBAL_CHAT = 1  # the global chat's id on RemiliaNET
CHAT_SYNC_EVERY = 5  # while someone's looking, read the chat this often (seconds)
WS_STALE = 20  # while companion WebSocket frames are fresh (< 20s), skip redundant HTTP chat polling
CHAT_KEEP = 80
TYPING_TTL = 8
CHAT_OUT_FILE = APP_DIR / "chat_out.json"  # what you wrote on the dashboard, waiting to be sent, and how sending went
CHAT_FILES = APP_DIR / "chat_files"  # its pictures and videos, until they're sent
ATTACHMENT_NAME = re.compile(r"^[0-9a-f]{24}\.(jpg|png|gif|webp|mp4|webm|mov)$")  # as the dashboard saves them
RESULTS_KEPT = 20
_CHATTED = {"at": 0}


def _compact_chat_doc(doc, now):
    """Keeps CHAT_KEEP newest message_ids and trims unreferenced messages/users/roses/stale typing indicators."""
    chat = as_dict(doc.get("chat"))
    gl = as_dict(chat.get("global"))
    msgs = as_dict(gl.get("messages"))
    users = as_dict(gl.get("users"))
    roses = as_dict(gl.get("roses_tiers") or gl.get("rosesTiers"))
    ids = [mid for mid in (chat.get("message_ids") or []) if type(mid) is int][-CHAT_KEEP:]
    keep_m = {str(mid) for mid in ids}
    for mid in ids:
        m = msgs.get(str(mid))
        if isinstance(m, dict) and type(m.get("reply_to_message_id")) is int and m["reply_to_message_id"] > 0:
            keep_m.add(str(m["reply_to_message_id"]))
    msgs = {k: v for k, v in msgs.items() if k in keep_m and isinstance(v, dict)}
    keep_u = set()
    for m in msgs.values():
        if type(m.get("author_id")) is int:
            keep_u.add(str(m["author_id"]))
        for r in m.get("reactions") or []:
            if isinstance(r, dict) and type(r.get("user_id")) is int:
                keep_u.add(str(r["user_id"]))
    typing = {k: v for k, v in as_dict(doc.get("typing")).items()
              if isinstance(v, (int, float)) and not isinstance(v, bool) and now - v <= TYPING_TTL}
    keep_u.update(typing.keys())
    users = {k: v for k, v in users.items() if k in keep_u and isinstance(v, dict)}
    roses = {k: v for k, v in roses.items() if k in keep_u and isinstance(v, str)}
    gl["messages"], gl["users"], gl["roses_tiers"] = msgs, users, roses
    gl.pop("rosesTiers", None)
    chat["message_ids"], chat["global"] = ids, gl
    doc["chat"], doc["typing"] = chat, typing
    return doc


def apply_chat_ws(events, path=None, now=None):
    """Merges real-time RemiliaNET /api/ws chat frames for GLOBAL_CHAT into chat.json."""
    if not isinstance(events, list) or not events:
        return False
    ts = float(now if isinstance(now, (int, float)) else time.time())
    chat_path = path or CHAT_FILE
    applied = False
    with editing(chat_path):
        doc = read_json(chat_path)
        chat = as_dict(doc.get("chat"))
        gl = as_dict(chat.get("global"))
        msgs = as_dict(gl.get("messages"))
        users = as_dict(gl.get("users"))
        roses = as_dict(gl.get("roses_tiers") or gl.get("rosesTiers"))
        ids = [mid for mid in (chat.get("message_ids") or []) if type(mid) is int]
        seen_ids = set(ids)
        typing = as_dict(doc.get("typing"))

        def merge_global(raw):
            nonlocal applied
            g = as_dict(raw)
            if isinstance(g.get("users"), dict):
                for uid, u in g["users"].items():
                    if isinstance(u, dict):
                        users[str(uid)] = {**as_dict(users.get(str(uid))), **u}
                        applied = True
            if isinstance(g.get("messages"), dict):
                for mid, m in g["messages"].items():
                    if isinstance(m, dict) and m.get("chat_id", GLOBAL_CHAT) == GLOBAL_CHAT:
                        msgs[str(mid)] = {**as_dict(msgs.get(str(mid))), **m}
                        applied = True
            rt = g.get("roses_tiers") if isinstance(g.get("roses_tiers"), dict) else g.get("rosesTiers")
            if isinstance(rt, dict):
                for uid, tier in rt.items():
                    if isinstance(tier, str):
                        roses[str(uid)] = tier
                        applied = True

        for ev in events:
            if not isinstance(ev, dict):
                continue
            kind, p = ev.get("type"), as_dict(ev.get("payload"))
            cid = p.get("chat_id")
            if cid not in (None, GLOBAL_CHAT):
                continue
            if kind == "subscribed":
                merge_global(p.get("global"))
                g_msgs = as_dict(as_dict(p.get("global")).get("messages"))
                new_ids = sorted(int(k) for k, v in g_msgs.items()
                                 if str(k).isdigit() and isinstance(v, dict) and v.get("chat_id", GLOBAL_CHAT) == GLOBAL_CHAT)
                for mid in new_ids:
                    if mid not in seen_ids:
                        ids.append(mid)
                        seen_ids.add(mid)
                ids.sort()
                applied = True
            elif kind == "deliver":
                merge_global(p.get("global"))
                mid = p.get("message_id")
                if type(mid) is int and mid > 0:
                    if mid not in seen_ids:
                        ids.append(mid)
                        seen_ids.add(mid)
                    m = as_dict(msgs.get(str(mid)))
                    if type(m.get("author_id")) is int:
                        typing.pop(str(m["author_id"]), None)
                applied = True
            elif kind in ("message_edit", "reaction", "chat_update"):
                merge_global(p.get("global"))
            elif kind == "message_delete":
                mid = p.get("message_id")
                if type(mid) is int and str(mid) in msgs:
                    msgs[str(mid)] = {**as_dict(msgs.get(str(mid))), "is_deleted": True}
                    applied = True
            elif kind == "moderation":
                atype = p.get("action_type")
                if atype in (1, 9) and isinstance(p.get("expires_at"), (int, float)):
                    doc["muted_until"] = p["expires_at"]
                    applied = True
                elif atype == 2:
                    mid = p.get("target_message_id")
                    if type(mid) is int and mid > 0 and str(mid) in msgs:
                        hb = p.get("hash_banned") is True
                        msgs[str(mid)] = {**as_dict(msgs.get(str(mid))), "body": "", "images": [], "video": None,
                                          "mentions": [], "hash_banned": hb, "is_deleted": False if hb else True}
                        applied = True
            elif kind == "typing":
                uid = p.get("user_id")
                if type(uid) is int and uid > 0:
                    if p.get("is_typing") is True:
                        typing[str(uid)] = ts
                    else:
                        typing.pop(str(uid), None)
                    applied = True

        if not applied:
            return False
        gl["messages"], gl["users"], gl["roses_tiers"] = msgs, users, roses
        chat["message_ids"], chat["global"] = ids, gl
        doc.update({"at": ts, "ws_at": ts, "chat": chat, "typing": typing})
        write_json(chat_path, _compact_chat_doc(doc, ts))
    return True


def sync_chat(site):
    """While someone's looking at the dashboard: reads the newest messages in RemiliaNET's global chat, for its Global Chat
    tab (reading it needs your sign-in, which only the bot has). Only reads: nothing is marked read."""
    now = time.time()
    saved = read_json(CHAT_FILE)
    ws_at = saved.get("ws_at")
    if isinstance(ws_at, (int, float)) and not isinstance(ws_at, bool) and now - ws_at < WS_STALE:
        return
    if now - _CHATTED["at"] < CHAT_SYNC_EVERY or not someone_looking():
        return
    _CHATTED["at"] = now
    status, body = site.signed_api("GET", f"/api/chats/{GLOBAL_CHAT}/messages?limit=30")
    if status == 200 and isinstance(body, dict):
        doc = {k: saved[k] for k in ("ws_at", "typing", "muted_until") if k in saved}
        doc.update({"at": time.time(), "chat": body})
        write_json(CHAT_FILE, doc)
    elif status == 429:
        _CHATTED["at"] = time.time() + 25


def chat_waiting(path=None):
    """Whether there's a message from the dashboard to send (path: another bot's CHAT_OUT_FILE)."""
    q = read_json(path or CHAT_OUT_FILE).get("queue")
    return isinstance(q, list) and any(isinstance(i, dict) and isinstance(i.get("id"), str) for i in q)


def enqueue_message(item, path=None, queue_max=10):
    """Appends one validated chat item to chat_out.json unless queue_max reached. Returns True if queued."""
    target = path or CHAT_OUT_FILE
    with editing(target):
        out = read_json(target)
        raw_q = out.get("queue")
        queue = [q for q in (raw_q if isinstance(raw_q, list) else []) if isinstance(q, dict)]
        if len(queue) >= queue_max:
            return False
        write_json(target, {**out, "queue": queue + [item]})
    return True


def attachments(item):
    """A message's pictures or video, as saved by the dashboard: [{"name": the file in CHAT_FILES, "label"}]."""
    return [f for f in item.get("files") or [] if isinstance(f, dict) and isinstance(f.get("name"), str) and ATTACHMENT_NAME.match(f["name"])]


def note_result(item_id, result):
    with editing(CHAT_OUT_FILE):
        out = read_json(CHAT_OUT_FILE)
        results = as_dict(out.get("results"))
        results.pop(item_id, None)
        out["results"] = {**dict(list(results.items())[-RESULTS_KEPT + 1:]), item_id: {**result, "at": time.time()}}
        write_json(CHAT_OUT_FILE, out)


REACTIONS = ("😹", "🤍", "👍", "😮", "🔥")  # the ones RemiliaNET's chat offers


def format_chat_view(saved, my_id=None, pic_fn=None, video_fn=None, stale_after=60, limit=50):
    """Formats a chat.json snapshot into UI/companion-ready messages, typing state, and mute metadata."""
    saved = as_dict(saved)
    chat = as_dict(saved.get("chat"))
    everything = as_dict(chat.get("global"))
    messages, users = as_dict(everything.get("messages")), as_dict(everything.get("users"))
    roses = as_dict(everything.get("roses_tiers") or everything.get("rosesTiers"))
    listed = lambda v: v if isinstance(v, list) else []  # noqa: E731
    resolve_pic = pic_fn or (lambda _p: None)

    def author(m):
        u = as_dict(users.get(str(m.get("author_id"))))
        handle, name, pic = parse_user(u) or (None, u.get("display_name") or u.get("displayName") or "SYSTEM", u.get("profile_pic_url") or u.get("pfpUrl"))
        tier = roses.get(str(m.get("author_id")))
        roses_tier = tier if isinstance(tier, str) and tier and tier != "none" else None
        return {"handle": handle, "name": name, "color": u.get("color") if isinstance(u.get("color"), int) else None,
                "pic": resolve_pic(pic), "roses": roses_tier}

    def text(m):
        return m.get("body") if isinstance(m.get("body"), str) else ""

    def reactor(user_id):
        u = as_dict(users.get(str(user_id)))
        _, name, pic = parse_user(u, "Unknown") or (None, "Unknown", None)
        return {"name": name, "pic": resolve_pic(pic), "mine": user_id == my_id}

    shown = []
    cap = max(1, min(CHAT_KEEP, int(limit) if isinstance(limit, int) else 50))
    for message_id in listed(chat.get("message_ids"))[-cap:]:
        m = as_dict(messages.get(str(message_id)))
        if not m or m.get("is_deleted") is True:
            continue
        hash_banned = m.get("hash_banned") is True
        replied = as_dict(messages.get(str(m.get("reply_to_message_id")))) if m.get("reply_to_message_id") else {}
        reactions = [as_dict(r) for r in listed(m.get("reactions"))]
        reactions = [{"emoji": e, "n": len(by), "mine": any(r.get("user_id") == my_id for r in by), "who": [reactor(r.get("user_id")) for r in by]}
                     for e in REACTIONS if (by := [r for r in reactions if r.get("emoji") == e])]
        raw_imgs = [i for i in listed(m.get("images")) if isinstance(i, dict) and i.get("url")] if not hash_banned else []
        images = [{"src": src, "w": i.get("width"), "h": i.get("height")} for i in raw_imgs if (src := resolve_pic(i.get("url")))]
        raw_video = as_dict(m.get("video")) if not hash_banned else {}
        has_video = bool(isinstance(raw_video.get("url"), str) and raw_video.get("url"))
        video = video_fn(raw_video, resolve_pic) if (has_video and video_fn) else None
        entry = {
            "id": message_id,
            "at": (m.get("created_at") or 0) / 1000 if isinstance(m.get("created_at"), (int, float)) else 0,
            **author(m),
            "text": "" if hash_banned else text(m),
            "images": images,
            "images_count": len(raw_imgs),
            "reactions": reactions,
            "video": video,
            "has_video": has_video,
            "reply": {"name": author(replied)["name"], "text": text(replied)[:120]} if replied else None,
        }
        if hash_banned:
            entry["hash_banned"] = True
        shown.append(entry)

    now_ts = time.time()
    at = saved.get("at") if isinstance(saved.get("at"), (int, float)) else None
    ws_at = saved.get("ws_at")
    ws_live = isinstance(ws_at, (int, float)) and not isinstance(ws_at, bool) and now_ts - ws_at < WS_STALE
    typing = []
    for uid, ts in sorted(as_dict(saved.get("typing")).items(), key=lambda kv: kv[1] if isinstance(kv[1], (int, float)) else 0):
        if uid != str(my_id) and isinstance(ts, (int, float)) and not isinstance(ts, bool) and now_ts - ts <= TYPING_TTL:
            u = as_dict(users.get(str(uid)))
            info = parse_user(u)
            typing.append((info[0] if info else None) or u.get("display_name") or u.get("displayName") or f"user#{uid}")
    muted_until = saved.get("muted_until") if isinstance(saved.get("muted_until"), (int, float)) and saved["muted_until"] > now_ts * 1000 else None
    return {"at": at, "stale": not at or now_ts - at > stale_after, "ws": ws_live, "typing": typing[:3], "muted_until": muted_until, "messages": shown}


def send_one(site, item, me):
    """A reaction, or a message (its pictures or video uploaded first). Returns {"ok": True, False, or None (sent, but
    RemiliaNET didn't confirm it)}, "error": why not}."""
    if item.get("kind") == "react":
        if type(item.get("message_id")) is not int or item.get("emoji") not in REACTIONS:
            return {"ok": False, "error": "not a reaction"}
        my_id = as_dict(getattr(site, "look", None)).get("userId")
        answer = as_dict(site.chat_send(GLOBAL_CHAT, "react" if item.get("on") is not False else "unreact",
                                        {"message_id": item["message_id"], "emoji": item["emoji"]}, {"myId": my_id if type(my_id) is int else None}))
        return {"ok": answer.get("ok") if type(answer.get("ok")) is bool else None, "error": answer.get("error")}
    media = []
    for f in attachments(item):
        media_id, error = site.upload(CHAT_FILES / f["name"])
        if media_id is None:
            return {"ok": False, "error": f"couldn't upload {f.get('label') or 'the attachment'} ({error})"}
        media.append(media_id)
    payload = {"text": item.get("text") or ""}
    if type(item.get("reply_to")) is int:
        payload["in_reply_to_id"] = item["reply_to"]
    if media:
        payload["media_ids"] = media
    answer = as_dict(site.chat_send(GLOBAL_CHAT, "submit", payload, {"me": me}))
    return {"ok": answer.get("ok") if type(answer.get("ok")) is bool else None, "error": answer.get("error")}


def send_chat(site, state):
    """Sends what was written on the dashboard, oldest first. How each went is noted for the dashboard. Each is sent once:
    one RemiliaNET didn't confirm is reported, never sent again (it may have gone through)."""
    raw_queue = read_json(CHAT_OUT_FILE).get("queue")
    queue = raw_queue if isinstance(raw_queue, list) else []
    valid_items = [item for item in queue if isinstance(item, dict) and isinstance(item.get("id"), str)]
    if len(valid_items) != len(queue) or not isinstance(raw_queue, list):
        with editing(CHAT_OUT_FILE):
            out = read_json(CHAT_OUT_FILE)
            cur = out.get("queue") if isinstance(out.get("queue"), list) else []
            out["queue"] = [q for q in cur if isinstance(q, dict) and isinstance(q.get("id"), str)]
            write_json(CHAT_OUT_FILE, out)
    for item in valid_items:
        with editing(CHAT_OUT_FILE):  # taken off the queue before sending: a crash mid-send can't send it twice
            out = read_json(CHAT_OUT_FILE)
            cur = out.get("queue") if isinstance(out.get("queue"), list) else []
            out["queue"] = [q for q in cur if isinstance(q, dict) and isinstance(q.get("id"), str) and q.get("id") != item["id"]]
            write_json(CHAT_OUT_FILE, out)
        note_result(item["id"], {"ok": None, "sending": True, "error": None})
        result = send_one(site, item, state.get("handle"))
        note_result(item["id"], result)
        for f in attachments(item):
            (CHAT_FILES / f["name"]).unlink(missing_ok=True)
        if result["ok"] is not True:
            what = "reaction" if item.get("kind") == "react" else "message"
            log(f"Chat: your {what} {'may not have been sent' if result['ok'] is None else 'was not sent'} ({result.get('error') or 'unknown error'}).")
        _CHATTED["at"] = 0  # show it in the chat straight away
