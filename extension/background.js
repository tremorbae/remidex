importScripts("shared.js");
const {b64ToBytes, bytesToB64, isBinaryType, looksCfChallenge: looksCf, jwtMeta, computeExtBuild} = globalThis.RemiDexShared;

const ALARM_NAME = "remidex_companion_keepalive";
const EXT_VERSION = (chrome.runtime.getManifest && chrome.runtime.getManifest().version) || "0.0.0";
let extBuild = null;
let cfg = null;  // {origin, handle, token}
let cfgTouched = false;
let state = {connected: false, cf_blocked: false, remilia_handle: null, tab_open: false, gift: null, last_error: null,
  ext_version: EXT_VERSION, ext_build: null, ext_outdated: false, latest_ext_version: null, latest_ext_build: null};
let streamAbort = null;
let connecting = false;
let retryTimer = null;
let streamBackoffMs = 3000;
let initPromise = null;

function saveState() {
  try {
    if (chrome.storage.session) {
      chrome.storage.session.set({
        companionState: {
          cf_blocked: state.cf_blocked,
          remilia_handle: state.remilia_handle,
          last_error: state.last_error,
        },
      }).catch(() => {});
    }
  } catch {}
}

function sameDeployOrigin(a, b) {
  try {
    const ua = new URL(a), ub = new URL(b);
    return ua.protocol === ub.protocol
      && ua.port === ub.port
      && ua.hostname.replace(/^www\./, "") === ub.hostname.replace(/^www\./, "");
  } catch {
    return a === b;
  }
}

function scheduleReconnect(delayMs = streamBackoffMs) {
  if (retryTimer) clearTimeout(retryTimer);
  retryTimer = setTimeout(() => {
    retryTimer = null;
    connectStream();
  }, delayMs);
}

function clearReconnect() {
  if (retryTimer) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
}

function updateBadge() {
  if (!cfg || !cfg.token) {
    chrome.action.setBadgeText({text: ""});
    return;
  }
  if (state.cf_blocked) {
    chrome.action.setBadgeText({text: "CF"});
    chrome.action.setBadgeBackgroundColor({color: "#d97706"});
  } else if (state.ext_outdated) {
    chrome.action.setBadgeText({text: "UPD"});
    chrome.action.setBadgeBackgroundColor({color: "#2563eb"});
  } else if (state.connected) {
    chrome.action.setBadgeText({text: "ON"});
    chrome.action.setBadgeBackgroundColor({color: "#16a34a"});
  } else {
    chrome.action.setBadgeText({text: "..."});
    chrome.action.setBadgeBackgroundColor({color: "#6b7280"});
  }
}

async function postCompanion(path, payload) {
  if (!cfg || !cfg.origin || !cfg.token) return null;
  try {
    const r = await fetch(`${cfg.origin}${path}`, {
      method: "POST",
      headers: {"Content-Type": "application/json", "Authorization": "Bearer " + cfg.token},
      body: JSON.stringify(payload),
    });
    if (r.status === 401 || r.status === 403) {
      state.last_error = `Auth refused (HTTP ${r.status})`;
      saveState();
    } else if (r.ok && state.last_error) {
      state.last_error = null;
      saveState();
    }
    return r;
  } catch (e) {
    state.last_error = String(e && e.message ? e.message : e);
    saveState();
    return null;
  }
}

async function findRemiliaTab() {
  const tabs = await chrome.tabs.query({url: "https://www.remilia.net/*"});
  const usable = tabs.filter(t => !t.discarded);
  state.tab_open = usable.length > 0;
  if (!usable.length) return null;
  return usable.find(t => t.active && t.status === "complete")
    || usable.find(t => t.status === "complete")
    || usable.find(t => t.active)
    || usable[0];
}

async function readCookieToken() {
  try {
    if (!chrome.cookies) return null;
    const ck = await chrome.cookies.get({url: "https://www.remilia.net", name: "authToken"});
    return (ck && ck.value) ? ck.value : null;
  } catch {
    return null;
  }
}

