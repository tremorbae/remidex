const $ = id => document.getElementById(id);
let currentOrigin = "https://remidex.xyz";

function formatOrigin(origin) {
  try {
    return new URL(origin).host;
  } catch {
    return String(origin || "unknown");
  }
}

function draw() {
  chrome.runtime.sendMessage({type: "REMIDEX_STATUS"}, st => {
    if (chrome.runtime.lastError || !st) {
      $("badge").textContent = "WAIT"; $("badge").className = "pill";
      $("acct").textContent = "Extension waking up…";
      $("note").textContent = "Try reopening popup in a second.";
      return;
    }
    if (st.origin) currentOrigin = st.origin;
    const badge = $("badge");
    $("ver").textContent = st.ext_version ? `v${st.ext_version}${st.ext_build ? ` (${st.ext_build.slice(0, 6)})` : ""}` : "-";
    const showUpd = Boolean(st.ext_outdated);
    $("downloadUpd").hidden = !showUpd;
    $("reloadExt").hidden = !showUpd;
    if (!st.paired) {
      badge.textContent = "UNPAIRED"; badge.className = "pill";
      $("acct").textContent = "Open RemiDex to auto-pair";
      $("tab").textContent = st.tab_open ? "Open" : "Not open";
      $("note").textContent = "Sign in on remidex.xyz and open www.remilia.net in a tab.";
      $("unpair").hidden = true;
      return;
    }
    $("acct").textContent = `~${st.handle || "account"} (${formatOrigin(st.origin)})`;
    $("tab").textContent = st.cf_blocked ? "Cloudflare check needed" : st.tab_open ? `Ready${st.remilia_handle ? ` (~${st.remilia_handle})` : ""}` : "No open tab (using cookies)";
    if (st.cf_blocked) {
      badge.textContent = "CF CHECK"; badge.className = "pill warn";
      $("note").textContent = "Open www.remilia.net, pass Cloudflare check / sign in, then refresh.";
    } else if (showUpd) {
      badge.textContent = "UPDATE"; badge.className = "pill warn";
      const next = st.latest_ext_version ? `v${st.latest_ext_version}` : "newer build";
      $("note").textContent = st.last_error || `Update available (${next}). Download & unzip over your folder, then click Reload.`;
    } else if (st.connected) {
      badge.textContent = "CONNECTED"; badge.className = "pill ok";
      $("note").textContent = st.last_error || "Relaying RemiliaNET actions from this browser.";
    } else {
      badge.textContent = "OFFLINE"; badge.className = "pill warn";
      $("note").textContent = st.last_error || "Reconnecting to RemiDex...";
    }
    $("unpair").hidden = false;
  });
}

$("openDex").onclick = () => chrome.tabs.create({url: currentOrigin});
$("openRemi").onclick = () => chrome.tabs.create({url: "https://www.remilia.net"});
$("downloadUpd").onclick = () => chrome.tabs.create({url: `${currentOrigin}/companion.zip`});
$("reloadExt").onclick = () => chrome.runtime.sendMessage({type: "REMIDEX_RELOAD"}, () => { void chrome.runtime.lastError; window.close(); });
$("reconn").onclick = () => chrome.runtime.sendMessage({type: "REMIDEX_RECONNECT"}, () => { void chrome.runtime.lastError; setTimeout(draw, 300); });
$("unpair").onclick = () => chrome.runtime.sendMessage({type: "REMIDEX_UNPAIR"}, () => { void chrome.runtime.lastError; draw(); });
draw();
