const isFirefoxApi = typeof globalThis.browser !== "undefined";
const api = isFirefoxApi ? globalThis.browser : globalThis.chrome;

function storageGet(defaults) {
  if (isFirefoxApi) return api.storage.local.get(defaults);
  return new Promise((resolve) => api.storage.local.get(defaults, resolve));
}

function sendPing() {
  if (isFirefoxApi) return api.runtime.sendMessage({ type: "PING" });
  return new Promise((resolve) => api.runtime.sendMessage({ type: "PING" }, resolve));
}

document.addEventListener("DOMContentLoaded", () => {
  const statusEl = document.getElementById("status");
  const enabledEl = document.getElementById("enabled");
  const autoSubmitEl = document.getElementById("autoSubmit");
  const autoSubmitPwdEl = document.getElementById("autoSubmitPassword");
  const extIdEl = document.getElementById("extId");
  const copyBtn = document.getElementById("copyId");
  const chromePairBox = document.getElementById("chromePairBox");
  const firefoxPairBox = document.getElementById("firefoxPairBox");

  if (isFirefoxApi) {
    chromePairBox.style.display = "none";
    firefoxPairBox.style.display = "block";
  } else {
    extIdEl.textContent = api.runtime.id;
    copyBtn.addEventListener("click", async () => {
      await navigator.clipboard.writeText(api.runtime.id);
      copyBtn.textContent = "Copied!";
      setTimeout(() => { copyBtn.textContent = "Copy Extension ID"; }, 1500);
    });
  }

  storageGet({ enabled: true, autoSubmit: true, autoSubmitPassword: false }).then((stored) => {
    enabledEl.checked = stored.enabled;
    autoSubmitEl.checked = stored.autoSubmit;
    autoSubmitPwdEl.checked = stored.autoSubmitPassword;
  });

  enabledEl.addEventListener("change", () => {
    api.storage.local.set({ enabled: enabledEl.checked });
  });
  autoSubmitEl.addEventListener("change", () => {
    api.storage.local.set({ autoSubmit: autoSubmitEl.checked });
  });
  autoSubmitPwdEl.addEventListener("change", () => {
    api.storage.local.set({ autoSubmitPassword: autoSubmitPwdEl.checked });
  });

  sendPing().then((resp) => {
    if (resp && resp.ok) {
      statusEl.className = "status ok";
      statusEl.textContent = `Connected to OpenAuth ${resp.version || ""} (${resp.accounts} accounts)`;
    } else {
      statusEl.className = "status err";
      const err = (resp && resp.error) ? resp.error : "Not paired or OpenAuth closed";
      statusEl.textContent = `Disconnected: ${err}`;
    }
  });
});
