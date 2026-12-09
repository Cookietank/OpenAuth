import os
import queue
import sys
import threading

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    WM_APP_CMD = 0x8001
    MOD_ALT = 0x0001
    MOD_CTRL = 0x0002
    MOD_SHIFT = 0x0004
    MOD_WIN = 0x0008

    VK_CODES = {
        'a': 0x41, 'b': 0x42, 'c': 0x43, 'd': 0x44, 'e': 0x45, 'f': 0x46,
        'g': 0x47, 'h': 0x48, 'i': 0x49, 'j': 0x4A, 'k': 0x4B, 'l': 0x4C,
        'm': 0x4D, 'n': 0x4E, 'o': 0x4F, 'p': 0x50, 'q': 0x51, 'r': 0x52,
        's': 0x53, 't': 0x54, 'u': 0x55, 'v': 0x56, 'w': 0x57, 'x': 0x58,
        'y': 0x59, 'z': 0x5A,
        '0': 0x30, '1': 0x31, '2': 0x32, '3': 0x33, '4': 0x34,
        '5': 0x35, '6': 0x36, '7': 0x37, '8': 0x38, '9': 0x39,
        'f1': 0x70, 'f2': 0x71, 'f3': 0x72, 'f4': 0x73, 'f5': 0x74, 'f6': 0x75,
        'f7': 0x76, 'f8': 0x77, 'f9': 0x78, 'f10': 0x79, 'f11': 0x7A, 'f12': 0x7B,
        'space': 0x20, 'enter': 0x0D, 'esc': 0x1B, 'tab': 0x09,
    }

    class Win32HotkeyManager(threading.Thread):
        """Single-thread Win32 hotkey dispatcher managing all plugin hotkeys."""

        _instance = None
        _instance_lock = threading.Lock()

        @classmethod
        def get_instance(cls):
            with cls._instance_lock:
                if cls._instance is None or not cls._instance.is_alive():
                    mgr = cls()
                    mgr.start()
                    mgr._ready_event.wait(timeout=2.0)
                    cls._instance = mgr
                return cls._instance

        @classmethod
        def shutdown_if_running(cls):
            with cls._instance_lock:
                if cls._instance is not None:
                    cls._instance.stop()
                    cls._instance.join(timeout=1.0)
                    cls._instance = None

        def __init__(self):
            super().__init__(daemon=True)
            self.thread_id = None
            self._ready_event = threading.Event()
            self._cmd_queue = queue.Queue()
            self._callbacks = {}
            self._next_id = 1
            self._id_lock = threading.Lock()

        @staticmethod
        def _parse_hotkey(hotkey_str):
            modifiers = 0
            vk = 0
            for part in hotkey_str.lower().split('+'):
                part = part.strip()
                if part == 'ctrl':
                    modifiers |= MOD_CTRL
                elif part == 'alt':
                    modifiers |= MOD_ALT
                elif part == 'shift':
                    modifiers |= MOD_SHIFT
                elif part in ('win', 'cmd'):
                    modifiers |= MOD_WIN
                elif part in VK_CODES:
                    vk = VK_CODES[part]
            return modifiers, vk

        def _process_commands(self):
            while True:
                try:
                    cmd = self._cmd_queue.get_nowait()
                except queue.Empty:
                    break
                action = cmd[0]
                if action == 'register':
                    _, hotkey_id, modifiers, vk, callback, result_box, done_event = cmd
                    ok = bool(ctypes.windll.user32.RegisterHotKey(None, hotkey_id, modifiers, vk))
                    if ok:
                        self._callbacks[hotkey_id] = callback
                    result_box.append(ok)
                    done_event.set()
                elif action == 'unregister':
                    _, hotkey_id, done_event = cmd
                    self._callbacks.pop(hotkey_id, None)
                    ctypes.windll.user32.UnregisterHotKey(None, hotkey_id)
                    done_event.set()

        def run(self):
            self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            msg = wintypes.MSG()
            # Force creation of the thread's Win32 message queue before signaling ready
            ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            self._ready_event.set()

            while ctypes.windll.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_APP_CMD:
                    self._process_commands()
                elif msg.message == WM_HOTKEY:
                    cb = self._callbacks.get(msg.wParam)
                    if cb:
                        threading.Thread(target=cb, daemon=True).start()
                ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
                ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))

            for hotkey_id in list(self._callbacks.keys()):
                ctypes.windll.user32.UnregisterHotKey(None, hotkey_id)
            self._callbacks.clear()

        def register(self, hotkey_str, callback):
            modifiers, vk = self._parse_hotkey(hotkey_str)
            if vk == 0:
                print(f"[HOTKEY ERROR] Unknown key in hotkey: {hotkey_str}")
                return None

            with self._id_lock:
                hotkey_id = self._next_id
                self._next_id += 1

            result_box = []
            done_event = threading.Event()
            self._cmd_queue.put(('register', hotkey_id, modifiers, vk, callback, result_box, done_event))
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, WM_APP_CMD, 0, 0)

            if done_event.wait(timeout=2.0) and result_box and result_box[0]:
                print(f"[*] Bound Native Windows Hotkey: {hotkey_str} (id={hotkey_id})")
                return hotkey_id

            print(f"[HOTKEY ERROR] Failed to register native hotkey: {hotkey_str}")
            return None

        def unregister(self, hotkey_id):
            if hotkey_id is None or not self.is_alive():
                return
            done_event = threading.Event()
            self._cmd_queue.put(('unregister', hotkey_id, done_event))
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, WM_APP_CMD, 0, 0)
            done_event.wait(timeout=2.0)

        def stop(self):
            if self.thread_id:
                ctypes.windll.user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)

