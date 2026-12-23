(() => {
  if (window.__remidexRemiliaLoaded) return;
  window.__remidexRemiliaLoaded = true;
  const {b64ToBytes, bytesToB64, isBinaryType, looksCfChallenge, jwtMeta} = globalThis.RemiDexShared;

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

  function authTokenInfo() {
    const candidates = [["cookie", cookieValue("authToken")]];
    try {
      for (const [src, store] of [["localStorage", localStorage], ["sessionStorage", sessionStorage]]) {
        const direct = store.getItem("authToken") || store.getItem("access_token");
        if (direct && direct.split(".").length === 3) candidates.push([src, direct]);
      }
    } catch {}
    let expiredSrc = null;
    for (const [src, tok] of candidates) {
      if (!tok) continue;
      const meta = jwtMeta(tok);
      if (!meta.expired) return {token: tok, src, expired: false};
      if (!expiredSrc) expiredSrc = src;
    }
    return {token: null, src: expiredSrc || "none", expired: Boolean(expiredSrc)};
  }

  async function doFetch(msg) {
    const t0 = Date.now();
    let authSrc = "none";
    let authExpired = false;
    try {
      const targetUrl = new URL(msg.url, location.origin);
      if (targetUrl.origin !== location.origin) {
        return {status: 403, error: "cross_origin_disallowed", meta: {via: "tab", ms: Date.now() - t0, auth_src: authSrc, auth_expired: authExpired}};
      }
      const headers = new Headers(msg.headers || {});
      headers.delete("User-Agent");
      headers.delete("Cookie");
      if (headers.has("Authorization")) {
        authSrc = "header";
      } else {
        const info = authTokenInfo();
        authSrc = info.src;
        authExpired = info.expired;
        if (info.token) headers.set("Authorization", "Bearer " + info.token);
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
      const meta = {via: "tab", ms: Date.now() - t0, auth_src: authSrc, auth_expired: authExpired};
      const ct = res.headers.get("content-type") || "";
      if (isBinaryType(ct)) {
        const buf = new Uint8Array(await res.arrayBuffer());
        return {status: res.status, headers: respHeaders, body_b64: bytesToB64(buf), cf_challenge: looksCfChallenge(res.status, respHeaders, ""), meta};
      }
      const text = await res.text();
      return {
        status: res.status,
        headers: respHeaders,
        text,
        cf_challenge: looksCfChallenge(res.status, respHeaders, text.slice(0, 32768)),
        meta,
      };
    } catch (e) {
      return {status: 0, error: String(e && e.message ? e.message : e), meta: {via: "tab", ms: Date.now() - t0, auth_src: authSrc, auth_expired: authExpired}};
    }
  }

  let lastGiftSig = null;
  let lastHandle = null;

  function inspectGift() {
    try {
      const btn = document.querySelector('nav button[aria-label*="gift" i], nav button[title*="gift" i]');
      if (!btn) return {present: false, ready: false};
      const label = (btn.getAttribute("aria-label") || btn.getAttribute("title") || btn.textContent || "Gift").trim().slice(0, 80);
      const descId = btn.getAttribute("aria-describedby");
      const descEl = descId ? document.getElementById(descId) : null;
      const desc = (btn.getAttribute("aria-description") || (descEl && descEl.textContent) || btn.getAttribute("title") || "").trim().slice(0, 160);
      const ready = !btn.disabled && btn.getAttribute("aria-disabled") !== "true" && !/not yet/i.test(desc);
      const url = location.pathname.startsWith("/db") ? "https://www.remilia.net/db/posts" : "https://www.remilia.net/home";
      return {present: true, ready, label, description: desc, url};
    } catch {
      return null;
    }
  }

  async function reportState() {
    let cf = document.title.includes("Just a moment");
    let handle = null;
    let whoamiErr = null;
    if (!cf) {
      try {
        const r = await doFetch({method: "GET", url: location.origin + "/api/profile/whoami", headers: {Accept: "application/json"}});
        if (r.cf_challenge) {
          cf = true;
          whoamiErr = "Cloudflare challenge on whoami";
        } else if (r.status === 200 && r.text) {
          const d = JSON.parse(r.text);
          const u = d && (d.user || d);
          handle = (u && (u.handle || u.userHandle || u.username)) || null;
        } else if (r.status) {
          const src = r.meta && r.meta.auth_src ? ` auth=${r.meta.auth_src}${r.meta.auth_expired ? "(expired)" : ""}` : "";
          whoamiErr = `whoami HTTP ${r.status}${src}`;
        } else if (r.error) {
          whoamiErr = `whoami error: ${String(r.error).slice(0, 80)}`;
        }
      } catch {}
    }
    lastHandle = handle;
    const gift = cf ? null : inspectGift();
    lastGiftSig = JSON.stringify(gift);
    if (!handle) stopChatWs();
    else if (feedLeaderActive && !chatWs && !chatWsTimer) openChatWs();
    chrome.runtime.sendMessage({type: "REMILIA_TAB_HELLO", cf_blocked: cf, remilia_handle: handle, gift, whoami_error: whoamiErr}, () => {
      void chrome.runtime.lastError;
    });
  }

  let feedStream = null;
  let feedBatch = [];
  let feedTimer = null;
  let feedRetryTimer = null;
  let feedBackoffMs = 2000;
  let streamWatch = null;
  let streamWatchRetryTimer = null;
  let streamWatchBackoffMs = 2000;
  let lastStreamSig = "";
  let chatWs = null;
  let chatWsBatch = [];
  let chatWsFlushTimer = null;
  let chatWsTimer = null;
  let chatWsBackoffMs = 2000;
  let giftWatchTimer = null;
  let navObserver = null;
  let feedLeaderActive = false;
  let pageUnloaded = false;
  const WS_FORWARD_TYPES = new Set(["subscribed", "deliver", "message_edit", "message_delete", "moderation", "reaction", "chat_update", "typing"]);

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

  function flushChatWs() {
    if (chatWsFlushTimer) {
      clearTimeout(chatWsFlushTimer);
      chatWsFlushTimer = null;
    }
    if (!chatWsBatch.length) return;
    const events = chatWsBatch.splice(0, 40);
    chrome.runtime.sendMessage({type: "REMILIA_CHAT_WS", events}, () => {
      void chrome.runtime.lastError;
    });
    if (chatWsBatch.length) {
      chatWsFlushTimer = setTimeout(flushChatWs, 150);
    }
  }

  function stopChatWs() {
    if (chatWsTimer) {
      clearTimeout(chatWsTimer);
      chatWsTimer = null;
    }
    if (chatWs) {
      const ws = chatWs;
      chatWs = null;
      try { ws.close(); } catch {}
    }
    flushChatWs();
  }

  function stopStreamingWatch() {
    if (streamWatchRetryTimer) {
      clearTimeout(streamWatchRetryTimer);
      streamWatchRetryTimer = null;
    }
    if (streamWatch) {
      try { streamWatch.close(); } catch {}
      streamWatch = null;
    }
  }

  function stopFeed() {
    if (feedRetryTimer) {
      clearTimeout(feedRetryTimer);
      feedRetryTimer = null;
    }
    if (feedStream) {
      try { feedStream.abort(); } catch {}
      feedStream = null;
    }
    stopStreamingWatch();
    stopChatWs();
    flushFeed();
  }

  function handleFeedMessage(ev) {
    try {
      const parsed = JSON.parse(ev.data);
      const list = Array.isArray(parsed) ? parsed : [parsed];
      for (const item of list) {
        if (!item || typeof item !== "object") continue;
        if (item.id === undefined && ev.lastEventId) item.id = ev.lastEventId;
        feedBatch.push(item);
      }
      if (feedBatch.length >= 25) flushFeed();
      else if (!feedTimer) feedTimer = setTimeout(flushFeed, 4000);
    } catch {}
  }

  function openFeedStream() {
    if (pageUnloaded || feedStream || document.title.includes("Just a moment")) return;
    const ac = new AbortController();
    feedStream = ac;
    const scheduleFeedRetry = () => {
      if (feedStream === ac) feedStream = null;
      if (!pageUnloaded && !feedRetryTimer) {
        const delay = feedBackoffMs;
        feedBackoffMs = Math.min(feedBackoffMs * 2, 60000);
        feedRetryTimer = setTimeout(() => {
          feedRetryTimer = null;
          openFeedStream();
        }, delay);
      }
    };
    const headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"};
    const tok = authTokenFromStorage();
    if (tok) headers["Authorization"] = "Bearer " + tok;
    fetch("/api/activityFeed", {credentials: "include", headers, signal: ac.signal}).then(async res => {
      if (!res.ok || !res.body) {
        scheduleFeedRetry();
        return;
      }
      feedBackoffMs = 2000;
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = "", dataLines = [], lastId = "";
      const dispatch = () => {
        if (!dataLines.length) return;
        const data = dataLines.join("\n");
        dataLines = [];
        handleFeedMessage({data, lastEventId: lastId});
      };
      while (!ac.signal.aborted && !pageUnloaded) {
        const {value, done} = await reader.read();
        if (done) break;
        buf += dec.decode(value, {stream: true});
        const lines = buf.split(/\r?\n/);
        buf = lines.pop() || "";
        for (const line of lines) {
          if (!line) {
            dispatch();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trimStart());
          } else if (line.startsWith("id:")) {
            lastId = line.slice(3).trim();
          }
        }
      }
      dispatch();
      if (!ac.signal.aborted) scheduleFeedRetry();
    }).catch(() => {
      if (!ac.signal.aborted) scheduleFeedRetry();
    });
  }

  function handleStreamingData(raw) {
    try {
      const parsed = JSON.parse(raw);
      const item = Array.isArray(parsed) ? parsed[parsed.length - 1] : parsed;
      if (!item || typeof item !== "object") return;
      const streaming = {
        is_active: Boolean(item.is_active),
        channel_name: typeof item.channel_name === "string" ? item.channel_name.slice(0, 120) : "",
        embed_url: typeof item.embed_url === "string" ? item.embed_url.slice(0, 512) : "",
      };
      const sig = JSON.stringify(streaming);
      if (sig === lastStreamSig) return;
      lastStreamSig = sig;
      chrome.runtime.sendMessage({type: "REMILIA_STREAMING", streaming}, () => {
        void chrome.runtime.lastError;
      });
    } catch {}
  }

  function openStreamingWatch() {
    if (pageUnloaded || streamWatch || document.title.includes("Just a moment")) return;
    try {
      const es = streamWatch = new EventSource("/api/streaming/status/stream");
      es.onopen = () => {
        streamWatchBackoffMs = 2000;
      };
      es.onmessage = ev => handleStreamingData(ev.data);
      es.addEventListener("status", ev => handleStreamingData(ev.data));
      es.addEventListener("streaming", ev => handleStreamingData(ev.data));
      es.onerror = () => {
        if (es.readyState === EventSource.CLOSED && streamWatch === es) {
          streamWatch = null;
          if (!pageUnloaded && !streamWatchRetryTimer) {
            const delay = streamWatchBackoffMs;
            streamWatchBackoffMs = Math.min(streamWatchBackoffMs * 2, 60000);
            streamWatchRetryTimer = setTimeout(() => {
              streamWatchRetryTimer = null;
              openStreamingWatch();
            }, delay);
          }
        }
      };
    } catch {}
  }

  function scheduleChatWsReconnect() {
    if (pageUnloaded || !feedLeaderActive || chatWsTimer) return;
    const delay = chatWsBackoffMs;
    chatWsBackoffMs = Math.min(chatWsBackoffMs * 2, 60000);
    chatWsTimer = setTimeout(() => {
      chatWsTimer = null;
      openChatWs();
    }, delay);
  }

  function openChatWs() {
    if (pageUnloaded || chatWs || document.title.includes("Just a moment")) return;
    if (!lastHandle || !authTokenFromStorage()) {
      scheduleChatWsReconnect();
      return;
    }
    try {
      const ws = chatWs = new WebSocket("wss://www.remilia.net/api/ws");
      ws.addEventListener("open", () => {
        if (chatWs !== ws) return;
        chatWsBackoffMs = 2000;
        try {
          ws.send(JSON.stringify({type: "subscribe", payload: {chat_id: 1}}));
        } catch {}
      });
      ws.addEventListener("message", ev => {
        if (typeof ev.data !== "string") return;
        try {
          const msg = JSON.parse(ev.data);
          if (!msg || typeof msg !== "object" || !WS_FORWARD_TYPES.has(msg.type)) return;
          const p = msg.payload;
          if (p && typeof p === "object" && p.chat_id !== undefined && p.chat_id !== 1) return;
          chatWsBatch.push(msg);
          if (chatWsBatch.length >= 10) flushChatWs();
          else if (!chatWsFlushTimer) chatWsFlushTimer = setTimeout(flushChatWs, 150);
        } catch {}
      });
      ws.addEventListener("close", () => {
        if (chatWs === ws) {
          chatWs = null;
          scheduleChatWsReconnect();
        }
      });
      ws.addEventListener("error", () => {});
    } catch {
      chatWs = null;
      scheduleChatWsReconnect();
    }
  }

  function startGiftWatch() {
    if (navObserver || !document.body) return;
    const checkGiftChange = () => {
      if (pageUnloaded || document.title.includes("Just a moment")) return;
      const gift = inspectGift();
      const sig = JSON.stringify(gift);
      if (sig !== lastGiftSig) {
        lastGiftSig = sig;
        chrome.runtime.sendMessage({type: "REMILIA_TAB_HELLO", cf_blocked: false, remilia_handle: lastHandle, gift}, () => {
          void chrome.runtime.lastError;
        });
      }
    };
    navObserver = new MutationObserver(() => {
      if (giftWatchTimer) return;
      giftWatchTimer = setTimeout(() => {
        giftWatchTimer = null;
        checkGiftChange();
      }, 1500);
    });
    const target = document.querySelector("nav") || document.body;
    navObserver.observe(target, {childList: true, subtree: true, attributes: true, attributeFilter: ["disabled", "aria-disabled", "aria-label", "aria-describedby", "title"]});
  }

  function startFeed() {
    if (pageUnloaded || feedLeaderActive || document.title.includes("Just a moment")) return;
    const runStreams = () => {
      openFeedStream();
      openStreamingWatch();
      openChatWs();
    };
    if (navigator.locks && typeof navigator.locks.request === "function") {
      feedLeaderActive = true;
      navigator.locks.request("remidex_activity_feed_leader", () => new Promise(resolve => {
        if (pageUnloaded) {
          feedLeaderActive = false;
          resolve();
          return;
        }
        runStreams();
        window.addEventListener("pagehide", () => {
          feedLeaderActive = false;
          resolve();
        }, {once: true});
      })).catch(() => {
        feedLeaderActive = false;
        runStreams();
      });
    } else {
      feedLeaderActive = true;
      runStreams();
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

  window.addEventListener("storage", ev => {
    if (ev && ev.key === "remilia:logout") {
      lastHandle = null;
      stopChatWs();
    }
  });
  window.addEventListener("pagehide", () => {
    pageUnloaded = true;
    if (navObserver) { navObserver.disconnect(); navObserver = null; }
    if (giftWatchTimer) { clearTimeout(giftWatchTimer); giftWatchTimer = null; }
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
  startGiftWatch();
  startFeed();
})();
