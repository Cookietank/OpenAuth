<div align="center">

# 🛡️ OpenAuth
**The Modular Desktop Authenticator for Windows & macOS**

[![OS](https://img.shields.io/badge/OS-Windows%20%7C%20macOS-blue?style=flat-square&logo=windows)](https://github.com/cookietank/OpenAuth)
[![Python](https://img.shields.io/badge/Python-3.10+-yellow?style=flat-square&logo=python)](https://www.python.org/)
[![Release](https://img.shields.io/badge/Release-v1.0.0-success?style=flat-square)](https://github.com/cookietank/OpenAuth/releases/latest)

OpenAuth is a fast, modular desktop 2FA/MFA authenticator built for Microsoft Entra ID / Azure AD and standard OATH TOTP accounts. It replaces phone-checking friction with zero-touch browser autofill, OS accessibility automation, and global hotkeys.

[Download Windows (.exe)](https://github.com/cookietank/OpenAuth/releases/latest) • [Download macOS (.dmg)](https://github.com/cookietank/OpenAuth/releases/latest) • [Browser Extensions](https://github.com/cookietank/OpenAuth/releases/latest) • [Report a Bug](../../issues)

</div>

---

## 🚀 Quick Install

### 🪟 Windows
1. Download **`OpenAuth_v1.0.0_win.exe`** from [Releases](https://github.com/cookietank/OpenAuth/releases/latest).
2. Place it anywhere (portable single executable — no installer required) and double-click to run.
   - *SmartScreen prompt on first launch:* click **More info** → **Run anyway**.

### 🍏 macOS
1. Download **`OpenAuth_v1.0.0_macOS.dmg`** from [Releases](https://github.com/cookietank/OpenAuth/releases/latest).
2. Open the `.dmg` and drag **OpenAuth** into **Applications**.
   - *Gatekeeper prompt on first launch:* click **Done**, then open **System Settings → Privacy & Security → Open Anyway**.
   - *Permissions:* Grant **Accessibility** for global hotkeys/auto-login, and **Screen Recording** if you use Screen QR Scanning (optional — Upload QR Image & Manual Entry work without it).

> Every release includes **`SHA256SUMS.txt`** so you can verify downloads locally and OpenAuth verifies updates automatically.

---

## ✨ Core Features & Security

* 🔒 **Native OS Credential Storage:** 2FA secrets are stored in the **Windows Credential Vault** or **macOS Keychain** via `keyring` (never plain text; legacy macOS `secrets.dat` files migrate automatically).
* ☁️ **Verified Auto-Updates:** Checks GitHub Releases on startup and verifies `SHA256SUMS.txt` via SHA-256 before swapping executables.
* ⏱️ **Full RFC 6238 TOTP:** Supports `SHA1`, `SHA256`, `SHA512`, 6/7/8-digit codes, and custom intervals, with a live color-coded countdown bar (amber `<= 10s`, red `<= 5s`).
* 📜 **Scrollable & Reorderable:** Smooth scrollable account list with drag-to-reorder (`≡`), **Privacy Blur Mode** (hover to reveal), and **NTP Clock-Drift Protection**.
* 🪶 **Background & Single-Instance:** Minimizes to System Tray / macOS Menu Bar; launching a second instance brings the running window to front.
* 🧩 **Live Plugin Toggling:** Enable or disable modules in **Settings** immediately without restarting.

---

## 🤖 Smart Auto-Login (3-Tier Architecture)

OpenAuth uses three tiers so login automation works reliably without fragile fixed sleeps:

1. **Tier 1 — Zero-Touch Browser Extension (Chrome, Edge & Firefox):**
   - Uses an event-driven `MutationObserver` over OS-authenticated Native Messaging (zero open network ports).
   - Handles Microsoft Entra ID push-approval screens, *"We're struggling to verify your identity"* / skipped screens, verification-button enablement delays, and optional **Auto-Submit Autofilled Password** (off by default in the extension popup).
   - **Chrome / Edge Setup:** Download & extract `OpenAuth_v1.0.0_chrome_edge_ext.zip` (or load [browser_extension/](file:///c:/Projects/open-auth/browser_extension/manifest.json)) in `chrome://extensions` with **Developer Mode** on → open popup → **Copy Extension ID** → paste in OpenAuth **Settings → Advanced → Pair Chrome/Edge**.
   - **Firefox Setup:** Open `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on** → select `manifest.json` in [browser_extension_firefox/](file:///c:/Projects/open-auth/browser_extension_firefox/manifest.json) (or install `OpenAuth_v1.0.0_firefox_ext.xpi`) → click **Pair Firefox** in OpenAuth **Settings → Advanced**.

2. **Tier 2 — OS Accessibility Tree (`Ctrl+Alt+Q`):**
   - Inspects the active window via Windows UI Automation (`uiautomation`) or macOS Accessibility (`AXUIElement`) to locate and submit verification fields directly.

3. **Tier 3 — Legacy Keystroke Macro Fallback (RDP / Citrix Safe):**
   - If neither the extension nor UIA/AX recognizes the window (such as pixel-only RDP/Citrix sessions), OpenAuth falls back cleanly to the classic `Tab` / `Enter` keystroke macro. You can also lock **Auto-Login Mode** to **Legacy Macro Only** in Settings.

---

## 🧩 Other Modules

* **⌨️ Copy Code to Clipboard (`Ctrl+Alt+C`):** Copies your primary code globally (or types & presses `Enter` with Auto-Paste enabled) with an automatic **3-second rollover guard** so you never paste an expiring code.
* **📱 Tailscale Phone Sync:** Hosts a local HTTP endpoint bound strictly to your Tailscale `100.64.0.0/10` IP (or `127.0.0.1` fallback — never `0.0.0.0`) with constant-time Bearer token auth and rate limiting.
  <details>
  <summary><b>Android Quick-Settings Setup (HTTP Request Shortcuts)</b></summary>

  1. Enable **Tailscale Phone Sync** in **Settings → Advanced** and copy your **Secret API Token**.
  2. Install [HTTP Request Shortcuts](https://play.google.com/store/apps/details?id=ch.rmy.android.http_shortcuts) on Android.
  3. Create a `GET` shortcut to `http://<YOUR_TAILSCALE_IP>:<PORT>` with header `Authorization: Bearer <YOUR_API_TOKEN>`.
  4. In **Scripting → On Success**, add:
     ```javascript
     copyToClipboard(response.body);
     showToast("Copied: " + response.body);
     ```
  </details>
* **📸 Account Provisioning:** Screen QR Scanner, QR Image Upload (supports multiple QRs per image), and Manual Secret / `otpauth://` URI entry.
* **📡 Local Broadcaster:** Sends active account codes over local UDP (`127.0.0.1:50000+`) on epoch rollover.
* **🎒 Backup & Export / Uninstall:** View/copy raw `otpauth://` URIs after a security prompt, or wipe all keys, config, and startup entries via **Settings → Advanced → Factory Reset / Uninstall** (or `OpenAuth.exe --uninstall`).

---

## 🧑‍💻 Developer Guide

**Setup clean environment:**
```bash
python -m venv .venv
.venv\Scripts\activate      # Windows
# source .venv/bin/activate # macOS
pip install -r requirements.txt
```

**Run from source & run tests:**
```bash
python app.py
python -m unittest discover -s tests -v
```

**Build Windows `.exe` locally:**
```bash
pip install pyinstaller
pyinstaller --noupx --noconsole --onefile --name "OpenAuth" --icon=plugins/icon.ico --add-data "plugins/*;plugins" --collect-all pyzbar --hidden-import keyring.backends.Windows --hidden-import PIL._tkinter_finder --hidden-import uiautomation --hidden-import comtypes --hidden-import nmh_host --hidden-import plugins.smart_uia --exclude-module numpy --exclude-module pandas --exclude-module matplotlib --exclude-module scipy --exclude-module IPython --exclude-module pytest app.py
```

**Automated Multi-Platform Releases:**  
Pushing a `v*` tag (e.g. `git tag v1.0.0 && git push origin v1.0.0`, or using `openauth_dev.bat` option `[9]`) triggers [release.yml](file:///c:/Projects/open-auth/.github/workflows/release.yml) to run tests, build Windows `.exe` + macOS `.dmg` + Chrome/Edge `.zip` + Firefox `.xpi`, generate `SHA256SUMS.txt`, and publish the GitHub Release.

---

## ❓ FAQ

**Q: Does OpenAuth require an internet connection?**  
**A:** No. TOTP generation is offline math based on your system clock. Internet is only used for optional auto-update checks and NTP clock-drift warnings.

**Q: Where are settings and secrets stored?**  
**A:** Config and rotated logs (`openauth.log`) live in `%APPDATA%\OpenAuth\` (Windows) or `~/Library/Application Support/OpenAuth/` (macOS). 2FA secrets are stored exclusively in the OS Credential Vault / Keychain.

**Q: How do I report a bug?**  
**A:** Go to **Settings → General → Report an Issue / Bug** to copy a pre-filled template and open your log folder for [GitHub Issues](https://github.com/cookietank/OpenAuth/issues).
