"""RemiliaNET Gallery (RemiliaDB) batch image & video uploader."""

import email.utils
import math
import re
import time
import uuid

from remidex.core import (
    GALLERY_FILES,
    GALLERY_QUEUE_FILE,
    as_dict,
    editing,
    log,
    read_json,
    write_json,
)

GALLERY_TYPES = {
    "image/jpeg": (".jpg", 10),
    "image/png": (".png", 10),
    "image/gif": (".gif", 10),
    "image/webp": (".webp", 10),
    "video/mp4": (".mp4", 100),
    "video/webm": (".webm", 100),
    "video/quicktime": (".mov", 100),
}
GALLERY_IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
GALLERY_FILE_NAME = re.compile(r"^[0-9a-f]{24}\.(jpg|png|gif|webp|mp4|webm|mov)\Z")
GALLERY_QUEUE_MAX = None  # unlimited staged/queued uploads
GALLERY_FILES_MAX = None
GALLERY_DISK_CAP = None
GALLERY_DISK_FREE_MIN = 100 * 1024 * 1024  # leave at least 100 MB free on host disk
GALLERY_FILE_MAX_RELAY = 10_800_000  # headroom under 11.5 MB / 16 MB JSON relay limit
GALLERY_GAP = 16.0  # RemiliaDB enforces a 15s limit per post (create_remiliadb_post_15sec)
GALLERY_GAP_MIN = 5.0
GALLERY_GAP_MAX = 300.0
RESULTS_KEPT = 2000
GALLERY_FILE_KEPT = 86400

VALID_RATINGS = ("s", "q", "e")
VALID_IMAGE_TYPES = ("", "illustration", "photograph", "meme", "graphic", "scan", "render")
RESERVED_MEDIA_TAGS = frozenset({"image", "video", "audio", *VALID_IMAGE_TYPES[1:]})

_CATEGORY_PREFIXES = {
    "general": "",
    "artist": "artist:",
    "by": "artist:",
    "contributor": "contributor:",
    "copyright": "copyright:",
    "from": "copyright:",
    "character": "character:",
    "depicts": "character:",
    "species": "species:",
    "lore": "lore:",
    "meta": "meta:",
}
_GLYPH_PREFIXES = {
    "#": "",
    "@": "artist:",
    "!": "copyright:",
    "%": "character:",
}


def _clean_tag_token(raw):
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    out_prefix = ""
    if s[0] in _GLYPH_PREFIXES:
        out_prefix = _GLYPH_PREFIXES[s[0]]
        s = s[1:].strip()
    elif ":" in s:
        pfx, rest = s.split(":", 1)
        key = pfx.strip().lower()
        if key not in _CATEGORY_PREFIXES:
            return None
        out_prefix = _CATEGORY_PREFIXES[key]
        s = rest.strip()
    name = re.sub(r"\s+", "_", s.lstrip("~").strip().lower())
    if not name or name.startswith("-") or ":" in name:
        return None
    if out_prefix == "" and name in RESERVED_MEDIA_TAGS:
        return None
    return out_prefix + name


def normalize_gallery_tags(raw_tags, media_type="image", image_type=""):
    """Normalizes Gallery tags cleanly matching RemiliaDB formatting (#general -> bare, @artist -> artist:name, etc.)."""
    mtype = media_type if media_type in ("image", "video") else "image"
    itype = image_type if (mtype == "image" and image_type in VALID_IMAGE_TYPES) else ""
    if isinstance(raw_tags, str):
        stripped = raw_tags.strip()
        if "," in stripped:
            tokens = [p.strip() for p in stripped.split(",") if p.strip()]
        else:
            tokens = [p for p in stripped.split() if p]
    elif isinstance(raw_tags, list):
        tokens = [p for p in raw_tags if isinstance(p, str)]
    else:
        tokens = []
    out = [mtype]
    if itype:
        out.append(itype)
    seen = set(out)
    for raw in tokens:
        cleaned = _clean_tag_token(raw)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
        if len(out) >= 100:
            break
    return out


def _finite_float(val, default=0.0):
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    return default