async function executeFetchInSw(job) {
  const t0 = Date.now();
  let authSrc = "none";
  let authExpired = false;
  try {
    const parsed = new URL(String(job.url || ""));
    if (parsed.protocol !== "https:" || (parsed.hostname !== "remilia.net" && !parsed.hostname.endsWith(".remilia.net"))) {
      return {status: 403, error: "disallowed_host", meta: {via: "sw", ms: Date.now() - t0, auth_src: authSrc, auth_expired: authExpired}};
    }
    const headers = new Headers(job.headers || {});
    headers.delete("User-Agent");
    headers.delete("Cookie");
    if (headers.has("Authorization")) {
      authSrc = "header";
    } else if (parsed.hostname === "www.remilia.net" || parsed.hostname === "remilia.net") {
      const tok = await readCookieToken();
      if (tok) {
        const jm = jwtMeta(tok);
        authSrc = "cookie";
        authExpired = jm.expired;
        if (!jm.expired) headers.set("Authorization", "Bearer " + tok);
      }
    }
    const method = String(job.method || "GET").toUpperCase();
    const init = {method, credentials: "include", headers};
    if (method !== "GET" && method !== "HEAD") {
      if (job.body_b64) init.body = b64ToBytes(job.body_b64);
      else if (job.body !== null && job.body !== undefined) {
        init.body = typeof job.body === "string" ? job.body : JSON.stringify(job.body);
        if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
      }
    }
    const res = await fetch(parsed.toString(), init);
    const respHeaders = {};
    res.headers.forEach((v, k) => { respHeaders[k] = v; });
    const meta = {via: "sw", ms: Date.now() - t0, auth_src: authSrc, auth_expired: authExpired};
    const ct = res.headers.get("content-type") || "";
    if (isBinaryType(ct)) {
      const buf = new Uint8Array(await res.arrayBuffer());
      const cfBin = looksCf(res.status, respHeaders, "");
      return {status: res.status, headers: respHeaders, body_b64: bytesToB64(buf), cf_challenge: cfBin, meta};
    }
    const text = await res.text();
    return {status: res.status, headers: respHeaders, text, cf_challenge: looksCf(res.status, respHeaders, text.slice(0, 32768)), meta};
  } catch (e) {
    return {status: 0, error: String(e && e.message ? e.message : e), meta: {via: "sw", ms: Date.now() - t0, auth_src: authSrc, auth_expired: authExpired}};
  }
}

async function handleJob(job) {
  let result = null;
  let dispatchedToTab = false;
  let lastErrMsg = "";
  const method = String(job.method || "GET").toUpperCase();
  const isMainSite = typeof job.url === "string" && job.url.startsWith("https://www.remilia.net/");
  if (isMainSite) {
    const tab = await findRemiliaTab();
    if (tab && tab.id != null) {
      dispatchedToTab = true;
      result = await new Promise(resolve => {
        chrome.tabs.sendMessage(tab.id, {type: "REMILIA_FETCH", ...job}, ans => {
          if (chrome.runtime.lastError || !ans) {
            lastErrMsg = chrome.runtime.lastError ? String(chrome.runtime.lastError.message || "") : "";
            resolve(null);
          } else {
            resolve(ans);
          }
        });
      });
    }
  }
  if (!result) {
    const isMutating = method !== "GET" && method !== "HEAD";
    const missingReceiver = lastErrMsg.includes("Receiving end does not exist") || lastErrMsg.includes("Could not establish connection");
    if (dispatchedToTab && isMutating && !missingReceiver) {
      result = {status: 0, error: "tab_closed_mid_request", meta: {via: "tab", tab_err: lastErrMsg.slice(0, 100)}};
    } else {
      result = await executeFetchInSw(job);
      if (lastErrMsg && result && typeof result === "object") {
        result.meta = {...(result.meta || {}), tab_err: lastErrMsg.slice(0, 100)};
      }
    }
  }
  if (result.cf_challenge) {
    state.cf_blocked = true;
  } else if (isMainSite && result.status > 0) {
    state.cf_blocked = false;
  }
  saveState();
  updateBadge();
  await postCompanion("/api/companion/reply", {id: job.id, ...result});
}

async function maybeSelfReload(serverBuild) {
  if (!serverBuild || !extBuild) return;
  const diskBuild = await computeExtBuild();
  if (!diskBuild || diskBuild !== serverBuild || diskBuild === extBuild) return;
  try {
    const prev = await chrome.storage.local.get(["lastAutoReloadBuild", "lastAutoReloadAt"]);
    const lastBuild = prev && prev.lastAutoReloadBuild;
    const lastAt = (prev && typeof prev.lastAutoReloadAt === "number") ? prev.lastAutoReloadAt : 0;
    if (lastBuild === diskBuild && Date.now() - lastAt < 60000) return;
    await chrome.storage.local.set({lastAutoReloadBuild: diskBuild, lastAutoReloadAt: Date.now()});
  } catch {}
  chrome.runtime.reload();
}

