import datetime
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk
import tkinter.messagebox as messagebox
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from PIL import Image, ImageDraw, ImageTk

from core import StandardAuthAccount
from nmh_host import (
    DEFAULT_ALLOWED_ORIGINS,
    install_firefox_native_messaging_host,
    install_native_messaging_host,
)
from plugin_manager import PluginManager

# --- Core Plugins ---
from plugins.qr_scanner import ScreenQRScannerPlugin
from plugins.manual_entry import ManualEntryPlugin
from plugins.tray_icon import TrayIconPlugin
from plugins.tutorial import TutorialPlugin

# --- Toggleable Plugins ---
from plugins.backup_export import BackupExportPlugin
from plugins.secure_storage import SecureStoragePlugin
from plugins.broadcaster import LocalBroadcasterPlugin
from plugins.auto_login import AutoLoginPlugin
from plugins.virtual_yubikey import VirtualYubiKeyPlugin
from plugins.tailscale_sync import TailscaleSyncPlugin

APP_VERSION = "v1.0.0"
GITHUB_REPO = "cookietank/OpenAuth"

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    import winreg

IPC_PORT = 50052
IPC_SHOW_MSG = b"OPENAUTH_SHOW\n"
IPC_OK_MSG = b"OPENAUTH_OK\n"
LOG_MAX_BYTES = 1_048_576  # 1 MB


def parse_sha256_sums(text):
    """Parse sha256sum-style text into a {filename: lower_hex} dict."""
    sums = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^([a-fA-F0-9]{64})\s+\*?(.+)$", line)
        if match:
            digest, filename = match.group(1).lower(), os.path.basename(match.group(2).strip())
            sums[filename] = digest
    return sums


def format_code(code):
    """Format a 6-8 digit TOTP code with a center space for readability."""
    mid = len(code) // 2
    return f"{code[:mid]} {code[mid:]}" if mid > 0 else code


def is_origin_allowed(origin, accounts, extra_allowed=None):
    """Validate that an origin hostname is in built-in, user-approved, or account domains."""
    if not origin:
        return False
    host = (urllib.parse.urlparse(origin).hostname or "").lower()
    if not host:
        return False

    allowed = set(DEFAULT_ALLOWED_ORIGINS)
    if extra_allowed:
        for item in extra_allowed:
            clean = item.strip().lower()
            if clean:
                allowed.add(clean)

    for domain in allowed:
        if host == domain or host.endswith("." + domain):
            return True

    for acc in accounts:
        if "@" in acc.name:
            acc_domain = acc.name.split("@", 1)[1].strip().lower()
            if acc_domain and (host == acc_domain or host.endswith("." + acc_domain)):
                return True
        issuer = (acc.issuer or "").strip().lower()
        if issuer and len(issuer) >= 3 and issuer in host:
            return True

    return False


def select_account_for_request(accounts, origin="", account_hint=""):
    """Pick the best matching account by username hint, then origin/issuer, else primary."""
    if not accounts:
        return None

    hint = (account_hint or "").strip().lower()
    if hint:
        for acc in accounts:
            if acc.name.lower() == hint:
                return acc
        for acc in accounts:
            if hint in acc.name.lower():
                return acc

    host = (urllib.parse.urlparse(origin).hostname or "").lower()
    if host:
        for acc in accounts:
            if "@" in acc.name:
                acc_domain = acc.name.split("@", 1)[1].strip().lower()
                if acc_domain and (host == acc_domain or host.endswith("." + acc_domain)):
                    return acc
        for acc in accounts:
            issuer = (acc.issuer or "").strip().lower()
            if issuer and len(issuer) >= 3 and issuer in host:
                return acc

    return accounts[0]


def handle_ipc_json_request(req, expected_token, accounts, allowed_origins=None, version=APP_VERSION):
    """Handle JSON IPC requests from the Native Messaging Host."""
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid_request"}

    req_type = req.get("type")
    if req_type == "PING":
        return {"ok": True, "version": version, "accounts": len(accounts)}

    if req_type == "REQUEST_TOTP":
        provided_token = str(req.get("ipc_token", ""))
        if not expected_token or not hmac.compare_digest(provided_token, expected_token):
            return {"ok": False, "error": "unauthorized"}

        origin = str(req.get("origin", ""))
        if not is_origin_allowed(origin, accounts, allowed_origins):
            return {"ok": False, "error": "origin_not_allowed"}

        account_hint = str(req.get("account_hint", ""))
        acc = select_account_for_request(accounts, origin=origin, account_hint=account_hint)
        if acc is None:
            return {"ok": False, "error": "no_accounts"}

        try:
            wait_secs = min(max(0.0, float(req.get("wait_if_expiring_secs", 3.0))), 5.0)
        except (TypeError, ValueError):
            wait_secs = 3.0

        rem_precise = acc.get_precise_time_remaining()
        if rem_precise <= wait_secs:
            time.sleep(max(0.1, rem_precise + 0.15))

        return {
            "ok": True,
            "code": acc.get_current_code(),
            "account": f"{acc.issuer} - {acc.name}",
            "valid_for_secs": acc.get_time_remaining(),
        }

    return {"ok": False, "error": "unknown_request"}


