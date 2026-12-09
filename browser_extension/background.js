const HOST_NAME = "com.cookietank.openauth";
const isFirefoxApi = typeof globalThis.browser !== "undefined";
const api = isFirefoxApi ? globalThis.browser : globalThis.chrome;

api.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || !msg.type) {
    if (isFirefoxApi) {
      return Promise.resolve({ ok: false, error: "invalid_message" });
    }
    sendResponse({ ok: false, error: "invalid_message" });
    return false;
  }

  if (isFirefoxApi) {
    return api.runtime.sendNativeMessage(HOST_NAME, msg).catch((err) => ({
      ok: false,
      error: (err && err.message) ? err.message : String(err || "native_messaging_error"),
    }));
  }

  api.runtime.sendNativeMessage(HOST_NAME, msg, (response) => {
    if (api.runtime.lastError) {
      sendResponse({ ok: false, error: api.runtime.lastError.message });
      return;
    }
    sendResponse(response || { ok: false, error: "empty_response" });
  });

  return true;
});
