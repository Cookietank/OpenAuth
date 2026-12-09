(() => {
  const isFirefoxApi = typeof globalThis.browser !== "undefined";
  const api = isFirefoxApi ? globalThis.browser : globalThis.chrome;

  const clickedElements = new WeakSet();
  const filledInputs = new WeakSet();
  const submittedPasswords = new WeakSet();
  const watchedPasswords = new WeakSet();

  let inFlight = false;
  let settings = { enabled: true, autoSubmit: true, autoSubmitPassword: false };

  function storageGet(defaults) {
    if (isFirefoxApi) {
      return api.storage.local.get(defaults);
    }
    return new Promise((resolve) => api.storage.local.get(defaults, resolve));
  }

  function sendRuntimeMessage(payload) {
    if (isFirefoxApi) {
      return api.runtime.sendMessage(payload);
    }
    return new Promise((resolve) => api.runtime.sendMessage(payload, resolve));
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function isButtonEnabled(btn) {
    if (!btn || !isVisible(btn)) return false;
    if (btn.disabled) return false;
    if (btn.getAttribute("aria-disabled") === "true") return false;
    return true;
  }

  function hasErrorBanner() {
    const errSelectors = [
      "#otcError",
      "#passwordError",
      "#usernameError",
      "#idDiv_SAOTCC_ErrorMsg_OTC",
      ".alert-error",
      "[role='alert']"
    ];
    for (const sel of errSelectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (!isVisible(el)) continue;
        const txt = (el.textContent || "").toLowerCase();
        if (
          txt.includes("invalid") ||
          txt.includes("incorrect") ||
          txt.includes("didn't match") ||
          txt.includes("expired") ||
          txt.includes("wrong password") ||
          txt.includes("too many") ||
          txt.includes("try again")
        ) {
          return true;
        }
      }
    }
    return false;
  }

  function isSpinnerActive() {
    const spinners = document.querySelectorAll(".progress, [role='progressbar']");
    for (const sp of spinners) {
      if (isVisible(sp)) return true;
    }
    return false;
  }

  function setNativeValue(input, value) {
    input.focus();
    const descriptor = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    if (descriptor && descriptor.set) {
      descriptor.set.call(input, value);
    } else {
      input.value = value;
    }
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    input.dispatchEvent(new KeyboardEvent("keyup", { key: "0", bubbles: true }));
    input.dispatchEvent(new Event("blur", { bubbles: true }));
    input.focus();
  }

  function getAccountHint() {
    const el = document.querySelector("#displayName, input[name='loginfmt']");
    if (!el) return "";
    return (el.value || el.textContent || "").trim();
  }

  function findSubmitButton(inputEl) {
    const direct = document.querySelector(
      "#idSubmit_SAOTCC_Continue, #idSIButton9, input[type='submit'], button[type='submit']"
    );
    if (direct && isVisible(direct)) return direct;

    const scope = (inputEl && inputEl.closest("form")) || document;
    const candidates = scope.querySelectorAll("button, input[type='button'], input[type='submit']");
    for (const btn of candidates) {
      if (!isVisible(btn)) continue;
      const label = (btn.value || btn.textContent || "").trim();
      if (/^(verify|sign in|next|continue|submit)$/i.test(label)) {
        return btn;
      }
    }
    return null;
  }

  async function waitForEnabledSubmit(inputEl, maxWaitMs = 1500) {
    const start = Date.now();
    while (Date.now() - start < maxWaitMs) {
      const btn = findSubmitButton(inputEl);
      if (isButtonEnabled(btn)) {
        return btn;
      }
      await sleep(50);
    }
    return findSubmitButton(inputEl);
  }

  async function fillAndVerifyOtp(otpInput, code) {
    setNativeValue(otpInput, code);
    if (!settings.autoSubmit) return;

    await sleep(150);
    const submitBtn = await waitForEnabledSubmit(otpInput, 1500);
    if (submitBtn && isVisible(submitBtn)) {
      submitBtn.click();
    } else if (otpInput.form && typeof otpInput.form.requestSubmit === "function") {
      otpInput.form.requestSubmit();
    }

    // 1-shot verification retry if Knockout swallowed the first click
    await sleep(800);
    if (
      otpInput.isConnected &&
      isVisible(otpInput) &&
      otpInput.value.trim() === code &&
      !hasErrorBanner() &&
      !isSpinnerActive()
    ) {
      const retryBtn = await waitForEnabledSubmit(otpInput, 800);
      if (retryBtn && isButtonEnabled(retryBtn)) {
        retryBtn.click();
      }
      otpInput.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
      otpInput.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    }
  }

  function findOtpInput() {
    const candidates = document.querySelectorAll(
      "input[name='otc'], input#idTxtBx_SAOTCC_OTC, input[autocomplete='one-time-code'], input[aria-label*='code' i][maxlength='6'], input[aria-label*='code' i][maxlength='8']"
    );
    for (const el of candidates) {
      if (isVisible(el)) return el;
    }
    return null;
  }

  function findOtpMethodButton() {
    const direct = document.querySelector(
      "[data-value='PhoneAppOTP'], [data-value='OneWayOTP'], #idDiv_SAOTCS_Proofs [data-value*='OTP' i]"
    );
    if (direct && isVisible(direct)) return direct;

    const containers = document.querySelectorAll("#idDiv_SAOTCS_Proofs, .table, [role='list'], main, form");
    for (const container of containers) {
      for (const el of container.querySelectorAll("[role='button'], button, a, .tile, div[data-value]")) {
        if (!isVisible(el)) continue;
        const txt = (el.textContent || "").trim();
        if (/approve a request/i.test(txt)) continue;
        if (/use a verification code|enter a verification code|enter code from.*authenticator/i.test(txt)) {
          return el;
        }
      }
    }
    return null;
  }

  function findAlternativeSignInLink() {
    const direct = document.querySelector(
      "#signInAnotherWay, #idA_SAOTCS_Trouble, a[id*='signInAnotherWay' i], a[data-bind*='anotherWay']"
    );
    if (direct && isVisible(direct)) return direct;

    for (const el of document.querySelectorAll("a, button")) {
      if (!isVisible(el)) continue;
      const txt = (el.textContent || "").trim();
      if (/sign in another way|i can't use my.*app right now|other ways to sign in|try another way|use a verification code instead/i.test(txt)) {
        return el;
      }
    }
    return null;
  }

  function hasAutofillValue(pwdInput) {
    if (pwdInput.value && pwdInput.value.length > 0) return true;
    try {
      return pwdInput.matches(":autofill") || pwdInput.matches(":-webkit-autofill");
    } catch (_err) {
      return false;
    }
  }

  async function tryAutoSubmitPassword(pwdInput) {
    if (!settings.autoSubmitPassword || !pwdInput || submittedPasswords.has(pwdInput)) return;
    if (!isVisible(pwdInput) || hasErrorBanner() || !hasAutofillValue(pwdInput)) return;

    submittedPasswords.add(pwdInput);
    await sleep(200);
    if (hasErrorBanner() || !isVisible(pwdInput) || !hasAutofillValue(pwdInput)) return;

    const btn = await waitForEnabledSubmit(pwdInput, 1200);
    if (btn && isButtonEnabled(btn)) {
      btn.click();
    }
  }

  function watchPasswordInput(pwdInput) {
    if (!pwdInput || watchedPasswords.has(pwdInput)) return;
    watchedPasswords.add(pwdInput);

    const check = () => tryAutoSubmitPassword(pwdInput);
    pwdInput.addEventListener("input", check, { passive: true });
    pwdInput.addEventListener("change", check, { passive: true });
    pwdInput.addEventListener("animationstart", check, { passive: true });
    setTimeout(check, 350);
  }

  async function processDom() {
    if (!settings.enabled || inFlight || hasErrorBanner()) return;

    // 1. Optional: Autofilled Password Auto-Submit
    if (settings.autoSubmitPassword) {
      const pwdInput = document.querySelector("input[name='passwd'], input[type='password']");
      if (pwdInput && isVisible(pwdInput)) {
        watchPasswordInput(pwdInput);
        if (hasAutofillValue(pwdInput) && !submittedPasswords.has(pwdInput)) {
          tryAutoSubmitPassword(pwdInput);
          return;
        }
      }
    }

    // 2. OTP Input Screen
    const otpInput = findOtpInput();
    if (otpInput && !filledInputs.has(otpInput) && !otpInput.value.trim()) {
      filledInputs.add(otpInput);
      inFlight = true;
      try {
        const resp = await sendRuntimeMessage({
          type: "REQUEST_TOTP",
          origin: window.location.origin,
          account_hint: getAccountHint(),
          wait_if_expiring_secs: 3
        });
        if (resp && resp.ok && resp.code) {
          await fillAndVerifyOtp(otpInput, resp.code);
        }
      } finally {
        inFlight = false;
      }
      return;
    }

    // 3. Method Picker Screen ("Use a verification code" — also handles "We're struggling to verify" jump)
    const otpMethodBtn = findOtpMethodButton();
    if (otpMethodBtn && !clickedElements.has(otpMethodBtn)) {
      clickedElements.add(otpMethodBtn);
      otpMethodBtn.click();
      return;
    }

    // 4. Push Approval / Trouble Screen ("Sign in another way")
    const anotherWayLink = findAlternativeSignInLink();
    if (anotherWayLink && !clickedElements.has(anotherWayLink)) {
      clickedElements.add(anotherWayLink);
      anotherWayLink.click();
    }
  }

  storageGet({ enabled: true, autoSubmit: true, autoSubmitPassword: false }).then((stored) => {
    settings = stored;
    if (!settings.enabled) return;

    const observer = new MutationObserver(() => {
      processDom();
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
    processDom();
  });

  api.storage.onChanged.addListener((changes, areaName) => {
    if (areaName !== "local") return;
    if (changes.enabled) settings.enabled = changes.enabled.newValue;
    if (changes.autoSubmit) settings.autoSubmit = changes.autoSubmit.newValue;
    if (changes.autoSubmitPassword) settings.autoSubmitPassword = changes.autoSubmitPassword.newValue;
  });
})();
