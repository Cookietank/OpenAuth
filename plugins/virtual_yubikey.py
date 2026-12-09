import math
import subprocess
import sys
import threading
import time
from plugin_manager import PluginBase

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

if IS_WIN:
    try:
        import keyboard
    except ImportError:
        keyboard = None


class VirtualYubiKeyPlugin(PluginBase):
    def setup(self):
        delay_ms = 15000 if "--tray" in sys.argv else 1000
        self._bind_timer = self.app.root.after(delay_ms, self._delayed_bind)

    def _delayed_bind(self):
        self._bind_timer = None
        hotkey = self.app.config.get("hotkeys", {}).get("Copy Code to Clipboard", "ctrl+alt+c")
        self.bind_native_hotkey(hotkey, self.execute_hotkey_action)

    def config_updated(self):
        if getattr(self, "_bind_timer", None):
            try:
                self.app.root.after_cancel(self._bind_timer)
            except Exception:
                pass
            self._bind_timer = None
        new_hotkey = self.app.config.get("hotkeys", {}).get("Copy Code to Clipboard", "")
        self.bind_native_hotkey(new_hotkey, self.execute_hotkey_action)

    def teardown(self):
        if getattr(self, "_bind_timer", None):
            try:
                self.app.root.after_cancel(self._bind_timer)
            except Exception:
                pass
            self._bind_timer = None
        super().teardown()

    def execute_hotkey_action(self):
        if not self.app.accounts:
            self.app.root.after(0, self.app.show_toast, "No accounts provisioned!")
            return

        primary_acc = self.app.accounts[0]
        rem_precise = primary_acc.get_precise_time_remaining()

        if rem_precise <= 3.0:
            rem_secs = int(math.ceil(rem_precise))
            self.app.root.after(0, self.app.show_toast, f"Code expiring in {rem_secs}s!\nWaiting for next code...", 3000)
            threading.Thread(target=self._wait_and_copy_next, args=(primary_acc, rem_precise), daemon=True).start()
        else:
            code = primary_acc.get_current_code()
            rem_secs = primary_acc.get_time_remaining()
            self._process_code(code, rem_secs)

    def _process_code(self, code, rem_time):
        self.app.root.after(0, lambda c=code: self.app.copy_to_clipboard(c))
        auto_paste = self.app.config.get("hotkeys", {}).get("auto_paste", False)

        if auto_paste:
            try:
                if IS_WIN and keyboard is not None:
                    keyboard.write(code, delay=0.02)
                    keyboard.send('enter')
                elif IS_MAC:
                    subprocess.run(
                        [
                            "osascript",
                            "-e",
                            'on run argv\ntell application "System Events"\nkeystroke (item 1 of argv)\nkey code 36\nend tell\nend run',
                            "--",
                            str(code),
                        ],
                        check=False,
                    )
                self.app.root.after(0, self.app.show_toast, f"Code Pasted: {code}\n(Valid for {rem_time}s)")
            except Exception as exc:
                self.app.root.after(0, self.app.show_toast, f"Paste failed: {exc}")
        else:
            self.app.root.after(0, self.app.show_toast, f"Copied: {code} (Disappears in 10s)")

    def _wait_and_copy_next(self, primary_acc, wait_time):
        time.sleep(max(0.1, wait_time + 0.15))
        new_code = primary_acc.get_current_code()
        new_rem = primary_acc.get_time_remaining()
        self._process_code(new_code, new_rem)
