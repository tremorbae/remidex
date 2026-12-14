(async () => {
  async function syncPair() {
    try {
      const r = await fetch("/api/companion/token", {credentials: "include", cache: "no-store"});
      if (!r.ok) {
        chrome.runtime.sendMessage({type: "REMIDEX_STATUS"}, res => {
          void chrome.runtime.lastError;
          window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", ...(res || {})}, "*");
        });
        return;
      }
      const d = await r.json();
      if (d && d.handle && d.token) {
        chrome.runtime.sendMessage(
          {type: "REMIDEX_PAIR", origin: location.origin, handle: d.handle, token: d.token},
          res => {
            void chrome.runtime.lastError;
            window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", paired: true, handle: d.handle, ...(res || {})}, "*");
          }
        );
      }
    } catch {
      window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", installed: true}, "*");
    }
  }

  window.addEventListener("message", ev => {
    if (ev.source === window && ev.data && ev.data.type === "REMIDEX_REQUEST_SYNC") syncPair();
  });
  window.postMessage({type: "REMIDEX_EXTENSION_PRESENT", installed: true}, "*");
  await syncPair();
  setInterval(syncPair, 30000);
})();