def acquire_single_instance_socket(port=IPC_PORT):
    """Bind localhost IPC port. If already bound, signal existing instance and return None."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if IS_WIN and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        except OSError:
            pass
    try:
        srv.bind(("127.0.0.1", port))
        srv.listen(5)
        return srv
    except OSError:
        try:
            srv.close()
        except OSError:
            pass
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0) as client:
                client.sendall(IPC_SHOW_MSG)
                client.recv(64)
        except OSError:
            pass
        return None


if IS_WIN:
    APPDATA_DIR = os.path.join(os.getenv('APPDATA', ''), 'OpenAuth')
elif IS_MAC:
    APPDATA_DIR = os.path.expanduser('~/Library/Application Support/OpenAuth')
else:
    APPDATA_DIR = os.path.abspath('OpenAuth_Data')

CONFIG_FILE = os.path.join(APPDATA_DIR, "app_config.json")
LOG_FILE = os.path.join(APPDATA_DIR, "openauth.log")


class _SharedLogFile:
    def __init__(self, filename):
        self.lock = threading.Lock()
        if os.path.exists(filename) and os.path.getsize(filename) > LOG_MAX_BYTES:
            backup = f"{filename}.1"
            try:
                os.replace(filename, backup)
            except OSError:
                pass
        self._file = open(filename, "a", encoding="utf-8")

    def write(self, message):
        with self.lock:
            if self._file and not self._file.closed:
                self._file.write(message)
                self._file.flush()

    def flush(self):
        with self.lock:
            if self._file and not self._file.closed:
                self._file.flush()

    def close(self):
        with self.lock:
            if self._file and not self._file.closed:
                self._file.close()


class SafeLogger:
    def __init__(self, shared_log, is_stdout=True):
        self.terminal = sys.stdout if is_stdout else sys.stderr
        self.shared_log = shared_log

    def write(self, message):
        if self.terminal:
            try:
                self.terminal.write(message)
            except Exception:
                pass
        if self.shared_log:
            try:
                self.shared_log.write(message)
            except Exception:
                pass

    def flush(self):
        if self.terminal:
            try:
                self.terminal.flush()
            except Exception:
                pass
        if self.shared_log:
            try:
                self.shared_log.flush()
            except Exception:
                pass

    def close(self):
        if self.shared_log:
            try:
                self.shared_log.close()
            except Exception:
                pass


def setup_logging():
    os.makedirs(APPDATA_DIR, exist_ok=True)
    shared = _SharedLogFile(LOG_FILE)
    shared.write(f"\n\n[{datetime.datetime.now()}] === NEW OPENAUTH SESSION ({APP_VERSION}) ===\n")
    sys.stdout = SafeLogger(shared, is_stdout=True)
    sys.stderr = SafeLogger(shared, is_stdout=False)
    return shared


def perform_cli_uninstall():
    try:
        import keyring
        keyring.delete_password("ModularDesktopAuthenticator", "TOTP_Secrets")
    except Exception:
        pass

    if IS_WIN:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_ALL_ACCESS,
            ) as key:
                winreg.DeleteValue(key, "OpenAuth")
        except Exception:
            pass
        vbs_path = os.path.join(
            os.getenv('APPDATA', ''),
            r'Microsoft\Windows\Start Menu\Programs\Startup\OpenAuth.vbs',
        )
        if os.path.exists(vbs_path):
            try:
                os.remove(vbs_path)
            except OSError:
                pass
    elif IS_MAC:
        plist_path = os.path.expanduser('~/Library/LaunchAgents/com.cookietank.openauth.plist')
        if os.path.exists(plist_path):
            try:
                os.remove(plist_path)
            except OSError:
                pass

    if os.path.exists(APPDATA_DIR):
        shutil.rmtree(APPDATA_DIR, ignore_errors=True)

    root = tk.Tk()
    root.withdraw()
    messagebox.showinfo(
        "Uninstall Complete",
        "OpenAuth has been completely removed from your system.\n\nYou can now safely delete the executable.",
    )
    sys.exit(0)


CORE_PLUGINS = {
    "Tray Icon": TrayIconPlugin,
    "Screen QR Scanner": ScreenQRScannerPlugin,
    "Manual Entry": ManualEntryPlugin,
    "Tutorial": TutorialPlugin,
}

TOGGLEABLE_PLUGINS = {
    "Backup & Export": BackupExportPlugin,
    "Copy Code to Clipboard": VirtualYubiKeyPlugin,
    "Auto-Login": AutoLoginPlugin,
    "Local Broadcaster": LocalBroadcasterPlugin,
    "Tailscale Phone Sync": TailscaleSyncPlugin,
}

PLUGIN_DESCRIPTIONS = {
    "Backup & Export": "Allows you to securely view and export your raw 2FA secrets to backup in a password manager.",
    "Copy Code to Clipboard": "Provides a global keyboard shortcut to instantly copy (or paste) your primary code.",
    "Auto-Login": "Uses an automated keystroke macro to automatically navigate the Microsoft login screen, pasting the current code and handling login for you.",
    "Local Broadcaster": "Broadcasts codes over local UDP for external app integration.",
    "Tailscale Phone Sync": "Hosts a secure API to send codes instantly to your phone via Tailscale VPN.",
}


class ToolTip:
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tw = None
        self.widget.bind("<Enter>", self.enter)
        self.widget.bind("<Leave>", self.leave)

    def enter(self, event=None):
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + 25
        self.tw = tk.Toplevel(self.widget)
        self.tw.wm_overrideredirect(True)
        self.tw.wm_geometry(f"+{x}+{y}")
        self.tw.attributes("-topmost", True)

        label = tk.Label(
            self.tw,
            text=self.text,
            justify='left',
            background="#2d2d2d",
            foreground="white",
            relief='solid',
            borderwidth=1,
            font=("tahoma", "9", "normal"),
            padx=8,
            pady=4,
        )
        label.pack(ipadx=1)

    def leave(self, event=None):
        if self.tw:
            self.tw.destroy()
            self.tw = None


class DesktopAuthenticator:
    def __init__(self, root, instance_socket=None):
        self.root = root
        self._instance_socket = instance_socket
        self._ipc_running = True
        self.root.title("OpenAuth")
        self.root.minsize(420, 180)
        self.root.attributes("-topmost", True)
        self.settings_window = None

        # Ephemeral Clipboard Trackers
        self._clipboard_timer_id = None
        self._original_clipboard = None

        if "--tray" in sys.argv:
            self.root.withdraw()

        self.accounts = []
        self.update_job = None
        self._last_title_rem = None
        self.account_ui_hooks = []
        self.tick_hooks = []

        self.config = {
            "version": "v0.0.0",
            "show_tutorial": True,
            "auto_update": True,
            "start_on_boot": False,
            "understood_tray": False,
            "privacy_mode": False,
            "theme": "Automatic",
            "plugins": {
                "Backup & Export": True,
                "Copy Code to Clipboard": True,
                "Auto-Login": True,
                "Local Broadcaster": False,
                "Tailscale Phone Sync": False,
            },
            "hotkeys": {
                "Copy Code to Clipboard": "ctrl+alt+c",
                "Auto-Login": "ctrl+alt+q",
                "auto_paste": False,
                "auto_login_mode": "smart",
                "auto_login_delay": 0.8,
                "auto_login_ways": 2,
            },
            "browser_extension": {
                "extension_id": "",
                "allowed_origins": [],
            },
            "tailscale": {
                "port": 50051,
                "bind_host": "auto",
                "api_token": "",
            },
        }
        os.makedirs(APPDATA_DIR, exist_ok=True)
        self._ipc_token = secrets.token_hex(16)
        self._write_ipc_token()
        self.load_config()
        self.apply_theme_colors()

        try:
            self.tk_icon = ImageTk.PhotoImage(self.get_icon_image())
            self.root.iconphoto(True, self.tk_icon)
        except Exception:
            pass

        self.root.protocol("WM_DELETE_WINDOW", self.send_to_tray)

        self.toolbar = tk.Frame(root, bd=1, relief=tk.RAISED, bg=self.colors['bg'])
        self.toolbar.pack(side=tk.TOP, fill=tk.X)

        self.auth_menu_btn = ttk.Menubutton(self.toolbar, text="➕ Add Auth Key")
        self.auth_menu = tk.Menu(self.auth_menu_btn, tearoff=0, bg=self.colors['frame_bg'], fg=self.colors['fg'])
        self.auth_menu_btn.configure(menu=self.auth_menu)
        self.auth_menu_btn.pack(side=tk.LEFT, padx=5, pady=2)

        self.add_toolbar_action("Quit", self.quit_app_prompt, side=tk.RIGHT)
        self.add_toolbar_action("Settings", self.open_settings, side=tk.RIGHT)

        self.main_frame = tk.Frame(root, bg=self.colors['bg'])
        self.main_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # Scrollable accounts list
        self.accounts_canvas = tk.Canvas(self.main_frame, bg=self.colors['bg'], highlightthickness=0)
        self.accounts_scrollbar = ttk.Scrollbar(self.main_frame, orient="vertical", command=self.accounts_canvas.yview)
        self.accounts_container = tk.Frame(self.accounts_canvas, bg=self.colors['bg'])
        self._canvas_window_id = self.accounts_canvas.create_window((0, 0), window=self.accounts_container, anchor="nw")

        self.accounts_container.bind(
            "<Configure>",
            lambda e: self.accounts_canvas.configure(scrollregion=self.accounts_canvas.bbox("all")),
        )
        self.accounts_canvas.bind(
            "<Configure>",
            lambda e: self.accounts_canvas.itemconfig(self._canvas_window_id, width=e.width),
        )
        self.accounts_canvas.configure(yscrollcommand=self.accounts_scrollbar.set)
        self.accounts_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.accounts_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self._bind_mousewheel()

        if IS_MAC:
            try:
                urllib.request.getproxies()
            except Exception:
                pass

        self.plugin_manager = PluginManager(self)
        self.load_plugins()

        self.update_codes()
        self.resize_main_window()

        if self._instance_socket is not None:
            threading.Thread(target=self._ipc_listener, daemon=True).start()

        if self.config.get("version") != APP_VERSION:
            self.config["version"] = APP_VERSION
            self.save_config()

            if self.config.get("start_on_boot", False):
                self.manage_startup(True)

            if self.config.get("show_tutorial", True):
                self.root.after(500, lambda: self.plugin_manager.broadcast('open_tutorial'))

        if getattr(sys, 'frozen', False) and self.config.get("auto_update", True):
            threading.Thread(target=self.check_for_updates, daemon=True).start()

        threading.Thread(target=self.check_time_drift, daemon=True).start()

    # =========================================================================
    # SINGLE-INSTANCE & NATIVE MESSAGING IPC
    # =========================================================================
    def _write_ipc_token(self):
        token_path = os.path.join(APPDATA_DIR, "ipc_token")
        tmp_path = f"{token_path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(self._ipc_token)
            os.replace(tmp_path, token_path)
            if not IS_WIN:
                os.chmod(token_path, 0o600)
        except OSError:
            pass

    def _ipc_listener(self):
        while self._ipc_running and self._instance_socket is not None:
            try:
                conn, _ = self._instance_socket.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_ipc_client, args=(conn,), daemon=True).start()

    def _handle_ipc_client(self, conn):
        try:
            with conn:
                conn.settimeout(2.0)
                chunks = []
                total = 0
                while total < 4096:
                    data = conn.recv(1024)
                    if not data:
                        break
                    chunks.append(data)
                    total += len(data)
                    if b"\n" in data:
                        break
                raw = b"".join(chunks).split(b"\n", 1)[0]
                if raw.startswith(b"OPENAUTH_SHOW"):
                    conn.sendall(IPC_OK_MSG)
                    self.root.after(0, self.bring_to_front)
                elif raw.lstrip().startswith(b"{"):
                    try:
                        req = json.loads(raw.decode("utf-8"))
                    except Exception:
                        req = None
                    allowed_extra = self.config.get("browser_extension", {}).get("allowed_origins", [])
                    resp = handle_ipc_json_request(
                        req,
                        self._ipc_token,
                        self.accounts,
                        allowed_origins=allowed_extra,
                        version=APP_VERSION,
                    )
                    conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
        except OSError:
            pass

    def bring_to_front(self):
        if self.root.state() == "withdrawn":
            for p in self.plugin_manager.plugins:
                if type(p).__name__ == "TrayIconPlugin":
                    p.restore_from_tray()
                    return
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.focus_force()

    # =========================================================================
    # MOUSEWHEEL SCROLLING
    # =========================================================================
    def _bind_mousewheel(self):
        def _on_mousewheel(event):
            if self.accounts_canvas.winfo_height() <= 1:
                return
            bbox = self.accounts_canvas.bbox("all")
            if not bbox or (bbox[3] - bbox[1]) <= self.accounts_canvas.winfo_height():
                return
            if IS_MAC:
                self.accounts_canvas.yview_scroll(int(-1 * event.delta), "units")
            else:
                self.accounts_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        self.root.bind("<MouseWheel>", _on_mousewheel)
        if not IS_MAC:
            self.root.bind("<Button-4>", lambda e: self.accounts_canvas.yview_scroll(-1, "units"))
            self.root.bind("<Button-5>", lambda e: self.accounts_canvas.yview_scroll(1, "units"))

    # =========================================================================
    # EPHEMERAL CLIPBOARD ENGINE
    # =========================================================================
    def copy_to_clipboard(self, text, revert_after_seconds=10):
        """Copies text, then securely reverts to the previous clipboard state after X seconds."""
        try:
            current_clip = self.root.clipboard_get()
            if not self._clipboard_timer_id:
                self._original_clipboard = current_clip
        except Exception:
            if not self._clipboard_timer_id:
                self._original_clipboard = None

        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()

        if self._clipboard_timer_id:
            self.root.after_cancel(self._clipboard_timer_id)

        def restore():
            try:
                if self.root.clipboard_get() == text:
                    self.root.clipboard_clear()
                    if self._original_clipboard:
                        self.root.clipboard_append(self._original_clipboard)
                    self.root.update()
            except Exception:
                pass
            self._clipboard_timer_id = None
            self._original_clipboard = None

        self._clipboard_timer_id = self.root.after(revert_after_seconds * 1000, restore)

    # =========================================================================
    def get_os_theme(self):
        if IS_WIN:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                ) as key:
                    val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                    return "Light" if val == 1 else "Dark"
            except Exception:
                return "Light"
        elif IS_MAC:
            try:
                out = subprocess.check_output(
                    ['defaults', 'read', '-g', 'AppleInterfaceStyle'],
                    stderr=subprocess.DEVNULL,
                )
                if out.strip() == b'Dark':
                    return "Dark"
            except Exception:
                pass
        return "Light"

    def send_to_tray(self):
        for p in self.plugin_manager.plugins:
            if type(p).__name__ == "TrayIconPlugin":
                p.minimize_to_tray()
                return
        self.force_quit_app()

    def quit_app_prompt(self):
        if messagebox.askyesno(
            "Quit OpenAuth",
            "Are you sure you want to quit OpenAuth?\n\nYou will not be able to use Hotkeys or Auto-Login while the application is closed.",
            parent=self.root,
        ):
            self.force_quit_app()

    def force_quit_app(self):
        self._ipc_running = False
        if self._instance_socket is not None:
            try:
                self._instance_socket.close()
            except OSError:
                pass
            self._instance_socket = None

        token_path = os.path.join(APPDATA_DIR, "ipc_token")
        if os.path.exists(token_path):
            try:
                os.remove(token_path)
            except OSError:
                pass

        if self.update_job is not None:
            self.root.after_cancel(self.update_job)
            self.update_job = None

        self.plugin_manager.teardown_all()
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def get_resource_path(self, relative_path):
        if hasattr(sys, '_MEIPASS'):
            return os.path.join(sys._MEIPASS, relative_path)
        return os.path.join(os.path.abspath("."), relative_path)

    def show_toast(self, message, duration=2500):
        if IS_MAC:
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    'on run argv\ndisplay notification (item 1 of argv) with title "OpenAuth"\nend run',
                    "--",
                    str(message),
                ],
                check=False,
            )
            return

        toast = tk.Toplevel(self.root)
        toast.overrideredirect(True)
        toast.attributes('-topmost', True)
        toast.configure(bg="#2d2d2d", bd=1, relief=tk.SOLID)

        lbl = tk.Label(toast, text=message, fg="white", bg="#2d2d2d", font=("Helvetica", 10), padx=15, pady=10)
        lbl.pack()

        self.root.update_idletasks()
        x = toast.winfo_screenwidth() - toast.winfo_width() - 20
        y = toast.winfo_screenheight() - toast.winfo_height() - 60
        toast.geometry(f"+{x}+{y}")

        self.root.after(duration, toast.destroy)

    def check_time_drift(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(3)
                client.sendto(b'\x1b' + 47 * b'\0', ('pool.ntp.org', 123))
                msg, _ = client.recvfrom(1024)
            ntp_time = struct.unpack("!12I", msg)[10] - 2208988800
            local_time = time.time()

            drift = abs(ntp_time - local_time)
            print(f"[*] System Clock NTP Drift: {drift:.2f} seconds")

            if drift > 15:
                warning_msg = (
                    "⚠️ CRITICAL WARNING: TIME DRIFT DETECTED ⚠️\n\n"
                    f"Your OS clock is out of sync by {drift:.0f} seconds.\n\n"
                    "2FA codes rely on mathematically perfect timing. If your clock is out of sync, "
                    "Microsoft and other services will completely REJECT your codes!\n\n"
                    "Please adjust your system date/time and click 'Sync Now' immediately."
                )
                self.root.after(0, lambda: messagebox.showwarning("Clock Out of Sync", warning_msg))
        except Exception as exc:
            print(f"NTP Time check failed or offline: {exc}")

    def resize_main_window(self):
        self.root.update_idletasks()
        num_accounts = len(self.accounts)
        base_height = 55
        acc_height = 128

        if num_accounts == 0:
            calc_height = 180
        else:
            calc_height = base_height + (min(num_accounts, 3) * acc_height) + 20

        self.root.geometry(f"500x{calc_height}")

    def trigger_backup_export(self):
        for p in self.plugin_manager.plugins:
            if type(p).__name__ == "BackupExportPlugin":
                p.open_export_ui()
                return
        messagebox.showerror("Error", "Backup & Export plugin is not enabled in the 'Plugins' tab!")

    # =========================================================================
    # AUTO-UPDATER (CHECKSUM VERIFIED)
    # =========================================================================
    def check_for_updates(self):
        try:
            url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
            req = urllib.request.Request(url, headers={'User-Agent': 'OpenAuth-Updater'})
            with urllib.request.urlopen(req, timeout=5) as response:
                data = json.loads(response.read().decode('utf-8'))

            latest_version = data.get('tag_name', '')
            if not latest_version:
                return

            def get_v_tuple(v_str):
                return tuple(map(int, re.findall(r'\d+', v_str)))

            if get_v_tuple(latest_version) <= get_v_tuple(APP_VERSION):
                return

            download_url = None
            asset_name = None
            checksum_url = None
            release_page = data.get('html_url', f"https://github.com/{GITHUB_REPO}/releases/latest")

            for asset in data.get('assets', []):
                name = asset.get('name', '')
                if name == "SHA256SUMS.txt":
                    checksum_url = asset.get('browser_download_url')
                elif IS_WIN and name.endswith('.exe') and download_url is None:
                    download_url = asset.get('browser_download_url')
                    asset_name = name
                elif IS_MAC and name.endswith('.dmg') and download_url is None:
                    download_url = asset.get('browser_download_url')
                    asset_name = name

            if IS_WIN and download_url:
                self.root.after(
                    0,
                    lambda: self.prompt_update(latest_version, download_url, asset_name, checksum_url),
                )
            elif IS_MAC and download_url:
                self.root.after(
                    0,
                    lambda: self.prompt_mac_update(latest_version, release_page),
                )
        except Exception as exc:
            print(f"Update check failed: {exc}")

    def prompt_mac_update(self, latest_version, release_page):
        if messagebox.askyesno(
            "Update Available",
            f"A new version of OpenAuth ({latest_version}) is available!\n\nOpen the GitHub release page to download the latest .dmg?",
        ):
            webbrowser.open(release_page)

    def prompt_update(self, latest_version, download_url, asset_name, checksum_url):
        if not checksum_url:
            print(f"[UPDATER] Skipping auto-update for {latest_version}: SHA256SUMS.txt missing from release.")
            return
        if messagebox.askyesno(
            "Update Available",
            f"A new version of OpenAuth ({latest_version}) is available!\n\nWould you like to automatically download and install it now?",
        ):
            threading.Thread(
                target=self.perform_update,
                args=(download_url, asset_name, checksum_url),
                daemon=True,
            ).start()

    def perform_update(self, download_url, asset_name, checksum_url):
        self.root.after(0, self.show_toast, "Downloading update... Please wait.", 5000)

        download_target = None
        try:
            if not checksum_url:
                raise ValueError("Release checksum file (SHA256SUMS.txt) is missing.")

            cs_req = urllib.request.Request(checksum_url, headers={'User-Agent': 'OpenAuth-Updater'})
            with urllib.request.urlopen(cs_req, timeout=15) as cs_resp:
                sums = parse_sha256_sums(cs_resp.read().decode('utf-8'))

            expected_hash = sums.get(asset_name)
            if not expected_hash:
                raise ValueError(f"No SHA-256 checksum found for {asset_name}.")

            current_exe = sys.executable
            exe_dir = os.path.dirname(current_exe)
            if not os.access(exe_dir, os.W_OK):
                raise PermissionError(f"No write permission in {exe_dir}.")

            final_exe = os.path.join(exe_dir, asset_name)
            download_target = final_exe if current_exe != final_exe else f"{current_exe}.update"

            req = urllib.request.Request(download_url, headers={'User-Agent': 'OpenAuth-Updater'})
            hasher = hashlib.sha256()
            with urllib.request.urlopen(req, timeout=30) as response, open(download_target, 'wb') as out_file:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    out_file.write(chunk)

            actual_hash = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual_hash, expected_hash):
                raise ValueError("SHA-256 checksum mismatch! Downloaded file aborted.")

            self.apply_update_and_restart(download_target, final_exe, current_exe)
        except Exception as exc:
            if download_target and os.path.exists(download_target):
                try:
                    os.remove(download_target)
                except OSError:
                    pass
            self.root.after(0, lambda e=exc: messagebox.showerror("Update Failed", f"Failed to download update:\n{e}"))

    def apply_update_and_restart(self, download_target, final_exe, current_exe):
        if self.config.get("start_on_boot", False):
            self.manage_startup(True, exe_override=final_exe)

        if IS_WIN:
            bat_path = os.path.join(tempfile.gettempdir(), "apply_openauth_update.bat")
            if current_exe != final_exe:
                bat_content = (
                    f'@echo off\n:wait\ntimeout /t 1 /nobreak > NUL\n'
                    f'del "{current_exe}"\nif exist "{current_exe}" goto wait\n'
                    f'start "" "{final_exe}"\ndel "%~f0"\n'
                )
            else:
                bat_content = (
                    f'@echo off\n:wait\ntimeout /t 1 /nobreak > NUL\n'
                    f'del "{current_exe}"\nif exist "{current_exe}" goto wait\n'
                    f'move /Y "{download_target}" "{final_exe}"\n'
                    f'start "" "{final_exe}"\ndel "%~f0"\n'
                )

            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(bat_content)

            env = os.environ.copy()
            env.pop('_MEIPASS', None)
            env.pop('_MEIPASS2', None)
            env.pop('TCL_LIBRARY', None)
            env.pop('TK_LIBRARY', None)

            subprocess.Popen(["cmd", "/c", bat_path], env=env, creationflags=0x00000008)

        os._exit(0)

    def get_icon_image(self):
        icon_path = self.get_resource_path(os.path.join('plugins', 'icon.ico'))
        if os.path.exists(icon_path):
            return Image.open(icon_path)

        image = Image.new('RGBA', (64, 64), color=(255, 255, 255, 0))
        draw = ImageDraw.Draw(image)
        draw.polygon([(32, 4), (8, 16), (8, 40), (32, 60), (56, 40), (56, 16)], fill="#005A9E")
        draw.ellipse([(26, 22), (38, 34)], fill="white")
        draw.polygon([(30, 32), (34, 32), (34, 48), (30, 48)], fill="white")
        return image

    def apply_theme_colors(self):
        theme_setting = self.config.get("theme", "Automatic")
        if theme_setting == "Automatic":
            theme_choice = self.get_os_theme()
        else:
            theme_choice = theme_setting

        is_dark = theme_choice == "Dark"

        self.colors = {
            "bg": "#1e1e1e" if is_dark else "SystemButtonFace",
            "fg": "#ffffff" if is_dark else "black",
            "frame_bg": "#2d2d2d" if is_dark else "white",
            "entry_bg": "#333333" if is_dark else "white",
            "highlight": "#004060" if is_dark else "#e6f2ff",
            "primary_text": "#4da6ff" if is_dark else "green",
            "code": "#66b3ff" if is_dark else "#005A9E",
            "handle": "#aaaaaa" if is_dark else "gray",
            "bar_bg": "#3c3c3c" if is_dark else "#e0e0e0",
        }

        self.root.configure(bg=self.colors['bg'])
        if hasattr(self, 'toolbar'):
            self.toolbar.configure(bg=self.colors['bg'])
        if hasattr(self, 'main_frame'):
            self.main_frame.configure(bg=self.colors['bg'])
        if hasattr(self, 'accounts_canvas'):
            self.accounts_canvas.configure(bg=self.colors['bg'])
        if hasattr(self, 'accounts_container'):
            self.accounts_container.configure(bg=self.colors['bg'])
        if hasattr(self, 'auth_menu'):
            self.auth_menu.configure(bg=self.colors['frame_bg'], fg=self.colors['fg'])

        style = ttk.Style()
        try:
            if is_dark:
                style.theme_use('clam')
                style.configure('.', background=self.colors['bg'], foreground=self.colors['fg'])
                style.configure('TButton', background="#333333", foreground="white")
                style.map('TButton', background=[('active', '#555555')])
                style.configure('TNotebook', background=self.colors['bg'])
                style.configure('TNotebook.Tab', background="#333333", foreground="white")
                style.map('TNotebook.Tab', background=[('selected', self.colors['frame_bg'])])
                style.configure('TCheckbutton', background=self.colors['bg'], foreground=self.colors['fg'])
                style.map('TCheckbutton', background=[('active', self.colors['bg'])])

                style.map(
                    'TCombobox',
                    fieldbackground=[('readonly', self.colors['entry_bg'])],
                    selectbackground=[('readonly', self.colors['highlight'])],
                    foreground=[('readonly', self.colors['fg'])],
                )
                self.root.option_add('*TCombobox*Listbox.background', self.colors['entry_bg'])
                self.root.option_add('*TCombobox*Listbox.foreground', self.colors['fg'])
                self.root.option_add('*TCombobox*Listbox.selectBackground', self.colors['highlight'])
            else:
                if 'vista' in style.theme_names():
                    style.theme_use('vista')
                else:
                    style.theme_use('clam')
        except Exception:
            pass

    def create_styled_entry(self, parent, text_var, state="normal"):
        return tk.Entry(
            parent,
            textvariable=text_var,
            state=state,
            bg=self.colors['entry_bg'],
            fg=self.colors['fg'],
            readonlybackground=self.colors['entry_bg'],
            insertbackground=self.colors['fg'],
            relief=tk.SOLID,
            borderwidth=1,
        )

    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                    saved_config = json.load(f)
                self.config["version"] = saved_config.get("version", "v0.0.0")
                self.config["show_tutorial"] = saved_config.get("show_tutorial", True)
                self.config["auto_update"] = saved_config.get("auto_update", True)
                self.config["start_on_boot"] = saved_config.get("start_on_boot", False)
                self.config["understood_tray"] = saved_config.get("understood_tray", False)
                self.config["privacy_mode"] = saved_config.get("privacy_mode", False)
                self.config["theme"] = saved_config.get("theme", "Automatic")

                self.config["plugins"].update(saved_config.get("plugins", {}))
                self.config["hotkeys"].update(saved_config.get("hotkeys", {}))
                self.config["browser_extension"].update(saved_config.get("browser_extension", {}))
                self.config["tailscale"].update(saved_config.get("tailscale", {}))
            except Exception:
                pass

        if not self.config.get("tailscale", {}).get("api_token"):
            self.config.setdefault("tailscale", {})["api_token"] = secrets.token_hex(16)
            self.save_config()

    def save_config(self):
        os.makedirs(APPDATA_DIR, exist_ok=True)
        tmp_path = f"{CONFIG_FILE}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(self.config, f, indent=4)
        os.replace(tmp_path, CONFIG_FILE)

    def manage_startup(self, enable, exe_override=None):
        if IS_WIN:
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            app_name = "OpenAuth"

            vbs_path = os.path.join(
                os.getenv('APPDATA', ''),
                r'Microsoft\Windows\Start Menu\Programs\Startup\OpenAuth.vbs',
            )
            if os.path.exists(vbs_path):
                try:
                    os.remove(vbs_path)
                except OSError:
                    pass

            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_ALL_ACCESS) as key:
                    if enable:
                        if getattr(sys, 'frozen', False):
                            target_exe = exe_override if exe_override else sys.executable
                            app_path = f'"{target_exe}" --tray'
                        else:
                            pythonw_path = sys.executable.replace("python.exe", "pythonw.exe")
                            script_path = os.path.abspath(sys.argv[0])
                            app_path = f'"{pythonw_path}" "{script_path}" --tray'
                        winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, app_path)
                    else:
                        try:
                            winreg.DeleteValue(key, app_name)
                        except FileNotFoundError:
                            pass
            except Exception as exc:
                print(f"Failed to manage startup registry: {exc}")
        elif IS_MAC:
            import plistlib
            plist_path = os.path.expanduser('~/Library/LaunchAgents/com.cookietank.openauth.plist')
            if enable:
                plist_dict = {
                    "Label": "com.cookietank.openauth",
                    "ProgramArguments": (
                        [sys.executable, "--tray"]
                        if getattr(sys, 'frozen', False)
                        else [sys.executable, os.path.abspath(sys.argv[0]), "--tray"]
                    ),
                    "RunAtLoad": True,
                    "KeepAlive": False,
                }
                try:
                    with open(plist_path, 'wb') as f:
                        plistlib.dump(plist_dict, f)
                except Exception as exc:
                    print(f"Failed to set Mac startup: {exc}")
            else:
                if os.path.exists(plist_path):
                    try:
                        os.remove(plist_path)
                    except OSError:
                        pass

    def report_issue(self):
        issue_win = tk.Toplevel(self.root)
        issue_win.title("Report an Issue")
        issue_win.geometry("400x380")
        issue_win.attributes("-topmost", True)
        issue_win.configure(bg=self.colors['bg'])

        tk.Label(issue_win, text="🐞 Report a Bug / Issue", font=("Helvetica", 14, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(pady=15)

        steps = (
            "1. A bug report template has been copied to your clipboard.\n\n"
            "2. Click 'Open Log Folder' below to find 'openauth.log'. You can drag this file directly into your GitHub issue to help us debug!\n\n"
            "3. Click 'Copy Template & Open GitHub' to open the official Issues page.\n\n"
            "4. Paste (Ctrl+V) the template and explain what went wrong."
        )

        msg = tk.Message(issue_win, text=steps, bg=self.colors['bg'], fg=self.colors['fg'], width=350, justify=tk.LEFT)
        msg.pack(padx=20, pady=10)

        def open_log_folder():
            if IS_WIN:
                os.startfile(APPDATA_DIR)
            elif IS_MAC:
                subprocess.call(["open", APPDATA_DIR])

        def open_and_close():
            template = f"**OpenAuth Version:** {APP_VERSION}\n**OS:** {sys.platform}\n\n**Bug Description:**\n[Describe what went wrong here]\n\n**Steps to Reproduce:**\n1. \n2. "
            self.root.clipboard_clear()
            self.root.clipboard_append(template)
            self.root.update()
            webbrowser.open(f"https://github.com/{GITHUB_REPO}/issues")
            issue_win.destroy()

        ttk.Button(issue_win, text="1. Open Log Folder", command=open_log_folder).pack(pady=(10, 5))
        ttk.Button(issue_win, text="2. Copy Template & Open GitHub", command=open_and_close).pack(pady=5)

    def factory_reset(self):
        warning = (
            "⚠️ UNINSTALL & FACTORY RESET ⚠️\n\n"
            "This will PERMANENTLY DELETE:\n"
            "- All your saved 2FA Secret Keys\n"
            "- All application settings & logs\n"
            "- Your Tailscale API Token\n"
            f"- OpenAuth from {'macOS Startup' if IS_MAC else 'Windows Startup'}\n\n"
            "Are you absolutely sure you want to wipe OpenAuth from this computer?"
        )
        if messagebox.askyesno("Factory Reset", warning, icon="warning", parent=self.settings_window):
            try:
                self.manage_startup(False)
                try:
                    import keyring
                    keyring.delete_password("ModularDesktopAuthenticator", "TOTP_Secrets")
                except Exception:
                    pass

                self.plugin_manager.teardown_all()
                try:
                    sys.stdout.close()
                    sys.stderr.close()
                except Exception:
                    pass

                shutil.rmtree(APPDATA_DIR, ignore_errors=True)

                messagebox.showinfo(
                    "Uninstall Complete",
                    "OpenAuth has been completely wiped from your system.\n\nThe application will now close. You can safely delete the executable.",
                )
                os._exit(0)
            except Exception as exc:
                messagebox.showerror("Error", f"Failed to completely wipe data:\n{exc}")

    def open_settings(self):
        if hasattr(self, 'settings_window') and self.settings_window and self.settings_window.winfo_exists():
            self.settings_window.lift()
            self.settings_window.focus_force()
            return

        self.settings_window = tk.Toplevel(self.root)
        top = self.settings_window
        top.title("OpenAuth Settings")
        top.geometry("460x700")
        top.attributes("-topmost", True)
        top.configure(bg=self.colors['bg'])

        notebook = ttk.Notebook(top)
        notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        plugin_vars = {}

        # TAB 1: General
        general_frame = ttk.Frame(notebook)
        notebook.add(general_frame, text="General")

        boot_var = tk.BooleanVar(value=self.config.get("start_on_boot", False))
        os_name = "macOS" if IS_MAC else "Windows"
        ttk.Checkbutton(general_frame, text=f"Start OpenAuth silently on login ({os_name})", variable=boot_var).pack(anchor="w", padx=10, pady=(15, 5))

        update_var = tk.BooleanVar(value=self.config.get("auto_update", True))
        ttk.Checkbutton(general_frame, text="Check for updates automatically on launch", variable=update_var).pack(anchor="w", padx=10, pady=5)

        tut_var = tk.BooleanVar(value=self.config.get("show_tutorial", True))
        ttk.Checkbutton(general_frame, text="Show Tutorial on App Updates", variable=tut_var).pack(anchor="w", padx=10, pady=5)

        privacy_var = tk.BooleanVar(value=self.config.get("privacy_mode", False))
        ttk.Checkbutton(general_frame, text="Privacy Mode (Hide codes until hovered)", variable=privacy_var).pack(anchor="w", padx=10, pady=5)

        tk.Label(general_frame, text="App Theme:", bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(10, 0))
        theme_var = tk.StringVar(value=self.config.get("theme", "Automatic"))
        ttk.Combobox(general_frame, textvariable=theme_var, values=["Automatic", "Light", "Dark"], state="readonly").pack(fill=tk.X, padx=10, pady=5)

        tk.Label(general_frame, text=f"OpenAuth Version: {APP_VERSION}", bg=self.colors['bg'], fg=self.colors['handle']).pack(anchor="w", padx=10, pady=(30, 0))
        ttk.Button(general_frame, text="Report an Issue / Bug", command=self.report_issue).pack(anchor="w", padx=10, pady=(5, 0))

        # TAB 2: Plugins & Hotkeys
        plugin_frame = ttk.Frame(notebook)
        notebook.add(plugin_frame, text="Plugins & Hotkeys")

        tk.Label(plugin_frame, text="Optional Modules", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(10, 2))

        automation_plugins = ["Copy Code to Clipboard", "Auto-Login"]
        for name in automation_plugins:
            var = tk.BooleanVar(value=self.config["plugins"].get(name, TOGGLEABLE_PLUGINS.get(name) is not None))
            plugin_vars[name] = var
            chk = ttk.Checkbutton(plugin_frame, text=f"Enable {name}", variable=var)
            chk.pack(anchor="w", padx=10, pady=2)
            ToolTip(chk, PLUGIN_DESCRIPTIONS.get(name, ""))

        ttk.Separator(plugin_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=10, pady=10)

        hk_vars = {}
        for name in ["Copy Code to Clipboard", "Auto-Login"]:
            tk.Label(plugin_frame, text=f"{name} Shortcut:", bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(5, 0))
            var = tk.StringVar(value=self.config["hotkeys"].get(name, ""))
            hk_vars[name] = var
            self.create_styled_entry(plugin_frame, var).pack(fill=tk.X, padx=10, pady=(0, 5), ipady=3)

        auto_paste_var = tk.BooleanVar(value=self.config["hotkeys"].get("auto_paste", False))
        ap_chk = ttk.Checkbutton(plugin_frame, text="Auto-Paste Code (Inject Keystrokes & Press Enter)", variable=auto_paste_var)
        ap_chk.pack(anchor="w", padx=10, pady=(5, 0))

        mode_labels = {
            "smart": "Smart (UI Detection + Legacy Fallback)",
            "legacy": "Legacy Macro Only",
        }
        rev_mode_labels = {v: k for k, v in mode_labels.items()}
        curr_mode = self.config["hotkeys"].get("auto_login_mode", "smart")
        mode_var = tk.StringVar(value=mode_labels.get(curr_mode, mode_labels["smart"]))
        tk.Label(plugin_frame, text="Auto-Login Mode:", bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(8, 0))
        ttk.Combobox(plugin_frame, textvariable=mode_var, values=list(mode_labels.values()), state="readonly").pack(fill=tk.X, padx=10, pady=(0, 5))

        delay_var = tk.StringVar(value=str(self.config["hotkeys"].get("auto_login_delay", 0.8)))
        tk.Label(plugin_frame, text="Auto-Login Network Delay (seconds):", bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(5, 0))
        self.create_styled_entry(plugin_frame, delay_var).pack(fill=tk.X, padx=10, pady=(0, 5), ipady=3)

        ways_var = tk.StringVar(value=str(self.config["hotkeys"].get("auto_login_ways", 2)))
        tk.Label(plugin_frame, text="Auto-Login 'Ways to Verify' count:", bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(5, 0))
        self.create_styled_entry(plugin_frame, ways_var).pack(fill=tk.X, padx=10, pady=(0, 5), ipady=3)

        # TAB 3: Advanced
        adv_frame = ttk.Frame(notebook)
        notebook.add(adv_frame, text="Advanced")

        tk.Label(adv_frame, text="Account Backup", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(10, 2))

        backup_var = tk.BooleanVar(value=self.config["plugins"].get("Backup & Export", True))
        plugin_vars["Backup & Export"] = backup_var
        chk_backup = ttk.Checkbutton(adv_frame, text="Enable Backup & Export", variable=backup_var)
        chk_backup.pack(anchor="w", padx=10, pady=2)
        ToolTip(chk_backup, PLUGIN_DESCRIPTIONS.get("Backup & Export", ""))

        ttk.Button(adv_frame, text="Export Accounts / Secret Keys", command=self.trigger_backup_export).pack(fill=tk.X, padx=10, pady=5)
        ttk.Separator(adv_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=10, pady=10)

        tk.Label(adv_frame, text="Network & Broadcast Modules", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(10, 2))

        for name in ["Local Broadcaster", "Tailscale Phone Sync"]:
            var = tk.BooleanVar(value=self.config["plugins"].get(name, False))
            plugin_vars[name] = var
            chk = ttk.Checkbutton(adv_frame, text=f"Enable {name}", variable=var)
            chk.pack(anchor="w", padx=10, pady=2)
            ToolTip(chk, PLUGIN_DESCRIPTIONS.get(name, ""))

        ttk.Separator(adv_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=10, pady=10)

        tk.Label(adv_frame, text="Tailscale Server Port:", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(5, 2))
        port_var = tk.StringVar(value=str(self.config["tailscale"].get("port", 50051)))
        self.create_styled_entry(adv_frame, port_var).pack(fill=tk.X, padx=10, pady=2, ipady=3)

        tk.Label(adv_frame, text="Tailscale Secret API Token:", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(15, 2))
        token_frame = tk.Frame(adv_frame, bg=self.colors['bg'])
        token_frame.pack(fill=tk.X, padx=10)

        token_var = tk.StringVar(value=self.config["tailscale"].get("api_token", ""))
        self.create_styled_entry(token_frame, token_var, state="readonly").pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)

        def regen_token():
            if messagebox.askyesno("Confirm", "Regenerate token? You will need to update your phone's shortcut."):
                new_tok = secrets.token_hex(16)
                self.config["tailscale"]["api_token"] = new_tok
                token_var.set(new_tok)

        ttk.Button(token_frame, text="↻", width=3, command=regen_token).pack(side=tk.LEFT, padx=5)

        ttk.Separator(adv_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=10, pady=10)

        tk.Label(adv_frame, text="Browser Extension (Zero-Touch)", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg=self.colors['fg']).pack(anchor="w", padx=10, pady=(5, 2))
        ext_frame = tk.Frame(adv_frame, bg=self.colors['bg'])
        ext_frame.pack(fill=tk.X, padx=10)
        ext_id_var = tk.StringVar(value=self.config.get("browser_extension", {}).get("extension_id", ""))
        self.create_styled_entry(ext_frame, ext_id_var).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)

        def pair_extension():
            eid = ext_id_var.get().strip()
            try:
                manifest_path = install_native_messaging_host(eid, appdata_dir=APPDATA_DIR, register_os=True)
                self.config.setdefault("browser_extension", {})["extension_id"] = eid
                self.save_config()
                messagebox.showinfo("Paired", f"Native Messaging Host registered for Chrome & Edge!\n\nManifest: {manifest_path}", parent=top)
            except Exception as exc:
                messagebox.showerror("Pairing Failed", str(exc), parent=top)

        def pair_firefox():
            try:
                manifest_path = install_firefox_native_messaging_host(appdata_dir=APPDATA_DIR, register_os=True)
                messagebox.showinfo("Paired", f"Native Messaging Host registered for Firefox!\n\nManifest: {manifest_path}", parent=top)
            except Exception as exc:
                messagebox.showerror("Pairing Failed", str(exc), parent=top)

        ttk.Button(ext_frame, text="Pair Chrome/Edge", command=pair_extension).pack(side=tk.LEFT, padx=(5, 0))
        ttk.Button(ext_frame, text="Pair Firefox", command=pair_firefox).pack(side=tk.LEFT, padx=(5, 0))

        ttk.Separator(adv_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=10, pady=10)

        tk.Label(adv_frame, text="Danger Zone", font=("Helvetica", 9, "bold"), bg=self.colors['bg'], fg="red").pack(anchor="w", padx=10, pady=(5, 2))
        ttk.Button(adv_frame, text="Factory Reset / Uninstall", command=self.factory_reset).pack(fill=tk.X, padx=10, pady=5)

        # Bottom Buttons
        btn_frame = tk.Frame(top, bg=self.colors['bg'])
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=10, padx=10)

        ttk.Button(btn_frame, text="Help / Tutorial", command=lambda: self.plugin_manager.broadcast('open_tutorial')).pack(side=tk.LEFT)

        def save_and_apply():
            try:
                self.config["start_on_boot"] = boot_var.get()
                self.manage_startup(boot_var.get())
                self.config["auto_update"] = update_var.get()
                self.config["show_tutorial"] = tut_var.get()
                self.config["privacy_mode"] = privacy_var.get()
                self.config["theme"] = theme_var.get()

                try:
                    port_val = int(port_var.get())
                except ValueError:
                    port_val = 50051
                self.config["tailscale"]["port"] = port_val

                self.config["hotkeys"]["auto_paste"] = auto_paste_var.get()
                self.config["hotkeys"]["auto_login_mode"] = rev_mode_labels.get(mode_var.get(), "smart")
                self.config.setdefault("browser_extension", {})["extension_id"] = ext_id_var.get().strip()

                try:
                    delay_val = float(delay_var.get())
                except ValueError:
                    delay_val = 0.8
                self.config["hotkeys"]["auto_login_delay"] = delay_val

                try:
                    ways_val = int(ways_var.get())
                except ValueError:
                    ways_val = 2
                self.config["hotkeys"]["auto_login_ways"] = ways_val

                for name, var in plugin_vars.items():
                    self.config["plugins"][name] = var.get()

                for name, var in hk_vars.items():
                    self.config["hotkeys"][name] = var.get()

                self.save_config()

                self.apply_theme_colors()
                self.plugin_manager.sync_toggleable_plugins(TOGGLEABLE_PLUGINS, self.config["plugins"])
                self.refresh_ui()
                self.plugin_manager.broadcast('config_updated')

                top.destroy()
                self.show_toast("Settings applied!")
            except Exception as exc:
                messagebox.showerror("Settings Error", f"An error occurred while saving:\n{str(exc)}")

        ttk.Button(btn_frame, text="Save & Apply", command=save_and_apply).pack(side=tk.RIGHT)

    def load_plugins(self):
        for name, plugin_class in CORE_PLUGINS.items():
            cli_flag = f"--disable-{name.lower().replace(' ', '-')}"
            if cli_flag not in sys.argv:
                self.plugin_manager.register_plugin(plugin_class, name=name)

        self.plugin_manager.sync_toggleable_plugins(TOGGLEABLE_PLUGINS, self.config["plugins"])
        self.plugin_manager.register_plugin(SecureStoragePlugin, name="Secure Storage")
        self.refresh_ui()

    def add_toolbar_action(self, text, command, side=tk.LEFT):
        btn = ttk.Button(self.toolbar, text=text, command=command)
        btn.pack(side=side, padx=2, pady=2)
        return btn

    def add_auth_action(self, text, command):
        self.auth_menu.add_command(label=text, command=command)

    def add_account(self, uri, save=True, refresh=True):
        try:
            account = StandardAuthAccount(uri)
            self.accounts.append(account)
            if refresh:
                self.refresh_ui()
            if save:
                self.plugin_manager.broadcast('on_accounts_changed')
            return True
        except ValueError as exc:
            messagebox.showerror("Invalid Account", str(exc))
            return False

    def remove_account(self, account):
        if messagebox.askyesno("Confirm Delete", f"Remove {account.name}?"):
            self.accounts.remove(account)
            self.refresh_ui()
            self.plugin_manager.broadcast('on_accounts_changed')

    def make_draggable(self, handle_widget, card_widget, index):
        def on_press(event):
            self._drag_start_y = event.y_root
            handle_widget.config(cursor="fleur")

        def on_release(event):
            handle_widget.config(cursor="hand2")
            y_diff = event.y_root - self._drag_start_y
            card_height = max(card_widget.winfo_height(), card_widget.winfo_reqheight(), 1)
            slots_moved = round(y_diff / card_height)
            new_idx = min(max(0, index + slots_moved), len(self.accounts) - 1)
            if new_idx != index:
                acc = self.accounts.pop(index)
                self.accounts.insert(new_idx, acc)
                self.refresh_ui()
                self.plugin_manager.broadcast('on_accounts_changed')

        handle_widget.bind("<ButtonPress-1>", on_press)
        handle_widget.bind("<ButtonRelease-1>", on_release)
        handle_widget.config(cursor="hand2")

    def animate_code_reveal(self, acc, step):
        if not getattr(acc, 'is_hovered', False):
            return

        if step < 6:
            scramble = f"{random.randint(100, 999)} {random.randint(100, 999)}"
            if hasattr(acc, 'label_ref') and acc.label_ref.winfo_exists():
                acc.label_ref.config(text=scramble)
            self.root.after(25, lambda: self.animate_code_reveal(acc, step + 1))
        else:
            real_code = acc.get_current_code()
            if hasattr(acc, 'label_ref') and acc.label_ref.winfo_exists():
                acc.label_ref.config(text=format_code(real_code))

    def refresh_ui(self):
        for widget in self.accounts_container.winfo_children():
            widget.destroy()

        privacy_on = self.config.get("privacy_mode", False)
        now = time.time()

        for idx, acc in enumerate(self.accounts):
            bg_color = self.colors['highlight'] if idx == 0 else self.colors['frame_bg']
            frame = tk.Frame(self.accounts_container, pady=10, borderwidth=1, relief=tk.SOLID, bg=bg_color)
            frame.pack(fill=tk.X, padx=10, pady=5)

            header_frame = tk.Frame(frame, bg=bg_color)
            header_frame.pack(fill=tk.X, padx=5)

            drag_lbl = tk.Label(header_frame, text=" ≡ ", font=("Helvetica", 14, "bold"), fg=self.colors['handle'], bg=bg_color)
            drag_lbl.pack(side=tk.LEFT, padx=(0, 10))
            self.make_draggable(drag_lbl, frame, idx)

            ttk.Label(
                header_frame,
                text=f"{acc.issuer} - {acc.name}",
                font=("Helvetica", 10, "bold"),
                background=bg_color,
                foreground=self.colors['fg'],
            ).pack(side=tk.LEFT)

            del_btn = ttk.Button(header_frame, text="Delete", width=6, command=lambda a=acc: self.remove_account(a))
            del_btn.pack(side=tk.RIGHT)

            rem_secs = acc.get_time_remaining(now)
            timer_lbl = tk.Label(
                header_frame,
                text=f"{rem_secs}s",
                font=("Helvetica", 9, "bold"),
                fg=self.colors['handle'],
                bg=bg_color,
            )
            timer_lbl.pack(side=tk.RIGHT, padx=(0, 8))
            acc.timer_lbl_ref = timer_lbl
            acc._last_rem_int = rem_secs

            raw_code = acc.get_current_code()
            acc.last_code = raw_code
            acc._last_epoch = acc.get_epoch(now)
            display_text = "••• •••" if privacy_on else format_code(raw_code)

            code_label = ttk.Label(
                frame,
                text=display_text,
                font=("Helvetica", 24, "bold"),
                foreground=self.colors['code'],
                background=bg_color,
                cursor="hand2",
            )
            code_label.pack()
            acc.label_ref = code_label
            acc.is_hovered = False

            def copy_code_from_click(event, a=acc):
                code = a.get_current_code()
                self.copy_to_clipboard(code)
                self.show_toast(f"Copied: {code} (Disappears in 10s)")

            code_label.bind("<Button-1>", copy_code_from_click)

            if privacy_on:
                def on_enter(event, a=acc):
                    if not getattr(a, 'is_hovered', False):
                        a.is_hovered = True
                        self.animate_code_reveal(a, 0)

                def on_leave(event, a=acc, f=frame):
                    def check_leave():
                        x, y = self.root.winfo_pointerxy()
                        widget_under_mouse = self.root.winfo_containing(x, y)
                        is_inside = False
                        if widget_under_mouse:
                            temp = widget_under_mouse
                            while temp:
                                if temp == f:
                                    is_inside = True
                                    break
                                temp = temp.master

                        if not is_inside:
                            a.is_hovered = False
                            if hasattr(a, 'label_ref') and a.label_ref.winfo_exists():
                                a.label_ref.config(text="••• •••")

                    self.root.after(50, check_leave)

                frame.bind("<Enter>", on_enter)
                frame.bind("<Leave>", on_leave)
                for child in frame.winfo_children():
                    child.bind("<Enter>", on_enter)
                    child.bind("<Leave>", on_leave)

            # Visual Countdown Progress Bar
            bar_canvas = tk.Canvas(frame, height=6, bg=self.colors['bar_bg'], highlightthickness=0)
            bar_canvas.pack(fill=tk.X, padx=10, pady=(4, 4))
            bar_rect = bar_canvas.create_rectangle(0, 0, 0, 6, fill=self.colors['code'], width=0)
            acc.bar_canvas = bar_canvas
            acc.bar_rect = bar_rect

            if idx == 0:
                tk.Label(
                    frame,
                    text="★ PRIMARY ACCOUNT",
                    font=("Helvetica", 8, "bold"),
                    fg=self.colors['primary_text'],
                    bg=bg_color,
                ).pack()

            for hook in self.account_ui_hooks:
                hook(acc, frame)

        self.resize_main_window()

    def _bar_color_for_remaining(self, rem_precise):
        if rem_precise <= 5.0:
            return "#e74c3c"
        if rem_precise <= 10.0:
            return "#f0ad4e"
        return self.colors['code']

    def update_codes(self):
        # EVERYTHING ON THE MAIN THREAD - Prevents macOS 15 HIToolbox Crashes!
        now = time.time()
        if self.accounts:
            primary_rem = self.accounts[0].get_time_remaining(now)
            if primary_rem != self._last_title_rem:
                self._last_title_rem = primary_rem
                self.root.title(f"OpenAuth ({primary_rem}s)")

            privacy_on = self.config.get("privacy_mode", False)
            code_changed = False

            for acc in self.accounts:
                epoch = acc.get_epoch(now)
                if epoch != getattr(acc, '_last_epoch', None):
                    new_code = acc.get_current_code()
                    old_code = getattr(acc, 'last_code', None)
                    acc._last_epoch = epoch

                    if new_code != old_code:
                        acc.last_code = new_code
                        code_changed = True
                        if hasattr(acc, 'label_ref') and acc.label_ref.winfo_exists():
                            if not privacy_on or getattr(acc, 'is_hovered', False):
                                acc.label_ref.config(text=format_code(new_code))
                            else:
                                acc.label_ref.config(text="••• •••")

                rem_precise = acc.get_precise_time_remaining(now)
                rem_int = acc.get_time_remaining(now)

                if hasattr(acc, 'timer_lbl_ref') and acc.timer_lbl_ref.winfo_exists():
                    if rem_int != getattr(acc, '_last_rem_int', None):
                        acc._last_rem_int = rem_int
                        acc.timer_lbl_ref.config(text=f"{rem_int}s")

                if hasattr(acc, 'bar_canvas') and acc.bar_canvas.winfo_exists():
                    w = acc.bar_canvas.winfo_width()
                    if w > 1:
                        ratio = max(0.0, min(1.0, rem_precise / acc.interval))
                        acc.bar_canvas.coords(acc.bar_rect, 0, 0, int(w * ratio), 6)
                        acc.bar_canvas.itemconfig(acc.bar_rect, fill=self._bar_color_for_remaining(rem_precise))

            if code_changed:
                for hook in self.tick_hooks:
                    hook()
        else:
            if self._last_title_rem is not None:
                self._last_title_rem = None
                self.root.title("OpenAuth")

        self.update_job = self.root.after(250, self.update_codes)


if __name__ == "__main__":
    if "--nmh" in sys.argv:
        from nmh_host import run_nmh_loop
        run_nmh_loop()
        sys.exit(0)

    if "--uninstall" in sys.argv:
        perform_cli_uninstall()

    setup_logging()

    instance_sock = acquire_single_instance_socket()
    if instance_sock is None:
        print("OpenAuth is already running. Signaled existing window to front.")
        sys.exit(0)

    root = tk.Tk()
    app = DesktopAuthenticator(root, instance_socket=instance_sock)
    root.mainloop()
