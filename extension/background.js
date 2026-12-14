const ALARM_NAME = "remidex_companion_keepalive";
let cfg = null;  // {origin, handle, token}
let state = {connected: false, cf_blocked: false, remilia_handle: null, tab_open: false, last_error: null};
let streamAbort = null;
let connecting = false;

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

function isBinaryType(ct) {
  const low = (ct || "").toLowerCase().split(";")[0].trim();
  return low.startsWith("image/") || low.startsWith("video/") || low.startsWith("audio/") || low.startsWith("font/") || low === "application/octet-stream";
}

function looksCf(status, headers, text) {
  if (status !== 403) return false;
  if ((headers["cf-mitigated"] || "").toLowerCase() === "challenge") return true;
  return text.includes("challenges.cloudflare.com") || text.includes("<title>Just a moment...</title>") || text.includes("Enable JavaScript and cookies to continue");
}

function updateBadge() {
  if (!cfg || !cfg.token) {
    chrome.action.setBadgeText({text: ""});
    return;
  }
  if (state.cf_blocked) {
    chrome.action.setBadgeText({text: "CF"});
    chrome.action.setBadgeBackgroundColor({color: "#d97706"});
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
    }
    return r;
  } catch (e) {
    state.last_error = String(e && e.message ? e.message : e);
    return null;
  }
}

async function findRemiliaTab() {
  const tabs = await chrome.tabs.query({url: "https://www.remilia.net/*"});
  state.tab_open = tabs.length > 0;
  if (!tabs.length) return null;
  return tabs.find(t => !t.discarded && t.active) || tabs.find(t => !t.discarded) || tabs[0];
}

async function executeFetchInSw(job) {
  try {
    const headers = new Headers(job.headers || {});
    headers.delete("User-Agent");
    headers.delete("Cookie");
    const init = {method: job.method || "GET", credentials: "include", headers};
    if (job.body_b64) init.body = b64ToBytes(job.body_b64);
    else if (job.body !== null && job.body !== undefined) {
      init.body = typeof job.body === "string" ? job.body : JSON.stringify(job.body);
      if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    }
    const res = await fetch(job.url, init);
    const respHeaders = {};
    res.headers.forEach((v, k) => { respHeaders[k] = v; });
    const ct = res.headers.get("content-type") || "";
    if (isBinaryType(ct)) {
      const buf = new Uint8Array(await res.arrayBuffer());
      return {status: res.status, headers: respHeaders, body_b64: bytesToB64(buf), cf_challenge: false};
    }
    const text = await res.text();
    return {status: res.status, headers: respHeaders, text, cf_challenge: looksCf(res.status, respHeaders, text.slice(0, 4096))};
  } catch (e) {
    return {status: 0, error: String(e && e.message ? e.message : e)};
  }
}

async function handleJob(job) {
  let result = null;
  const isMainSite = typeof job.url === "string" && job.url.startsWith("https://www.remilia.net/");
  if (isMainSite) {
    const tab = await findRemiliaTab();
    if (tab && tab.id != null) {
      result = await new Promise(resolve => {
        chrome.tabs.sendMessage(tab.id, {type: "REMILIA_FETCH", ...job}, ans => {
          if (chrome.runtime.lastError || !ans) resolve(null);
          else resolve(ans);
        });
      });
    }
  }
  if (!result) {
    result = await executeFetchInSw(job);
  }
  state.cf_blocked = Boolean(result.cf_challenge);
  updateBadge();
  await postCompanion("/api/companion/reply", {id: job.id, ...result});
}

async function sendHello() {
  await findRemiliaTab();
  await postCompanion("/api/companion/hello", {
    tab_open: state.tab_open,
    cf_blocked: state.cf_blocked,
    remilia_handle: state.remilia_handle,
  });
}

async function connectStream() {
  if (connecting || !cfg || !cfg.origin || !cfg.token) return;
  if (streamAbort) return;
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
      state.connected = false;
      state.last_error = `Stream HTTP ${res.status}`;
      updateBadge();
      return;
    }
    state.connected = true;
    state.last_error = null;
    updateBadge();
    await sendHello();

    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true}).replace(/\r\n/g, "\n");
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
    }
  } catch (e) {
    if (!ctrl.signal.aborted) {
      state.last_error = String(e && e.message ? e.message : e);
    }
  } finally {
    if (streamAbort === ctrl) streamAbort = null;
    connecting = false;
    state.connected = false;
    updateBadge();
    if (cfg && cfg.token && !ctrl.signal.aborted) {
      setTimeout(connectStream, 3000);
    }
  }
}

function resetStream() {
  if (streamAbort) {
    try { streamAbort.abort(); } catch {}
    streamAbort = null;
  }
  connecting = false;
  connectStream();
}

async function init() {
  const got = await chrome.storage.local.get(["companionCfg"]);
  if (got && got.companionCfg && got.companionCfg.token) {
    cfg = got.companionCfg;
    connectStream();
  }
  updateBadge();
  chrome.alarms.create(ALARM_NAME, {periodInMinutes: 0.5});
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === ALARM_NAME) {
    if (!cfg) {
      init();
    } else if (!streamAbort) {
      connectStream();
    } else {
      sendHello();
    }
  }
});

chrome.tabs.onUpdated.addListener((_id, info, tab) => {
  if (tab && typeof tab.url === "string" && tab.url.startsWith("https://www.remilia.net/") && info.status === "complete") {
    state.tab_open = true;
    sendHello();
  }
});

chrome.tabs.onRemoved.addListener(() => {
  findRemiliaTab().then(() => sendHello());
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg) return;
  if (msg.type === "REMIDEX_PAIR") {
    const changed = !cfg || cfg.origin !== msg.origin || cfg.token !== msg.token || cfg.handle !== msg.handle;
    cfg = {origin: msg.origin, handle: msg.handle, token: msg.token};
    chrome.storage.local.set({companionCfg: cfg}).then(() => {
      if (changed || !streamAbort) resetStream();
      sendResponse({ok: true, ...state, handle: cfg.handle, origin: cfg.origin});
    });
    return true;
  }
  if (msg.type === "REMIDEX_STATUS") {
    findRemiliaTab().then(() => {
      sendResponse({paired: Boolean(cfg && cfg.token), handle: cfg?.handle || null, origin: cfg?.origin || null, ...state});
    });
    return true;
  }
  if (msg.type === "REMIDEX_RECONNECT") {
    resetStream();
    sendResponse({ok: true});
    return;
  }
  if (msg.type === "REMIDEX_UNPAIR") {
    cfg = null;
    if (streamAbort) { try { streamAbort.abort(); } catch {} streamAbort = null; }
    chrome.storage.local.remove(["companionCfg"]).then(() => {
      state.connected = false;
      updateBadge();
      sendResponse({ok: true});
    });
    return true;
  }
  if (msg.type === "REMILIA_TAB_HELLO") {
    state.tab_open = true;
    state.cf_blocked = Boolean(msg.cf_blocked);
    if (msg.remilia_handle) state.remilia_handle = msg.remilia_handle;
    updateBadge();
    sendHello();
    return;
  }
  if (msg.type === "REMILIA_FEED" && Array.isArray(msg.events)) {
    postCompanion("/api/companion/feed", {events: msg.events});
    return;
  }
});

chrome.runtime.onInstalled.addListener(init);
chrome.runtime.onStartup.addListener(init);
init();
