(() => {
  if (globalThis.RemiDexShared) return;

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
    return low.startsWith("image/") || low.startsWith("video/") || low.startsWith("audio/") || low.startsWith("font/")
      || low === "application/octet-stream" || low === "application/zip" || low === "application/pdf" || low === "application/wasm";
  }

  function looksCfChallenge(status, headers, text) {
    if ((headers["cf-mitigated"] || "").toLowerCase() === "challenge") return true;
    if (status !== 403) return false;
    return text.includes("challenges.cloudflare.com")
      || text.includes("<title>Just a moment...</title>")
      || text.includes("Enable JavaScript and cookies to continue");
  }

  function jwtMeta(token) {
    try {
      if (typeof token !== "string") return {expired: false, exp_in_s: null};
      const parts = token.split(".");
      if (parts.length !== 3) return {expired: false, exp_in_s: null};
      const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
      const pad = b64.length % 4 ? "=".repeat(4 - (b64.length % 4)) : "";
      const payload = JSON.parse(atob(b64 + pad));
      if (!payload || typeof payload.exp !== "number" || !Number.isFinite(payload.exp)) {
        return {expired: false, exp_in_s: null};
      }
      const expIn = Math.round(payload.exp - Date.now() / 1000);
      return {expired: expIn <= 0, exp_in_s: expIn};
    } catch {
      return {expired: false, exp_in_s: null};
    }
  }

  const EXT_FILES = ["background.js", "manifest.json", "popup.html", "popup.js", "remidex_bridge.js", "remilia.js", "shared.js"];

  async function computeExtBuild() {
    try {
      if (typeof chrome === "undefined" || !chrome.runtime || !chrome.runtime.getURL || !globalThis.crypto || !crypto.subtle) {
        return null;
      }
      const enc = new TextEncoder();
      const chunks = [];
      let total = 0;
      for (const name of EXT_FILES) {
        const res = await fetch(chrome.runtime.getURL(name), {cache: "no-store"});
        if (!res.ok) return null;
        const body = new Uint8Array(await res.arrayBuffer());
        const head = enc.encode(`${name}\n${body.length}\n`);
        const tail = enc.encode("\n");
        chunks.push(head, body, tail);
        total += head.length + body.length + tail.length;
      }
      const buf = new Uint8Array(total);
      let off = 0;
      for (const c of chunks) {
        buf.set(c, off);
        off += c.length;
      }
      const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", buf));
      let hex = "";
      for (let i = 0; i < 6; i++) hex += digest[i].toString(16).padStart(2, "0");
      return hex;
    } catch {
      return null;
    }
  }

  globalThis.RemiDexShared = {b64ToBytes, bytesToB64, isBinaryType, looksCfChallenge, jwtMeta, EXT_FILES, computeExtBuild};
})();
