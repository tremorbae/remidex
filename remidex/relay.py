"""HTTP client helpers for routing RemiliaNET requests through a connected browser companion."""

import base64
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

from remidex.core import SITE

_CF_MARKERS = ("challenges.cloudflare.com", "<title>Just a moment...</title>", "Enable JavaScript and cookies to continue")
_LAST_META = threading.local()


def last_meta():
    """Diagnostic metadata (via, ms, auth_src, auth_expired, tab_err) from this thread's last relay.request() call."""
    m = getattr(_LAST_META, "value", None)
    return dict(m) if isinstance(m, dict) else {}


def url():
    """Loopback URL of the active Browser Relay hub, or '' if direct HTTP mode is used."""
    return (os.environ.get("REMIDEX_RELAY_URL") or "").strip().rstrip("/")


def secret():
    """Shared internal secret for talking to the local Browser Relay hub."""
    return os.environ.get("REMIDEX_RELAY_SECRET") or ""


def active():
    """Whether RemiliaNET calls should route through the Browser Relay."""
    return bool(url())


def is_remilia_url(target):
    """Whether target (or relative site path) points to RemiliaNET."""
    if not isinstance(target, str) or not target:
        return False
    if target.startswith("/"):
        return not target.startswith("//")
    parsed = urllib.parse.urlparse(target)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    site_host = (urllib.parse.urlparse(SITE).hostname or "").lower()
    return host == site_host or host == "remilia.net" or host.endswith(".remilia.net")


def has_cf_challenge(status, headers=None, text_or_bytes=b""):
    """Whether an HTTP response is a Cloudflare anti-bot interstitial."""
    if status != 403:
        return False
    if headers:
        lower = {str(k).lower(): str(v).lower() for k, v in (headers.items() if hasattr(headers, "items") else headers)}
        if lower.get("cf-mitigated") == "challenge":
            return True
    sample = text_or_bytes.decode("utf-8", "replace") if isinstance(text_or_bytes, (bytes, bytearray)) else str(text_or_bytes or "")
    return any(marker in sample for marker in _CF_MARKERS)


def status(handle):
    """Returns companion connection status dict for handle, or None if relay is inactive/unreachable."""
    base = url()
    if not base or not handle:
        return None
    q = urllib.parse.urlencode({"handle": str(handle).lower()})
    req = urllib.request.Request(
        f"{base}/status?{q}",
        headers={"Authorization": f"Bearer {secret()}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def request(handle, method, target, body=None, binary_body=None, headers=None, timeout=35):
    """Forwards one HTTP request for handle through the Browser Relay hub.

    Returns (status_code, resp_headers_dict, raw_bytes, cf_challenge, error_code).
    """
    _LAST_META.value = {}
    base = url()
    if not base:
        return 0, {}, b"", False, "relay_inactive"
    if binary_body is None and isinstance(body, (bytes, bytearray)):
        binary_body = bytes(body)
        body = None
    full = SITE + target if str(target).startswith("/") else str(target)
    payload = {
        "handle": str(handle or "").strip().lower(),
        "method": str(method or "GET").upper(),
        "url": full,
        "headers": dict(headers or {}),
        "body": body,
        "body_b64": base64.b64encode(binary_body).decode("ascii") if binary_body is not None else None,
        "timeout": timeout,
    }
    req = urllib.request.Request(
        f"{base}/call",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret()}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout + 5) as resp:
            raw = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            raw = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            raw = {"status": e.code, "error": f"http_{e.code}"}
    except Exception as e:
        return 0, {}, b"", False, f"relay_error:{e}"

    if not isinstance(raw, dict):
        return 0, {}, b"", False, "bad_relay_payload"
    raw_status = raw.get("status")
    if isinstance(raw_status, bool):
        return 0, {}, b"", False, "bad_relay_payload"
    try:
        st = int(raw_status or 0)
    except (TypeError, ValueError):
        return 0, {}, b"", False, "bad_relay_payload"
    resp_headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
    b64 = raw.get("body_b64")
    if isinstance(b64, str) and b64 != "":
        try:
            data_bytes = base64.b64decode(b64, validate=True)
        except Exception:
            return st, resp_headers, b"", False, "bad_relay_payload"
    elif isinstance(raw.get("text"), str):
        data_bytes = raw["text"].encode("utf-8")
    elif isinstance(b64, str):
        data_bytes = b""
    else:
        data_bytes = b""
    cf = bool(raw.get("cf_challenge")) or has_cf_challenge(st, resp_headers, data_bytes[:4096])
    err = raw.get("error")
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    _LAST_META.value = {k: meta[k] for k in ("via", "ms", "auth_src", "auth_expired", "tab_err") if k in meta}
    return st, resp_headers, data_bytes, cf, (str(err) if err is not None else None)
