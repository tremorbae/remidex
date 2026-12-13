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
_last_error = None


def last_error():
    """Why the last Chrome attempt didn't return RemiliaNET's page, or None."""
    return _last_error


def _remember(error):
    global _last_error
    text = str(error).split("\n")[0].strip()
    if "No module named" in text and "playwright" in text:
        text = "Chrome isn't installed on the server"
    elif "Executable doesn't exist" in text or "BrowserType.launch" in text:
        text = "Chrome isn't installed on the server"
    elif "Xvfb" in text:
        text = "the virtual display isn't installed"
    elif "shown the check" in text:
        text = "Chrome was shown the check too"
    _last_error = text[:200] or "Chrome didn't start"


def is_challenge(headers, body):
    """Whether this response is Cloudflare's browser check rather than RemiliaNET."""
    mitigated = ""
    if headers is not None and hasattr(headers, "get"):
        mitigated = headers.get("cf-mitigated") or headers.get("Cf-Mitigated") or ""
    if str(mitigated).lower() == "challenge":
        return True
    # The real sign-in page also loads /cdn-cgi/challenge-platform/.../jsd/main.js.
    # The check itself is the "Just a moment" page, which carries _cf_chl_opt.
    text = (body or b"")[:8000].decode("utf-8", "replace")
    return "Just a moment" in text or "_cf_chl_opt" in text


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
    """Give the check a moment to finish. A blank document is not the real page."""
    for _ in range(24):
        try:
            html = page.content()
        except Exception:
            page.wait_for_timeout(500)
            continue
        challenged = "Just a moment" in html or "_cf_chl_opt" in html
        if not challenged and html and "<body></body>" not in html.replace(" ", "") and len(html) > 400:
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
    if method == "GET" and not body:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        _wait_until_clear(page)
        html = page.content().encode("utf-8")
        if is_challenge(None, html):
            raise OSError("Chrome was shown the check too")
        return 200, _cookie_pairs(context), html, page.url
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
    pairs = _cookie_pairs(context)
    if result.get("type"):
        pairs.insert(0, ("Content-Type", result["type"]))
    if is_challenge(None, raw):
        raise OSError("Chrome was shown the check too")
    return result.get("status") or 0, pairs, raw, result.get("url") or url


def _cookie_pairs(context):
    pairs = [("Content-Type", "text/html; charset=utf-8")]
    for cookie in context.cookies():
        name = cookie.get("name")
        if name and name not in _CF_COOKIES:
            pairs.append(("Set-Cookie", f"{name}={cookie.get('value', '')}"))
    return pairs


def _permanent_start_error(error):
    text = str(error)
    return ("No module named" in text and "playwright" in text) or "Executable doesn't exist" in text or "Xvfb" in text


def _reject_rest(permanent):
    """Answer requests that arrived while Chrome was failing. A missing install stays down."""
    global _stopped
    if permanent:
        _stopped = True
    while True:
        try:
            extra = _jobs.get(timeout=None if permanent else 1)
        except queue.Empty:
            return
        if extra is None:
            return
        extra[1].put(None)


def _browser_dead(error):
    text = str(error).lower()
    return "has been closed" in text or "browser closed" in text or "target closed" in text


def _worker():
    """Take the waiting request first, so a failure to open Chrome is told to that sign-in."""
    job = _jobs.get()
    if job is None:
        return
    playwright = None
    try:
        _ensure_display()
        from playwright.sync_api import sync_playwright
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(
            headless=False,
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = browser.new_context()
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()
    except Exception as error:
        _remember(error)
        log(f"Chrome couldn't start for RemiliaNET's browser check ({error}).")
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        job[1].put(None)
        _reject_rest(_permanent_start_error(error))
        return

    def run(current):
        args, box = current
        try:
            box.put(_run_fetch(context, page, *args))
            return True
        except Exception as error:
            _remember(error)
            log(f"Chrome couldn't repeat a RemiliaNET request ({error}).")
            box.put(None)
            return not _browser_dead(error)

    try:
        alive = run(job)
        while alive:
            job = _jobs.get()
            if job is None:
                break
            alive = run(job)
        if not alive:
            _reject_rest(False)
    finally:
        try:
            browser.close()
        except Exception:
            pass
        try:
            playwright.stop()
        except Exception:
            pass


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
    global _last_error
    url = request.full_url
    if _stopped or not _remilia(url):
        return None
    _last_error = None
    _ensure_worker()
    headers = {key: value for key, value in request.header_items()}
    box = queue.Queue(1)
    _jobs.put(((request.get_method(), url, headers, request.data), box))
    # Curl's timeout is too short for the first window: opening Chrome, then the check.
    try:
        result = box.get(timeout=max(int(timeout or 30), 30) + 90)
    except queue.Empty:
        _remember("Chrome took too long")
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