def clamp_gap(value):
    gap = _finite_float(value, GALLERY_GAP)
    return max(GALLERY_GAP_MIN, min(GALLERY_GAP_MAX, gap))


def _normalize_doc(doc):
    doc = as_dict(doc)
    cfg = as_dict(doc.get("config"))
    raw_q = doc.get("queue")
    queue = [q for q in (raw_q if isinstance(raw_q, list) else []) if isinstance(q, dict) and isinstance(q.get("id"), str) and isinstance(q.get("file"), str)]
    raw_res = doc.get("results")
    results = {k: v for k, v in (raw_res if isinstance(raw_res, dict) else {}).items() if isinstance(v, dict)}
    return {
        "config": {
            "gap": clamp_gap(cfg.get("gap", GALLERY_GAP)),
            "paused": bool(cfg.get("paused", False)),
            "skip_duplicates": cfg.get("skip_duplicates", True) is not False,
        },
        "next_post_at": _finite_float(doc.get("next_post_at"), 0.0),
        "upload_retry_at": _finite_float(doc.get("upload_retry_at"), 0.0),
        "paused_reason": doc.get("paused_reason") if isinstance(doc.get("paused_reason"), str) else None,
        "queue": queue,
        "results": results,
    }


def load_gallery_queue(path=None):
    return _normalize_doc(read_json(path or GALLERY_QUEUE_FILE))


def _next_action_at(doc, now):
    if doc["config"]["paused"] or not doc["queue"]:
        return None
    item = doc["queue"][0]
    retry_at = _finite_float(item.get("retry_at"), 0.0)
    if not item.get("upload_token"):
        return max(now, doc["upload_retry_at"], retry_at)
    return max(now, doc["next_post_at"], retry_at)


def gallery_waiting(path=None):
    """Whether RemiliaDB gallery uploads should run now or within the active round (~120s)."""
    doc = load_gallery_queue(path)
    due_at = _next_action_at(doc, time.time())
    if due_at is None:
        return False
    return due_at <= time.time() + 120.0


def gallery_due_in(path=None):
    """Seconds until the next Gallery upload/post action, or None if idle/paused."""
    doc = load_gallery_queue(path)
    now = time.time()
    due_at = _next_action_at(doc, now)
    if due_at is None:
        return None
    return max(0.0, due_at - now)


def parse_retry_after(hdrs, body, default=16.0):
    """Extracts rate-limit retry seconds + explicit zero flag from RemiliaDB 429 responses."""
    body_dict = body if isinstance(body, dict) else {}
    raw_sec = body_dict.get("retry_after_seconds")
    if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool) and math.isfinite(raw_sec):
        return max(0.0, float(raw_sec)), raw_sec == 0
    if isinstance(hdrs, dict):
        ra = hdrs.get("retry-after") or hdrs.get("Retry-After")
        if isinstance(ra, str) and (clean := ra.strip()):
            try:
                sec = float(clean)
                if math.isfinite(sec):
                    return max(0.0, sec), False
            except ValueError:
                try:
                    dt = email.utils.parsedate_to_datetime(clean)
                    return max(0.0, dt.timestamp() - time.time()), False
                except Exception:
                    pass
    return float(default), False


def _body_error(body, status):
    if isinstance(body, dict):
        msg = body.get("error") or body.get("message") or body.get("_raw_text")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return f"HTTP {status}" if status else "connection error"


def _rate_limit_message(body, wait, is_upload=False):
    b = body if isinstance(body, dict) else {}
    limit = b.get("limit")
    reason = b.get("reason")
    sec = max(1, math.ceil(wait))
    if is_upload:
        if reason == "uploads_disabled":
            return "RemiliaDB uploads are disabled by your current account limit"
        if reason == "file_exceeds_budget":
            return "File exceeds your remaining daily RemiliaDB upload allowance"
        if reason == "budget_exhausted":
            return f"Daily upload byte limit reached (try again in {sec}s)" if wait > 0 else "Daily upload byte limit reached"
        return f"Upload rate limited (retrying in {sec}s)"
    if limit == "create_remiliadb_post_15sec":
        return f"15s post cooldown — waiting {sec}s"
    if limit == "create_remiliadb_post_day":
        return f"Daily Gallery post limit reached (resumes in {sec}s)" if wait > 0 else "Daily Gallery post limit reached"
    if limit == "create_remiliadb_post_ip":
        return f"IP post limit reached (retrying in {sec}s)" if wait > 0 else "IP post limit reached"
    return f"Rate limited by RemiliaNET (retrying in {sec}s)"


