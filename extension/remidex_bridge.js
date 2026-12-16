(() => {
  if (window.__remidexBridgeLoaded) return;
  window.__remidexBridgeLoaded = true;

  const postStatus = () => {
    chrome.runtime.sendMessage({type: "REMIDEX_STATUS"}, res => {
      void chrome.runtime.lastError;
      window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", ...(res || {})}, location.origin);
    });
  };

  async function syncPair() {
    try {
      const r = await fetch("/api/companion/token", {credentials: "include", cache: "no-store"});
      if (r.status === 401 || r.status === 403) {
        chrome.runtime.sendMessage({type: "REMIDEX_UNPAIR", origin: location.origin}, () => {
          void chrome.runtime.lastError;
          postStatus();
        });
        return;
      }
      if (!r.ok) {
        postStatus();
        return;
      }
      const d = await r.json();
      if (d && d.handle && d.token) {
        chrome.runtime.sendMessage(
          {type: "REMIDEX_PAIR", origin: location.origin, handle: d.handle, token: d.token},
          res => {
            void chrome.runtime.lastError;
            window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", paired: true, handle: d.handle, ...(res || {})}, location.origin);
          }
        );
      } else {
        postStatus();
      }
    } catch {
      window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", installed: true}, location.origin);
    }
  }

  window.addEventListener("message", ev => {
    if (ev.source === window && ev.data && ev.data.type === "REMIDEX_REQUEST_SYNC") syncPair();
  });
  window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", installed: true}, location.origin);
  syncPair();
  setInterval(syncPair, 30000);
})();
