"""The bot's HTTP client session with RemiliaNET: makes API calls with saved sign-in cookies,
and signs in via direct HTTP."""

import base64
import hashlib
import html
import http.client
import json
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from remidex import relay
from remidex.core import (
    APP_DIR,
    COOKIES_FILE,
    NeedsLogin,
    OVERRIDES_FILE,
    SITE,
    STATE_FILE,
    USER_AGENT,
    as_dict,
    log,
    norm_handle,
    note_health,
    parse_user,
    read_json,
    resolve_relay_handle,
    write_json,
)
from remidex.settings import BEETLE_SETTINGS, SOCIAL_SETTINGS

SIGN_IN_WAIT = 45  # how long a run gives the page to restore its sign-in
CODE_WAIT = 5 * 60  # how long a sign-in waits for your two-factor code
CODE_TRIES = 5  # codes that don't work before it gives up

CANT_DO = {
    "webauthn-authenticate.ftl": "RemiliaNET asked for a passkey or security key, which RemiDex can't use. An authenticator app code works",
    "login-page-expired.ftl": "RemiliaNET's sign-in page expired. Sign in again",
}


class FormParser(HTMLParser):
    """Extracts form action, method, and inputs from HTML."""

    def __init__(self):
        super().__init__()
        self.action = None
        self.method = "POST"
        self.inputs = {}
        self.form_id = None
        self.feedback = ""
        self.page_id = ""
        self._in_form = False
        self._in_feedback = False

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        if tag == "form":
            self._in_form = True
            self.action = attrs_dict.get("action")
            self.method = attrs_dict.get("method", "POST").upper()
            self.form_id = attrs_dict.get("id")
        elif tag in ("input", "button") and self._in_form:
            name = attrs_dict.get("name")
            if name:
                self.inputs[name] = attrs_dict.get("value", "")
        elif "alert" in attrs_dict.get("class", "") or "kc-feedback-text" in attrs_dict.get("class", ""):
            self._in_feedback = True

    def handle_endtag(self, tag):
        if tag == "form":
            self._in_form = False
        elif tag in ("div", "span", "p"):
            self._in_feedback = False

    def handle_data(self, data):
        if self._in_feedback:
            self.feedback += data.strip() + " "
        if "kcContext" in data and "pageId" in data:
            match = re.search(r'["\']pageId["\']\s*:\s*["\']([^"\']+)["\']', data)
            if match:
                self.page_id = match.group(1)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevents following redirects so we can intercept 302 Location containing authorization codes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SAFE_SITE_HOST = urllib.parse.urlparse(SITE).netloc.lower()


def _is_oidc_url(url, require_oidc_path=False):
    parsed = urllib.parse.urlparse(url)
    if parsed.username or parsed.password or parsed.port is not None:
        return False
    host = (parsed.hostname or "").lower()
    expected_scheme = urllib.parse.urlparse(SITE).scheme.lower()
    if parsed.scheme.lower() not in (expected_scheme, "https"):
        return False
    if not (host == _SAFE_SITE_HOST.split(":")[0] or host == "remilia.net" or host.endswith(".remilia.net")):
        return False
    if require_oidc_path and not (parsed.path or "").startswith("/oidc/"):
        return False
    return True


def _safe_filename(name):
    clean = re.sub(r'["\r\n\\]', "_", str(name or "upload.bin")).strip()
    return clean or "upload.bin"


def _media_content_type(path):
    suffix = Path(path).suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        return "image/jpeg"
    if suffix == ".png":
        return "image/png"
    if suffix == ".gif":
        return "image/gif"
    if suffix == ".webp":
        return "image/webp"
    if suffix == ".mov":
        return "video/quicktime"
    if suffix in (".mp4", ".webm"):
        return f"video/{suffix[1:]}"
    return "application/octet-stream"


def _parse_api_payload(raw_bytes):
    if not raw_bytes:
        return None
    text = raw_bytes.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except Exception:
        clean = text.strip()
        return {"_raw_text": clean[:1000]} if clean else None


_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