def _record_result(doc, item, ok, error=None, post_id=None, duplicate=False, list_id=None, keep_file=False):
    results = doc["results"]
    results.pop(item["id"], None)
    trimmed = dict(list(results.items())[-(RESULTS_KEPT - 1):]) if RESULTS_KEPT > 1 else {}
    trimmed[item["id"]] = {
        "id": item["id"],
        "filename": item.get("filename") or item.get("file"),
        "file": item["file"] if keep_file else None,
        "media_type": item.get("media_type") or "image",
        "image_type": item.get("image_type") or "",
        "rating": item.get("rating") or "s",
        "tags": list(item.get("tags") or []),
        "source": item.get("source") or "",
        "description": item.get("description") or "",
        "ok": ok,
        "duplicate": bool(duplicate),
        "post_id": post_id,
        "list_id": list_id,
        "error": error,
        "at": time.time(),
    }
    doc["results"] = trimmed
    if not keep_file and GALLERY_FILE_NAME.match(item.get("file") or ""):
        (GALLERY_FILES / item["file"]).unlink(missing_ok=True)


def _signed_call_full(site, method, path, body=None, timeout=60):
    if hasattr(site, "signed_api_full"):
        return site.signed_api_full(method, path, body, timeout=timeout)
    status, data = site.signed_api(method, path, body)
    return status, {}, data


