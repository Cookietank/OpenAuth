import socket
import tkinter as tk
from tkinter import ttk
from plugin_manager import PluginBase


class LocalBroadcasterPlugin(PluginBase):
    def setup(self):
        self.broadcast_states = {}
        self.app.account_ui_hooks.append(self.inject_ui)
        self.app.tick_hooks.append(self.on_code_reset)

    def inject_ui(self, acc, frame):
        """Adds the toggle button and port text to the bottom of the account frame."""
        port = 50000 + self.app.accounts.index(acc)
        acc.broadcast_port = port

        b_frame = tk.Frame(frame, bg=frame.cget("bg"))
        b_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=5)

        is_on = tk.BooleanVar(value=self.broadcast_states.get(acc.uri, False))

        def on_toggle(a=acc, v=is_on):
            self.broadcast_states[a.uri] = v.get()

        chk = ttk.Checkbutton(b_frame, text="Local Broadcast", variable=is_on, command=on_toggle)
        chk.pack(side=tk.LEFT, padx=5)

        lbl = ttk.Label(
            b_frame,
            text=f"UDP Port: {port}",
            foreground=self.app.colors.get("handle", "gray"),
            background=frame.cget("bg"),
            font=("Helvetica", 8),
        )
        lbl.pack(side=tk.RIGHT, padx=5)

    def on_code_reset(self):
        """Called by app.py when the TOTP epoch rolls over."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for acc in self.app.accounts:
                if self.broadcast_states.get(acc.uri, False):
                    port = getattr(acc, 'broadcast_port', None)
                    if port:
                        code = acc.get_current_code()
                        try:
                            sock.sendto(code.encode('utf-8'), ('127.0.0.1', port))
                        except Exception as exc:
                            print(f"Failed to broadcast {acc.name}: {exc}")

    def teardown(self):
        if self.inject_ui in self.app.account_ui_hooks:
            self.app.account_ui_hooks.remove(self.inject_ui)
        if self.on_code_reset in self.app.tick_hooks:
            self.app.tick_hooks.remove(self.on_code_reset)
        super().teardown()