def _redact_snippet(value, limit=140):
    """Short single-line summary of an API body with Bearer tokens and JWTs scrubbed."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    text = _BEARER_RE.sub("Bearer [redacted]", text)
    text = _JWT_RE.sub("[jwt]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return (text[:limit] + "...") if len(text) > limit else text


def format_diag(diag):
    """Formats a Site.last_diag dict into a compact, secret-free diagnostic string."""
    if not isinstance(diag, dict) or not diag.get("path"):
        return ""
    bits = [f"{diag.get('method') or 'GET'} {diag['path']} -> HTTP {diag.get('status', 0)}"]
    if diag.get("via"):
        bits.append(f"via={diag['via']}")
    if diag.get("auth_src"):
        bits.append(f"auth={diag['auth_src']}{'(expired)' if diag.get('auth_expired') else ''}")
    if isinstance(diag.get("ms"), (int, float)):
        bits.append(f"ms={int(diag['ms'])}")
    if diag.get("err"):
        bits.append(f"err={diag['err']}")
    if diag.get("tab_err"):
        bits.append(f"tab_err={diag['tab_err']}")
    if diag.get("body"):
        bits.append(f"body={diag['body']}")
    return " ".join(bits)


class Site:
    """An HTTP client session with remilia.net, with persistent cookies and sign-in."""

    def __init__(self, *args, cookies_file=None, direct=False, **kwargs):
        self.cookies_file = cookies_file or COOKIES_FILE
        self.direct = bool(direct)
        self.cookies = {}
        self.look = None
        self.last_diag = None
        self._step = None
        self._otp_context = None
        self._sent_codes = []
        self._trust_answers = []
        self.load_cookies()

    def load_cookies(self):
        self.cookies.clear()
        saved = read_json(self.cookies_file).get("cookies") or []
        for c in saved:
            if isinstance(c, dict) and "name" in c and "value" in c:
                self.cookies[c["name"]] = c["value"]

    def save_cookies(self):
        cookie_list = [{"name": k, "value": v} for k, v in self.cookies.items()]
        write_json(self.cookies_file, {"cookies": cookie_list})

    def _cookie_header(self):
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def _update_cookies(self, headers):
        if not headers:
            return
        cookie_headers = (headers.get_all("Set-Cookie") or []) if hasattr(headers, "get_all") else (headers.getlist("Set-Cookie") or []) if hasattr(headers, "getlist") else []
        for h in cookie_headers:
            part = h.split(";")[0]
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip()
                if v and v.lower() != "deleted":
                    self.cookies[k] = v
                elif k in self.cookies:
                    del self.cookies[k]

    def _use_relay(self, target):
        return not self.direct and relay.active() and relay.is_remilia_url(target)

    def _relay_handle(self):
        return resolve_relay_handle(
            os.environ.get("REMIDEX_HANDLE"),
            read_json(STATE_FILE).get("handle"),
            self.cookies_file.parent.name,
            Path(APP_DIR).name,
        )

    def api_full(self, method, path, body=None, _retry_auth=True, timeout=30):
        """Sends an HTTP request with saved sign-in cookies (or routes via Browser Relay when active).
        Returns (status_code, lower_headers_dict, parsed_json_or_raw_text_dict). Status 0 means connection failure."""
        url = SITE + path if str(path).startswith("/") else str(path)
        parsed = urllib.parse.urlparse(url)
        is_oidc = (parsed.path or "").startswith("/oidc/")
        if self._use_relay(url):
            req_headers = {"Accept": "application/json"}
            if body is not None:
                req_headers["Content-Type"] = "application/json"
            t0 = time.monotonic()
            status, resp_hdrs, raw_bytes, cf, err = relay.request(
                self._relay_handle(), method, url, body=body, headers=req_headers, timeout=max(35, int(timeout))
            )
            rmeta = relay.last_meta()
            lower_hdrs = {str(k).lower(): str(v) for k, v in (resp_hdrs or {}).items()}
            parsed_body = _parse_api_payload(raw_bytes)
            self.last_diag = {
                "method": method,
                "path": (parsed.path or url)[:100],
                "status": 403 if cf else status,
                "via": rmeta.get("via"),
                "ms": rmeta.get("ms") if isinstance(rmeta.get("ms"), (int, float)) else int((time.monotonic() - t0) * 1000),
                "auth_src": rmeta.get("auth_src"),
                "auth_expired": bool(rmeta.get("auth_expired")),
                "tab_err": _redact_snippet(rmeta.get("tab_err"), 80) if rmeta.get("tab_err") else "",
                "err": _redact_snippet(err, 80) if err else ("cf_challenge" if cf else ""),
                "body": _redact_snippet(parsed_body),
            }
            if cf:
                note_health(0)
                return 403, lower_hdrs, {"error": "Cloudflare check required in Chrome on www.remilia.net", "cf_challenge": True}
            if err in ("companion_offline", "companion_busy", "companion_timeout", "relay_inactive", "bad_relay_payload") or str(err or "").startswith("relay_error:"):
                note_health(0)
                return 0, lower_hdrs, {"error": err}
            note_health(status)
            return status, lower_hdrs, parsed_body
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Referer": SITE + "/",
            "Origin": SITE,
        }
        same_origin = (parsed.scheme.lower(), parsed.netloc.lower()) == (
            urllib.parse.urlparse(SITE).scheme.lower(), _SAFE_SITE_HOST
        )
        if same_origin:
            cookie_hdr = self._cookie_header()
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
            if "authToken" in self.cookies:
                headers["Authorization"] = f"Bearer {self.cookies['authToken']}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        for _ in range(5):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if same_origin:
                        self._update_cookies(resp.headers)
                    raw = resp.read()
                    status = resp.status
                    lower_hdrs = {str(k).lower(): str(v) for k, v in (resp.headers.items() if resp.headers else ())}
                    if status == 401 and _retry_auth and not is_oidc and self.cookies.get("refreshToken"):
                        if self.refresh_token():
                            return self.api_full(method, path, body, _retry_auth=False, timeout=timeout)
                    parsed_body = _parse_api_payload(raw)
                    self.last_diag = {"method": method, "path": (parsed.path or url)[:100], "status": status, "via": "direct", "body": _redact_snippet(parsed_body)}
                    note_health(status)
                    return status, lower_hdrs, parsed_body
            except urllib.error.HTTPError as e:
                if same_origin:
                    self._update_cookies(e.headers)
                raw = e.read()
                lower_hdrs = {str(k).lower(): str(v) for k, v in (e.headers.items() if e.headers else ())}
                if e.code == 401 and _retry_auth and not is_oidc and self.cookies.get("refreshToken"):
                    if self.refresh_token():
                        return self.api_full(method, path, body, _retry_auth=False, timeout=timeout)
                parsed_body = _parse_api_payload(raw)
                self.last_diag = {"method": method, "path": (parsed.path or url)[:100], "status": e.code, "via": "direct", "body": _redact_snippet(parsed_body)}
                note_health(e.code)
                return e.code, lower_hdrs, parsed_body
            except (urllib.error.URLError, http.client.HTTPException, socket.timeout, OSError) as exc:
                self.last_diag = {"method": method, "path": (parsed.path or url)[:100], "status": 0, "via": "direct", "err": _redact_snippet(f"{type(exc).__name__}: {exc}", 100)}
                note_health(0)
                if method not in ("GET", "HEAD"):
                    return 0, {}, None  # a craft, poke or claim may have gone through: never duplicate mutating calls
                time.sleep(1)
        return 0, {}, None

    def api(self, method, path, body=None, _retry_auth=True):
        """Sends an HTTP request with saved sign-in cookies (or routes via Browser Relay when active).
        Status 0 means it couldn't be sent or connection failed."""
        status, _, parsed = self.api_full(method, path, body, _retry_auth=_retry_auth)
        if isinstance(parsed, dict) and set(parsed) == {"_raw_text"}:
            return status, None
        return status, parsed

    def signed_api_full(self, method, path, body=None, timeout=30):
        """Sends an API request returning (status, headers, body); reloads session once on 401."""
        status, hdrs, answer = self.api_full(method, path, body, timeout=timeout)
        if status == 401:
            self.restore_sign_in(reason=format_diag(self.last_diag) or f"{method} {path} -> HTTP 401")
            status, hdrs, answer = self.api_full(method, path, body, timeout=timeout)
        return status, hdrs, answer

    def signed_api(self, method, path, body=None):
        """Sends an API request; if 401 is returned, reloads cookies/session and tries once more."""
        status, answer = self.api(method, path, body)
        if status == 401:
            self.restore_sign_in(reason=format_diag(self.last_diag) or f"{method} {path} -> HTTP 401")
            status, answer = self.api(method, path, body)
        return status, answer

    def wait(self, seconds):
        time.sleep(seconds)

    def signed_in_handle(self, wait=SIGN_IN_WAIT):
        """Polls whoami to verify sign-in. Returns (handle or None, status)."""
        deadline = time.time() + wait
        while True:
            status, body = self.api("GET", "/api/profile/whoami")
            user = body.get("user") if isinstance(body, dict) and isinstance(body.get("user"), dict) else body
            info = parse_user(user) if status == 200 else None
            if info:
                handle, name, pic = info
                self.look = {"userHandle": handle, "userId": user.get("userId") or user.get("id") or body.get("userId") or body.get("id"),
                             "displayName": name, "theme": user.get("theme") or body.get("theme"),
                             "color": user.get("color") if user.get("color") is not None else body.get("color"), "pfpUrl": pic}
                return handle, status
            cf_hit = status == 403 and isinstance(body, dict) and bool(body.get("cf_challenge"))
            relay_fail = (not self.direct and relay.active() and status in (0, 403))
            if time.time() >= deadline or status == 401 or cf_hit or relay_fail:
                return None, status
            time.sleep(2)

    def _diag_suffix(self, st=None, reason=None):
        parts = []
        if reason:
            parts.append(f"step={reason}")
        who = format_diag(self.last_diag)
        if who:
            parts.append(f"check={who}")
        if isinstance(st, dict):
            seen_age = int(max(0, time.time() - st["seen_at"])) if isinstance(st.get("seen_at"), (int, float)) else None
            hub = f"conn={bool(st.get('connected'))} tab={'open' if st.get('tab_open') else 'closed'} cf={bool(st.get('cf_blocked'))}"
            if st.get("remilia_handle"):
                hub += f" handle=~{st['remilia_handle']}"
            if seen_age is not None:
                hub += f" seen={seen_age}s"
            parts.append(f"hub({hub})")
        return f" [{'; '.join(parts)}]" if parts else ""

    def require_sign_in(self, reason=None):
        reason = reason or getattr(self, "_check_reason", None)
        handle, status = self.signed_in_handle(wait=3)
        if not handle and status == 401 and (self.direct or not relay.active()) and self.cookies.get("refreshToken") and self.refresh_token():
            handle, status = self.signed_in_handle(wait=3)
        if handle:
            if self.direct or not relay.active():
                self.save_cookies()
            return handle
        if not self.direct and relay.active():
            st = relay.status(self._relay_handle())
            suffix = self._diag_suffix(st=st, reason=reason)
            if (st and st.get("cf_blocked")) or status == 403:
                raise RuntimeError(f"RemiliaNET needs a Cloudflare check in your Chrome browser — open www.remilia.net and refresh{suffix}")
            if not st or not st.get("connected") or status == 0:
                raise RuntimeError(f"Browser companion offline — open Chrome with the RemiDex extension{suffix}")
            if status == 401:
                raise RuntimeError(f"Sign in to www.remilia.net in Chrome so RemiDex Companion can act{suffix}")
            raise RuntimeError(f"couldn't check the sign-in via Companion (HTTP {status}){suffix}")
        suffix = self._diag_suffix(reason=reason)
        if status == 401 or not self.cookies:
            raise NeedsLogin("the website isn't signed in any more")
        raise RuntimeError(f"couldn't check the sign-in (HTTP {status}){suffix}")

    def restore_sign_in(self, reason=None):
        reason = reason or getattr(self, "_check_reason", None)
        self.load_cookies()
        if (self.direct or not relay.active()) and self.cookies.get("refreshToken"):
            self.refresh_token()
        self.require_sign_in(reason=reason or "restore_sign_in")

    def refresh_token(self):
        """Refreshes the authToken using the saved refreshToken."""
        refresh_token = self.cookies.get("refreshToken")
        if not refresh_token:
            return False
        token_url = f"{SITE}/oidc/realms/remilia/protocol/openid-connect/token"
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "client_id": "profile",
            "refresh_token": refresh_token,
        }).encode("utf-8")
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Origin": SITE,
        }
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        req = urllib.request.Request(token_url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                self._update_cookies(resp.headers)
                tokens = json.loads(resp.read().decode("utf-8", "replace"))
                if tokens.get("access_token"):
                    self.cookies["authToken"] = tokens["access_token"]
                    if tokens.get("refresh_token"):
                        self.cookies["refreshToken"] = tokens["refresh_token"]
                    self.save_cookies()
                    return True
        except Exception:
            pass
        return False

    def _exchange_token(self, auth_code, verifier):
        """Exchanges an authorization code for an authToken via Keycloak OIDC."""
        token_url = f"{SITE}/oidc/realms/remilia/protocol/openid-connect/token"
        data = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "client_id": "profile",
            "code": auth_code,
            "redirect_uri": f"{SITE}/",
            "code_verifier": verifier,
        }).encode("utf-8")
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Origin": SITE,
        }
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        req = urllib.request.Request(token_url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                self._update_cookies(resp.headers)
                raw = resp.read()
                try:
                    tokens = json.loads(raw.decode("utf-8", "replace")) if raw else {}
                except Exception:
                    tokens = {}
        except urllib.error.HTTPError as e:
            self._update_cookies(e.headers)
            raw = e.read()
            try:
                tokens = json.loads(raw.decode("utf-8", "replace")) if raw else {}
            except Exception:
                tokens = {}
            return tokens.get("error_description") or tokens.get("error") or f"Token exchange failed (HTTP {e.code})"
        except Exception as e:
            return f"Token exchange error: {e}"

        access_token = tokens.get("access_token")
        if not access_token:
            return "No access token returned by RemiliaNET"

        self.cookies["authToken"] = access_token
        if tokens.get("refresh_token"):
            self.cookies["refreshToken"] = tokens["refresh_token"]
        self.save_cookies()
        return None

    def download_checked(self, path):
        """Downloads a file from the site (attaching credentials only for SITE's own origin).
        Returns (bytes, 200) on success or (None, status_code_or_0) on failure."""
        url = SITE + path if str(path).startswith("/") else str(path)
        if self._use_relay(url):
            st, _, raw_bytes, cf, err = relay.request(self._relay_handle(), "GET", url, timeout=30)
            if st == 200 and not cf and not err:
                return raw_bytes[:10 * 1024 * 1024], 200
            return None, 403 if cf else (0 if err else st)
        headers = {"User-Agent": USER_AGENT}
        parsed = urllib.parse.urlparse(url)
        same_origin = (parsed.scheme.lower(), parsed.netloc.lower()) == (
            urllib.parse.urlparse(SITE).scheme.lower(), _SAFE_SITE_HOST
        )
        if same_origin:
            cookie_hdr = self._cookie_header()
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
            if "authToken" in self.cookies:
                headers["Authorization"] = f"Bearer {self.cookies['authToken']}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return (resp.read(10 * 1024 * 1024), 200) if resp.status == 200 else (None, resp.status)
        except urllib.error.HTTPError as e:
            return None, e.code
        except (OSError, http.client.HTTPException, ValueError):
            return None, 0

    def download(self, path):
        """Downloads a file from the site (attaching credentials only for SITE's own origin)."""
        return self.download_checked(path)[0]

    def _post_multipart(self, url, fields, file_field, path, timeout=60):
        """Posts multipart/form-data to url (on SITE) via Browser Relay or direct HTTP.
        Returns (status, lower_headers, parsed_body, cf_challenge, error_code)."""
        path = Path(path)
        if not path.is_file():
            return 0, {}, None, False, "file not found"
        boundary = f"----WebKitFormBoundary{secrets.token_hex(16)}"
        content_type = _media_content_type(path)
        fname = _safe_filename(path.name)
        parts = []
        for k, v in (fields or {}).items():
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode("utf-8"))
        parts.append((
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{fname}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8"))
        use_relay = self._use_relay(url)
        try:
            file_size = path.stat().st_size
        except OSError:
            return 0, {}, None, False, "file not found"
        if use_relay and file_size > 11_000_000:
            return 413, {}, {"error": "the file is too large for companion upload"}, False, None
        file_data = path.read_bytes()
        body = b"".join(parts) + file_data + f"\r\n--{boundary}--\r\n".encode("utf-8")
        ct_header = f"multipart/form-data; boundary={boundary}"
        if use_relay:
            st, resp_hdrs, raw_bytes, cf, err = relay.request(
                self._relay_handle(),
                "POST",
                url,
                binary_body=body,
                headers={"Accept": "application/json", "Content-Type": ct_header},
                timeout=timeout,
            )
            lower_hdrs = {str(k).lower(): str(v) for k, v in (resp_hdrs or {}).items()}
            note_health(0 if cf or err else st)
            return st, lower_hdrs, _parse_api_payload(raw_bytes), cf, err
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": ct_header,
            "Origin": SITE,
            "Referer": SITE + "/",
        }
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        if "authToken" in self.cookies:
            headers["Authorization"] = f"Bearer {self.cookies['authToken']}"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                self._update_cookies(resp.headers)
                raw = resp.read()
                lower_hdrs = {str(k).lower(): str(v) for k, v in (resp.headers.items() if resp.headers else ())}
                note_health(resp.status)
                return resp.status, lower_hdrs, _parse_api_payload(raw), False, None
        except urllib.error.HTTPError as e:
            self._update_cookies(e.headers)
            raw = e.read()
            lower_hdrs = {str(k).lower(): str(v) for k, v in (e.headers.items() if e.headers else ())}
            cf = relay.has_cf_challenge(e.code, lower_hdrs, raw[:4096])
            note_health(0 if cf else e.code)
            return e.code, lower_hdrs, _parse_api_payload(raw), cf, None
        except (OSError, http.client.HTTPException, ValueError) as e:
            note_health(0)
            return 0, {}, None, False, f"upload failed: {e}"

    def upload_remiliadb(self, path, upload_id):
        """Uploads a media file to RemiliaDB Gallery (POST /media/upload/remiliadb) with upload_id UUID.
        Returns (status, lower_headers, parsed_body_dict, cf_challenge, error_code)."""
        return self._post_multipart(f"{SITE}/media/upload/remiliadb", {"upload_id": str(upload_id)}, "file", path, timeout=120)

    def upload(self, path):
        """Uploads a picture or video to RemiliaNET for chat. Returns (media_id, None) or (None, error)."""
        st, _, data, cf, err = self._post_multipart(f"{SITE}/media/upload/", None, "file", path, timeout=60)
        if cf:
            return None, "Cloudflare check required in Chrome"
        if err:
            return None, f"upload failed ({err})"
        if st not in (200, 201):
            return None, "the file is too large for companion upload" if st == 413 else f"the upload was refused (HTTP {st})"
        data = data if isinstance(data, dict) else {}
        token = data.get("media_id") or data.get("mediaId") or data.get("id") or data.get("token")
        if not token:
            return None, "the upload was refused"

        status, res = self.api("POST", "/media/upload/confirm", {"tokens": [token]})
        media_list = (res.get("media") if isinstance(res, dict) else None) or []
        if status in (200, 201) and isinstance(media_list, list) and media_list and isinstance(media_list[0], dict) and media_list[0].get("media_id"):
            note_health(200)
            return media_list[0]["media_id"], None
        return None, f"the upload wasn't confirmed (HTTP {status})"

    def chat_send(self, chat_id, kind, payload, expect):
        """Sends a chat message or reaction."""
        status, body = self.api("POST", f"/api/chats/{chat_id}/messages", payload)
        if status in (200, 201):
            return {"ok": True}
        msg = (body.get("error") or body.get("message")) if isinstance(body, dict) else None
        if status == 0:
            return {"ok": None, "error": msg or "No response from RemiliaNET (it may still have sent)"}
        return {"ok": False, "error": msg or f"Chat send refused (HTTP {status})"}

    def close(self):
        """Closes the session."""
        pass

    def sign_in_step(self):
        """Returns the current sign-in step state, or None if complete."""
        return self._step

    def send_code(self, code):
        """Sends a two-factor code."""
        self._sent_codes.append(code)
        if not self._otp_context or not self._otp_context.get("action"):
            return None
        otp_action = self._otp_context["action"]
        verifier = self._otp_context.get("verifier")
        referer = self._otp_context.get("referer", SITE)
        post_data = urllib.parse.urlencode({"otp": code}).encode("utf-8")
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": referer,
            "Origin": SITE,
        }
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        req = urllib.request.Request(otp_action, data=post_data, headers=headers, method="POST")
        opener = urllib.request.build_opener(NoRedirectHandler)
        try:
            with opener.open(req, timeout=30) as resp:
                self._update_cookies(resp.headers)
                status_code = resp.status
                location = resp.headers.get("Location")
                page_html = resp.read().decode("utf-8", "replace")
                page_url = resp.geturl()
        except urllib.error.HTTPError as e:
            self._update_cookies(e.headers)
            status_code = e.code
            location = e.headers.get("Location")
            page_html = e.read().decode("utf-8", "replace")
            page_url = e.geturl()
        except Exception as e:
            return f"RemiDex couldn't send code to RemiliaNET ({e})"

        # Follow redirects to reach the authorization callback or next page
        redirect_hops = 0
        while (location or status_code in (301, 302, 303, 307, 308)) and redirect_hops < 5:
            dest_url = urllib.parse.urljoin(page_url, location) if location else page_url
            if not _is_oidc_url(dest_url):
                return "RemiliaNET redirected outside its sign-in origin"
            parsed = urllib.parse.urlparse(dest_url)
            auth_code = urllib.parse.parse_qs(parsed.query).get("code", [None])[0]
            if auth_code and verifier:
                err = self._exchange_token(auth_code, verifier)
                if err:
                    return err
                self._step = None
                self._otp_context = None
                return None
            redirect_hops += 1
            try:
                get_headers = {
                    "User-Agent": USER_AGENT,
                    "Referer": page_url,
                }
                cookie_hdr = self._cookie_header()
                if cookie_hdr:
                    get_headers["Cookie"] = cookie_hdr
                get_req = urllib.request.Request(dest_url, headers=get_headers, method="GET")
                with opener.open(get_req, timeout=30) as resp:
                    self._update_cookies(resp.headers)
                    status_code = resp.status
                    location = resp.headers.get("Location")
                    page_html = resp.read().decode("utf-8", "replace")
                    page_url = resp.geturl()
            except urllib.error.HTTPError as e:
                self._update_cookies(e.headers)
                status_code = e.code
                location = e.headers.get("Location")
                page_html = e.read().decode("utf-8", "replace")
                page_url = e.geturl()
            except Exception as e:
                return f"RemiDex couldn't send code to RemiliaNET ({e})"

        if location or status_code in (301, 302, 303, 307, 308):
            parsed = urllib.parse.urlparse(location or page_url)
            auth_code = urllib.parse.parse_qs(parsed.query).get("code", [None])[0]
            if auth_code and verifier:
                err = self._exchange_token(auth_code, verifier)
                if err:
                    return err
                self._step = None
                self._otp_context = None
                return None

        # Check if Keycloak moved to trusted device
        page_match = re.search(r'["\']pageId["\']\s*:\s*["\']([^"\']+)["\']', page_html)
        page_id = page_match.group(1) if page_match else ""
        if page_id.startswith("trusted-device") or "trusted-device" in page_html:
            self._step = {"page": "trusted-device.ftl", "error": None}
            self._trust_context = {
                "page_url": page_url,
                "page_html": page_html,
                "verifier": verifier,
            }
            return None

        summary_match = re.search(r'["\']summary["\']\s*:\s*["\']([^"\']+)["\']', page_html)
        err_msg = summary_match.group(1) if summary_match else "Invalid authenticator code"
        next_action_match = re.search(r'["\']loginAction["\']\s*:\s*["\']([^"\']+)["\']', page_html)
        if next_action_match and self._otp_context is not None:
            self._otp_context["action"] = html.unescape(next_action_match.group(1).replace(r"\/", "/"))
        if self._step:
            self._step["error"] = err_msg
        return None

    def answer_trust(self, yes=False):
        """Answers RemiliaNET's 'Trust this device?' and completes OIDC login."""
        self._trust_answers.append(("trust", yes))
        if not getattr(self, "_trust_context", None):
            self._step = None
            return None
        ctx = self._trust_context
        page_url = ctx.get("page_url", SITE)
        page_html = ctx.get("page_html", "")
        verifier = ctx.get("verifier")

        parser = FormParser()
        parser.feed(page_html)
        action_match = re.search(r'["\']loginAction["\']\s*:\s*["\']([^"\']+)["\']', page_html)
        action = html.unescape(action_match.group(1).replace(r"\/", "/")) if action_match else parser.action

        if not action:
            self._step = None
            return None

        action_url = urllib.parse.urljoin(page_url, action)
        post_data_dict = dict(parser.inputs)
        if yes:
            post_data_dict["trust"] = "true"
        else:
            post_data_dict["dontTrust"] = "true"
            post_data_dict["trust"] = "false"

        post_data = urllib.parse.urlencode(post_data_dict).encode("utf-8")
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": page_url,
            "Origin": SITE,
        }
        cookie_hdr = self._cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr

        req = urllib.request.Request(action_url, data=post_data, headers=headers, method="POST")
        opener = urllib.request.build_opener(NoRedirectHandler)
        try:
            with opener.open(req, timeout=30) as resp:
                self._update_cookies(resp.headers)
                status_code = resp.status
                location = resp.headers.get("Location")
                resp_html = resp.read().decode("utf-8", "replace")
                resp_url = resp.geturl()
        except urllib.error.HTTPError as e:
            self._update_cookies(e.headers)
            status_code = e.code
            location = e.headers.get("Location")
            resp_html = e.read().decode("utf-8", "replace")
            resp_url = e.geturl()
        except Exception as e:
            return f"RemiDex couldn't complete sign-in ({e})"

        redirect_hops = 0
        while (location or status_code in (301, 302, 303, 307, 308)) and redirect_hops < 5:
            dest_url = urllib.parse.urljoin(resp_url, location) if location else resp_url
            if not _is_oidc_url(dest_url):
                return "RemiliaNET redirected outside its sign-in origin"
            parsed = urllib.parse.urlparse(dest_url)
            auth_code = urllib.parse.parse_qs(parsed.query).get("code", [None])[0]
            if auth_code and verifier:
                err = self._exchange_token(auth_code, verifier)
                if err:
                    return err
                self._step = None
                self._otp_context = None
                self._trust_context = None
                return None
            redirect_hops += 1
            try:
                get_headers = {"User-Agent": USER_AGENT, "Referer": resp_url}
                cookie_hdr = self._cookie_header()
                if cookie_hdr:
                    get_headers["Cookie"] = cookie_hdr
                get_req = urllib.request.Request(dest_url, headers=get_headers, method="GET")
                with opener.open(get_req, timeout=30) as resp:
                    self._update_cookies(resp.headers)
                    status_code = resp.status
                    location = resp.headers.get("Location")
                    resp_html = resp.read().decode("utf-8", "replace")
                    resp_url = resp.geturl()
            except urllib.error.HTTPError as e:
                self._update_cookies(e.headers)
                status_code = e.code
                location = e.headers.get("Location")
                resp_html = e.read().decode("utf-8", "replace")
                resp_url = e.geturl()
            except Exception as e:
                return f"RemiDex couldn't complete sign-in ({e})"

        if location or status_code in (301, 302, 303, 307, 308):
            parsed = urllib.parse.urlparse(location or resp_url)
            auth_code = urllib.parse.parse_qs(parsed.query).get("code", [None])[0]
            if auth_code and verifier:
                err = self._exchange_token(auth_code, verifier)
                if err:
                    return err
                self._step = None
                self._otp_context = None
                self._trust_context = None
                return None

        self._step = None
        return None

    def finish_steps(self, ask_code):
        """Executes whatever RemiliaNET asks after the password (2FA, device trust)."""
        codes = 0
        for _ in range(CODE_TRIES + 3):
            step = self.sign_in_step()
            if step is None:
                return None
            page, error = step["page"], step["error"]
            if page.startswith("login-otp"):
                if codes >= CODE_TRIES:
                    return error or "Too many codes that didn't work. Sign in again"
                codes += 1
                code = ask_code(error or None) if ask_code else None
                if not code:
                    return "No code came in time. Sign in again"
                why = self.send_code(code)
            elif page.startswith("trusted-device"):
                why = self.answer_trust(False)
            else:
                return error or CANT_DO.get(page) or f"RemiliaNET asked for a step RemiDex can't do yet ({page.removesuffix('.ftl') or 'unknown'})"
            if why:
                return why
        return "RemiliaNET's sign-in didn't finish. Try again in a minute"

    def http_login(self, email, password, ask_code=None):
        """Performs standard HTTP OIDC/Keycloak authentication with PKCE."""
        try:
            verifier = secrets.token_urlsafe(64)
            digest = hashlib.sha256(verifier.encode("utf-8")).digest()
            challenge = base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")

            auth_url = (
                f"{SITE}/oidc/realms/remilia/protocol/openid-connect/auth?"
                f"client_id=profile&redirect_uri={urllib.parse.quote(SITE + '/')}"
                f"&response_type=code&scope=openid%20profile%20email"
                f"&code_challenge={challenge}&code_challenge_method=S256"
            )

            req = urllib.request.Request(auth_url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            })
            cookie_hdr = self._cookie_header()
            if cookie_hdr:
                req.add_header("Cookie", cookie_hdr)

            status_code = 200
            headers_page1 = None
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    self._update_cookies(resp.headers)
                    status_code = resp.status
                    headers_page1 = resp.headers
                    final_url = resp.geturl()
                    html_text = resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                self._update_cookies(e.headers)
                status_code = e.code
                headers_page1 = e.headers
                final_url = e.geturl()
                html_text = e.read().decode("utf-8", "replace")

            if relay.has_cf_challenge(status_code, headers_page1, html_text):
                return "RemiliaNET is blocking automated server login with a Cloudflare check. Use the RemiDex Chrome Extension instead"

            # Extract loginAction from Keycloakify kcContext or fallback form
            action_match = re.search(r'["\']loginAction["\']\s*:\s*["\']([^"\']+)["\']', html_text)
            if action_match:
                action = html.unescape(action_match.group(1).replace(r"\/", "/"))
            else:
                parser = FormParser()
                parser.feed(html_text)
                action = html.unescape(parser.action) if parser.action else None

            if not action:
                return "RemiliaNET's sign-in form didn't open. Try again in a minute"
            action = urllib.parse.urljoin(final_url, action)
            if not _is_oidc_url(action, require_oidc_path=True):
                return "RemiliaNET's sign-in form pointed outside its sign-in origin"

            post_data = urllib.parse.urlencode({
                "username": email,
                "password": password,
                "rememberMe": "on",
            }).encode("utf-8")

            post_headers = {
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": final_url,
                "Origin": SITE,
            }
            cookie_hdr = self._cookie_header()
            if cookie_hdr:
                post_headers["Cookie"] = cookie_hdr

            post_req = urllib.request.Request(action, data=post_data, headers=post_headers, method="POST")
            opener = urllib.request.build_opener(NoRedirectHandler)

            try:
                with opener.open(post_req, timeout=30) as resp2:
                    self._update_cookies(resp2.headers)
                    page2_url = resp2.geturl()
                    page2_html = resp2.read().decode("utf-8", "replace")
                    status2 = resp2.status
                    loc2 = resp2.headers.get("Location")
            except urllib.error.HTTPError as e2:
                self._update_cookies(e2.headers)
                page2_url = e2.geturl()
                page2_html = e2.read().decode("utf-8", "replace")
                status2 = e2.code
                loc2 = e2.headers.get("Location")

            # Follow redirects to reach the authorization callback or next page (e.g. OTP prompt)
            hops2 = 0
            while (loc2 or status2 in (301, 302, 303, 307, 308)) and hops2 < 5:
                dest_url2 = urllib.parse.urljoin(page2_url, loc2) if loc2 else page2_url
                if not _is_oidc_url(dest_url2):
                    return "RemiliaNET redirected outside its sign-in origin"
                parsed2 = urllib.parse.urlparse(dest_url2)
                auth_code = urllib.parse.parse_qs(parsed2.query).get("code", [None])[0]
                if auth_code:
                    err = self._exchange_token(auth_code, verifier)
                    if err:
                        return err
                    return None
                hops2 += 1
                try:
                    get_headers2 = {"User-Agent": USER_AGENT, "Referer": page2_url}
                    cookie_hdr = self._cookie_header()
                    if cookie_hdr:
                        get_headers2["Cookie"] = cookie_hdr
                    get_req2 = urllib.request.Request(dest_url2, headers=get_headers2, method="GET")
                    with opener.open(get_req2, timeout=30) as resp2:
                        self._update_cookies(resp2.headers)
                        status2 = resp2.status
                        loc2 = resp2.headers.get("Location")
                        page2_html = resp2.read().decode("utf-8", "replace")
                        page2_url = resp2.geturl()
                except urllib.error.HTTPError as e2:
                    self._update_cookies(e2.headers)
                    status2 = e2.code
                    loc2 = e2.headers.get("Location")
                    page2_html = e2.read().decode("utf-8", "replace")
                    page2_url = e2.geturl()
                except Exception:
                    break

            if loc2 or status2 in (301, 302, 303, 307, 308):
                parsed = urllib.parse.urlparse(loc2 or page2_url)
                auth_code = urllib.parse.parse_qs(parsed.query).get("code", [None])[0]
                if auth_code:
                    err = self._exchange_token(auth_code, verifier)
                    if err:
                        return err
                    return None

            # Check for error or OTP prompt
            summary_match = re.search(r'["\']summary["\']\s*:\s*["\']([^"\']+)["\']', page2_html)
            err_msg = summary_match.group(1) if summary_match else ""

            page_match = re.search(r'["\']pageId["\']\s*:\s*["\']([^"\']+)["\']', page2_html)
            page_id = page_match.group(1) if page_match else ""

            p2 = FormParser()
            p2.feed(page2_html)
            if not page_id:
                page_id = p2.page_id or ""
                if not err_msg:
                    err_msg = p2.feedback.strip()

            if page_id.startswith("login-otp") or "login-otp" in page2_html:
                otp_action_match = re.search(r'["\']loginAction["\']\s*:\s*["\']([^"\']+)["\']', page2_html)
                otp_action = html.unescape(otp_action_match.group(1).replace(r"\/", "/")) if otp_action_match else (html.unescape(p2.action) if p2.action else None)
                otp_action = urllib.parse.urljoin(page2_url, otp_action) if otp_action else None
                if otp_action and not _is_oidc_url(otp_action, require_oidc_path=True):
                    return "RemiliaNET's two-factor form pointed outside its sign-in origin"
                self._otp_context = {"action": otp_action, "verifier": verifier, "referer": page2_url}
                self._step = {"page": "login-otp.ftl", "error": err_msg}
                return self.finish_steps(ask_code)

            if page_id.startswith("trusted-device") or "trusted-device" in page2_html:
                self._step = {"page": "trusted-device.ftl", "error": None}
                self._trust_context = {
                    "page_url": page2_url,
                    "page_html": page2_html,
                    "verifier": verifier,
                }
                return self.finish_steps(ask_code)

            if err_msg:
                return err_msg

            if page_id:
                return CANT_DO.get(page_id) or f"RemiliaNET asked for a step RemiDex can't do yet ({page_id.removesuffix('.ftl') or 'unknown'})"

            return "RemiliaNET took the sign-in but didn't finish it. Try again in a minute"
        except Exception as e:
            return f"RemiDex couldn't open RemiliaNET ({e})"


