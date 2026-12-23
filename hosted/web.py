#!/usr/bin/env python3
"""RemiDex on the web (remidex.xyz). Anyone signs in with their RemiliaNET account and gets a RemiDex of their own: their
own bot, run on this server, and the dashboard they know. What everyone's crafts teach about recipes is shared.

This one program runs it all:
  - the website: the sign-in page for anyone not signed in to RemiDex, and each person's own dashboard, which it passes
    their requests on to. Each person's dashboard is dashboard.py, run in their own folder on a port of its own: started
    when they visit, stopped a while after they've gone.
  - the scheduler: each person's bot, a round at a time (poke_browser.py --round in their folder), a few at once.
  - one watcher of RemiliaNET's activity feed, for everyone.
Signing in is dashboard.py's own sign-in, run in a new folder of its own; once it has worked, that folder becomes the
person's (or brings their new sign-in into theirs). Their password goes only to RemiliaNET: what's kept is the sign-in
RemiliaNET gives, so their bot can run. RemiDex's own sign-in is a cookie (a random token; only a hash of it is kept).

    REMIDEX_DATA=/data PORT=10000 python3 hosted/web.py
REMIDEX_DATA is the server's disk. REMIDEX_HOSTS: the names the site answers to (comma-separated). REMIDEX_ROUNDS: rounds
at once (else worked out from the server's memory). REMIDEX_SIGN_INS: sign-ins at once.
"""

import base64
import collections
import hashlib
import hmac
import http.client
import http.cookies
import io
import ipaddress
import json
import os
import queue
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ThreadingHTTPServer.request_queue_size = 128

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.setdefault("REMIDEX_DATA", "/data"))
os.environ.setdefault("REMIDEX_ADDRESS", "https://remidex.xyz")
os.environ.pop("REMIDEX_HOME", None)  # (the website's own folder is DATA/site: see remidex/places.py)
sys.path.insert(0, str(ROOT))
import dashboard  # noqa: E402  (the website's logo and fonts, made as each dashboard makes them)
import store  # noqa: E402
from remidex import chat as chat_mod, loop, recipes, relay, social  # noqa: E402
from remidex.core import HANDLE_RE, SITE, editing, log, norm_handle, read_json, write_json  # noqa: E402
from remidex.places import SHARED_DIR, USERS_DIR, homes  # noqa: E402
from remidex.settings import BEETLE_SETTINGS, SOCIAL_SETTINGS  # noqa: E402

PORT = int(os.environ.get("PORT") or 10000)
HOSTS = {h.strip().lower() for h in (os.environ.get("REMIDEX_HOSTS") or "remidex.xyz,www.remidex.xyz,remidex.onrender.com").split(",") if h.strip()}
# Cloudflare's published edges (https://www.cloudflare.com/ips-v4 and ips-v6), snapshotted 2026-12-15. A direct request
# to the origin can send CF-Connecting-IP itself; that header counts only when the TCP peer is one of these.
_CF_CIDRS = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22", "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
    "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
)
_CF_NETS = tuple(ipaddress.ip_network(cidr) for cidr in _CF_CIDRS)


def _parse_ip(value):
    if not isinstance(value, str):
        return None
    try:
        ip = ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None
    # IPv4 has no ipv4_mapped; an IPv4-mapped IPv6 address (::ffff:a.b.c.d) unwraps to the IPv4.
    return getattr(ip, "ipv4_mapped", None) or ip


def _cloudflare_ip(value):
    ip = _parse_ip(value)
    if ip is None:
        return False
    return any(ip.version == net.version and ip in net for net in _CF_NETS)


def client_ip(peer, forwarded, connecting):
    """The client a request came from. CF-Connecting-IP is the visitor only when the peer that delivered it is Cloudflare.
    Otherwise the last X-Forwarded-For hop (the peer the host saw) wins, and a client-supplied Cloudflare header is ignored."""
    hops = [hop.strip() for hop in (forwarded or "").split(",") if hop.strip()]
    seen = hops[-1] if hops else (peer or "")
    connecting = (connecting or "").strip()
    if connecting and _cloudflare_ip(seen):
        return connecting
    return seen
SIGNING_IN_DIR = DATA / "signing-in"  # each sign-in's own folder, until it has worked
SESSIONS_FILE = DATA / "sessions.json"  # RemiDex's sign-ins: {hash of the cookie's token: {"handle", "at", "seen"}}
INVITES_FILE = DATA / "invites.json"  # RemiDex's invited handles and codes: {handle: {"code": str or None}}
SCHEDULER_FILE = dashboard.SCHEDULER_FILE  # the scheduler says it's there (each dashboard's green light)
COOKIE, PENDING = "remidex", "remidex_signin"  # RemiDex's sign-in; a sign-in under way (before it has worked)
SESSION_FOR = 30 * 86400  # unused this long, a RemiDex sign-in ends
HANDLE = HANDLE_RE  # a RemiliaNET handle, as a folder name
# Invite-only: the RemiliaNET handles that may use RemiDex (comma-separated; "*" lets anyone in). Anyone else is turned
# away before typing a password, and isn't let in (nor their bot run) even with an old RemiDex sign-in.
# Invites come from REMIDEX_INVITES (static env var) and Neon (DATABASE_URL, refreshed periodically).
DATABASE_URL = os.environ.get("DATABASE_URL")  # Neon connection string
INVITE_REFRESH = max(1, int(os.environ.get("REMIDEX_INVITE_REFRESH") or 60))  # seconds between Neon re-fetches
def _parse_handles(raw):
    return [h for part in (raw or "").split(",") if part.strip() and part.strip() != "*" and (h := norm_handle(part))]


_explicit_admins = _parse_handles(os.environ.get("REMIDEX_ADMINS"))
ADMINS = set(_explicit_admins or _parse_handles(os.environ.get("REMIDEX_INVITES"))[:1])  # who can manage invites
ADMIN_CODE = (os.environ.get("REMIDEX_ADMIN_CODE") or "").strip().upper()

_invites_lock = threading.Lock()
_invites_disk_lock = threading.Lock()
_invites_epoch = 0
_invite_checks = {}  # address -> [timestamps]
_invite_checks_lock = threading.Lock()
INVITE_CHECK_WINDOW = 300  # seconds of invite checks kept per address
_setup_claims = set()  # handles whose first password is being chosen, so a second claim does not also get a session
INVITES = set()  # the invite cache (env + Neon); mutated in place
INVITE_DETAILS = {}  # handle -> {"code": str or None, "claimed": bool}
INVITE_CODES = {}  # code.upper() -> handle.lower()
_pending_invite_deletes = set()  # handles deleted locally while Neon was unreachable
_db = None  # Neon connection, lazy
_db_lock = threading.RLock()
_db_restored = False
_db_restore_attempted = False
_seed_pending = False
_synced_hashes = {}  # key -> sha256 of last synced JSON payload
_sync_lock = threading.Lock()
_user_sync_lock = threading.Lock()


def _reset_db():
    """Close and clear the cached Neon connection (caller holds _db_lock)."""
    global _db
    if _db is not None:
        try:
            _db.close()
        except Exception:
            pass
        _db = None


def env_invites():
    """Handles from the REMIDEX_INVITES env var (comma-separated, "*" lets anyone in)."""
    return {h for part in (os.environ.get("REMIDEX_INVITES") or "").split(",") if (h := norm_handle(part))}


def db_connect():
    """A Neon connection, or None if DATABASE_URL isn't set or Neon can't be reached."""
    global _db
    if not DATABASE_URL:
        return None
    with _db_lock:
        try:
            import psycopg2
            if _db is not None and not _db.closed:
                try:
                    with _db.cursor() as cur:
                        cur.execute("SELECT 1")
                    _db.commit()
                except Exception:
                    _reset_db()
            if _db is None or _db.closed:
                try:
                    _db = psycopg2.connect(DATABASE_URL, connect_timeout=10)
                except TypeError:
                    _db = psycopg2.connect(DATABASE_URL)
            return _db
        except ImportError:
            log("Website: psycopg2 not installed; install it to use Neon invites.")
            return None
        except Exception as e:
            log(f"Website: can't reach Neon ({type(e).__name__}: {e}); using cached invites.")
            _reset_db()
            return None


def ensure_invites_table():
    """Create Neon tables (invites, sessions, user_state, shared_state) if they aren't there yet."""
    with _db_lock:
        db = db_connect()
        if not db:
            return
        try:
            with db.cursor() as cur:
                cur.execute("""CREATE TABLE IF NOT EXISTS invites (
                    handle TEXT PRIMARY KEY,
                    code TEXT,
                    claimed BOOLEAN DEFAULT FALSE,
                    password_hash TEXT,
                    added_at TIMESTAMPTZ DEFAULT NOW()
                )""")
                cur.execute("ALTER TABLE invites ADD COLUMN IF NOT EXISTS code TEXT")
                cur.execute("ALTER TABLE invites ADD COLUMN IF NOT EXISTS claimed BOOLEAN DEFAULT FALSE")
                cur.execute("ALTER TABLE invites ADD COLUMN IF NOT EXISTS password_hash TEXT")
                cur.execute("""CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    handle TEXT NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    seen_at DOUBLE PRECISION NOT NULL
                )""")
                cur.execute("""CREATE TABLE IF NOT EXISTS user_state (
                    handle TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )""")
                cur.execute("""CREATE TABLE IF NOT EXISTS shared_state (
                    key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )""")
            db.commit()
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            _reset_db()
            log(f"Website: couldn't create/update Neon tables ({type(e).__name__}: {e}).")


def collect_user_snapshot(home):
    """Collects essential persistent files + daily history for one user's home folder."""
    db_path = home / "remidex.db"
    snap = store.export_snapshot(db_path) if db_path.exists() else {}
    return {
        "cookies": read_json(home / "cookies.json"),
        "auth": read_json(home / "auth.json"),
        "companion": read_json(home / "companion.json"),
        "overrides": read_json(home / "overrides.json"),
        "state": read_json(home / "state.json"),
        "quests": read_json(home / "dashboard" / "quests.json"),
        "views": read_json(home / "dashboard" / "views.json"),
        "social": read_json(home / "dashboard" / "social.json"),
        "daily": snap.get("daily") or [],
        "streak": snap.get("streak"),
        "views_seen": snap.get("views_seen") or [],
    }


def _needs_json_restore(path):
    if not path.exists():
        return True
    try:
        return path.stat().st_size == 0
    except OSError:
        return True


def _db_empty(db_path):
    if not db_path.exists():
        return True
    try:
        existing = store.export_snapshot(db_path)
        return not (existing.get("daily") or existing.get("streak") is not None or existing.get("views_seen"))
    except Exception:
        return False


def apply_user_snapshot(home, data):
    """Writes missing/empty user state files from a Neon snapshot into home (non-destructive if already populated)."""
    if not isinstance(data, dict):
        return False
    restored = False
    home.mkdir(parents=True, exist_ok=True)
    for name, rel in (("cookies", home / "cookies.json"), ("auth", home / "auth.json"),
                      ("companion", home / "companion.json"), ("overrides", home / "overrides.json"),
                      ("state", home / "state.json"), ("quests", home / "dashboard" / "quests.json"),
                      ("views", home / "dashboard" / "views.json"), ("social", home / "dashboard" / "social.json")):
        val = data.get(name)
        if isinstance(val, dict) and val and _needs_json_restore(rel):
            write_json(rel, val)
            restored = True
    db_path = home / "remidex.db"
    if (data.get("daily") or data.get("streak") is not None or data.get("views_seen")) and _db_empty(db_path):
        store.import_snapshot(data, db_path)
        restored = True
    return restored


def sync_user_to_db(home):
    """Syncs one user's essential files and history to Neon when changed."""
    global _db
    if not DATABASE_URL or not home.is_dir() or (_db_restore_attempted and not _db_restored):
        return
    handle = home.name
    if not HANDLE.fullmatch(handle):
        return
    with _user_sync_lock:
        try:
            raw = json.dumps(collect_user_snapshot(home), sort_keys=True)
        except Exception:
            return
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with _sync_lock:
            if _synced_hashes.get(f"user:{handle}") == digest:
                return
        with _db_lock:
            db = db_connect()
            if not db:
                return
            try:
                with db.cursor() as cur:
                    cur.execute("""INSERT INTO user_state (handle, payload, updated_at)
                                   VALUES (%s, %s, NOW())
                                   ON CONFLICT (handle) DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()""",
                                (handle, raw))
                db.commit()
                with _sync_lock:
                    _synced_hashes[f"user:{handle}"] = digest
            except Exception as e:
                try:
                    db.rollback()
                except Exception:
                    pass
                _reset_db()
                log(f"Website: couldn't sync ~{handle} to Neon ({type(e).__name__}: {e}).")


def sync_shared_to_db():
    """Syncs shared recipe stats, removed recipes, and seed markers to Neon when changed."""
    if not DATABASE_URL or (_db_restore_attempted and not _db_restored):
        return
    items = {}
    for key, path in (("craft_stats", recipes.CRAFT_STATS_FILE), ("removed_recipes", recipes.REMOVED_FILE), ("seeded", SEEDED_FILE)):
        if path.exists():
            data = read_json(path)
            if isinstance(data, dict) and data:
                raw = json.dumps(data, sort_keys=True)
                digest = hashlib.sha256(raw.encode()).hexdigest()
                with _sync_lock:
                    unchanged = _synced_hashes.get(f"shared:{key}") == digest
                if not unchanged:
                    items[key] = (raw, digest)
    if not items:
        return
    with _db_lock:
        db = db_connect()
        if not db:
            return
        try:
            with db.cursor() as cur:
                for key, (raw, _) in items.items():
                    cur.execute("""INSERT INTO shared_state (key, payload, updated_at)
                                   VALUES (%s, %s, NOW())
                                   ON CONFLICT (key) DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()""",
                                (key, raw))
            db.commit()
            with _sync_lock:
                for key, (_, digest) in items.items():
                    _synced_hashes[f"shared:{key}"] = digest
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            _reset_db()
            log(f"Website: couldn't sync shared state to Neon ({type(e).__name__}: {e}).")


