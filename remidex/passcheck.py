"""Redo a RemiliaNET request in a real Chrome window when Cloudflare serves a browser check.

Headless Chrome is challenged and left on "Just a moment…". A normal Chrome window clears
that check. The server has no screen, so the window is opened on a virtual display (Xvfb).
One window is kept and reused. It only ever talks to remilia.net.
"""

import atexit
import base64
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

from remidex.core import log

_CF_COOKIES = {"cf_clearance", "__cf_bm"}
_SKIP_HEADERS = {"cookie", "host", "connection", "content-length", "user-agent", "accept-encoding"}
_MAX_BODY = 2_000_000

_jobs = queue.Queue()
_start_lock = threading.Lock()
_thread = None
_display = None
_stopped = False


def is_challenge(headers, body):
    """Whether this response is Cloudflare's browser check rather than RemiliaNET."""
    mitigated = ""
    if headers is not None and hasattr(headers, "get"):
        mitigated = headers.get("cf-mitigated") or headers.get("Cf-Mitigated") or ""
    if str(mitigated).lower() == "challenge":
        return True
    text = (body or b"")[:4000].decode("utf-8", "replace")
    return "Just a moment" in text or "_cf_chl_opt" in text or "challenge-platform" in text


def _remilia(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host == "remilia.net" or host.endswith(".remilia.net")


def _ensure_display():
    """A virtual screen on Linux. macOS already has one; a set DISPLAY is used as it is."""
    global _display
    if os.environ.get("DISPLAY") or sys.platform == "darwin" or _display is not None:
        return
    if not shutil.which("Xvfb"):
        raise OSError("Xvfb is not installed")
    _display = subprocess.Popen(
        ["Xvfb", ":99", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os.environ["DISPLAY"] = ":99"
    time.sleep(0.8)


def _cookie_header_pairs(header):
    pairs = []
    for part in (header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name and name not in _CF_COOKIES:
            pairs.append((name, value))
    return pairs


def _as_cookie(cookie, name=None, value=None):
    item = {
        "name": name or cookie.get("name"),
        "value": value if value is not None else cookie.get("value", ""),
        "path": cookie.get("path") or "/",
        "secure": True,
        "sameSite": cookie.get("sameSite") or "Lax",
    }
    if cookie.get("domain"):
        item["domain"] = cookie["domain"]
    else:
        item["domain"] = ".remilia.net"
    return item


def _wait_until_clear(page):
    for _ in range(20):
        try:
            html = page.content()
        except Exception:
            page.wait_for_timeout(500)
            continue
        if "Just a moment" not in html and "_cf_chl_opt" not in html[:4000]:
            return
        page.wait_for_timeout(500)


def _run_fetch(context, page, method, url, headers, body):
    kept = [_as_cookie(c) for c in context.cookies() if c.get("name") in _CF_COOKIES]
    context.clear_cookies()
    jar = list(kept)
    for name, value in _cookie_header_pairs(headers.get("Cookie") or headers.get("cookie")):
        jar.append(_as_cookie({}, name=name, value=value))
    if jar:
        context.add_cookies(jar)
    safe = {key: value for key, value in headers.items() if key.lower() not in _SKIP_HEADERS}
    payload = body.decode("latin-1") if isinstance(body, bytes) else body
    result = page.evaluate(
        """async ({url, method, headers, body}) => {
            const opts = {method, headers, credentials: 'include', redirect: 'follow'};
            if (body !== null && body !== undefined) opts.body = body;
            const response = await fetch(url, opts);
            const bytes = new Uint8Array(await response.arrayBuffer());
            if (bytes.length > 2000000) return {status: response.status, url: response.url, big: true, type: response.headers.get('content-type') || ''};
            let text = '';
            for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
            return {status: response.status, url: response.url, b64: btoa(text), type: response.headers.get('content-type') || ''};
        }""",
        {"url": url, "method": method, "headers": safe, "body": payload},
    )
    if result.get("big"):
        raise OSError("RemiliaNET's reply was too large to read through Chrome")
    raw = base64.b64decode(result.get("b64") or "")
    pairs = []
    if result.get("type"):
        pairs.append(("Content-Type", result["type"]))
    for cookie in context.cookies():
        name = cookie.get("name")
        if name and name not in _CF_COOKIES:
            pairs.append(("Set-Cookie", f"{name}={cookie.get('value', '')}"))
    return result.get("status") or 0, pairs, raw, result.get("url") or url


def _worker():
    global _stopped
    try:
        _ensure_display()
        from playwright.sync_api import sync_playwright
    except Exception as error:
        log(f"Chrome couldn't start for RemiliaNET's browser check ({error}).")
        _stopped = True
        while True:
            job = _jobs.get()
            if job is None:
                return
            job[1].put(None)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto("https://www.remilia.net/", wait_until="domcontentloaded", timeout=45000)
            _wait_until_clear(page)
        except Exception as error:
            log(f"Chrome didn't get past RemiliaNET's browser check ({error}).")
        while True:
            job = _jobs.get()
            if job is None:
                break
            args, box = job
            try:
                box.put(_run_fetch(context, page, *args))
            except Exception as error:
                log(f"Chrome couldn't repeat a RemiliaNET request ({error}).")
                box.put(None)
        browser.close()


def _ensure_worker():
    global _thread
    with _start_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_worker, name="remilia-chrome", daemon=True)
            _thread.start()


def through_chrome(request, timeout, redirects):
    """Run request in the shared Chrome. Returns (status, header pairs, body, url), or None.

    Fetch follows redirects, so a sign-in that lands on RemiliaNET's ?code= address is
    reported as the 302 the rest of sign-in already understands.
    """
    url = request.full_url
    if _stopped or not _remilia(url):
        return None
    _ensure_worker()
    headers = {key: value for key, value in request.header_items()}
    box = queue.Queue(1)
    _jobs.put(((request.get_method(), url, headers, request.data), box))
    try:
        result = box.get(timeout=max(timeout or 30, 30) + 30)
    except queue.Empty:
        return None
    if result is None:
        return None
    status, pairs, body, final = result
    if not redirects and "code=" in (final or ""):
        return 302, pairs + [("Location", final)], body, final
    return status, pairs, body, final


def _shutdown():
    if _thread is not None and _thread.is_alive():
        _jobs.put(None)
        _thread.join(timeout=5)


atexit.register(_shutdown)