def first_sign_in_defaults():
    if not new_here():
        return False
    write_json(OVERRIDES_FILE, {"beetleboy": dict.fromkeys(BEETLE_SETTINGS, False), "social": dict.fromkeys(SOCIAL_SETTINGS, False),
                                "crafting": {"junk_cubes": False, "tin_hammer": False}})
    return True


def new_here():
    return not (COOKIES_FILE.exists() or OVERRIDES_FILE.exists() or read_json(STATE_FILE).get("handle"))


def signed_out():
    state = read_json(STATE_FILE)
    if bool(state.get("needs_login")):
        return True
    if relay.active():
        return not COOKIES_FILE.exists() and not bool(state.get("handle"))
    return not COOKIES_FILE.exists()


def finish_sign_in(cookies, first_time, handle=None):
    if first_time:
        first_sign_in_defaults()
    write_json(COOKIES_FILE, {"cookies": cookies})
    state = read_json(STATE_FILE)
    if clean := norm_handle(handle):
        state["handle"] = clean
    state.pop("needs_login", None)
    write_json(STATE_FILE, state)


def sign_in_with(email, password, ask_code=None):
    if not signed_out():
        return None, "RemiDex is already signed in"
    first_time = new_here()
    site = Site(direct=True)
    try:
        handle, _ = site.signed_in_handle(wait=1)
        if not handle:
            why = site.http_login(email, password, ask_code)
            if why:
                return None, why
            handle, _ = site.signed_in_handle(wait=SIGN_IN_WAIT)
        if not handle:
            return None, "RemiliaNET took the sign-in but didn't finish it. Try again in a minute"
        cookies = [{"name": k, "value": v} for k, v in site.cookies.items()]
    finally:
        site.close()
    finish_sign_in(cookies, first_time, handle=handle)
    log(f"Signed in as ~{handle} from the RemiDex dashboard.")
    return handle, None


def sign_in_from_dashboard():
    lines = queue.Queue()

    def read():
        for line in sys.stdin:
            lines.put(line)
        lines.put("")
    threading.Thread(target=read, daemon=True).start()

    def message(wait):
        try:
            return as_dict(json.loads(lines.get(timeout=wait) or "{}"))
        except (queue.Empty, ValueError):
            return {}

    def say(what):
        print(json.dumps(what), flush=True)

    def ask_code(error):
        say({"step": "code", "error": error})
        code = message(CODE_WAIT).get("code")
        return code if isinstance(code, str) and re.fullmatch(r"\d{4,10}", code) else None

    asked = message(30)
    email, password = asked.get("email"), asked.get("password")
    if not (isinstance(email, str) and email.strip() and isinstance(password, str) and password):
        handle, why = None, "Type your RemiliaNET email and password"
    else:
        try:
            handle, why = sign_in_with(email.strip(), password, ask_code)
        except (RuntimeError, OSError) as e:
            handle, why = None, f"RemiDex couldn't open RemiliaNET ({e})"
    say({"ok": True, "handle": handle} if handle else {"ok": False, "error": why})
