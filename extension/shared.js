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

  globalThis.RemiDexShared = {b64ToBytes, bytesToB64, isBinaryType, looksCfChallenge};
})();