elif IS_MAC:
    import AppKit
    import ApplicationServices

    MAC_VK_CODES = {
        'a': 0x00, 's': 0x01, 'd': 0x02, 'f': 0x03, 'h': 0x04, 'g': 0x05, 'z': 0x06, 'x': 0x07,
        'c': 0x08, 'v': 0x09, 'b': 0x0B, 'q': 0x0C, 'w': 0x0D, 'e': 0x0E, 'r': 0x0F, 'y': 0x10,
        't': 0x11, '1': 0x12, '2': 0x13, '3': 0x14, '4': 0x15, '6': 0x16, '5': 0x17, '=': 0x18,
        '9': 0x19, '7': 0x1A, '-': 0x1B, '8': 0x1C, '0': 0x1D, ']': 0x1E, 'o': 0x1F, 'u': 0x20,
        '[': 0x21, 'i': 0x22, 'p': 0x23, 'l': 0x25, 'j': 0x26, '\'': 0x27, 'k': 0x28, ';': 0x29,
        '\\': 0x2A, ',': 0x2B, '/': 0x2C, 'n': 0x2D, 'm': 0x2E, '.': 0x2F, '`': 0x32, 'space': 0x31,
        'enter': 0x24, 'tab': 0x30, 'esc': 0x35
    }

    class NativeHotkeyThread:
        def __init__(self, hotkey_str, callback, app_ref):
            self.hotkey_str = hotkey_str
            self.callback = callback
            self.app_ref = app_ref
            self.global_monitor = None
            self.local_monitor = None

            parts = hotkey_str.lower().split('+')
            self.req_ctrl = False
            self.req_alt = False
            self.req_shift = False
            self.req_cmd = False
            self.req_vk = None

            for part in parts:
                part = part.strip()
                if part == 'ctrl':
                    self.req_ctrl = True
                elif part == 'alt':
                    self.req_alt = True
                elif part == 'shift':
                    self.req_shift = True
                elif part in ('win', 'cmd'):
                    self.req_cmd = True
                elif part in MAC_VK_CODES:
                    self.req_vk = MAC_VK_CODES[part]

        def _check_event(self, event):
            flags = event.modifierFlags()
            has_ctrl = bool(flags & AppKit.NSEventModifierFlagControl)
            has_alt = bool(flags & AppKit.NSEventModifierFlagOption)
            has_shift = bool(flags & AppKit.NSEventModifierFlagShift)
            has_cmd = bool(flags & AppKit.NSEventModifierFlagCommand)

            if (has_ctrl == self.req_ctrl and has_alt == self.req_alt and
                    has_shift == self.req_shift and has_cmd == self.req_cmd):
                if event.keyCode() == self.req_vk:
                    # Fire callback in a separate thread so we don't stall the macOS Event Stream
                    threading.Thread(target=self.callback, daemon=True).start()
                    return True
            return False

        def _global_handler(self, event):
            self._check_event(event)

        def _local_handler(self, event):
            if self._check_event(event):
                return None
            return event

        def start(self):
            if self.req_vk is None:
                return

            if not ApplicationServices.AXIsProcessTrusted():
                print("[!] macOS Accessibility Permissions missing!")
                if self.app_ref:
                    self.app_ref.root.after(1000, lambda: self.app_ref.show_toast(
                        "⚠️ macOS Accessibility Permissions required for Hotkeys!\nGo to System Settings -> Privacy & Security -> Accessibility", 5000))

            print(f"[*] Bound Native macOS Cocoa Hotkey: {self.hotkey_str}")
            mask = 1 << 10  # NSEventMaskKeyDown
            self.global_monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(mask, self._global_handler)
            self.local_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, self._local_handler)

        def stop(self):
            if self.global_monitor:
                AppKit.NSEvent.removeMonitor_(self.global_monitor)
                self.global_monitor = None
            if self.local_monitor:
                AppKit.NSEvent.removeMonitor_(self.local_monitor)
                self.local_monitor = None

