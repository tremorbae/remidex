(() => {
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
        return decodeURIComponent(part.slice(eq + 1).trim());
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
    if (status !== 403) return false;
    if ((headers["cf-mitigated"] || "").toLowerCase() === "challenge") return true;
    return text.includes("challenges.cloudflare.com") || text.includes("<title>Just a moment...</title>") || text.includes("Enable JavaScript and cookies to continue");
  }

  function isBinaryType(ct) {
    const low = (ct || "").toLowerCase().split(";")[0].trim();
    return low.startsWith("image/") || low.startsWith("video/") || low.startsWith("audio/") || low.startsWith("font/") || low === "application/octet-stream";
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
      const init = {
        method: msg.method || "GET",
        credentials: "include",
        headers,
      };
      if (msg.body_b64) {
        init.body = b64ToBytes(msg.body_b64);
      } else if (msg.body !== null && msg.body !== undefined) {
        init.body = typeof msg.body === "string" ? msg.body : JSON.stringify(msg.body);
        if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
      }
      const res = await fetch(targetUrl.pathname + targetUrl.search, init);
      const respHeaders = {};
      res.headers.forEach((v, k) => { respHeaders[k] = v; });
      const ct = res.headers.get("content-type") || "";
      if (isBinaryType(ct)) {
        const buf = new Uint8Array(await res.arrayBuffer());
        return {status: res.status, headers: respHeaders, body_b64: bytesToB64(buf), cf_challenge: false};
      }
      const text = await res.text();
      return {
        status: res.status,
        headers: respHeaders,
        text,
        cf_challenge: looksCfChallenge(res.status, respHeaders, text.slice(0, 4096)),
      };
    } catch (e) {
      return {status: 0, error: String(e && e.message ? e.message : e)};
    }
  }

  async function reportState() {
    const cf = document.title.includes("Just a moment");
    let handle = null;
    if (!cf) {
      try {
        const r = await doFetch({method: "GET", url: location.origin + "/api/profile/whoami", headers: {Accept: "application/json"}});
        if (r.status === 200 && r.text) {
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

  function flushFeed() {
    feedTimer = null;
    if (!feedBatch.length) return;
    const events = feedBatch.splice(0, 50);
    chrome.runtime.sendMessage({type: "REMILIA_FEED", events}, () => {
      void chrome.runtime.lastError;
    });
  }

  function startFeed() {
    if (feedStream || document.title.includes("Just a moment")) return;
    try {
      const es = feedStream = new EventSource("/api/activityFeed");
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
        }
      };
    } catch {}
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
    if (feedStream) {
      try { feedStream.close(); } catch {}
      feedStream = null;
    }
  });

  reportState();
  startFeed();
})();
