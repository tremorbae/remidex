(() => {
  if (window.__remidexRemiliaLoaded) return;
  window.__remidexRemiliaLoaded = true;

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function bytesToB64(bytes) {
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(bin);
  }

  function cookieValue(name) {
    for (const part of document.cookie.split(";")) {
      const eq = part.indexOf("=");
      if (eq > 0 && part.slice(0, eq).trim() === name) {
        let raw = part.slice(eq + 1).trim();
        if (raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"')) raw = raw.slice(1, -1);
        try {
          return decodeURIComponent(raw);
        } catch {
          return raw;
        }
      }
    }
    return null;
  }

  function authTokenFromStorage() {
    const ck = cookieValue("authToken");
    if (ck) return ck;
    try {
      for (const store of [localStorage, sessionStorage]) {
        const direct = store.getItem("authToken") || store.getItem("access_token");
        if (direct && direct.split(".").length === 3) return direct;
      }
    } catch {}
    return null;
  }

  function looksCfChallenge(status, headers, text) {
    if ((headers["cf-mitigated"] || "").toLowerCase() === "challenge") return true;
    if (status !== 403) return false;
    return text.includes("challenges.cloudflare.com") || text.includes("<title>Just a moment...</title>") || text.includes("Enable JavaScript and cookies to continue");
  }

  function isBinaryType(ct) {
    const low = (ct || "").toLowerCase().split(";")[0].trim();
    return low.startsWith("image/") || low.startsWith("video/") || low.startsWith("audio/") || low.startsWith("font/")
      || low === "application/octet-stream" || low === "application/zip" || low === "application/pdf" || low === "application/wasm";
  }

  async function doFetch(msg) {
    try {
      const targetUrl = new URL(msg.url, location.origin);
      if (targetUrl.origin !== location.origin) {
        return {status: 403, error: "cross_origin_disallowed"};
      }
      const headers = new Headers(msg.headers || {});
      headers.delete("User-Agent");
      headers.delete("Cookie");
      if (!headers.has("Authorization")) {
        const tok = authTokenFromStorage();
        if (tok) headers.set("Authorization", "Bearer " + tok);
      }
      const method = String(msg.method || "GET").toUpperCase();
      const init = {
        method,
        credentials: "include",
        headers,
      };
      if (method !== "GET" && method !== "HEAD") {
        if (msg.body_b64) {
          init.body = b64ToBytes(msg.body_b64);
        } else if (msg.body !== null && msg.body !== undefined) {
          init.body = typeof msg.body === "string" ? msg.body : JSON.stringify(msg.body);
          if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
        }
      }
      const res = await fetch(targetUrl.pathname + targetUrl.search, init);
      const respHeaders = {};
      res.headers.forEach((v, k) => { respHeaders[k] = v; });
      const ct = res.headers.get("content-type") || "";
      if (isBinaryType(ct)) {
        const buf = new Uint8Array(await res.arrayBuffer());
        return {status: res.status, headers: respHeaders, body_b64: bytesToB64(buf), cf_challenge: looksCfChallenge(res.status, respHeaders, "")};
      }
      const text = await res.text();
      return {
        status: res.status,
        headers: respHeaders,
        text,
        cf_challenge: looksCfChallenge(res.status, respHeaders, text.slice(0, 32768)),
      };
    } catch (e) {
      return {status: 0, error: String(e && e.message ? e.message : e)};
    }
  }

  async function reportState() {
    let cf = document.title.includes("Just a moment");
    let handle = null;
    if (!cf) {
      try {
        const r = await doFetch({method: "GET", url: location.origin + "/api/profile/whoami", headers: {Accept: "application/json"}});
        if (r.cf_challenge) cf = true;
        else if (r.status === 200 && r.text) {
          const d = JSON.parse(r.text);
          const u = d && (d.user || d);
          handle = (u && (u.handle || u.userHandle || u.username)) || null;
        }
      } catch {}
    }
    chrome.runtime.sendMessage({type: "REMILIA_TAB_HELLO", cf_blocked: cf, remilia_handle: handle}, () => {
      void chrome.runtime.lastError;
    });
  }

  let feedStream = null;
  let feedBatch = [];
  let feedTimer = null;
  let feedRetryTimer = null;
  let feedBackoffMs = 2000;
  let feedLeaderActive = false;
  let pageUnloaded = false;

  function flushFeed() {
    if (feedTimer) {
      clearTimeout(feedTimer);
      feedTimer = null;
    }
    if (!feedBatch.length) return;
    const events = feedBatch.splice(0, 50);
    chrome.runtime.sendMessage({type: "REMILIA_FEED", events}, () => {
      void chrome.runtime.lastError;
    });
    if (feedBatch.length) {
      feedTimer = setTimeout(flushFeed, 4000);
    }
  }

  function stopFeed() {
    if (feedRetryTimer) {
      clearTimeout(feedRetryTimer);
      feedRetryTimer = null;
    }
    if (feedStream) {
      try { feedStream.close(); } catch {}
      feedStream = null;
    }
    flushFeed();
  }

  function openFeedStream() {
    if (pageUnloaded || feedStream || document.title.includes("Just a moment")) return;
    try {
      const es = feedStream = new EventSource("/api/activityFeed");
      es.onopen = () => {
        feedBackoffMs = 2000;
      };
      es.onmessage = ev => {
        try {
          const parsed = JSON.parse(ev.data);
          const list = Array.isArray(parsed) ? parsed : [parsed];
          for (const item of list) {
            if (item && typeof item === "object") feedBatch.push(item);
          }
          if (feedBatch.length >= 25) flushFeed();
          else if (!feedTimer) feedTimer = setTimeout(flushFeed, 4000);
        } catch {}
      };
      es.onerror = () => {
        if (es.readyState === EventSource.CLOSED && feedStream === es) {
          feedStream = null;
          if (!pageUnloaded && !feedRetryTimer) {
            const delay = feedBackoffMs;
            feedBackoffMs = Math.min(feedBackoffMs * 2, 60000);
            feedRetryTimer = setTimeout(() => {
              feedRetryTimer = null;
              openFeedStream();
            }, delay);
          }
        }
      };
    } catch {}
  }

  function startFeed() {
    if (pageUnloaded || feedLeaderActive || document.title.includes("Just a moment")) return;
    if (navigator.locks && typeof navigator.locks.request === "function") {
      feedLeaderActive = true;
      navigator.locks.request("remidex_activity_feed_leader", () => new Promise(resolve => {
        if (pageUnloaded) {
          feedLeaderActive = false;
          resolve();
          return;
        }
        openFeedStream();
        window.addEventListener("pagehide", () => {
          feedLeaderActive = false;
          resolve();
        }, {once: true});
      })).catch(() => {
        feedLeaderActive = false;
        openFeedStream();
      });
    } else {
      feedLeaderActive = true;
      openFeedStream();
    }
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "REMILIA_FETCH") {
      doFetch(msg).then(sendResponse);
      return true;
    }
    if (msg && msg.type === "REMILIA_PING") {
      reportState().then(() => sendResponse({ok: true}));
      return true;
    }
  });

  window.addEventListener("pagehide", () => {
    pageUnloaded = true;
    stopFeed();
  });
  window.addEventListener("pageshow", ev => {
    pageUnloaded = false;
    if (ev.persisted) {
      reportState();
      startFeed();
    }
  });

  reportState();
  startFeed();
})();