def process_gallery(site, state=None):
    """Advances the RemiliaDB Gallery upload queue cleanly (Step 1 upload -> Step 2 dupe check -> Step 3 create post -> Step 4 add to list).
    Returns seconds to wait until the next actionable moment, or None if idle/paused."""
    now = time.time()
    with editing(GALLERY_QUEUE_FILE):
        doc = load_gallery_queue()
        if doc["config"]["paused"] or not doc["queue"]:
            return None
        item = doc["queue"][0]
        item_id = item["id"]
        needs_upload = not item.get("upload_token")
        retry_at = _finite_float(item.get("retry_at"), 0.0)
        crashed_posting = item.get("state") == "posting" and not needs_upload
        if needs_upload:
            if max(doc["upload_retry_at"], retry_at) > now:
                return max(doc["upload_retry_at"], retry_at) - now
            item["state"] = "uploading"
            item["error"] = None
            write_json(GALLERY_QUEUE_FILE, doc)
        else:
            wait_until = max(doc["next_post_at"], retry_at)
            if wait_until > now:
                if item.get("state") != "cooldown":
                    item["state"] = "cooldown"
                    write_json(GALLERY_QUEUE_FILE, doc)
                return wait_until - now
            if crashed_posting:
                # Re-verify via dupe_check in case a previous process died mid-POST /booru/posts/new
                item["dupe_checked"] = False
            item["state"] = "posting"
            item["error"] = None
            write_json(GALLERY_QUEUE_FILE, doc)
        snapshot = dict(item)
        cfg = dict(doc["config"])
        next_post_at = doc["next_post_at"]

    file_path = GALLERY_FILES / snapshot["file"]
    if not GALLERY_FILE_NAME.match(snapshot["file"]) or not file_path.is_file():
        with editing(GALLERY_QUEUE_FILE):
            doc = load_gallery_queue()
            cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
            if cur:
                doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                _record_result(doc, cur, False, error="staged image file missing", keep_file=False)
                write_json(GALLERY_QUEUE_FILE, doc)
        log(f"Gallery: skipped {snapshot.get('filename', item_id)} (staged file missing).")
        return 0.0

    # ---- Step 1: POST /media/upload/remiliadb (using stable upload_id UUID)
    if not snapshot.get("upload_token"):
        uid = snapshot.get("upload_id") or str(uuid.uuid4())
        st, hdrs, body, cf, err = site.upload_remiliadb(file_path, uid)
        if st == 401 and hasattr(site, "restore_sign_in"):
            site.restore_sign_in()
            st, hdrs, body, cf, err = site.upload_remiliadb(file_path, uid)
        if cf:
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                for q in doc["queue"]:
                    if q["id"] == item_id:
                        q.update(state="cooldown", retry_at=time.time() + 15, upload_id=uid, error="Cloudflare check needed in Chrome")
                doc["paused_reason"] = "Cloudflare check needed in Chrome on www.remilia.net"
                write_json(GALLERY_QUEUE_FILE, doc)
            return 15.0
        if st in (200, 201) and isinstance(body, dict) and isinstance(body.get("token"), str) and body["token"]:
            token = body["token"]
            dupe_post_id = None
            dupe_checked = False
            if snapshot.get("skip_duplicates", cfg["skip_duplicates"]):
                d_st, _, d_body = _signed_call_full(site, "POST", "/booru/posts/dupe_check", {"token": token, "is_private": False}, timeout=20)
                if d_st == 200:
                    dupe_checked = True
                    if isinstance(d_body, dict) and type(d_body.get("post_id")) is int:
                        dupe_post_id = d_body["post_id"]
            if dupe_post_id is not None:
                with editing(GALLERY_QUEUE_FILE):
                    doc = load_gallery_queue()
                    cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
                    if cur:
                        doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                        _record_result(doc, cur, True, post_id=dupe_post_id, duplicate=True, keep_file=False)
                        doc["paused_reason"] = None
                        write_json(GALLERY_QUEUE_FILE, doc)
                log(f"Gallery: {snapshot.get('filename', item_id)} already on Gallery (#{dupe_post_id}); skipped.")
                return 0.0
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
                if not cur:
                    file_path.unlink(missing_ok=True)
                    return 0.0
                cur.update(upload_id=uid, upload_token=token, dupe_checked=dupe_checked, error=None, attempts=0)
                if time.time() < doc["next_post_at"]:
                    cur["state"] = "cooldown"
                    write_json(GALLERY_QUEUE_FILE, doc)
                    return max(0.0, doc["next_post_at"] - time.time())
                cur["state"] = "posting"
                write_json(GALLERY_QUEUE_FILE, doc)
                snapshot = dict(cur)
                next_post_at = doc["next_post_at"]
        elif st == 429:
            wait, disabled = parse_retry_after(hdrs, body, default=15.0)
            reason = (body or {}).get("reason") if isinstance(body, dict) else None
            msg = _rate_limit_message(body, wait, is_upload=True)
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
                if cur:
                    if reason == "file_exceeds_budget":
                        doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                        _record_result(doc, cur, False, error=msg, keep_file=True)
                    elif reason == "uploads_disabled" or (reason == "budget_exhausted" and disabled):
                        doc["config"]["paused"] = True
                        doc["paused_reason"] = msg
                        cur.update(state="paused", upload_id=uid, error=msg)
                    else:
                        doc["upload_retry_at"] = time.time() + max(wait, 5.0)
                        doc["paused_reason"] = msg
                        cur.update(state="cooldown", upload_id=uid, retry_at=doc["upload_retry_at"], error=msg)
                    write_json(GALLERY_QUEUE_FILE, doc)
            log(f"Gallery: upload limited for {snapshot.get('filename', item_id)} ({msg}).")
            return None if doc["config"]["paused"] else max(0.0, wait)
        elif st == 413 or (400 <= st < 500 and st != 408):
            msg = _body_error(body, st)
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
                if cur:
                    doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                    _record_result(doc, cur, False, error=msg, keep_file=True)
                    write_json(GALLERY_QUEUE_FILE, doc)
            log(f"Gallery: {snapshot.get('filename', item_id)} upload refused ({msg}).")
            return 0.0
        else:
            msg = err or _body_error(body, st)
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
                if cur:
                    tries = int(cur.get("attempts") or 0) + 1
                    cur["attempts"] = tries
                    cur["upload_id"] = uid
                    if tries >= 3:
                        doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                        _record_result(doc, cur, False, error=msg, keep_file=True)
                    else:
                        cur.update(state="cooldown", retry_at=time.time() + 10.0, error=msg)
                    write_json(GALLERY_QUEUE_FILE, doc)
            log(f"Gallery: upload hiccup for {snapshot.get('filename', item_id)} ({msg}).")
            return 10.0

    # Respect post cooldown if it's not time yet after Step 1
    if time.time() < next_post_at:
        return max(0.0, next_post_at - time.time())

    # ---- Step 2 (if skipped earlier and skip_duplicates enabled)
    token = snapshot["upload_token"]
    if snapshot.get("skip_duplicates", cfg["skip_duplicates"]) and not snapshot.get("dupe_checked"):
        d_st, _, d_body = _signed_call_full(site, "POST", "/booru/posts/dupe_check", {"token": token, "is_private": False}, timeout=20)
        if d_st == 200 and isinstance(d_body, dict) and type(d_body.get("post_id")) is int:
            dupe_post_id = d_body["post_id"]
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
                if cur:
                    doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                    _record_result(doc, cur, True, post_id=dupe_post_id, duplicate=True, keep_file=False)
                    doc["paused_reason"] = None
                    write_json(GALLERY_QUEUE_FILE, doc)
            log(f"Gallery: {snapshot.get('filename', item_id)} already on Gallery (#{dupe_post_id}); skipped.")
            return 0.0
        if d_st == 200:
            with editing(GALLERY_QUEUE_FILE):
                doc = load_gallery_queue()
                for q in doc["queue"]:
                    if q["id"] == item_id:
                        q["dupe_checked"] = True
                write_json(GALLERY_QUEUE_FILE, doc)

    # ---- Step 3: POST /booru/posts/new
    tags = normalize_gallery_tags(snapshot.get("tags"), media_type=snapshot.get("media_type") or "image", image_type=snapshot.get("image_type") or "")
    payload = {
        "upload_token": token,
        "rating": snapshot.get("rating") if snapshot.get("rating") in VALID_RATINGS else "s",
        "source": str(snapshot.get("source") or "").strip(),
        "description": str(snapshot.get("description") or "").strip(),
        "caption": "",
        "tags": tags,
        "ai_tags": [],
        "is_private": False,
    }
    st, hdrs, body = _signed_call_full(site, "POST", "/booru/posts/new", payload, timeout=60)
    if st in (200, 201) and isinstance(body, dict) and type(body.get("post_id")) is int:
        post_id = body["post_id"]
        list_err = None
        target_list = snapshot.get("list_id")
        added_list = None
        if type(target_list) is int and target_list > 0:
            lst_st, _, lst_body = _signed_call_full(site, "POST", f"/booru/lists/{target_list}/posts", {"post_id": post_id}, timeout=20)
            if 200 <= lst_st < 300:
                added_list = target_list
            else:
                list_err = f"Posted #{post_id} (couldn't add to list: {_body_error(lst_body, lst_st)})"
        with editing(GALLERY_QUEUE_FILE):
            doc = load_gallery_queue()
            gap = clamp_gap(doc["config"].get("gap"))
            doc["next_post_at"] = time.time() + gap
            doc["paused_reason"] = None
            cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
            if cur:
                doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                _record_result(doc, cur, True, error=list_err, post_id=post_id, list_id=added_list, keep_file=False)
            else:
                _record_result(doc, snapshot, True, error=list_err, post_id=post_id, list_id=added_list, keep_file=False)
            write_json(GALLERY_QUEUE_FILE, doc)
        log(f"Gallery: posted {snapshot.get('filename', item_id)} (#{post_id})." + (f" {list_err}" if list_err else ""))
        return gap

    if st == 429:
        wait, disabled = parse_retry_after(hdrs, body, default=16.0)
        msg = _rate_limit_message(body, wait, is_upload=False)
        with editing(GALLERY_QUEUE_FILE):
            doc = load_gallery_queue()
            cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
            if disabled:
                doc["config"]["paused"] = True
                doc["paused_reason"] = msg
                if cur:
                    cur.update(state="paused", error=msg)
            else:
                next_at = time.time() + max(wait, 5.0)
                doc["next_post_at"] = max(doc["next_post_at"], next_at)
                doc["paused_reason"] = msg
                if cur:
                    cur.update(state="cooldown", retry_at=doc["next_post_at"], error=msg)
            write_json(GALLERY_QUEUE_FILE, doc)
        log(f"Gallery: {msg}.")
        return None if disabled else max(wait, 5.0)

    if st == 403:
        msg = _body_error(body, st)
        cf_hit = isinstance(body, dict) and bool(body.get("cf_challenge"))
        muted = "booru:muted" in str((hdrs or {}).get("hx-trigger") or "").lower() or "muted" in msg.lower()
        with editing(GALLERY_QUEUE_FILE):
            doc = load_gallery_queue()
            cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
            if cf_hit:
                if cur:
                    cur.update(state="cooldown", retry_at=time.time() + 15.0, error="Cloudflare check needed in Chrome")
                doc["paused_reason"] = "Cloudflare check needed in Chrome on www.remilia.net"
                write_json(GALLERY_QUEUE_FILE, doc)
                return 15.0
            if muted:
                doc["config"]["paused"] = True
                doc["paused_reason"] = "You are muted on RemiliaNET Gallery"
                if cur:
                    cur.update(state="paused", error="You have been muted on RemiliaNET")
                write_json(GALLERY_QUEUE_FILE, doc)
                return None
            if cur:
                doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                _record_result(doc, cur, False, error=msg, keep_file=True)
                write_json(GALLERY_QUEUE_FILE, doc)
        log(f"Gallery: post refused for {snapshot.get('filename', item_id)} ({msg}).")
        return 0.0

    msg = _body_error(body, st)
    if st in (400, 404) and "token" in msg.lower() and not snapshot.get("token_retried"):
        with editing(GALLERY_QUEUE_FILE):
            doc = load_gallery_queue()
            cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
            if cur:
                cur.update(upload_token=None, dupe_checked=False, token_retried=True, state="queued", retry_at=time.time() + 1.0, error="Re-uploading expired token")
                write_json(GALLERY_QUEUE_FILE, doc)
        return 1.0

    if st == 0:
        with editing(GALLERY_QUEUE_FILE):
            doc = load_gallery_queue()
            cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
            if cur:
                doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
                _record_result(doc, cur, None, error="No response from RemiliaNET (check Gallery before retrying)", keep_file=True)
                write_json(GALLERY_QUEUE_FILE, doc)
        log(f"Gallery: {snapshot.get('filename', item_id)} may or may not have posted ({msg}).")
        return 0.0

    with editing(GALLERY_QUEUE_FILE):
        doc = load_gallery_queue()
        cur = next((q for q in doc["queue"] if q["id"] == item_id), None)
        if cur:
            if st >= 500 and int(cur.get("attempts") or 0) < 2:
                cur["attempts"] = int(cur.get("attempts") or 0) + 1
                cur.update(state="cooldown", retry_at=time.time() + 10.0, error=msg)
                write_json(GALLERY_QUEUE_FILE, doc)
                return 10.0
            doc["queue"] = [q for q in doc["queue"] if q["id"] != item_id]
            _record_result(doc, cur, False, error=msg, keep_file=True)
            write_json(GALLERY_QUEUE_FILE, doc)
    log(f"Gallery: couldn't post {snapshot.get('filename', item_id)} ({msg}).")
    return 0.0