async function sendHello() {
  await findRemiliaTab();
  if (!extBuild) {
    extBuild = await computeExtBuild();
    state.ext_build = extBuild;
  }
  const r = await postCompanion("/api/companion/hello", {
    tab_open: state.tab_open,
    cf_blocked: state.cf_blocked,
    remilia_handle: state.remilia_handle,
    ext_version: EXT_VERSION,
    ...(extBuild ? {ext_build: extBuild} : {}),
    ...(state.gift ? {gift: state.gift} : {}),
  });
  if (r && r.ok) {
    try {
      const data = await r.json();
      const st = data && data.status;
      if (st && typeof st === "object") {
        state.ext_outdated = Boolean(st.ext_outdated);
        state.latest_ext_version = st.latest_ext_version || null;
        state.latest_ext_build = st.latest_ext_build || null;
        updateBadge();
        if (state.ext_outdated && state.latest_ext_build) {
          await maybeSelfReload(state.latest_ext_build);
        }
      }
    } catch {}
  }
}

async function connectStream() {
  if (connecting || !cfg || !cfg.origin || !cfg.token) return;
  if (streamAbort) return;
  clearReconnect();
  connecting = true;
  const ctrl = new AbortController();
  streamAbort = ctrl;
  try {
    const res = await fetch(`${cfg.origin}/api/companion/stream`, {
      headers: {"Authorization": "Bearer " + cfg.token, "Accept": "text/event-stream"},
      cache: "no-store",
      signal: ctrl.signal,
    });
    if (!res.ok || !res.body) {
      try { await res.body?.cancel(); } catch {}
      state.connected = false;
      state.last_error = `Stream HTTP ${res.status}`;
      if (res.status === 401 || res.status === 403) {
        streamBackoffMs = Math.min(streamBackoffMs * 2, 60000);
      }
      saveState();
      updateBadge();
      return;
    }
    streamBackoffMs = 3000;
    state.connected = true;
    state.last_error = null;
    saveState();
    updateBadge();
    await sendHello();

    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    let pendingCR = "";
    const dispatchFrames = () => {
      let idx;
      while ((idx = buf.indexOf("\n\n")) !== -1) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let evName = "message";
        let dataLines = [];
        for (const line of frame.split("\n")) {
          if (line.startsWith("event:")) evName = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
        }
        if (evName === "call" && dataLines.length) {
          try {
            const job = JSON.parse(dataLines.join("\n"));
            handleJob(job).catch(() => {});
          } catch {}
        }
      }
    };
    while (true) {
      const {value, done} = await reader.read();
      if (done) {
        buf += (pendingCR ? "\n" : "") + dec.decode().replace(/\r\n|\r/g, "\n");
        dispatchFrames();
        break;
      }
      let combined = pendingCR + dec.decode(value, {stream: true});
      pendingCR = combined.endsWith("\r") ? "\r" : "";
      if (pendingCR) combined = combined.slice(0, -1);
      buf += combined.replace(/\r\n|\r/g, "\n");
      dispatchFrames();
    }
  } catch (e) {
    if (!ctrl.signal.aborted) {
      state.last_error = String(e && e.message ? e.message : e);
      saveState();
    }
  } finally {
    if (streamAbort === ctrl) {
      streamAbort = null;
      connecting = false;
      state.connected = false;
      updateBadge();
      if (cfg && cfg.token && !ctrl.signal.aborted) {
        scheduleReconnect(streamBackoffMs);
      }
    }
  }
}

function resetStream() {
  clearReconnect();
  streamBackoffMs = 3000;
  if (streamAbort) {
    try { streamAbort.abort(); } catch {}
    streamAbort = null;
  }
  connecting = false;
  connectStream();
}

async function init() {
  extBuild = await computeExtBuild();
  state.ext_build = extBuild;
  try {
    if (chrome.storage.session) {
      const sess = await chrome.storage.session.get(["companionState"]);
      const st = sess && sess.companionState;
      if (st && typeof st === "object") {
        state.cf_blocked = Boolean(st.cf_blocked);
        state.remilia_handle = st.remilia_handle || null;
        state.last_error = st.last_error || null;
      }
    }
  } catch {}
  const got = await chrome.storage.local.get(["companionCfg"]);
  if (!cfgTouched && got && got.companionCfg && got.companionCfg.token) {
    cfg = got.companionCfg;
    connectStream();
  }
  await findRemiliaTab();
  updateBadge();
  chrome.alarms.create(ALARM_NAME, {periodInMinutes: 0.5});
}

function ready() {
  if (!initPromise) initPromise = init().catch(() => {});
  return initPromise;
}