else:
    class NativeHotkeyThread:
        def __init__(self, hotkey_str, callback, app_ref=None):
            pass

        def start(self):
            pass

        def stop(self):
            pass


class PluginBase:
    def __init__(self, app):
        self.app = app
        self._hotkey_thread = None
        self._hotkey_id = None

    def setup(self):
        pass

    def teardown(self):
        self.unbind_native_hotkey()

    def config_updated(self):
        pass

    def unbind_native_hotkey(self):
        if IS_WIN and self._hotkey_id is not None:
            Win32HotkeyManager.get_instance().unregister(self._hotkey_id)
            self._hotkey_id = None
        if self._hotkey_thread:
            self._hotkey_thread.stop()
            self._hotkey_thread = None

    def bind_native_hotkey(self, hotkey_str, callback):
        self.unbind_native_hotkey()
        if not hotkey_str:
            return

        if IS_WIN:
            self._hotkey_id = Win32HotkeyManager.get_instance().register(hotkey_str, callback)
        elif IS_MAC:
            self._hotkey_thread = NativeHotkeyThread(hotkey_str, callback, self.app)
            self._hotkey_thread.start()

    def get_resource_path(self, relative_path):
        if hasattr(sys, '_MEIPASS'):
            return os.path.join(sys._MEIPASS, relative_path)
        return os.path.join(os.path.abspath("."), relative_path)


class PluginManager:
    def __init__(self, app):
        self.app = app
        self.plugins_by_name = {}

    @property
    def plugins(self):
        return list(self.plugins_by_name.values())

    def register_plugin(self, plugin_class, name=None):
        key = name or plugin_class.__name__
        if key in self.plugins_by_name:
            return self.plugins_by_name[key]
        plugin_instance = plugin_class(self.app)
        plugin_instance.setup()
        self.plugins_by_name[key] = plugin_instance
        return plugin_instance

    def unregister_plugin(self, name):
        plugin_instance = self.plugins_by_name.pop(name, None)
        if plugin_instance is not None:
            try:
                plugin_instance.teardown()
            except Exception as exc:
                print(f"[PLUGIN TEARDOWN ERROR] {name}: {exc}")

    def sync_toggleable_plugins(self, registry, enabled_map):
        for name in registry:
            if not enabled_map.get(name, False) and name in self.plugins_by_name:
                self.unregister_plugin(name)
        for name, plugin_class in registry.items():
            if enabled_map.get(name, False) and name not in self.plugins_by_name:
                self.register_plugin(plugin_class, name=name)

    def broadcast(self, event_name, *args, **kwargs):
        for plugin in list(self.plugins_by_name.values()):
            method = getattr(plugin, event_name, None)
            if callable(method):
                method(*args, **kwargs)

    def teardown_all(self):
        for name in list(self.plugins_by_name.keys()):
            self.unregister_plugin(name)
        if IS_WIN:
            Win32HotkeyManager.shutdown_if_running()
