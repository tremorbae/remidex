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
$("reconn").onclick = () => chrome.runtime.sendMessage({type: "REMIDEX_RECONNECT"}, () => { void chrome.runtime.lastError; setTimeout(draw, 300); });
$("unpair").onclick = () => chrome.runtime.sendMessage({type: "REMIDEX_UNPAIR"}, () => { void chrome.runtime.lastError; draw(); });
draw();