async function injectOpenTabs() {
  if (!chrome.scripting) return;
  try {
    const remiliaTabs = await chrome.tabs.query({url: "https://www.remilia.net/*"});
    for (const t of remiliaTabs) {
      if (t.id != null && !t.discarded) {
        chrome.scripting.executeScript({target: {tabId: t.id}, files: ["shared.js", "remilia.js"]}).catch(() => {});
      }
    }
    const bridgeTabs = await chrome.tabs.query({
      url: [
        "https://remidex.xyz/*",
        "https://www.remidex.xyz/*",
        "https://remidex.onrender.com/*",
        "http://127.0.0.1/*",
        "http://localhost/*",
      ],
    });
    for (const t of bridgeTabs) {
      if (t.id != null && !t.discarded) {
        chrome.scripting.executeScript({target: {tabId: t.id}, files: ["remidex_bridge.js"]}).catch(() => {});
      }
    }
  } catch {}
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === ALARM_NAME) {
    ready().then(() => {
      if (!cfg) return;
      if (!streamAbort) {
        connectStream();
      } else {
        sendHello();
      }
    });
  }
});

chrome.tabs.onUpdated.addListener((_id, info, tab) => {
  const isRemilia = tab && typeof tab.url === "string" && tab.url.startsWith("https://www.remilia.net/");
  if (isRemilia && info.status === "complete") {
    ready().then(() => {
      state.tab_open = true;
      sendHello();
    });
  } else if (info.url && !isRemilia && state.tab_open) {
    ready().then(() => findRemiliaTab().then(() => sendHello()));
  }
});

chrome.tabs.onRemoved.addListener(() => {
  ready().then(() => findRemiliaTab().then(() => sendHello()));
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg) return;
  if (msg.type === "REMIDEX_PAIR") {
    ready().then(() => {
      const prev = cfg;
      cfgTouched = true;
      const sameAliasStream = Boolean(
        prev && prev.token === msg.token && prev.handle === msg.handle
        && sameDeployOrigin(prev.origin, msg.origin) && streamAbort && state.connected
      );
      cfg = {origin: msg.origin, handle: msg.handle, token: msg.token};
      chrome.storage.local.set({companionCfg: cfg}).then(() => {
        if (!sameAliasStream) resetStream();
        sendResponse({ok: true, ...state, handle: cfg.handle, origin: cfg.origin});
      });
    });
    return true;
  }
  if (msg.type === "REMIDEX_STATUS") {
    ready().then(() => findRemiliaTab()).then(() => {
      sendResponse({paired: Boolean(cfg && cfg.token), handle: cfg?.handle || null, origin: cfg?.origin || null, ...state});
    });
    return true;
  }
  if (msg.type === "REMIDEX_RECONNECT") {
    ready().then(() => {
      resetStream();
      sendResponse({ok: true});
    });
    return true;
  }
  if (msg.type === "REMIDEX_RELOAD") {
    sendResponse({ok: true});
    chrome.runtime.reload();
    return true;
  }
  if (msg.type === "REMIDEX_UNPAIR") {
    ready().then(() => {
      if (msg.origin && cfg && !sameDeployOrigin(cfg.origin, msg.origin)) {
        sendResponse({ok: false, skipped: true});
        return;
      }
      cfgTouched = true;
      cfg = null;
      clearReconnect();
      if (streamAbort) { try { streamAbort.abort(); } catch {} streamAbort = null; }
      connecting = false;
      chrome.storage.local.remove(["companionCfg"]).then(() => {
        state.connected = false;
        state.cf_blocked = false;
        state.remilia_handle = null;
        state.last_error = null;
        saveState();
        updateBadge();
        sendResponse({ok: true});
      });
    });
    return true;
  }
  if (msg.type === "REMILIA_TAB_HELLO") {
    ready().then(() => {
      state.tab_open = true;
      state.cf_blocked = Boolean(msg.cf_blocked);
      if (msg.remilia_handle !== undefined) state.remilia_handle = msg.remilia_handle || null;
      if (msg.gift !== undefined) state.gift = msg.gift || null;
      if (msg.whoami_error) state.last_error = String(msg.whoami_error).slice(0, 140);
      else if (msg.whoami_error === null && state.last_error && state.last_error.startsWith("whoami ")) state.last_error = null;
      saveState();
      updateBadge();
      sendHello();
    });
    return;
  }
  if (msg.type === "REMILIA_FEED" && Array.isArray(msg.events)) {
    ready().then(() => postCompanion("/api/companion/feed", {events: msg.events}));
    return;
  }
  if (msg.type === "REMILIA_CHAT_WS" && Array.isArray(msg.events)) {
    ready().then(() => postCompanion("/api/companion/chat", {events: msg.events}));
    return;
  }
  if (msg.type === "REMILIA_STREAMING" && msg.streaming && typeof msg.streaming === "object") {
    ready().then(() => postCompanion("/api/companion/streaming", {streaming: msg.streaming}));
    return;
  }
});

chrome.runtime.onInstalled.addListener(() => {
  ready().then(injectOpenTabs);
});
chrome.runtime.onStartup.addListener(() => {
  ready();
});
ready();