def _remove_deleted_results(post_id, result_id=None):
    with editing(GALLERY_QUEUE_FILE):
        doc = load_gallery_queue()
        removed_files = []
        keep_results = {}
        for rid, r in doc["results"].items():
            if (result_id and rid == result_id) or r.get("post_id") == post_id:
                if isinstance(r.get("file"), str):
                    removed_files.append(r["file"])
            else:
                keep_results[rid] = r
        doc["results"] = keep_results
        referenced = {q.get("file") for q in doc["queue"]} | {r.get("file") for r in doc["results"].values()}
        for fname in removed_files:
            if fname not in referenced and GALLERY_FILE_NAME.match(fname):
                (GALLERY_FILES / fname).unlink(missing_ok=True)
        write_json(GALLERY_QUEUE_FILE, doc)


def _record_delete_error(result_id, error):
    if not result_id:
        return
    with editing(GALLERY_QUEUE_FILE):
        doc = load_gallery_queue()
        if result_id in doc["results"]:
            doc["results"][result_id]["error"] = error
            write_json(GALLERY_QUEUE_FILE, doc)


def delete_gallery_post(site, post_id, result_id=None):
    """Attempts to permanently delete a RemiliaDB Gallery post from RemiliaNET (`DELETE /booru/posts/{id}`,
    falling back to `POST /booru/posts/{id}/privacy` -> `DELETE` if public posts require privatization first)."""
    if type(post_id) is not int or post_id <= 0:
        return {"ok": False, "status": 400, "error": "Invalid Gallery post ID"}

    st, hdrs, body = _signed_call_full(site, "DELETE", f"/booru/posts/{post_id}", None, timeout=30)
    if st in (200, 202, 204):
        _remove_deleted_results(post_id, result_id=result_id)
        log(f"Gallery: deleted post #{post_id} from RemiliaNET.")
        return {"ok": True, "post_id": post_id, "privatized": False, "status": st}

    msg = _body_error(body, st)
    cf_hit = st == 403 and isinstance(body, dict) and bool(body.get("cf_challenge"))
    muted = st == 403 and ("booru:muted" in str((hdrs or {}).get("hx-trigger") or "").lower() or "muted" in msg.lower())
    if cf_hit:
        err = "Cloudflare check needed in Chrome on www.remilia.net"
        _record_delete_error(result_id, err)
        return {"ok": False, "post_id": post_id, "cf": True, "status": st, "error": err}
    if muted:
        err = "You are muted on RemiliaNET Gallery"
        _record_delete_error(result_id, err)
        return {"ok": False, "post_id": post_id, "muted": True, "status": st, "error": err}
    if st == 429:
        wait, _ = parse_retry_after(hdrs, body, default=5.0)
        err = f"Rate limited by RemiliaNET (wait {max(1, math.ceil(wait))}s)"
        _record_delete_error(result_id, err)
        return {"ok": False, "post_id": post_id, "status": 429, "retry_after": wait, "error": err}
    if st == 0:
        err = "No response from RemiliaNET (check connection and try again)"
        _record_delete_error(result_id, err)
        return {"ok": False, "post_id": post_id, "status": 0, "error": err}

    if st in (400, 403, 409):
        p_st, _, p_body = _signed_call_full(site, "POST", f"/booru/posts/{post_id}/privacy", {"is_private": True}, timeout=20)
        if p_st in (200, 202, 204):
            st2, _, body2 = _signed_call_full(site, "DELETE", f"/booru/posts/{post_id}", None, timeout=30)
            if st2 in (200, 202, 204):
                _remove_deleted_results(post_id, result_id=result_id)
                log(f"Gallery: privatized and deleted post #{post_id} from RemiliaNET.")
                return {"ok": True, "post_id": post_id, "privatized": True, "status": st2}
            msg2 = _body_error(body2, st2)
            err = f"Post #{post_id} set private (hidden), but RemiliaNET refused delete ({msg2})"
            _record_delete_error(result_id, err)
            return {"ok": False, "post_id": post_id, "privatized": True, "status": st2, "error": err}
        p_msg = _body_error(p_body, p_st)
        if p_st and p_st not in (404, 405):
            msg = f"{msg} (privacy update also returned {p_msg})"

    err = f"RemiliaNET refused to delete #{post_id}: {msg}"
    _record_delete_error(result_id, err)
    return {"ok": False, "post_id": post_id, "status": st, "error": err}


def clean_orphaned_gallery_files():
    """Deletes staged gallery files no longer referenced by queue or retryable results after 24 hours."""
    if not GALLERY_FILES.is_dir():
        return
    doc = load_gallery_queue()
    keep = {q["file"] for q in doc["queue"] if isinstance(q.get("file"), str)}
    keep |= {r["file"] for r in doc["results"].values() if isinstance(r.get("file"), str)}
    cutoff = time.time() - GALLERY_FILE_KEPT
    for p in GALLERY_FILES.iterdir():
        try:
            if p.name not in keep and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        except OSError:
            pass
