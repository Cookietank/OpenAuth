import subprocess
import sys
import threading
import time
from plugin_manager import PluginBase
from plugins.smart_uia import (
    STATUS_ABORTED,
    STATUS_HANDLED,
    STATUS_NOT_FOUND,
    try_smart_autologin,
)

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

if IS_WIN:
    try:
        import keyboard
    except ImportError:
        keyboard = None


class AutoLoginPlugin(PluginBase):
    def setup(self):
        delay_ms = 15000 if "--tray" in sys.argv else 1000
        self._bind_timer = self.app.root.after(delay_ms, self._delayed_bind)

    def _delayed_bind(self):
        self._bind_timer = None
        hotkey = self.app.config.get("hotkeys", {}).get("Auto-Login", "ctrl+alt+q")
        self.bind_native_hotkey(hotkey, self.execute_automation)

    def config_updated(self):
        if getattr(self, "_bind_timer", None):
            try:
                self.app.root.after_cancel(self._bind_timer)
            except Exception:
                pass
            self._bind_timer = None
        new_hotkey = self.app.config.get("hotkeys", {}).get("Auto-Login", "")
        self.bind_native_hotkey(new_hotkey, self.execute_automation)

    def teardown(self):
        if getattr(self, "_bind_timer", None):
            try:
                self.app.root.after_cancel(self._bind_timer)
            except Exception:
                pass
            self._bind_timer = None
        super().teardown()

    def get_target_code(self):
        if self.app.accounts:
            return self.app.accounts[0].get_current_code()
        return None

    def _get_fresh_code_with_rollover(self):
        if not self.app.accounts:
            return None
        primary_acc = self.app.accounts[0]
        rem_precise = primary_acc.get_precise_time_remaining()
        if rem_precise <= 3.0:
            self.app.root.after(0, self.app.show_toast, "Code expiring — waiting for fresh code...", 2500)
            time.sleep(max(0.1, rem_precise + 0.15))
        return primary_acc.get_current_code()

    def execute_automation(self):
        print("\n[AUTO-LOGIN] Sequence Initiated!")
        self.app.root.after(0, self.app.show_toast, "Triggering Microsoft Auto Login")
        threading.Thread(target=self._run_sequence, daemon=True).start()

    @staticmethod
    def _run_osascript(script):
        subprocess.run(["osascript", "-e", script], check=False)

    def _run_sequence(self):
        if not self.app.accounts:
            print("[AUTO-LOGIN] No account provisioned.")
            self.app.root.after(0, self.app.show_toast, "Error: No Primary Account provisioned!")
            return

        mode = self.app.config.get("hotkeys", {}).get("auto_login_mode", "smart")
        if mode == "smart":
            status, detail = try_smart_autologin(
                self._get_fresh_code_with_rollover,
                notify_fn=lambda msg: self.app.root.after(0, self.app.show_toast, msg),
            )
            if status == STATUS_HANDLED:
                print(f"[AUTO-LOGIN] Smart UIA succeeded: {detail}")
                self.app.root.after(0, self.app.show_toast, "Smart Auto-Login complete!")
                return
            if status == STATUS_ABORTED:
                print(f"[AUTO-LOGIN] Smart UIA stopped mid-flow: {detail}")
                self.app.root.after(0, self.app.show_toast, f"Smart Auto-Login: {detail}")
                return
            if status == STATUS_NOT_FOUND:
                print(f"[AUTO-LOGIN] Smart UIA did not match ({detail}); falling back to legacy macro.")

        self._run_legacy_sequence()

    def _run_legacy_sequence(self):
        try:
            if not self.app.accounts:
                print("[AUTO-LOGIN] No account provisioned.")
                self.app.root.after(0, self.app.show_toast, "Error: No Primary Account provisioned!")
                return

            delay = float(self.app.config.get("hotkeys", {}).get("auto_login_delay", 0.8))
            ways_to_verify = int(self.app.config.get("hotkeys", {}).get("auto_login_ways", 2))

            if IS_WIN and keyboard is not None:
                keyboard.release('ctrl')
                keyboard.release('alt')
                keyboard.release('shift')
                time.sleep(0.1)

                print("[AUTO-LOGIN] Step 1: Tab -> Enter")
                keyboard.send('tab')
                time.sleep(0.1)
                keyboard.send('enter')
                time.sleep(delay)

                tabs_needed = max(0, ways_to_verify - 1)
                print(f"[AUTO-LOGIN] Step 2: {tabs_needed}x Tab -> Enter")
                for _ in range(tabs_needed):
                    keyboard.send('tab')
                    time.sleep(0.1)
                keyboard.send('enter')

            elif IS_MAC:
                print("[AUTO-LOGIN] Step 1: Tab -> Enter (macOS)")
                self._run_osascript('tell application "System Events"\nkey code 48\ndelay 0.1\nkey code 36\nend tell')
                time.sleep(delay)

                tabs_needed = max(0, ways_to_verify - 1)
                print(f"[AUTO-LOGIN] Step 2: {tabs_needed}x Tab -> Enter (macOS)")
                for _ in range(tabs_needed):
                    self._run_osascript('tell application "System Events" to key code 48')
                    time.sleep(0.1)
                self._run_osascript('tell application "System Events" to key code 36')

            code = self._get_fresh_code_with_rollover()
            if code:
                print("[AUTO-LOGIN] Copying primary code to clipboard")
                self.app.root.after(0, lambda c=code: self.app.copy_to_clipboard(c))
            else:
                print("[AUTO-LOGIN] No code available to copy!")
                self.app.root.after(0, self.app.show_toast, "Error: No Primary Code available!")
                return

            time.sleep(delay)

            print("[AUTO-LOGIN] Step 3: Paste -> Enter")
            if IS_WIN and keyboard is not None:
                keyboard.send('ctrl+v')
                time.sleep(0.2)
                keyboard.send('enter')
            elif IS_MAC:
                self._run_osascript('tell application "System Events"\nkeystroke "v" using command down\ndelay 0.2\nkey code 36\nend tell')

            print("[AUTO-LOGIN] Sequence Complete!")

        except Exception as exc:
            print(f"[AUTO-LOGIN] Error during sequence: {exc}")