def restore_user_from_db(handle):
    """Restores one user's folder on demand from Neon user_state when missing on disk."""
    if not DATABASE_URL or not HANDLE.fullmatch(handle):
        return False
    with _db_lock:
        db = db_connect()
        if not db:
            return False
        try:
            with db.cursor() as cur:
                cur.execute("SELECT payload FROM user_state WHERE handle = %s", (handle,))
                row = cur.fetchone()
            db.commit()
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            _reset_db()
            log(f"Website: couldn't restore ~{handle} from Neon ({type(e).__name__}: {e}).")
            return False
    if not row or not row[0]:
        return False
    try:
        data = json.loads(row[0])
    except ValueError:
        return False
    restored = apply_user_snapshot(USERS_DIR / handle, data)
    with _sync_lock:
        _synced_hashes[f"user:{handle}"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return restored


def restore_all_from_db(retries=1):
    """Restores sessions, user folders, and shared recipe state from Neon on ephemeral container startup."""
    global _db_restored, _db_restore_attempted
    if not DATABASE_URL:
        return
    _db_restore_attempted = True
    db_sessions = db_users = db_shared = None
    for attempt in range(max(1, retries)):
        with _db_lock:
            db = db_connect()
            if db:
                try:
                    with db.cursor() as cur:
                        cur.execute("SELECT token_hash, handle, created_at, seen_at FROM sessions WHERE seen_at > %s", (time.time() - SESSION_FOR,))
                        db_sessions = cur.fetchall()
                        cur.execute("SELECT handle, payload FROM user_state")
                        db_users = cur.fetchall()
                        cur.execute("SELECT key, payload FROM shared_state")
                        db_shared = cur.fetchall()
                    db.commit()
                    break
                except Exception as e:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    _reset_db()
                    log(f"Website: couldn't restore state from Neon ({type(e).__name__}: {e}).")
        if attempt + 1 < retries:
            time.sleep(0.5 * (attempt + 1))
    if db_sessions is None:
        return
    _db_restored = True

    if db_sessions:
        saved = read_json(SESSIONS_FILE)
        known = {k: v for k, v in saved.items() if isinstance(v, dict) and isinstance(v.get("handle"), str)}
        merged = False
        for token_hash, handle, created_at, seen_at in db_sessions:
            if token_hash not in known or seen_at > known[token_hash].get("seen", 0):
                known[token_hash] = {"handle": handle, "at": float(created_at), "seen": float(seen_at)}
                merged = True
        if merged:
            write_json(SESSIONS_FILE, known)

    restored_users = 0
    for handle, payload in db_users:
        if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
            continue
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        if apply_user_snapshot(USERS_DIR / handle, data):
            restored_users += 1
        with _sync_lock:
            _synced_hashes[f"user:{handle}"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    shared_paths = {"craft_stats": recipes.CRAFT_STATS_FILE, "removed_recipes": recipes.REMOVED_FILE, "seeded": SEEDED_FILE}
    restored_shared = set()
    for key, payload in db_shared:
        path = shared_paths.get(key)
        if not path or not _needs_json_restore(path):
            continue
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        if isinstance(data, dict) and data:
            write_json(path, data)
            restored_shared.add(key)
            with _sync_lock:
                _synced_hashes[f"shared:{key}"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    # Migration guard: if Neon had craft_stats from before seeded.json was persisted, don't re-add seed counts onto it
    if "craft_stats" in restored_shared and "seeded" not in restored_shared and not SEEDED_FILE.exists():
        mark = _seed_mark()
        if mark:
            write_json(SEEDED_FILE, {"added": [mark]})

    if restored_users or db_sessions:
        log(f"Website: restored {restored_users} user(s) and {len(db_sessions)} session(s) from Neon.")


def _hash_password(password, salt=None):
    """Hashes a RemiDex password with a per-user random salt via PBKDF2-HMAC-SHA256."""
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()
    return f"pbkdf2_sha256$200000${salt}${dk}"


def _verify_password(password, stored):
    """Verifies a plaintext RemiDex password against a stored PBKDF2 hash in constant time."""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iters = int(parts[1])
        salt = bytes.fromhex(parts[2])
    except ValueError:
        return False
    if iters < 10_000 or iters > 1_000_000:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters).hex()
    return hmac.compare_digest(dk, parts[3])


def _stored_password_hash(handle):
    """Returns a user's stored PBKDF2 hash from INVITE_DETAILS or users/<handle>/auth.json."""
    name = norm_handle(str(handle or ""))
    if not HANDLE.fullmatch(name):
        return None
    with _invites_lock:
        h = (INVITE_DETAILS.get(name) or {}).get("password_hash")
    if isinstance(h, str) and h.startswith("pbkdf2_sha256$"):
        return h
    disk = read_json(USERS_DIR / name / "auth.json").get("password_hash")
    return disk if isinstance(disk, str) and disk.startswith("pbkdf2_sha256$") else None


def _save_password_hash(handle, pw_hash):
    """Persists pw_hash in invite cache, invites.json, user auth.json, and Neon invites."""
    global _invites_epoch
    name = norm_handle(str(handle or ""))
    if not HANDLE.fullmatch(name) or not pw_hash:
        return
    with _invites_lock:
        _invites_epoch += 1
        _pending_invite_deletes.discard(name)
        INVITES.add(name)
        cur_info = INVITE_DETAILS.setdefault(name, {"code": None, "claimed": True})
        cur_info["claimed"] = True
        cur_info["password_hash"] = pw_hash
        code = cur_info.get("code")
    home = USERS_DIR / name
    home.mkdir(parents=True, exist_ok=True)
    write_json(home / "auth.json", {"password_hash": pw_hash})
    save_invites_to_disk()
    if DATABASE_URL:
        with _db_lock:
            db = db_connect()
            if db:
                try:
                    with db.cursor() as cur:
                        cur.execute("""INSERT INTO invites (handle, code, claimed, password_hash)
                                       VALUES (%s, %s, TRUE, %s)
                                       ON CONFLICT (handle) DO UPDATE SET claimed = TRUE, password_hash = EXCLUDED.password_hash""",
                                    (name, code, pw_hash))
                    db.commit()
                except Exception as e:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    _reset_db()
                    log(f"Website: couldn't save password for ~{name} to Neon ({type(e).__name__}: {e}).")


def load_invites_from_disk():
    """All invited handles and details from DATA / invites.json (if present)."""
    if not INVITES_FILE.exists():
        return {}
    try:
        data = read_json(INVITES_FILE)
        if isinstance(data, dict):
            details = {}
            for k, v in data.items():
                h = norm_handle(str(k))
                if not h:
                    continue
                code, claimed, pw_hash = None, False, None
                if isinstance(v, dict):
                    c = v.get("code")
                    code = str(c).strip().upper() if c else None
                    claimed = bool(v.get("claimed"))
                    ph = v.get("password_hash")
                    pw_hash = ph if isinstance(ph, str) and ph.startswith("pbkdf2_sha256$") else None
                elif isinstance(v, str):
                    code = v.strip().upper() or None
                details[h] = {"code": code, "claimed": claimed, "password_hash": pw_hash}
            return details
    except Exception as e:
        log(f"Website: couldn't read invites from disk ({type(e).__name__}: {e}).")
    return {}


def save_invites_to_disk():
    """Persist current in-memory invites to DATA / invites.json."""
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with _invites_disk_lock:
            with _invites_lock:
                data = {h: {"code": (INVITE_DETAILS.get(h) or {}).get("code"),
                            "claimed": bool((INVITE_DETAILS.get(h) or {}).get("claimed")),
                            **({"password_hash": INVITE_DETAILS[h]["password_hash"]}
                               if (INVITE_DETAILS.get(h) or {}).get("password_hash") else {})} for h in INVITES}
            write_json(INVITES_FILE, data)
    except Exception as e:
        log(f"Website: couldn't save invites to disk ({type(e).__name__}: {e}).")


def load_invites_from_db():
    """All invited handles and details from Neon (or None if Neon couldn't be reached)."""
    if not DATABASE_URL:
        return None
    with _db_lock:
        db = db_connect()
        if not db:
            return None
        try:
            with db.cursor() as cur:
                cur.execute("SELECT handle, code, COALESCE(claimed, FALSE), password_hash FROM invites")
                details = {}
                for row in cur.fetchall():
                    h = norm_handle(row[0])
                    code = row[1].strip().upper() if row[1] else None
                    pw_hash = row[3] if len(row) > 3 and isinstance(row[3], str) and row[3].startswith("pbkdf2_sha256$") else None
                    details[h] = {"code": code, "claimed": bool(row[2]), "password_hash": pw_hash}
            db.commit()
            return details
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            log(f"Website: couldn't read invites from Neon ({type(e).__name__}: {e}).")
            _reset_db()
            return None


def _flush_pending_invite_deletes():
    """Retries Neon deletes that failed earlier so refresh_invites doesn't resurrect removed users."""
    with _invites_lock:
        pending = list(_pending_invite_deletes)
    if not pending or not DATABASE_URL:
        return
    with _db_lock:
        db = db_connect()
        if not db:
            return
        try:
            with db.cursor() as cur:
                cur.execute("DELETE FROM invites WHERE handle = ANY(%s)", (pending,))
            db.commit()
            with _invites_lock:
                _pending_invite_deletes.difference_update(pending)
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            _reset_db()
            log(f"Website: couldn't flush invite deletes to Neon ({type(e).__name__}: {e}).")


def refresh_invites():
    """Re-sync the invite cache from Neon, disk, and env (called on startup and periodically)."""
    _flush_pending_invite_deletes()
    for _ in range(2):
        with _invites_lock:
            start_epoch = _invites_epoch
        db_inv = load_invites_from_db()
        disk_inv = load_invites_from_disk()
        new_admin_codes = {}
        with _invites_lock:
            if _invites_epoch != start_epoch:
                continue  # a concurrent invite/claim/password edit ran mid-read; retry cleanly without clobbering it
            env_set = env_invites()
            combined = dict(disk_inv)
            if db_inv is not None:
                for h, info in db_inv.items():
                    if h in _pending_invite_deletes:
                        continue
                    if h in combined and not (info or {}).get("code") and (combined[h] or {}).get("code"):
                        combined[h]["claimed"] = bool((info or {}).get("claimed") or combined[h].get("claimed"))
                        combined[h]["password_hash"] = (info or {}).get("password_hash") or combined[h].get("password_hash")
                    else:
                        combined[h] = {
                            "code": (info or {}).get("code"),
                            "claimed": bool((info or {}).get("claimed") or (combined.get(h) or {}).get("claimed")),
                            "password_hash": (info or {}).get("password_hash") or (combined.get(h) or {}).get("password_hash"),
                        }
            else:
                for h in INVITES:
                    if h not in combined and h not in _pending_invite_deletes:
                        combined[h] = INVITE_DETAILS.get(h, {"code": None, "claimed": False})

            INVITES.clear()
            INVITE_DETAILS.clear()
            INVITE_CODES.clear()

            INVITES.update(env_set | set(combined.keys()))
            INVITE_DETAILS.update(combined)
            for h, info in combined.items():
                if info and info.get("code"):
                    INVITE_CODES[info["code"].upper()] = h

            for h in env_set:
                INVITE_DETAILS.setdefault(h, {"code": None, "claimed": False})

            # Every admin needs a code. One shared ADMIN_CODE belongs to a single admin and does not replace the others' codes.
            admins_here = [adm for adm in sorted(ADMINS) if adm in INVITES]
            owner = None
            if ADMIN_CODE and admins_here:
                current = INVITE_CODES.get(ADMIN_CODE)
                if len(admins_here) == 1:
                    owner = admins_here[0]
                elif current in admins_here:
                    owner = current
                else:
                    for adm in admins_here:
                        if not (INVITE_DETAILS.get(adm) or {}).get("code"):
                            owner = adm
                            break
                    if owner and INVITE_CODES.get(ADMIN_CODE) not in (None, owner):
                        owner = None
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            for adm in admins_here:
                curr = INVITE_DETAILS.get(adm) or {}
                curr_code = curr.get("code")
                if owner and adm == owner and curr_code != ADMIN_CODE:
                    if curr_code and INVITE_CODES.get(str(curr_code).upper()) == adm:
                        INVITE_CODES.pop(str(curr_code).upper(), None)
                    INVITE_DETAILS[adm] = {"code": ADMIN_CODE, "claimed": True, "password_hash": curr.get("password_hash")}
                    INVITE_CODES[ADMIN_CODE] = adm
                    new_admin_codes[adm] = ADMIN_CODE
                elif not curr_code or (ADMIN_CODE and curr_code == ADMIN_CODE and adm != owner):
                    code = f"REMI-{''.join(secrets.choice(alphabet) for _ in range(6))}"
                    while INVITE_CODES.get(code):
                        code = f"REMI-{''.join(secrets.choice(alphabet) for _ in range(6))}"
                    if curr_code and INVITE_CODES.get(str(curr_code).upper()) == adm:
                        INVITE_CODES.pop(str(curr_code).upper(), None)
                    INVITE_DETAILS[adm] = {"code": code, "claimed": True, "password_hash": curr.get("password_hash")}
                    INVITE_CODES[code] = adm
                    new_admin_codes[adm] = code
                    log(f"Website: generated permanent invite code for admin ~{adm} (set REMIDEX_ADMIN_CODE to customize).")
        break
    else:
        return

    save_invites_to_disk()

    if new_admin_codes and DATABASE_URL:
        with _db_lock:
            db = db_connect()
            if db:
                try:
                    with db.cursor() as cur:
                        for adm, code in new_admin_codes.items():
                            cur.execute("""INSERT INTO invites (handle, code, claimed)
                                           VALUES (%s, %s, TRUE)
                                           ON CONFLICT (handle) DO UPDATE SET code = EXCLUDED.code, claimed = TRUE""",
                                        (adm, code))
                    db.commit()
                except Exception as e:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    _reset_db()
                    log(f"Website: couldn't save admin code to Neon ({type(e).__name__}: {e}).")

    log(f"Website: invite list refreshed ({len(INVITES)} invited, {len(INVITE_CODES)} codes).")


def invited(handle):
    """Whether this RemiliaNET handle may use RemiDex (see INVITES)."""
    with _invites_lock:
        return "*" in INVITES or norm_handle(str(handle or "")) in INVITES


def generate_invite_code(handle):
    """Generate and store a permanent invite code for this handle."""
    global _invites_epoch
    name = norm_handle(str(handle or ""))
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    suffix = "".join(secrets.choice(alphabet) for _ in range(6))
    code = f"REMI-{suffix}"
    with _invites_lock:
        _invites_epoch += 1
        _pending_invite_deletes.discard(name)
        INVITES.add(name)
        old_code = (INVITE_DETAILS.get(name) or {}).get("code")
        if old_code and old_code.upper() in INVITE_CODES:
            del INVITE_CODES[old_code.upper()]
        claimed = is_admin(name) or (USERS_DIR / name).exists()
        prev_pw = (INVITE_DETAILS.get(name) or {}).get("password_hash")
        INVITE_DETAILS[name] = {"code": code, "claimed": claimed, "password_hash": prev_pw}
        INVITE_CODES[code.upper()] = name
    save_invites_to_disk()
    if DATABASE_URL:
        with _db_lock:
            db = db_connect()
            if db:
                try:
                    with db.cursor() as cur:
                        cur.execute("""INSERT INTO invites (handle, code, claimed)
                                       VALUES (%s, %s, %s)
                                       ON CONFLICT (handle) DO UPDATE SET code = EXCLUDED.code, claimed = EXCLUDED.claimed""",
                                    (name, code, claimed))
                    db.commit()
                    log(f"Website: generated invite code for ~{name}.")
                except Exception as e:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    _reset_db()
                    log(f"Website: couldn't save invite code for ~{name} to Neon ({type(e).__name__}: {e}); kept in cache.")
    return code


def add_invite(handle):
    """Add a handle to the invite list (cache + disk + Neon if configured). Returns whether it worked."""
    global _invites_epoch
    name = norm_handle(str(handle or ""))
    with _invites_lock:
        _invites_epoch += 1
        _pending_invite_deletes.discard(name)
        INVITES.add(name)
        INVITE_DETAILS.setdefault(name, {"code": None, "claimed": False})
    save_invites_to_disk()
    if not DATABASE_URL:
        log(f"Website: invited ~{name} (cache + disk, no Neon).")
        return True
    with _db_lock:
        db = db_connect()
        if not db:
            log(f"Website: invited ~{name} (cache + disk, Neon offline).")
            return True
        try:
            with db.cursor() as cur:
                cur.execute("""INSERT INTO invites (handle, code, claimed)
                               VALUES (%s, NULL, FALSE)
                               ON CONFLICT (handle) DO NOTHING""",
                            (name,))
            db.commit()
            log(f"Website: invited ~{name}.")
            return True
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            _reset_db()
            log(f"Website: couldn't save ~{name} to Neon ({type(e).__name__}: {e}); kept in cache.")
            return True


def remove_invite(handle):
    """Remove a handle and its code from the invite list."""
    global _invites_epoch
    name = norm_handle(str(handle or ""))
    with _invites_lock:
        _invites_epoch += 1
        INVITES.discard(name)
        info = INVITE_DETAILS.pop(name, None)
        if info and info.get("code"):
            INVITE_CODES.pop(info["code"].upper(), None)
        for c in [k for k, v in INVITE_CODES.items() if v == name]:
            del INVITE_CODES[c]
    save_invites_to_disk()
    if sessions:
        sessions.drop(handle=name)
    relay_hub.disconnect(name)
    home = USERS_DIR / name
    if home.exists():
        if scheduler is not None:
            scheduler.hold(home)
            scheduler.stop(home)
        desks.stop(home)
    if not DATABASE_URL:
        log(f"Website: uninvited ~{name} (cache + disk, no Neon).")
        return True
    with _db_lock:
        db = db_connect()
        if not db:
            with _invites_lock:
                _pending_invite_deletes.add(name)
            log(f"Website: uninvited ~{name} (cache + disk; queued Neon delete).")
            return True
        try:
            with db.cursor() as cur:
                cur.execute("DELETE FROM invites WHERE handle = %s", (name,))
            db.commit()
            with _invites_lock:
                _pending_invite_deletes.discard(name)
            log(f"Website: uninvited ~{name}.")
            return True
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            _reset_db()
            with _invites_lock:
                _pending_invite_deletes.add(name)
            log(f"Website: couldn't remove ~{name} from Neon ({type(e).__name__}: {e}); queued delete.")
            return True


def is_admin(handle):
    """Whether this handle may add or remove invites."""
    return str(handle or "").strip().lower() in ADMINS


def _invite_refresh_loop():
    """Re-fetch invites and sync user/shared/session state to Neon every INVITE_REFRESH seconds."""
    global _seed_pending
    while True:
        try:
            time.sleep(INVITE_REFRESH)
            if DATABASE_URL and not _db_restored:
                restore_all_from_db(retries=1)
            if _seed_pending and (_db_restored or not DATABASE_URL):
                add_seed()
                _seed_pending = False
            refresh_invites()
            if sessions:
                sessions.sync_all_to_db()
            for home in homes():
                sync_user_to_db(home)
            sync_shared_to_db()
        except Exception as e:
            log(f"Website: invite refresh loop: {type(e).__name__}: {e}")


TICK = 2  # seconds between the scheduler's looks: how soon a change on someone's dashboard starts a round
DESK_IDLE = 10 * 60  # a dashboard nobody has asked anything of for this long is stopped (it starts again on the next visit)
DESK_START = 25  # how long a dashboard gets to start (seconds)
SIGN_IN_KEPT = 15 * 60  # a sign-in's folder is kept this long (to show how it went), then cleared away
SIGN_IN_TIME = 8 * 60  # a sign-in counts toward SIGN_INS_MOST this long (it takes about one, plus typing a code)
SIGN_INS_MOST = int(os.environ.get("REMIDEX_SIGN_INS") or 2)  # each opens a browser
DESKS_MOST = max(1, int(os.environ.get("REMIDEX_DESKS") or 25))  # dashboards running at once
DESK_LOG_BYTES = 1024 * 1024  # rotate dashboard.log before it grows past 1 MB
SIGN_INS_PER_ADDRESS = (6, 15 * 60)  # sign-ins started from one address, at most, in this many seconds (RemiliaNET's accounts' sake)
ROUND_LIMIT = 30 * 60  # a round still going after this long is stopped (rounds end on their own long before)
LOOK_EVERY = 30  # the housekeeping's pace (seconds)
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"}
PASSED_ON = ("Content-Type", "Content-Length", "Accept", "Accept-Encoding", "Range", "Last-Event-ID", "Cache-Control")  # what a dashboard is told
HEADERS = (*dashboard.SAFE_HEADERS, ("Strict-Transport-Security", "max-age=31536000"))
DESK_COMMAND = [sys.executable, str(ROOT / "dashboard.py")]  # a person's dashboard (a test runs a stand-in)
ROUND_COMMAND = [sys.executable, str(ROOT / "poke_browser.py"), "--round"]  # a round of a person's bot


def rounds_most():
    """Rounds at once: REMIDEX_ROUNDS, else what the server's memory allows."""
    if os.environ.get("REMIDEX_ROUNDS"):
        return max(1, int(os.environ["REMIDEX_ROUNDS"]))
    try:
        memory = int(Path("/sys/fs/cgroup/memory.max").read_text())
    except (OSError, ValueError):
        return 10
    return max(1, min(50, (memory - 100 * 2 ** 20) // (25 * 2 ** 20)))


def stop(proc):
    """Stops a program this started, and everything it started."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


def stop_procs(procs, timeout=4.0):
    """Stops many subprocess groups concurrently within timeout seconds before SIGKILLing stragglers."""
    live = [p for p in procs if p is not None and p.poll() is None]
    for p in live:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + timeout
    for p in live:
        if p.poll() is not None:
            continue
        left = deadline - time.time()
        if left > 0:
            try:
                p.wait(timeout=left)
                continue
            except subprocess.TimeoutExpired:
                pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.wait(timeout=1)
        except Exception:
            pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Sessions:
    """RemiDex's own sign-ins: a random token in a cookie, kept here only as a hash, for SESSION_FOR after it was last used."""

    def __init__(self, path):
        self.path, self.lock, self._synced, self._dead = path, threading.Lock(), {}, set()
        saved = read_json(path)
        self.known = {k: v for k, v in saved.items() if isinstance(v, dict) and isinstance(v.get("handle"), str)}

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def save(self):
        write_json(self.path, self.known)

    @staticmethod
    def _db_upsert(token_hash, entry):
        if not DATABASE_URL:
            return False
        with _db_lock:
            db = db_connect()
            if not db:
                return False
            try:
                with db.cursor() as cur:
                    cur.execute("""INSERT INTO sessions (token_hash, handle, created_at, seen_at)
                                   VALUES (%s, %s, %s, %s)
                                   ON CONFLICT (token_hash) DO UPDATE SET seen_at = EXCLUDED.seen_at""",
                                (token_hash, entry["handle"], entry["at"], entry["seen"]))
                db.commit()
                return True
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                _reset_db()
                return False

    @staticmethod
    def _db_fetch(token_hash):
        if not DATABASE_URL:
            return None
        with _db_lock:
            db = db_connect()
            if not db:
                return None
            try:
                with db.cursor() as cur:
                    cur.execute("SELECT handle, created_at, seen_at FROM sessions WHERE token_hash = %s", (token_hash,))
                    row = cur.fetchone()
                db.commit()
                if row and isinstance(row[0], str):
                    return {"handle": row[0], "at": float(row[1]), "seen": float(row[2])}
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                _reset_db()
        return None

    @staticmethod
    def _db_delete(keys):
        """Deletes these sessions from Neon. True only once that commit has landed (or there is no database)."""
        if not keys:
            return True
        if not DATABASE_URL:
            return True
        with _db_lock:
            db = db_connect()
            if not db:
                return False
            try:
                with db.cursor() as cur:
                    cur.execute("DELETE FROM sessions WHERE token_hash = ANY(%s)", (list(keys),))
                db.commit()
                return True
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                _reset_db()
                return False

    def sync_all_to_db(self):
        """Persists any unsynced or touched active sessions to Neon (retrying transient DB failures)."""
        if not DATABASE_URL:
            return
        now = time.time()
        with self.lock:
            pending = [(k, dict(v)) for k, v in self.known.items()
                       if now - v.get("seen", 0) <= SESSION_FOR and self._synced.get(k) != v.get("seen")]
        for k, entry in pending:
            with self.lock:
                if k in self._dead or k not in self.known:
                    continue
            if self._db_upsert(k, entry):
                self._note_upsert(k, entry["seen"])

    def _note_upsert(self, key, seen):
        """Keeps a Neon write only while that sign-in is still live. A sign-out that won the race is deleted again."""
        with self.lock:
            if key in self.known and key not in self._dead:
                self._synced[key] = seen
                return
            self._dead.add(key)
            self._synced.pop(key, None)
        if self._db_delete([key]):
            with self.lock:
                if key not in self.known:
                    self._dead.discard(key)

    def new(self, handle):
        token = secrets.token_urlsafe(32)
        k = self.key(token)
        entry = {"handle": handle, "at": time.time(), "seen": time.time()}
        with self.lock:
            self._dead.discard(k)
            self.known[k] = entry
            self.save()
        if self._db_upsert(k, entry):
            self._note_upsert(k, entry["seen"])
        return token

    def who(self, token):
        """Whose sign-in token is (their handle), or None. A sign-out stays signed out until its database delete commits."""
        if not token or len(token) > 100:
            return None
        k = self.key(token)
        updated = None
        with self.lock:
            if k in self._dead:
                return None
            entry = self.known.get(k)
        if entry is None and DATABASE_URL:
            fetched = self._db_fetch(k)
            if fetched and time.time() - fetched["seen"] <= SESSION_FOR:
                with self.lock:
                    if k in self._dead:
                        return None
                    entry = self.known.setdefault(k, fetched)
                    self._synced[k] = fetched["seen"]
                    self.save()
        with self.lock:
            if k in self._dead:
                return None
            entry = self.known.get(k)
            if not entry or time.time() - entry["seen"] > SESSION_FOR:
                return None
            if time.time() - entry["seen"] > 3600:  # (noted at most hourly)
                entry["seen"] = time.time()
                self.save()
                updated = dict(entry)
            handle = entry["handle"]
        if updated:
            with self.lock:
                if k in self._dead or k not in self.known:
                    updated = None
            if updated and self._db_upsert(k, updated):
                self._note_upsert(k, updated["seen"])
        return handle

    def drop(self, token=None, handle=None):
        """Ends one sign-in (token), or every one someone has (handle)."""
        with self.lock:
            gone = [k for k, v in self.known.items() if (token and k == self.key(token)) or (handle and v["handle"] == handle)]
            for key in gone:
                del self.known[key]
                self._dead.add(key)
                self._synced.pop(key, None)
            if gone:
                self.save()
        if gone and self._db_delete(gone):
            with self.lock:
                self._dead.difference_update(gone)

    def tidy(self):
        with self.lock:
            old = [k for k, v in self.known.items() if time.time() - v["seen"] > SESSION_FOR]
            for key in old:
                del self.known[key]
                self._dead.add(key)
                self._synced.pop(key, None)
            if old:
                self.save()
        if old and self._db_delete(old):
            with self.lock:
                self._dead.difference_update(old)


class Desk:
    """One person's dashboard (dashboard.py in their folder), or a sign-in's."""

    def __init__(self, home):
        self.home, self.port, self.proc = home, free_port(), None
        self.used, self.busy, self.ready = time.time(), 0, threading.Event()


def _open_log(path):
    """Creates parent directories, rotates past DESK_LOG_BYTES, and opens path in append binary mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > DESK_LOG_BYTES:
            path.replace(path.with_name(f"{path.name}.old"))
    except OSError:
        pass
    return open(path, "ab")


class Desks:
    """The dashboards running now: one per folder, started when asked for, stopped when nobody has used it for a while."""

    def __init__(self):
        self.desks, self.lock = {}, threading.Lock()

    def port(self, home):
        """The port of home's dashboard, started if it isn't running. Raises RuntimeError if it won't start."""
        evicted_procs = []
        with self.lock:
            desk = self.desks.get(home)
            if desk is None or (desk.proc and desk.proc.poll() is not None):
                for h, d in list(self.desks.items()):
                    if h != home and d.proc and d.proc.poll() is not None:
                        self.desks.pop(h, None)
                live = {h: d for h, d in self.desks.items() if h != home}
                if len(live) >= DESKS_MOST:
                    idle = sorted(((d.used, h) for h, d in live.items() if d.busy <= 0))
                    need = len(live) - DESKS_MOST + 1
                    if len(idle) < need:
                        raise RuntimeError("too many dashboards open")
                    for _, h in idle[:need]:
                        evicted_procs.append(self.desks.pop(h).proc)
                desk = self.desks[home] = Desk(home)
                with _open_log(home / "logs" / "dashboard.log") as out:
                    desk.proc = subprocess.Popen(DESK_COMMAND, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=out,
                                                 stderr=subprocess.STDOUT, start_new_session=True,
                                                 env={**os.environ, "REMIDEX_HOME": str(home), "REMIDEX_PORT": str(desk.port),
                                                      "REMIDEX_NO_FEED_WATCH": "1"})
                threading.Thread(target=self.wait_for, args=(desk,), daemon=True).start()
            desk.used = time.time()
        if evicted_procs:
            stop_procs(evicted_procs)
        if not desk.ready.is_set():
            try:
                socket.create_connection(("127.0.0.1", desk.port), timeout=0.2).close()
                desk.ready.set()
            except OSError:
                pass
        if not desk.ready.wait(DESK_START) or (desk.proc and desk.proc.poll() is not None):
            with self.lock:
                if self.desks.get(home) is desk:
                    self.desks.pop(home, None)
            stop(desk.proc)
            raise RuntimeError("the dashboard didn't start")
        return desk.port

    @staticmethod
    def wait_for(desk):
        deadline = time.time() + DESK_START
        while time.time() < deadline and desk.proc.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", desk.port), timeout=1).close()
                desk.ready.set()
                return
            except OSError:
                time.sleep(0.2)

    def using(self, home, busy):
        """Notes a request to home's dashboard starting (busy 1) or ending (-1): one that's open (the live connection,
        say) keeps it running."""
        with self.lock:
            if desk := self.desks.get(home):
                desk.busy += busy
                desk.used = time.time()

    def stop(self, home):
        with self.lock:
            desk = self.desks.pop(home, None)
        if desk:
            stop(desk.proc)

    def tidy(self):
        with self.lock:
            idle = [h for h, d in self.desks.items() if (d.proc and d.proc.poll() is not None) or (d.busy <= 0 and time.time() - d.used > DESK_IDLE)]
        for home in idle:
            self.stop(home)

    def stop_all(self):
        with self.lock:
            procs = [self.desks.pop(h).proc for h in list(self.desks)]
        stop_procs(procs)


class Scheduler(threading.Thread):
    """Everyone's bots: a round for each when it wants one (see loop.round_wanted), ROUNDS at once at most, everyone in
    turn. Each round is poke_browser.py --round in the person's folder, its output in their log."""

    def __init__(self, most):
        super().__init__(daemon=True)
        self.most, self.rounds, self.held, self.lock, self.turn = most, {}, set(), threading.Lock(), 0

    def running(self, home):
        with self.lock:
            return home in self.rounds

    def hold(self, home, held=True):
        """No round starts for home while it's held (a new sign-in being brought in)."""
        with self.lock:
            (self.held.add if held else self.held.discard)(home)

    def stop(self, home):
        with self.lock:
            proc = self.rounds.pop(home, (None, 0))[0]
        stop(proc)

    def start_round(self, home):
        with _open_log(home / "logs" / dashboard.LOG_FILE.name) as out:
            return subprocess.Popen(ROUND_COMMAND, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True, env={**os.environ, "REMIDEX_HOME": str(home)})

    def look(self):
        """One look: rounds that have ended are let go (one going on too long is stopped), and new ones start."""
        timed_out = []
        now = time.time()
        with self.lock:
            for home, (proc, started) in list(self.rounds.items()):
                if proc.poll() is not None:
                    del self.rounds[home]
                elif now - started > ROUND_LIMIT:
                    look_file = home / "dashboard_open.json"
                    if look_file.exists() and loop.someone_looking(look_file) and now - started <= ROUND_LIMIT * 2:
                        continue  # user still has the app open: allow up to 2x ROUND_LIMIT
                    log(f"Scheduler: stopped a round going on too long (~{home.name}).")
                    timed_out.append(self.rounds.pop(home)[0])
        if timed_out:
            stop_procs(timed_out)
        with self.lock:
            everyone = homes()
            self.turn = (self.turn + 1) % max(1, len(everyone))
            for home in everyone[self.turn:] + everyone[:self.turn]:  # (everyone gets to go first in turn)
                if len(self.rounds) >= self.most:
                    break
                if home in self.rounds or home in self.held or not invited(home.name):  # (not invited: no rounds)
                    continue
                if relay_hub.url and not relay_hub.can_run(home.name):
                    continue  # browser companion offline or paused on Cloudflare check
                always_on = loop.load_settings(home / "overrides.json").get("always_on")
                look_file = home / "dashboard_open.json"
                if not always_on and look_file.exists() and not loop.someone_looking(look_file):
                    continue  # app closed in browser: no rounds
                try:
                    wanted = loop.round_wanted(home)
                except Exception as e:  # (one person's odd files mustn't stop everyone's bots)
                    log(f"Scheduler: couldn't look at ~{home.name}'s bot ({type(e).__name__}: {e}).")
                    continue
                if wanted:
                    try:
                        self.rounds[home] = (self.start_round(home), time.time())
                    except Exception as e:
                        log(f"Scheduler: couldn't start round for ~{home.name} ({type(e).__name__}: {e}).")
            round_count = len(self.rounds)
        write_json(SCHEDULER_FILE, {"at": time.time(), "rounds": round_count, "most": self.most})

    def run(self):
        while True:
            try:
                self.look()
            except Exception as e:
                log(f"Scheduler: {type(e).__name__}: {e}")
            time.sleep(TICK)

    def stop_all(self):
        with self.lock:
            procs = [self.rounds.pop(h)[0] for h in list(self.rounds)]
        stop_procs(procs)


class SignIn:
    """A sign-in under way: its own folder, and the address it came from."""

    def __init__(self, address, target_handle="", code=""):
        self.home, self.address, self.at = SIGNING_IN_DIR / secrets.token_hex(12), address, time.time()
        self.target_handle = target_handle
        self.code = code
        self.home.mkdir(parents=True)


_companion_lock = threading.Lock()
_companion_index = {}  # sha256(token) -> handle


def _companion_token_for(home, rotate=False):
    """Returns home's persistent companion token, generating or rotating one on disk."""
    path = home / "companion.json"
    with _companion_lock:
        saved = {} if rotate else read_json(path)
        tok = saved.get("token") if isinstance(saved, dict) else None
        if not (isinstance(tok, str) and len(tok) >= 24):
            tok = secrets.token_urlsafe(32)
            write_json(path, {"token": tok, "at": time.time()})
        key = hashlib.sha256(tok.encode("utf-8")).hexdigest()
        for k, v in list(_companion_index.items()):
            if v == home.name and k != key:
                _companion_index.pop(k, None)
        _companion_index[key] = home.name
        return tok


def _resolve_companion_token(token):
    """Resolves a companion bearer token to home Path if valid and invited, else None."""
    if not isinstance(token, str) or len(token) < 24 or len(token) > 128:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _companion_lock:
        handle = _companion_index.get(digest)
    if handle is None:
        for h_dir in homes():
            saved = read_json(h_dir / "companion.json")
            tok = saved.get("token") if isinstance(saved, dict) else None
            if isinstance(tok, str):
                d = hashlib.sha256(tok.encode("utf-8")).hexdigest()
                with _companion_lock:
                    _companion_index[d] = h_dir.name
                if hmac.compare_digest(d, digest):
                    handle = h_dir.name
    if not (handle and HANDLE.fullmatch(handle) and invited(handle)):
        return None
    home = USERS_DIR / handle
    if not home.is_dir():
        restore_user_from_db(handle)
    return home if home.is_dir() else None


class RelayHub:
    """In-memory broker routing internal HTTP calls from dashboards/bots to connected browser extensions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.streams = {}  # handle -> {stream_id: queue.Queue}
        self.status_by_handle = {}  # handle -> {"seen_at", "tab_open", "cf_blocked", "remilia_handle"}
        self.pending = {}  # call_id -> {"handle": str, "event": threading.Event, "result": dict|None}
        self.secret = secrets.token_urlsafe(24)
        self.server = None
        self.url = ""

    def start(self):
        with self.lock:
            if self.server is not None:
                return self.url
            hub = self

            class LoopbackHandler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def _authorized(self):
                    auth = self.headers.get("Authorization") or ""
                    return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], hub.secret)

                def _answer(self, code, payload):
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    if not self._authorized():
                        return self._answer(403, {"error": "forbidden"})
                    if self.path.startswith("/status"):
                        raw_q = self.path.split("?", 1)[1] if "?" in self.path else ""
                        handle = ""
                        for pair in raw_q.split("&"):
                            k, _, v = pair.partition("=")
                            if k == "handle":
                                handle = urllib.parse.unquote_plus(v).strip().lower()
                        return self._answer(200, hub.status(handle))
                    return self._answer(404, {"error": "not found"})

                def do_POST(self):
                    if not self._authorized():
                        return self._answer(403, {"error": "forbidden"})
                    if self.path != "/call":
                        return self._answer(404, {"error": "not found"})
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        req = json.loads(self.rfile.read(min(max(n, 0), 16 * 1024 * 1024)) or b"{}")
                    except ValueError:
                        return self._answer(400, {"error": "bad json"})
                    res = hub.call(req)
                    return self._answer(int(res.get("status") or 200) if res.get("error") == "companion_offline" else 200, res)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), LoopbackHandler)
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.server = srv
            self.url = f"http://127.0.0.1:{srv.server_address[1]}"
            os.environ["REMIDEX_RELAY_URL"] = self.url
            os.environ["REMIDEX_RELAY_SECRET"] = self.secret
            return self.url

    def stop(self):
        with self.lock:
            srv, self.server, self.url = self.server, None, ""
        if srv:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def register(self, handle):
        sid = secrets.token_hex(8)
        q = queue.Queue(maxsize=64)
        evict = []
        with self.lock:
            bucket = self.streams.setdefault(handle, {})
            while len(bucket) >= 4:
                old_sid = next(iter(bucket))
                evict.append(bucket.pop(old_sid))
            bucket[sid] = q
            st = self.status_by_handle.setdefault(handle, {})
            st["seen_at"] = time.time()
        for old_q in evict:
            try:
                old_q.put_nowait(None)
            except queue.Full:
                pass
        return sid, q

    def unregister(self, handle, sid):
        with self.lock:
            bucket = self.streams.get(handle)
            if bucket:
                bucket.pop(sid, None)
                if not bucket:
                    self.streams.pop(handle, None)

    def disconnect(self, handle):
        """Closes all active companion streams for handle (e.g. token rotation or invite revocation)."""
        with self.lock:
            bucket = self.streams.pop(handle, None) or {}
            queues = list(bucket.values())
        for q in queues:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def hello(self, handle, info):
        gift = _sanitize_gift(info.get("gift")) if isinstance(info, dict) else None
        with self.lock:
            st = self.status_by_handle.setdefault(handle, {})
            st["seen_at"] = time.time()
            if isinstance(info.get("tab_open"), bool):
                st["tab_open"] = info["tab_open"]
            if isinstance(info.get("cf_blocked"), bool):
                st["cf_blocked"] = info["cf_blocked"]
            if isinstance(info.get("remilia_handle"), str):
                st["remilia_handle"] = norm_handle(info["remilia_handle"]) or None
            if isinstance(info.get("ext_version"), str) and info["ext_version"].strip():
                st["ext_version"] = info["ext_version"].strip()[:32]
            if isinstance(info.get("ext_build"), str) and info["ext_build"].strip():
                st["ext_build"] = info["ext_build"].strip().lower()[:32]
            if gift is not None:
                st["gift"] = gift
        return gift

    def is_connected(self, handle):
        with self.lock:
            return bool(self.streams.get(handle))

    def can_run(self, handle):
        with self.lock:
            if not self.streams.get(handle):
                return False
            st = self.status_by_handle.get(handle) or {}
            return not st.get("cf_blocked")

    def status(self, handle):
        with self.lock:
            st = dict(self.status_by_handle.get(handle) or {})
            conn = bool(self.streams.get(handle))
        latest = extension_info()
        rep_build = st.get("ext_build")
        outdated = bool(conn and latest.get("build") and rep_build != latest["build"])
        return {
            "companion_mode": bool(self.url),
            "connected": conn,
            "tab_open": bool(st.get("tab_open")) if conn else False,
            "cf_blocked": bool(st.get("cf_blocked")),
            "remilia_handle": st.get("remilia_handle"),
            "seen_at": st.get("seen_at"),
            "ext_version": st.get("ext_version"),
            "ext_build": rep_build,
            "latest_ext_version": latest.get("version"),
            "latest_ext_build": latest.get("build"),
            "ext_outdated": outdated,
            "download_url": "/companion.zip",
        }

    def call(self, req):
        handle = str(req.get("handle") or "").strip().lower()
        timeout = min(max(float(req.get("timeout") or 30), 1.0), 125.0)
        with self.lock:
            bucket = list((self.streams.get(handle) or {}).values())
        if not bucket:
            return {"status": 503, "error": "companion_offline"}
        call_id = secrets.token_hex(12)
        ev = threading.Event()
        url = req.get("url") or ""
        method = str(req.get("method") or "GET").upper()
        with self.lock:
            self.pending[call_id] = {"handle": handle, "method": method, "url": url, "t0": time.monotonic(), "event": ev, "result": None}
        job = {
            "id": call_id,
            "method": method,
            "url": url,
            "headers": req.get("headers") or {},
            "body": req.get("body"),
            "body_b64": req.get("body_b64"),
        }
        delivered = False
        for q in reversed(bucket):  # prefer newest stream first so reconnecting doesn't starve behind stale sockets
            try:
                q.put_nowait(job)
                delivered = True
                break
            except queue.Full:
                continue
        if not delivered:
            with self.lock:
                self.pending.pop(call_id, None)
            return {"status": 503, "error": "companion_busy"}
        if not ev.wait(timeout):
            with self.lock:
                self.pending.pop(call_id, None)
            return {"status": 504, "error": "companion_timeout"}
        with self.lock:
            entry = self.pending.pop(call_id, None) or {}
        return entry.get("result") or {"status": 502, "error": "empty_reply"}

    def abort_call(self, call_id, error="companion_disconnected"):
        with self.lock:
            entry = self.pending.get(str(call_id or ""))
            if not entry or entry.get("result") is not None:
                return
            entry["result"] = {"status": 503, "error": error}
            entry["event"].set()

    def reply(self, handle, data):
        call_id = str(data.get("id") or "")
        try:
            st = int(data.get("status") or 0)
        except (ValueError, TypeError):
            st = 0
        hdrs = data.get("headers") if isinstance(data.get("headers"), dict) else {}
        txt = data.get("text") if isinstance(data.get("text"), str) else None
        b64 = data.get("body_b64") if isinstance(data.get("body_b64"), str) else None
        sample = txt[:4096] if txt is not None else b""
        if not sample and b64 and st == 403:
            try:
                sample = base64.b64decode(b64[:6000])
            except Exception:
                sample = b""
        cf = bool(data.get("cf_challenge")) or relay.has_cf_challenge(st, hdrs, sample)
        raw_meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        meta = {}
        if raw_meta.get("via") in ("tab", "sw"):
            meta["via"] = raw_meta["via"]
        if isinstance(raw_meta.get("ms"), (int, float)) and not isinstance(raw_meta.get("ms"), bool):
            meta["ms"] = max(0, int(raw_meta["ms"]))
        if raw_meta.get("auth_src") in ("cookie", "localStorage", "sessionStorage", "header", "none"):
            meta["auth_src"] = raw_meta["auth_src"]
        if isinstance(raw_meta.get("auth_expired"), bool):
            meta["auth_expired"] = raw_meta["auth_expired"]
        if isinstance(raw_meta.get("tab_err"), str) and raw_meta["tab_err"]:
            meta["tab_err"] = raw_meta["tab_err"][:120]
        log_msg = None
        with self.lock:
            entry = self.pending.get(call_id)
            if not entry or entry["handle"] != handle:
                return False
            info = self.status_by_handle.setdefault(handle, {})
            info["seen_at"] = time.time()
            call_url = entry.get("url") or ""
            call_host = (urllib.parse.urlparse(call_url).hostname or "").lower()
            call_path = urllib.parse.urlparse(call_url).path or call_url
            if "ms" not in meta and isinstance(entry.get("t0"), (int, float)):
                meta["ms"] = max(0, int((time.monotonic() - entry["t0"]) * 1000))
            if cf:
                info["cf_blocked"] = True
            elif st > 0 and call_host != "pfp.remilia.net":
                info["cf_blocked"] = False
            err_val = data.get("error")
            entry["result"] = {
                "status": st,
                "headers": hdrs,
                "text": txt,
                "body_b64": b64,
                "cf_challenge": cf,
                "error": err_val,
                "meta": meta,
            }
            if cf or err_val or st in (0, 401, 403, 429) or st >= 500:
                bits = [f"HTTP {st}"]
                if meta.get("via"):
                    bits.append(f"via={meta['via']}")
                if meta.get("auth_src"):
                    bits.append(f"auth={meta['auth_src']}{'(expired)' if meta.get('auth_expired') else ''}")
                if "ms" in meta:
                    bits.append(f"ms={meta['ms']}")
                if cf:
                    bits.append("cf=true")
                if err_val:
                    bits.append(f"err={str(err_val)[:80]}")
                if meta.get("tab_err"):
                    bits.append(f"tab_err={meta['tab_err'][:80]}")
                log_msg = f"Relay: ~{handle} {entry.get('method') or 'GET'} {call_path[:80]} -> {' '.join(bits)}"
            entry["event"].set()
        if log_msg:
            log(log_msg)
        return True


sessions, desks, scheduler, relay_hub = None, Desks(), None, RelayHub()
signins, signins_lock, started_from = {}, threading.Lock(), {}  # pending token -> SignIn; address -> [when each sign-in started]


def signed_in(home):
    """Whether home's bot has a RemiliaNET sign-in that works (as far as it knows)."""
    if home is None or read_json(home / "state.json").get("needs_login"):
        return False
    return bool(relay_hub.url) or relay.active() or (home / "cookies.json").exists()


def welcome(run, handle):
    """A sign-in that worked: its folder becomes the person's bot folder (someone new), or their new sign-in goes into
    theirs (with their switches, history and everything else as it was). Returns their folder, or None."""
    name = handle.lower()
    if not HANDLE.fullmatch(name):
        return None
    home = USERS_DIR / name
    desks.stop(run.home)  # (its dashboard and sign-in are done)
    if not home.exists() and DATABASE_URL:
        restore_user_from_db(name)
    scheduler.hold(home)
    try:
        new = not home.exists()
        if new:
            USERS_DIR.mkdir(parents=True, exist_ok=True)
            shutil.move(str(run.home), str(home))
        else:
            write_json(home / "cookies.json", read_json(run.home / "cookies.json"))
            with editing(home / "state.json"):
                state = read_json(home / "state.json")
                state.pop("needs_login", None)
                state.pop("rest_until", None)  # (straight to a round)
                write_json(home / "state.json", state)
            shutil.rmtree(run.home, ignore_errors=True)
    finally:
        scheduler.hold(home, False)
    threading.Thread(target=sync_user_to_db, args=(home,), daemon=True).start()
    log(f"Website: ~{name} signed in{' for the first time' if new else ''}.")
    return home


def tidy_sign_ins():
    """Clears away sign-ins long done with: their dashboards stopped, their folders deleted."""
    with signins_lock:
        old = [t for t, r in signins.items() if time.time() - r.at > SIGN_IN_KEPT]
        gone = [signins.pop(t) for t in old]
        for address in [a for a, times in list(started_from.items()) if all(time.time() - t > SIGN_INS_PER_ADDRESS[1] for t in times)]:
            started_from.pop(address, None)
    with _invite_checks_lock:
        for address in [a for a, times in list(_invite_checks.items()) if not times or all(time.time() - t > INVITE_CHECK_WINDOW for t in times)]:
            _invite_checks.pop(address, None)
    for run in gone:
        desks.stop(run.home)
        shutil.rmtree(run.home, ignore_errors=True)
    for folder in SIGNING_IN_DIR.iterdir() if SIGNING_IN_DIR.is_dir() else []:  # (left by a restart)
        if folder not in {r.home for r in signins.values()} and time.time() - folder.stat().st_mtime > SIGN_IN_KEPT:
            shutil.rmtree(folder, ignore_errors=True)


def housekeeping():
    while True:
        time.sleep(LOOK_EVERY)
        try:
            desks.tidy()
            tidy_sign_ins()
            sessions.tidy()
        except Exception as e:
            log(f"Website: housekeeping: {type(e).__name__}: {e}")


def sign_in_page():
    """The sign-in page (signin.html)."""
    return (ROOT / "signin.html").read_bytes()


def _feed_event_ok(event):
    """A companion feed event the shared list may keep: an id (so it can be deduped), a type, and real handles."""
    if not isinstance(event, dict):
        return False
    eid = event.get("id")
    if isinstance(eid, bool) or not isinstance(eid, (str, int)):
        return False
    if isinstance(eid, str) and (not eid.strip() or len(eid) > 200):
        return False
    kind = event.get("type")
    if not isinstance(kind, str) or not kind.strip() or len(kind) > 64:
        return False
    return all(HANDLE.fullmatch(handle) for handle in social.feed_handles(event))


def _sanitize_gift(raw):
    """Validates a companion holiday-gift status report from www.remilia.net navbar."""
    if not isinstance(raw, dict):
        return None
    present = bool(raw.get("present"))
    ready = bool(raw.get("ready")) if present else False
    label = str(raw.get("label") or ("Holiday Gift" if present else ""))[:80].strip()
    desc = str(raw.get("description") or "")[:160].strip()
    url_raw = raw.get("url")
    url = url_raw.strip()[:200] if isinstance(url_raw, str) and url_raw.strip().startswith("https://www.remilia.net/") else "https://www.remilia.net/home"
    return {"present": present, "ready": ready, "label": label, "description": desc, "url": url}


def _chat_ws_events_ok(events):
    """Filters and bounds companion Global Chat WebSocket frames."""
    if not isinstance(events, list):
        return []
    allowed = {"subscribed", "deliver", "message_edit", "message_delete", "moderation", "reaction", "chat_update", "typing"}
    cleaned = []
    for ev in events[:50]:
        if not isinstance(ev, dict) or ev.get("type") not in allowed:
            continue
        p = ev.get("payload")
        if p is not None and not isinstance(p, dict):
            continue
        if isinstance(p, dict) and p.get("chat_id") not in (None, chat_mod.GLOBAL_CHAT):
            continue
        cleaned.append(ev)
    return cleaned


_feed_deque = collections.deque(maxlen=social.FEED_SHOWN)
_existing_feed = read_json(social.REMILIA_FEED_FILE).get("events")
if isinstance(_existing_feed, list):
    _feed_deque.extend(e for e in _existing_feed if isinstance(e, dict))


EXT_FILES = ("background.js", "manifest.json", "popup.html", "popup.js", "remidex_bridge.js", "remilia.js", "shared.js")
_ext_info_cache = {"stamp": None, "info": None}
_ext_info_lock = threading.Lock()


def extension_info():
    """Returns {"version", "build", "download_url"} for the repo's extension/, cached by file mtimes/sizes.
    Matches extension/shared.js computeExtBuild() bit-for-bit."""
    ext_dir = ROOT / "extension"
    try:
        key = tuple((name, (ext_dir / name).stat().st_mtime_ns, (ext_dir / name).stat().st_size) for name in EXT_FILES)
    except OSError:
        return {"version": None, "build": None, "download_url": "/companion.zip"}
    with _ext_info_lock:
        if _ext_info_cache["stamp"] == key and _ext_info_cache["info"] is not None:
            return dict(_ext_info_cache["info"])
    h = hashlib.sha256()
    version = None
    try:
        for name in EXT_FILES:
            raw = (ext_dir / name).read_bytes()
            h.update(f"{name}\n{len(raw)}\n".encode("utf-8"))
            h.update(raw)
            h.update(b"\n")
            if name == "manifest.json":
                manifest = json.loads(raw.decode("utf-8"))
                if isinstance(manifest.get("version"), str):
                    version = manifest["version"].strip()[:32]
    except (OSError, ValueError):
        return {"version": version, "build": None, "download_url": "/companion.zip"}
    info = {"version": version, "build": h.hexdigest()[:12], "download_url": "/companion.zip"}
    with _ext_info_lock:
        _ext_info_cache.update(stamp=key, info=info)
    return dict(info)


def _companion_zip_bytes():
    """Packages extension/ into a fresh zip archive in memory for GET /companion.zip."""
    ext_dir = ROOT / "extension"
    if not ext_dir.is_dir():
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(ext_dir.rglob("*")):
            if f.is_file() and f.name != ".DS_Store":
                zf.write(f, Path("remidex-companion") / f.relative_to(ext_dir))
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # (the log is for what happens, not for every request)

    # ---- who's asking
    def cookies(self):
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, eq, value = part.strip().partition("=")
            name = name.strip()
            if eq and name:
                val = value.strip()
                if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                    val = val[1:-1]
                out[name] = val
        return out

    def address(self):
        """Where the request came from. See client_ip."""
        return client_ip(self.client_address[0], self.headers.get("X-Forwarded-For"), self.headers.get("CF-Connecting-IP"))

    def session(self):
        """(RemiDex sign-in token, the person's folder), or (None, None)."""
        token = self.cookies().get(COOKIE)
        handle = sessions.who(token)
        if not (handle and HANDLE.fullmatch(handle) and invited(handle)):  # (not invited any more: signed out)
            return None, None
        home = USERS_DIR / handle
        if not home.is_dir():
            restore_user_from_db(handle)
        return (token, home) if home.is_dir() else (None, None)

    def our_host(self):
        return (self.headers.get("Host") or "").lower() in HOSTS

    def our_origin(self):
        """A change must come from the site's own pages (browsers say where a request comes from)."""
        origin = (self.headers.get("Origin") or "").lower()
        return origin.split("//", 1)[-1] in HOSTS

    def cookie(self, name, value, seconds):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
        return f"{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={seconds}{secure}"

    # ---- answers
    def answer(self, status, body=b"", kind="text/plain; charset=utf-8", cookies=(), cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for value in cookies:
            self.send_header("Set-Cookie", value)
        for name, value in HEADERS:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def answer_json(self, value, status=200, cookies=()):
        self.answer(status, json.dumps(value).encode(), "application/json", cookies)

    def go_to(self, where, cookies=()):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for value in cookies:
            self.send_header("Set-Cookie", value)
        self.end_headers()

    def body(self, most=4000):
        try:
            return self.rfile.read(min(int(self.headers.get("Content-Length") or 0), most))
        except ValueError:
            return b""

    # ---- the way in
    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def do_POST(self):
        self.route()

    def do_DELETE(self):
        self.route()

    def _bearer_companion(self):
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            return None
        return _resolve_companion_token(auth[7:].strip())

    def route(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":  # (the host's own check: nothing in it)
            return self.answer(200, b"ok")
        if not self.our_host():
            return self.answer(403, b"Forbidden")
        origin = (self.headers.get("Origin") or "").lower()
        comp_home = self._bearer_companion() if path.startswith("/api/companion/") else None
        ext_origin = origin.startswith("chrome-extension://") or origin.startswith("moz-extension://")
        companion_bearer_post = path.startswith("/api/companion/") and comp_home is not None and (not origin or ext_origin or self.our_origin())
        if self.command in ("POST", "DELETE") and not (self.our_origin() or companion_bearer_post):
            return self.answer(403, b"Forbidden")
        if path == "/api/companion/version" and self.command == "GET":
            return self.answer_json(extension_info())
        if path in ("/companion.zip", "/extension.zip") and self.command in ("GET", "HEAD"):
            archive = _companion_zip_bytes()
            if not archive:
                return self.answer(404, b"Extension not found")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="remidex-companion.zip"')
            self.send_header("Content-Length", str(len(archive)))
            self.send_header("Cache-Control", "no-store")
            for name, value in HEADERS:
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(archive)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        token, home = self.session()
        if path in ("/logo.svg", "/icon.svg", "/favicon.ico") or path.startswith("/public/"):
            return self.asset(path)
        if path.startswith("/api/companion/"):
            return self.companion_api(path, comp_home or home, by_bearer=comp_home is not None)
        if path == "/sign-in":
            return self.go_to("/") if signed_in(home) else self.answer(200, sign_in_page(), "text/html; charset=utf-8")
        if path == "/api/invited" and self.command == "POST":
            return self.check_invite()
        if path == "/api/invites" and self.command == "GET":
            return self.list_invites(token, home)
        if path == "/api/invites" and self.command == "POST":
            return self.add_invite_api(token, home)
        if path == "/api/invites/code" and self.command == "POST":
            return self.generate_code_api(token, home)
        if path.startswith("/api/invites/") and self.command == "DELETE":
            return self.remove_invite_api(token, home, path)
        if path.startswith("/api/sign-in"):
            return self.sign_in(path, home)
        if path == "/api/sign-out":
            return self.sign_out(token, home)
        if home:
            return self.relay(home)
        if path in ("/", "/index.html"):
            return self.answer(200, sign_in_page(), "text/html; charset=utf-8")
        return self.answer(401 if path.startswith("/api/") else 404, b"Sign in first")

    def asset(self, path):
        """The website's logo, tab icon and RemiliaNET's fonts, made and fetched as the dashboards do."""
        name = path.removeprefix("/public/")
        if path == "/logo.svg":
            body, kind = dashboard.remidex_logo(), "image/svg+xml"
        elif path in ("/icon.svg", "/favicon.ico"):
            body, kind = dashboard.remidex_icon(), "image/svg+xml"
        elif name in dashboard.PUBLIC:
            body, kind = dashboard.public_asset(name), dashboard.PUBLIC[name][1]
        else:
            body, kind = None, None
        return self.answer(200, body, kind, cache="max-age=86400") if body else self.answer(404, b"Not found")

    # ---- signing in
    def sign_in(self, path, home):
        """The sign-in page's questions (see signin.html and dashboard.Handler.sign_in): passed on to the sign-in's own
        dashboard, in its own folder. GET /api/sign-in says how it's going; once it has worked, the person is let in."""
        global _invites_epoch
        pending = self.cookies().get(PENDING)
        with signins_lock:
            run = signins.get(pending) if pending else None
        if self.command == "GET" and path == "/api/sign-in":
            if run is None:
                known_handle = home.name if home is not None and invited(home.name) else None
                return self.answer_json({
                    "signed_in": signed_in(home), "running": False, "step": None, "error": None, "attempt": None,
                    "handle": known_handle, "has_password": bool(_stored_password_hash(known_handle)) if known_handle else False,
                    "needs_code": known_handle is None and not invited("*"), "hue": 204,
                })
            status, said = self.ask_desk(run.home, "GET", "/api/sign-in")
            if status != 200:
                return self.answer_json({"signed_in": False, "running": False, "step": None, "error": "RemiDex lost track of the sign-in. Try again", "attempt": None, "hue": 204})
            if said.get("signed_in") and said.get("handle"):
                with signins_lock:
                    mine = signins.pop(pending, None) is run  # (two asking at once: only one brings it in)
                if not mine:
                    return self.answer_json({"signed_in": signed_in(home), "running": True, "step": None, "error": None, "attempt": said.get("attempt"), "hue": 204})
                actual_handle = norm_handle(str(said["handle"]))
                run_code = str(getattr(run, "code", None) or "").strip().upper()
                with _invites_lock:
                    open_invites = "*" in INVITES
                    actual_invited = actual_handle in INVITES
                    actual_code = ((INVITE_DETAILS.get(actual_handle) or {}).get("code") or "").strip().upper()
                if not open_invites and actual_invited:
                    if actual_code and run_code != actual_code and not (home is not None and home.name == actual_handle):
                        desks.stop(run.home)
                        shutil.rmtree(run.home, ignore_errors=True)
                        log(f"Website: rejected ~{actual_handle} (invite code mismatch).")
                        return self.answer_json({**said, "signed_in": False, "running": False, "error": "Valid invite code required for this account"},
                                                cookies=[self.cookie(PENDING, "", 0)])
                    if actual_code:
                        with _invites_lock:
                            _invites_epoch += 1
                            if actual_handle in INVITE_DETAILS:
                                INVITE_DETAILS[actual_handle]["claimed"] = True
                        save_invites_to_disk()
                        if DATABASE_URL:
                            with _db_lock:
                                db = db_connect()
                                if db:
                                    try:
                                        with db.cursor() as cur:
                                            cur.execute("UPDATE invites SET claimed = TRUE WHERE handle = %s", (actual_handle,))
                                        db.commit()
                                    except Exception:
                                        try:
                                            db.rollback()
                                        except Exception:
                                            pass
                                        _reset_db()
                elif not open_invites and not actual_invited:
                    is_valid_via_code = False
                    code_target = None
                    if run_code and HANDLE.fullmatch(actual_handle):
                        with _invites_lock:
                            code_target = INVITE_CODES.get(run_code)
                            target_info = INVITE_DETAILS.get(code_target) or {}
                            if (code_target and code_target in INVITES and not is_admin(code_target)
                                    and not target_info.get("claimed") and not (USERS_DIR / code_target).exists()):
                                is_valid_via_code = True

                    if is_valid_via_code:
                        log(f"Website: claiming invite code for authenticated handle ~{actual_handle} (placeholder: ~{code_target}).")
                        keep_placeholder = bool(code_target and code_target != actual_handle and code_target in env_invites())
                        remove_placeholder = bool(code_target and code_target != actual_handle and not keep_placeholder)
                        with _invites_lock:
                            _invites_epoch += 1
                            _pending_invite_deletes.discard(actual_handle)
                            INVITES.add(actual_handle)
                            INVITE_DETAILS[actual_handle] = {"code": run_code, "claimed": True}
                            INVITE_CODES[run_code] = actual_handle
                            if keep_placeholder:
                                INVITE_DETAILS[code_target] = {"code": None, "claimed": False}
                            elif remove_placeholder:
                                INVITES.discard(code_target)
                                INVITE_DETAILS.pop(code_target, None)
                        save_invites_to_disk()
                        if DATABASE_URL:
                            with _db_lock:
                                db = db_connect()
                                if db:
                                    try:
                                        with db.cursor() as cur:
                                            if remove_placeholder:
                                                cur.execute("DELETE FROM invites WHERE handle = %s", (code_target,))
                                            elif keep_placeholder:
                                                cur.execute("UPDATE invites SET code = NULL, claimed = FALSE WHERE handle = %s", (code_target,))
                                            cur.execute("""INSERT INTO invites (handle, code, claimed)
                                                           VALUES (%s, %s, TRUE)
                                                           ON CONFLICT (handle) DO UPDATE SET code = EXCLUDED.code, claimed = TRUE""",
                                                        (actual_handle, run_code))
                                        db.commit()
                                    except Exception:
                                        try:
                                            db.rollback()
                                        except Exception:
                                            pass
                                        if remove_placeholder:
                                            with _invites_lock:
                                                _pending_invite_deletes.add(code_target)
                                        _reset_db()
                    else:
                        desks.stop(run.home)
                        shutil.rmtree(run.home, ignore_errors=True)
                        log(f"Website: turned away ~{said['handle']} (not invited); their sign-in was deleted.")
                        return self.answer_json({**said, "signed_in": False, "running": False, "error": "RemiDex is invite-only right now, and that account isn't on the list"},
                                                cookies=[self.cookie(PENDING, "", 0)])
                welcomed = welcome(run, actual_handle)
                if welcomed is None:
                    return self.answer_json({**said, "signed_in": False, "running": False, "error": "RemiliaNET's handle for you isn't one RemiDex can use"})
                token = sessions.new(welcomed.name)
                return self.answer_json({**said, "signed_in": True}, cookies=[self.cookie(COOKIE, token, SESSION_FOR), self.cookie(PENDING, "", 0)])
            return self.answer_json({**said, "signed_in": False})
        if self.command != "POST":
            return self.answer(405, b"Not allowed")
        body = self.body()
        if path != "/api/sign-in":  # (a code, or "start over": for the sign-in under way)
            if run is None:
                return self.answer(409, b"No sign-in under way")
            status, said = self.ask_desk(run.home, "POST", path, body)
            return self.answer_json(said, status) if status else self.answer(503, b"Try again in a minute")
        try:
            asked = json.loads(body or b"{}")
        except ValueError:
            asked = {}
        if isinstance(asked, dict) and (asked.get("mode") == "password" or "email" not in asked):
            return self._sign_in_password(asked, home)
        created_pending = None
        if run is None:
            target_handle = norm_handle(str(asked.get("handle") or "")) if isinstance(asked, dict) else ""
            provided_code = str(asked.get("code") or "").strip().upper() if isinstance(asked, dict) else ""
            authed_home = home is not None and invited(home.name) and (not target_handle or target_handle == home.name)
            if authed_home and not target_handle:
                target_handle = home.name
            if provided_code and not authed_home:
                with _invites_lock:
                    code_target = INVITE_CODES.get(provided_code, "")
                if code_target:
                    target_handle = code_target
                elif not invited("*"):
                    return self.answer_json({"error": "Valid invite code required to sign in"}, status=403)
            with _invites_lock:
                open_invites = "*" in INVITES
                target_ok = open_invites or (bool(target_handle) and target_handle in INVITES)
                info = INVITE_DETAILS.get(target_handle, {})
                stored_code = (info.get("code") or "").strip().upper()
            if not target_ok:
                return self.answer(403, b"RemiDex is invite-only right now")
            if not open_invites and not authed_home and stored_code and provided_code != stored_code:
                return self.answer_json({"error": "Valid invite code required to sign in"}, status=403)
            if authed_home and stored_code and not provided_code:
                provided_code = stored_code
            address = self.address()
            with signins_lock:
                recent = [t for t in started_from.get(address, []) if time.time() - t < SIGN_INS_PER_ADDRESS[1]]
                if len(recent) >= SIGN_INS_PER_ADDRESS[0]:
                    return self.answer(429, b"Too many sign-ins from here. Try again in a few minutes")
                if sum(time.time() - r.at < SIGN_IN_TIME for r in signins.values()) >= SIGN_INS_MOST:
                    return self.answer(503, b"RemiDex is busy signing other people in. Try again in a minute")
                started_from[address] = recent + [time.time()]
                run, pending = SignIn(address, target_handle=target_handle, code=provided_code), secrets.token_urlsafe(24)
                signins[pending] = run
                created_pending = pending
        status, said = self.ask_desk(run.home, "POST", path, body)
        if not status:
            if created_pending:
                with signins_lock:
                    signins.pop(created_pending, None)
            return self.answer(503, b"Try again in a minute")
        return self.answer_json(said, status, cookies=[self.cookie(PENDING, pending, SIGN_IN_KEPT)])

    def _finish_password_login(self, handle, new_pw=None):
        """Creates or wakes home after verifying RemiDex password/invite and issues a session cookie."""
        name = norm_handle(str(handle or ""))
        if not HANDLE.fullmatch(name):
            return self.answer_json({"signed_in": False, "error": "Invalid RemiliaNET handle"}, status=400)
        home = USERS_DIR / name
        if not home.exists() and DATABASE_URL:
            restore_user_from_db(name)
        scheduler.hold(home)
        try:
            new = not home.exists()
            home.mkdir(parents=True, exist_ok=True)
            if new and not (home / "overrides.json").exists():
                write_json(home / "overrides.json", {
                    "beetleboy": dict.fromkeys(BEETLE_SETTINGS, False),
                    "social": dict.fromkeys(SOCIAL_SETTINGS, False),
                    "crafting": {"junk_cubes": False, "tin_hammer": False},
                })
            with editing(home / "state.json"):
                st = read_json(home / "state.json")
                st["handle"] = name
                st.pop("needs_login", None)
                st.pop("rest_until", None)
                write_json(home / "state.json", st)
            if new_pw:
                _save_password_hash(name, _hash_password(new_pw))
            _companion_token_for(home)
        finally:
            scheduler.hold(home, False)
        threading.Thread(target=sync_user_to_db, args=(home,), daemon=True).start()
        token = sessions.new(name)
        log(f"Website: ~{name} signed in via RemiDex password{' (setup)' if new_pw else ''}.")
        return self.answer_json(
            {"signed_in": True, "handle": name},
            cookies=[self.cookie(COOKIE, token, SESSION_FOR), self.cookie(PENDING, "", 0)],
        )

    def _claim_invite_for(self, target_handle, provided_code):
        """Claims a placeholder/handle invite code on initial password setup using strict anti-hijack rules."""
        global _invites_epoch
        save_disk = False
        db_claim = None
        with _invites_lock:
            open_invites = "*" in INVITES
            if open_invites:
                chosen = target_handle or "guest"
                if not HANDLE.fullmatch(chosen):
                    return None, "Valid RemiliaNET handle required"
                if is_admin(chosen) or (USERS_DIR / chosen).exists() or chosen in _setup_claims:
                    return None, "Valid invite code required for this account"
                if (INVITE_DETAILS.get(chosen) or {}).get("password_hash"):
                    return None, "Password already set; sign in with your RemiDex password"
                _setup_claims.add(chosen)
                return chosen, None
            code_target = INVITE_CODES.get(provided_code) if provided_code else None
            if not code_target:
                return None, "Valid invite code required to create your RemiDex password"
            info = INVITE_DETAILS.get(code_target) or {}
            chosen = target_handle or code_target
            if not HANDLE.fullmatch(chosen):
                return None, "Valid RemiliaNET handle required"
            if code_target == chosen:
                if info.get("password_hash"):
                    return None, "Password already set; sign in with your RemiDex password"
                if chosen in _setup_claims:
                    return None, "Valid invite code required for this account"
                _invites_epoch += 1
                INVITE_DETAILS[chosen]["claimed"] = True
                _setup_claims.add(chosen)
                save_disk = True
            else:
                if (is_admin(code_target) or info.get("claimed") or (USERS_DIR / code_target).exists()
                        or is_admin(chosen) or chosen in INVITES or (USERS_DIR / chosen).exists()
                        or chosen in _setup_claims or (INVITE_DETAILS.get(chosen) or {}).get("password_hash")):
                    return None, "Valid invite code required for this account"
                keep_placeholder = code_target in env_invites()
                _invites_epoch += 1
                _pending_invite_deletes.discard(chosen)
                INVITES.add(chosen)
                INVITE_DETAILS[chosen] = {"code": provided_code, "claimed": True}
                INVITE_CODES[provided_code] = chosen
                if keep_placeholder:
                    INVITE_DETAILS[code_target] = {"code": None, "claimed": False}
                else:
                    INVITES.discard(code_target)
                    INVITE_DETAILS.pop(code_target, None)
                _setup_claims.add(chosen)
                save_disk = True
                db_claim = (chosen, code_target, provided_code, keep_placeholder)
        if save_disk:
            save_invites_to_disk()
        if db_claim and DATABASE_URL:
            c_chosen, c_target, c_code, c_keep = db_claim
            with _db_lock:
                db = db_connect()
                if db:
                    try:
                        with db.cursor() as cur:
                            if not c_keep:
                                cur.execute("DELETE FROM invites WHERE handle = %s", (c_target,))
                            else:
                                cur.execute("UPDATE invites SET code = NULL, claimed = FALSE WHERE handle = %s", (c_target,))
                            cur.execute("""INSERT INTO invites (handle, code, claimed)
                                           VALUES (%s, %s, TRUE)
                                           ON CONFLICT (handle) DO UPDATE SET code = EXCLUDED.code, claimed = TRUE""",
                                        (c_chosen, c_code))
                        db.commit()
                    except Exception:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                        if not c_keep:
                            with _invites_lock:
                                _pending_invite_deletes.add(c_target)
                        _reset_db()
        return chosen, None

    def _sign_in_password(self, asked, home):
        """POST /api/sign-in with RemiDex password (+ invite code for first-time setup)."""
        address = self.address()
        with signins_lock:
            recent = [t for t in started_from.get(address, []) if time.time() - t < SIGN_INS_PER_ADDRESS[1]]
            if len(recent) >= 12:
                return self.answer_json({"signed_in": False, "error": "Too many sign-in attempts. Try again in a few minutes"}, status=429)
            started_from[address] = recent + [time.time()]

        password = asked.get("password")
        target_handle = norm_handle(str(asked.get("handle") or ""))
        provided_code = str(asked.get("code") or "").strip().upper()
        if not isinstance(password, str) or not (1 <= len(password) <= 256):
            return self.answer_json({"signed_in": False, "error": "Enter your RemiDex password"}, status=400)

        # Authenticated session setting/confirming password OR first-time invite code claim:
        authed_home = home is not None and invited(home.name) and (not target_handle or target_handle == home.name)
        if authed_home:
            target_handle = home.name
        elif not target_handle and provided_code:
            with _invites_lock:
                target_handle = INVITE_CODES.get(provided_code, "")
        stored = _stored_password_hash(target_handle) if target_handle else None

        if stored:
            if not invited(target_handle):
                return self.answer_json({"signed_in": False, "error": "RemiDex is invite-only right now"}, status=403)
            if provided_code and not authed_home:
                with _invites_lock:
                    code_owner = INVITE_CODES.get(provided_code)
                if code_owner != target_handle:
                    return self.answer_json({"signed_in": False, "error": "Valid invite code required for this account"}, status=403)
            if not _verify_password(password, stored):
                return self.answer_json({"signed_in": False, "error": "Incorrect handle or RemiDex password"}, status=403)
            return self._finish_password_login(target_handle)

        # Setting a password for the first time
        if len(password) < 8:
            return self.answer_json({"signed_in": False, "error": "Choose a RemiDex password at least 8 characters long"}, status=400)
        if authed_home:
            return self._finish_password_login(target_handle, new_pw=password)
        if provided_code or "*" in INVITES:
            chosen, err = self._claim_invite_for(target_handle, provided_code)
            if err:
                return self.answer_json({"signed_in": False, "error": err}, status=403)
            try:
                if _stored_password_hash(chosen):
                    return self.answer_json({"signed_in": False, "error": "Password already set; sign in with your RemiDex password"}, status=403)
                return self._finish_password_login(chosen, new_pw=password)
            finally:
                with _invites_lock:
                    _setup_claims.discard(chosen)

        if target_handle and invited(target_handle):
            return self.answer_json({"signed_in": False, "error": "First time? Enter your invite code to set a RemiDex password"}, status=403)
        return self.answer_json({"signed_in": False, "error": "Valid invite code required to sign in"}, status=403)

    def companion_api(self, path, home, by_bearer=False):
        """Companion browser extension endpoints: /api/companion/token, status, password, stream, reply, hello, feed."""
        if home is None:
            return self.answer(401, b"Sign in first")
        if path == "/api/companion/token":
            if self.command == "GET":
                tok = _companion_token_for(home)
                return self.answer_json({"handle": home.name, "token": tok, "status": relay_hub.status(home.name)})
            if self.command == "POST" and not by_bearer:
                tok = _companion_token_for(home, rotate=True)
                relay_hub.disconnect(home.name)
                threading.Thread(target=sync_user_to_db, args=(home,), daemon=True).start()
                return self.answer_json({"handle": home.name, "token": tok, "status": relay_hub.status(home.name)})
            return self.answer(405, b"Not allowed")
        if path == "/api/companion/status" and self.command == "GET":
            return self.answer_json(relay_hub.status(home.name))
        if path == "/api/companion/password" and self.command == "POST" and not by_bearer:
            try:
                asked = json.loads(self.body() or b"{}")
            except ValueError:
                asked = {}
            pw = (asked or {}).get("password") if isinstance(asked, dict) else None
            if not isinstance(pw, str) or not (8 <= len(pw) <= 256):
                return self.answer_json({"error": "Password must be at least 8 characters"}, status=400)
            _save_password_hash(home.name, _hash_password(pw))
            threading.Thread(target=sync_user_to_db, args=(home,), daemon=True).start()
            return self.answer_json({"ok": True})
        if path in ("/api/companion/stream", "/api/companion/reply", "/api/companion/hello", "/api/companion/feed", "/api/companion/chat", "/api/companion/chat/send", "/api/companion/streaming") and not by_bearer:
            return self.answer(401, b"Companion Bearer token required")
        if path == "/api/companion/stream" and self.command == "GET":
            sid = None
            active_call_id = None
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                for name, value in HEADERS:
                    self.send_header(name, value)
                self.end_headers()
                sid, q = relay_hub.register(home.name)
                hello = json.dumps({"handle": home.name, "sid": sid}).encode("utf-8")
                self.wfile.write(b"event: hello\ndata: " + hello + b"\n\n")
                self.wfile.flush()
                while True:
                    try:
                        job = q.get(timeout=15)
                        if job is None:
                            break
                        active_call_id = job.get("id")
                        payload = json.dumps(job).encode("utf-8")
                        self.wfile.write(b"event: call\ndata: " + payload + b"\n\n")
                        self.wfile.flush()
                        active_call_id = None
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                if active_call_id:
                    relay_hub.abort_call(active_call_id, "companion_disconnected")
            finally:
                if sid is not None:
                    relay_hub.unregister(home.name, sid)
            return
        if path == "/api/companion/chat" and self.command == "GET":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                since = int((qs.get("since") or ["0"])[0])
            except (ValueError, TypeError):
                since = 0
            try:
                limit = max(1, min(chat_mod.CHAT_KEEP, int((qs.get("limit") or ["50"])[0])))
            except (ValueError, TypeError):
                limit = 50
            saved_chat = read_json(home / "dashboard" / "chat.json")
            look_doc = read_json(home / "dashboard" / "look.json")
            snap = chat_mod.format_chat_view(saved_chat, my_id=look_doc.get("userId"), limit=limit)
            if since > 0:
                snap["messages"] = [m for m in snap["messages"] if isinstance(m.get("id"), int) and m["id"] > since]
            rc_doc = read_json(social.REMICAST_FILE)
            rc_at = rc_doc.get("at")
            remicast = None
            if isinstance(rc_at, (int, float)) and not isinstance(rc_at, bool) and time.time() - rc_at <= 86400:
                remicast = {"active": bool(rc_doc.get("active")), "channel": str(rc_doc.get("channel") or "").strip(), "at": rc_at}
            return self.answer_json({"ok": True, "handle": home.name, **snap, "remicast": remicast})
        if self.command != "POST":
            return self.answer(405, b"Not allowed")
        raw = self.body(most=16 * 1024 * 1024 if path == "/api/companion/reply" else 256_000)
        try:
            asked = json.loads(raw or b"{}")
        except ValueError:
            return self.answer_json({"error": "bad json"}, status=400)
        if not isinstance(asked, dict):
            return self.answer_json({"error": "bad payload"}, status=400)
        if path == "/api/companion/reply":
            ok = relay_hub.reply(home.name, asked)
            return self.answer_json({"ok": ok})
        if path == "/api/companion/hello":
            gift = relay_hub.hello(home.name, asked)
            if gift is not None:
                gifts_path = home / "dashboard" / "gifts.json"
                prev = read_json(gifts_path)
                if prev.get("gift") != gift or prev.get("source") != "companion" or time.time() - (prev.get("at") or 0) > 3600:
                    write_json(gifts_path, {"gift": gift, "source": "companion", "at": time.time()})
            return self.answer_json({"ok": True, "status": relay_hub.status(home.name)})
        if path == "/api/companion/feed":
            raw_events = asked.get("events") if isinstance(asked.get("events"), list) else []
            events = [e for e in raw_events if _feed_event_ok(e)][:100]
            dropped = [e for e in raw_events if not _feed_event_ok(e)]
            if dropped and time.time() - getattr(_feed_event_ok, "_last_log", 0) > 60:
                _feed_event_ok._last_log = time.time()
                sample = dropped[0] if isinstance(dropped[0], dict) else {}
                log(f"Companion feed: dropped {len(dropped)}/{len(raw_events)} event(s) (sample type={sample.get('type')!r} keys={sorted(sample.keys())[:10]}).")
            if events:
                social.share_feed(events, time.time(), _feed_deque, fanout=False)
            return self.answer_json({"ok": True, "count": len(events)})
        if path == "/api/companion/chat":
            events = _chat_ws_events_ok(asked.get("events"))
            applied = chat_mod.apply_chat_ws(events, path=home / "dashboard" / "chat.json") if events else False
            return self.answer_json({"ok": True, "applied": applied, "count": len(events)})
        if path == "/api/companion/chat/send":
            text = asked.get("text")
            reply_to = asked.get("reply_to")
            if not (isinstance(text, str) and 1 <= len(text.strip()) <= 4000 and (reply_to is None or (type(reply_to) is int and reply_to > 0))):
                return self.answer_json({"ok": False, "error": "Invalid message text or reply_to"}, status=400)
            clean_text = text.strip()
            payload = {"text": clean_text}
            if reply_to is not None:
                payload["in_reply_to_id"] = reply_to
            if relay_hub.can_run(home.name):
                res = relay_hub.call({
                    "handle": home.name,
                    "method": "POST",
                    "url": f"{SITE}/api/chats/{chat_mod.GLOBAL_CHAT}/messages",
                    "headers": {"Content-Type": "application/json", "Accept": "application/json"},
                    "body": payload,
                    "timeout": 15,
                })
                st = int(res.get("status") or 0)
                if st in (200, 201):
                    return self.answer_json({"ok": True, "mode": "companion"})
                err_msg = res.get("error") or ""
                if not err_msg and isinstance(res.get("text"), str):
                    try:
                        parsed = json.loads(res["text"])
                        if isinstance(parsed, dict):
                            err_msg = str(parsed.get("error") or parsed.get("message") or "")
                    except ValueError:
                        pass
                if res.get("cf_challenge"):
                    return self.answer_json({"ok": False, "error": "Cloudflare check needed on www.remilia.net in Chrome."}, status=503)
                out_status = 429 if st == 429 else (400 if 400 <= st < 500 else 502)
                return self.answer_json({"ok": False, "error": err_msg or f"RemiliaNET refused send (HTTP {st})"}, status=out_status)
            if relay_hub.is_connected(home.name):
                return self.answer_json({"ok": False, "error": "Cloudflare check needed on www.remilia.net in Chrome."}, status=503)
            if (home / "cookies.json").exists():
                item = {"id": secrets.token_hex(8), "text": clean_text, "reply_to": reply_to, "asked_at": time.time(), "files": []}
                if not chat_mod.enqueue_message(item, path=home / "chat_out.json"):
                    return self.answer_json({"ok": False, "error": "Chat send queue full; try again shortly."}, status=429)
                return self.answer_json({"ok": True, "mode": "queued", "id": item["id"]}, status=202)
            return self.answer_json({"ok": False, "error": "RemiDex Chrome Companion is offline. Open www.remilia.net in Chrome."}, status=503)
        if path == "/api/companion/streaming":
            st = social.save_streaming(asked.get("streaming") if isinstance(asked.get("streaming"), dict) else asked)
            if st is None:
                return self.answer_json({"error": "bad streaming payload"}, status=400)
            return self.answer_json({"ok": True, "remicast": st})
        return self.answer(404, b"Not found")

    def check_invite(self):
        """POST /api/invited {"code"} or {"handle"}: validates code and returns associated handle."""
        address = self.address()
        now = time.time()
        with _invite_checks_lock:
            recent = [t for t in _invite_checks.get(address, []) if now - t < INVITE_CHECK_WINDOW]
            if len(recent) >= 30:
                return self.answer_json({"invited": False, "error": "Too many invite checks. Try again in a few minutes"}, status=429)
            _invite_checks[address] = recent + [now]
        try:
            asked = json.loads(self.body() or b"{}")
        except ValueError:
            asked = {}
        if not isinstance(asked, dict):
            return self.answer_json({"invited": False, "error": "Invalid request"})

        code = str(asked.get("code") or "").strip().upper()
        h = norm_handle(str(asked.get("handle") or ""))

        if "*" in INVITES:
            chosen = h or "guest"
            return self.answer_json({"invited": True, "handle": chosen, "has_password": bool(_stored_password_hash(chosen))})

        # Code provided (primary flow from sign-in page):
        if code:
            with _invites_lock:
                target = INVITE_CODES.get(code)
            if target and invited(target):
                return self.answer_json({"invited": True, "handle": target, "has_password": bool(_stored_password_hash(target))})
            return self.answer_json({"invited": False, "error": "Invalid invite code. Check with your admin."})

        # Handle provided (fallback or returning password login):
        if h:
            if not invited(h):
                return self.answer_json({"invited": False, "error": f"RemiDex is invite-only right now, and ~{h} isn't on the list."})
            return self.answer_json({"invited": True, "handle": h, "has_password": bool(_stored_password_hash(h))})

        return self.answer_json({"invited": False, "error": "Enter your invite code"})

    def _require_admin(self, token, home):
        """403 if the requester isn't an admin; None if they are."""
        if not is_admin(sessions.who(token) if token else None):
            return self.answer_json({"error": "invite management is admin-only"}, status=403)
        return None

    def list_invites(self, token, home):
        """GET /api/invites: the current invite list (admin only)."""
        blocked = self._require_admin(token, home)
        if blocked:
            return blocked
        with _invites_lock:
            invites_list = []
            for h in sorted(INVITES):
                if h == "*":
                    continue
                info = INVITE_DETAILS.get(h, {})
                invites_list.append({
                    "handle": h,
                    "code": info.get("code"),
                    "admin": is_admin(h),
                })
            return self.answer_json({"invites": invites_list, "admins": sorted(ADMINS)})

    def add_invite_api(self, token, home):
        """POST /api/invites {"handle": "calm"}: invite someone (admin only)."""
        blocked = self._require_admin(token, home)
        if blocked:
            return blocked
        try:
            asked = json.loads(self.body() or b"{}")
        except ValueError:
            asked = {}
        handle = norm_handle(str((asked or {}).get("handle", "")))
        if not handle or not HANDLE.fullmatch(handle):
            return self.answer_json({"error": "valid handle required"}, status=400)
        ok = add_invite(handle)
        return self.answer_json({"ok": ok, "handle": handle})

    def generate_code_api(self, token, home):
        """POST /api/invites/code {"handle": "calm"}: generate a new code for someone (admin only)."""
        blocked = self._require_admin(token, home)
        if blocked:
            return blocked
        try:
            asked = json.loads(self.body() or b"{}")
        except ValueError:
            asked = {}
        handle = norm_handle(str((asked or {}).get("handle", "")))
        if not handle or not HANDLE.fullmatch(handle):
            return self.answer_json({"error": "valid handle required"}, status=400)
        code = generate_invite_code(handle)
        return self.answer_json({"ok": True, "handle": handle, "code": code})

    def remove_invite_api(self, token, home, path):
        """DELETE /api/invites/{handle}: uninvite someone (admin only)."""
        blocked = self._require_admin(token, home)
        if blocked:
            return blocked
        handle = norm_handle(path.split("/api/invites/", 1)[-1].split("?", 1)[0])
        if not handle or not HANDLE.fullmatch(handle):
            return self.answer_json({"error": "valid handle required"}, status=400)
        if is_admin(handle):
            return self.answer_json({"error": "cannot remove an admin from invites"}, status=400)
        ok = remove_invite(handle)
        return self.answer_json({"ok": ok, "handle": handle})

    def ask_desk(self, home, method, path, body=None):
        """One question for home's dashboard, answered there: (status, its answer as JSON, or {}); (0, {}) if it can't be asked."""
        connection = None
        try:
            port = desks.port(home)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            headers = {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body=body, headers=headers)
            answer = connection.getresponse()
            raw = answer.read()
            status = answer.status
        except (OSError, RuntimeError, http.client.HTTPException):
            return 0, {}
        finally:
            if connection:
                try:
                    connection.close()
                except Exception:
                    pass
        try:
            said = json.loads(raw) if raw else {}
        except ValueError:
            said = {}
        return status, said if isinstance(said, dict) else {}

    # ---- signing out
    def sign_out(self, token, home):
        """POST /api/sign-out (the dashboard's Sign out button): ends RemiDex's sign-in in this browser. The person's bot
        carries on, with what they've switched on."""
        if home is None:
            return self.answer(401, b"Sign in first")
        if self.command != "POST":
            return self.answer(405, b"Not allowed")
        sessions.drop(token=token)
        return self.answer_json({"ok": True}, cookies=[self.cookie(COOKIE, "", 0)])

    # ---- your dashboard
    def relay(self, home):
        """Passes the request on to home's dashboard as it is (a picture, a change, the live connection...), and its answer
        back as it comes. The dashboard sees it come from itself; the person's RemiDex cookie stays here."""
        try:
            raw_len = self.headers.get("Content-Length")
            content_len = int(raw_len) if raw_len is not None else 0
        except (ValueError, TypeError):
            return self.answer(400, b"Bad Content-Length")
        if content_len < 0:
            return self.answer(400, b"Bad Content-Length")
        if content_len > 105 * 1024 * 1024:
            return self.answer(413, b"Payload too large")
        try:
            body = self.rfile.read(content_len) if content_len > 0 else b""
        except OSError:
            return self.answer(400, b"Incomplete request body")
        try:
            port = desks.port(home)
        except RuntimeError:
            return self.answer(503, b"Your dashboard is starting. Try again in a moment.")
        desks.using(home, 1)
        connection = None
        answered = False
        try:
            for attempt in range(4):
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                    connection.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
                    connection.putheader("Host", f"127.0.0.1:{port}")
                    if self.headers.get("Origin"):
                        connection.putheader("Origin", f"http://127.0.0.1:{port}")  # (checked above: it's the site's own page)
                    for name in PASSED_ON:
                        if self.headers.get(name) is not None:
                            if name == "Content-Length":
                                connection.putheader(name, str(len(body)))
                            else:
                                connection.putheader(name, self.headers[name])
                    connection.endheaders()
                    if body:
                        connection.send(body)
                    answer = connection.getresponse()
                    break
                except (ConnectionRefusedError, ConnectionResetError, http.client.CannotSendRequest, http.client.ResponseNotReady):
                    if connection:
                        try:
                            connection.close()
                        except Exception:
                            pass
                        connection = None
                    if attempt < 3:
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    return self.answer(503, b"Dashboard busy. Try again in a moment.")

            answered = True
            self.send_response(answer.status, answer.reason)
            for name, value in answer.getheaders():
                if name.lower() not in HOP and name.lower() not in ("server", "date"):
                    self.send_header(name, value)
            if "Strict-Transport-Security" not in answer.headers:
                self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.end_headers()
            while chunk := answer.read1(1 << 16):  # (as it comes: the live connection never ends while the page is open)
                self.wfile.write(chunk)
                self.wfile.flush()
            if (self.command == "POST" and answer.status < 400
                    and self.path.split("?", 1)[0] in ("/api/switch", "/api/goal", "/api/make", "/api/hammers", "/api/pause", "/api/queue", "/api/lock", "/api/sacrifice", "/api/step", "/api/restore")):
                threading.Thread(target=sync_user_to_db, args=(home,), daemon=True).start()
        except (BrokenPipeError, ConnectionResetError):
            pass  # (client disconnected)
        except Exception as e:
            if not answered:
                try:
                    self.answer(502, f"Dashboard error: {type(e).__name__}".encode())
                except Exception:
                    pass
        finally:
            if connection:
                try:
                    connection.close()
                except Exception:
                    pass
            desks.using(home, -1)


SEED_DIR = ROOT / "seed"  # recipe results from before the website (the old app's): added to everyone's once (see add_seed)
SEEDED_FILE = SHARED_DIR / "seeded.json"  # fingerprints of the seed files already added


def _seed_files():
    return [SEED_DIR / "craft_stats.json", SEED_DIR / "removed_recipes.json"]


def _seed_mark():
    files = _seed_files()
    if not any(f.exists() for f in files):
        return None
    return hashlib.sha256(b"".join(f.read_bytes() if f.exists() else b"-" for f in files)).hexdigest()


def add_seed():
    """Adds the recipe results in seed/ (craft_stats.json, removed_recipes.json) to everyone's shared ones, once: the
    counts are added to what everyone's crafts have shown since (see recipes.add_results). A fingerprint of the files
    keeps a restart from adding them again."""
    mark = _seed_mark()
    if not mark:
        return
    files = _seed_files()
    done = read_json(SEEDED_FILE).get("added") or []
    if mark in done:
        return
    had = len(read_json(recipes.CRAFT_STATS_FILE))
    added = recipes.add_results(read_json(files[0]), read_json(files[1]))
    write_json(SEEDED_FILE, {"added": [*done, mark]})
    log(f"Website: added the recipe results from before the website ({added} recipes) to the {had} everyone's crafts had shown.")


def warm_art_cache():
    """Background thread to pre-fetch catalog item icons into SHARED_DIR / 'fan-art' so dashboard visits never wait."""
    try:
        shared_art = SHARED_DIR / "fan-art"
        shared_art.mkdir(parents=True, exist_ok=True)
        catalog_file = ROOT / "catalog.json"
        if not catalog_file.exists():
            return
        catalog = json.loads(catalog_file.read_text()).get("items", {})
        for item in catalog.values():
            path = item.get("art")
            if not path:
                continue
            name = path.rsplit("/", 1)[-1]
            local = shared_art / name
            if not local.exists():
                url = f"https://raw.githubusercontent.com/sneedragon/beetleboy-advance/HEAD/{path}"
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "remilianet-poke (personal script)"})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        data = r.read()
                    local.write_bytes(data)
                except Exception:
                    pass
                time.sleep(0.02)
    except Exception as e:
        log(f"Website: art cache warming: {type(e).__name__}: {e}")


def drop_root():
    """Started as root (the server's disk belongs to root): the disk is handed to the remidex user, and everything runs
    as that user from here on."""
    if os.geteuid() != 0:
        return
    import pwd
    try:
        user = pwd.getpwnam("remidex")
    except KeyError as e:
        raise RuntimeError("remidex user missing; refusing to run as root") from e
    DATA.mkdir(parents=True, exist_ok=True)
    for path in [DATA, *DATA.rglob("*")]:
        try:
            if path.lstat().st_uid != user.pw_uid:
                os.chown(path, user.pw_uid, user.pw_gid, follow_symlinks=False)
        except FileNotFoundError:
            pass
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    os.environ["HOME"] = user.pw_dir


def main():
    global sessions, scheduler, _seed_pending
    drop_root()
    for folder in (DATA, USERS_DIR, SHARED_DIR, SIGNING_IN_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    relay_hub.start()
    ensure_invites_table()  # make sure Neon tables exist (invites, sessions, user_state, shared_state)
    restore_all_from_db(retries=3)  # restore ephemeral disk state from Neon before seeding so Neon stats aren't overwritten
    if not DATABASE_URL or _db_restored:
        add_seed()
    else:
        _seed_pending = True
    sessions = Sessions(SESSIONS_FILE)
    sessions.sync_all_to_db()
    scheduler = Scheduler(rounds_most())
    scheduler.start()
    refresh_invites()  # load invites from Neon + disk + env var
    if os.environ.get("REMIDEX_DIRECT_FEED") == "1" or not relay_hub.url:
        threading.Thread(target=social.watch_feed, daemon=True).start()
        threading.Thread(target=social.watch_streaming, daemon=True).start()
    threading.Thread(target=housekeeping, daemon=True).start()
    threading.Thread(target=_invite_refresh_loop, daemon=True).start()  # keep Neon invites fresh
    threading.Thread(target=warm_art_cache, daemon=True).start()  # pre-fetch catalog item icons
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    leaving = threading.Event()

    def leave(*_):
        if leaving.is_set():
            return
        leaving.set()
        scheduler.stop_all()
        desks.stop_all()
        relay_hub.stop()
        if sessions:
            sessions.sync_all_to_db()
        for home in homes():
            sync_user_to_db(home)
        sync_shared_to_db()
        with _db_lock:
            _reset_db()
        os._exit(0)
    signal.signal(signal.SIGTERM, leave)
    log(f"Website: RemiDex on port {PORT} for {', '.join(sorted(HOSTS))}; {scheduler.most} rounds at once; {len(homes())} people; "
        + ("open to anyone." if "*" in INVITES else f"invite-only: {', '.join(sorted(INVITES)) or 'nobody'}."))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        leave()


if __name__ == "__main__":
    main()
