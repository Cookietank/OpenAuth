import glob
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import pyotp

import app
import nmh_host
from core import StandardAuthAccount
from plugin_manager import PluginBase, PluginManager
from plugins.auto_login import AutoLoginPlugin
from plugins.secure_storage import SecureStoragePlugin
from plugins.smart_uia import STATUS_ABORTED, STATUS_HANDLED, STATUS_NOT_FOUND
from plugins.tailscale_sync import TailscaleSyncPlugin, _detect_bind_host


class TestStandardAuthAccount(unittest.TestCase):
    BASE_SECRET = "JBSWY3DPEHPK3PXP"

    def test_standard_6_digit_sha1(self):
        uri = f"otpauth://totp/Microsoft:user@example.com?secret={self.BASE_SECRET}&issuer=Microsoft"
        acc = StandardAuthAccount(uri)
        self.assertEqual(acc.issuer, "Microsoft")
        self.assertEqual(acc.name, "user@example.com")
        self.assertEqual(acc.digits, 6)
        self.assertEqual(acc.interval, 30)
        self.assertEqual(acc.algorithm, "SHA1")
        code = acc.get_current_code()
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

    def test_8_digit_60s_sha256(self):
        uri = (
            f"otpauth://totp/Custom:alice?secret={self.BASE_SECRET}"
            "&issuer=Custom&digits=8&period=60&algorithm=SHA256"
        )
        acc = StandardAuthAccount(uri)
        self.assertEqual(acc.digits, 8)
        self.assertEqual(acc.interval, 60)
        self.assertEqual(acc.algorithm, "SHA256")
        self.assertEqual(len(acc.get_current_code()), 8)

    def test_7_digit_sha512(self):
        uri = (
            f"otpauth://totp/Corp:bob?secret={self.BASE_SECRET}"
            "&digits=7&algorithm=SHA512"
        )
        acc = StandardAuthAccount(uri)
        self.assertEqual(acc.digits, 7)
        self.assertEqual(acc.algorithm, "SHA512")
        self.assertEqual(len(acc.get_current_code()), 7)

    def test_invalid_secret_raises_value_error(self):
        with self.assertRaises(ValueError):
            StandardAuthAccount("otpauth://totp/Test:user?secret=NOT_VALID_BASE32!!!")

    def test_invalid_params_raise_value_error(self):
        with self.assertRaises(ValueError):
            StandardAuthAccount(f"otpauth://totp/Test:user?secret={self.BASE_SECRET}&digits=5")
        with self.assertRaises(ValueError):
            StandardAuthAccount(f"otpauth://totp/Test:user?secret={self.BASE_SECRET}&period=0")
        with self.assertRaises(ValueError):
            StandardAuthAccount(f"otpauth://totp/Test:user?secret={self.BASE_SECRET}&algorithm=MD5")

    def test_epoch_and_precise_time_remaining(self):
        uri = f"otpauth://totp/Test:user?secret={self.BASE_SECRET}&period=30"
        acc = StandardAuthAccount(uri)
        self.assertEqual(acc.get_epoch(now=60.0), 2)
        self.assertAlmostEqual(acc.get_precise_time_remaining(now=58.5), 1.5, places=3)
        self.assertEqual(acc.get_time_remaining(now=58.5), 2)
        self.assertEqual(acc.get_time_remaining(now=60.0), 30)


class DummyPluginA(PluginBase):
    events = []

    def setup(self):
        self.events.append("setup_a")

    def teardown(self):
        self.events.append("teardown_a")
        super().teardown()


class DummyPluginB(PluginBase):
    events = []

    def setup(self):
        self.events.append("setup_b")

    def teardown(self):
        self.events.append("teardown_b")
        super().teardown()


class TestPluginManager(unittest.TestCase):
    def setUp(self):
        DummyPluginA.events.clear()
        DummyPluginB.events.clear()
        self.mgr = PluginManager(app=types.SimpleNamespace())

    def test_register_broadcast_unregister_and_sync(self):
        registry = {"A": DummyPluginA, "B": DummyPluginB}
        self.mgr.sync_toggleable_plugins(registry, {"A": True, "B": False})
        self.assertIn("A", self.mgr.plugins_by_name)
        self.assertNotIn("B", self.mgr.plugins_by_name)
        self.assertEqual(DummyPluginA.events, ["setup_a"])

        # Live toggle: disable A, enable B
        self.mgr.sync_toggleable_plugins(registry, {"A": False, "B": True})
        self.assertNotIn("A", self.mgr.plugins_by_name)
        self.assertIn("B", self.mgr.plugins_by_name)
        self.assertEqual(DummyPluginA.events, ["setup_a", "teardown_a"])
        self.assertEqual(DummyPluginB.events, ["setup_b"])

        self.mgr.teardown_all()
        self.assertEqual(DummyPluginB.events, ["setup_b", "teardown_b"])


class TestTailscaleSync(unittest.TestCase):
    def test_detect_bind_host_never_0000(self):
        with patch("plugins.tailscale_sync.subprocess.run", side_effect=FileNotFoundError), \
             patch("plugins.tailscale_sync.socket.getaddrinfo", return_value=[]):
            host = _detect_bind_host("auto")
            self.assertEqual(host, "127.0.0.1")
            self.assertNotEqual(host, "0.0.0.0")

            host2 = _detect_bind_host("0.0.0.0")
            self.assertNotEqual(host2, "0.0.0.0")

    def test_http_auth_and_rate_limiting(self):
        # Pick an ephemeral free port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        acc = StandardAuthAccount("otpauth://totp/Test:u@e.com?secret=JBSWY3DPEHPK3PXP")
        fake_app = types.SimpleNamespace(
            accounts=[acc],
            config={
                "tailscale": {
                    "port": port,
                    "bind_host": "127.0.0.1",
                    "api_token": "secret-token-123",
                }
            },
        )
        plugin = TailscaleSyncPlugin(fake_app)
        plugin.setup()
        try:
            # Wait briefly for server thread to bind
            for _ in range(30):
                if plugin.server is not None:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(plugin.server)

            url = f"http://127.0.0.1:{port}/"

            # Valid token -> 200 + current TOTP code
            req = urllib.request.Request(url, headers={"Authorization": "Bearer secret-token-123"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
                self.assertEqual(body, acc.get_current_code())

            # 5 invalid attempts -> 401, 6th -> 429 rate limited
            for i in range(5):
                bad_req = urllib.request.Request(url, headers={"Authorization": "Bearer wrong"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=2)
                self.assertEqual(ctx.exception.code, 401, f"Expected 401 on attempt {i+1}")

            req_429 = urllib.request.Request(url, headers={"Authorization": "Bearer secret-token-123"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_429, timeout=2)
            self.assertEqual(ctx.exception.code, 429)
        finally:
            plugin.teardown()


class TestSecureStorage(unittest.TestCase):
    def test_on_accounts_changed_saves_without_monkey_patching(self):
        acc = StandardAuthAccount("otpauth://totp/Test:u@e.com?secret=JBSWY3DPEHPK3PXP")
        add_calls = []

        def fake_add(uri, save=True, refresh=True):
            add_calls.append((uri, save, refresh))
            return True

        fake_app = types.SimpleNamespace(accounts=[acc], add_account=fake_add)
        plugin = SecureStoragePlugin(fake_app)

        with patch("plugins.secure_storage.keyring") as mock_keyring:
            mock_keyring.get_password.return_value = None
            plugin.setup()
            # add_account must NOT be monkey-patched
            self.assertIs(fake_app.add_account, fake_add)

            plugin.on_accounts_changed()
            mock_keyring.set_password.assert_called_once()
            args = mock_keyring.set_password.call_args[0]
            self.assertEqual(args[0], SecureStoragePlugin.SERVICE_NAME)
            self.assertEqual(args[1], SecureStoragePlugin.ACCOUNT_KEY)
            self.assertIn(acc.uri, args[2])

    def test_legacy_mac_xor_decrypt(self):
        plugin = SecureStoragePlugin(types.SimpleNamespace(accounts=[]))
        key = b"test_32_byte_key_0123456789abcde"
        payload = b'["otpauth://totp/Test:u@e.com?secret=JBSWY3DPEHPK3PXP"]'
        enc = plugin._xor_crypt(payload, key)
        dec = plugin._xor_crypt(enc, key)
        self.assertEqual(dec, payload)


class TestUpdaterAndIPC(unittest.TestCase):
    def test_parse_sha256_sums(self):
        sample = (
            "a" * 64 + "  OpenAuth_v2.0.0_win.exe\n"
            + "B" * 64 + " *OpenAuth_v2.0.0_macOS.dmg\n"
            + "invalid line\n"
        )
        sums = app.parse_sha256_sums(sample)
        self.assertEqual(sums["OpenAuth_v2.0.0_win.exe"], "a" * 64)
        self.assertEqual(sums["OpenAuth_v2.0.0_macOS.dmg"], "b" * 64)
        self.assertEqual(len(sums), 2)

    def test_single_instance_ipc_roundtrip(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        srv = app.acquire_single_instance_socket(port=port)
        self.assertIsNotNone(srv)

        received = []
        done = threading.Event()

        def server_once():
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(64)
                received.append(data)
                conn.sendall(app.IPC_OK_MSG)
            done.set()

        t = threading.Thread(target=server_once, daemon=True)
        t.start()

        try:
            second = app.acquire_single_instance_socket(port=port)
            self.assertIsNone(second)
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(received, [app.IPC_SHOW_MSG])
        finally:
            srv.close()


class TestStaticAudit(unittest.TestCase):
    def test_no_os_system_or_code_logging_or_unguarded_winreg(self):
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        py_files = (
            glob.glob(os.path.join(root_dir, "*.py"))
            + glob.glob(os.path.join(root_dir, "plugins", "*.py"))
        )
        for path in py_files:
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn("os.system(", src, f"os.system found in {path}")
            self.assertNotIn("Copying code:", src, f"Live code logging found in {path}")

        with open(os.path.join(root_dir, "app.py"), "r", encoding="utf-8") as f:
            app_src = f.read()
        self.assertIsNone(re.search(r"^import winreg\b", app_src, re.MULTILINE))
        self.assertRegex(app.APP_VERSION, r"^v\d+\.\d+\.\d+(?:\.\d+)?$")


class TestSmartAutoLoginAndNMH(unittest.TestCase):
    def setUp(self):
        self.acc_ms = StandardAuthAccount(
            "otpauth://totp/Microsoft:alice@contoso.com?secret=JBSWY3DPEHPK3PXP&issuer=Microsoft"
        )
        self.acc_gh = StandardAuthAccount(
            "otpauth://totp/GitHub:alice-dev?secret=JBSWY3DPEHPK3PXP&issuer=GitHub"
        )

    def test_ipc_json_protocol_ping_auth_origin_and_account_selection(self):
        accounts = [self.acc_ms, self.acc_gh]
        ping = app.handle_ipc_json_request({"type": "PING"}, "tok123", accounts)
        self.assertTrue(ping["ok"])
        self.assertEqual(ping["accounts"], 2)

        unauth = app.handle_ipc_json_request(
            {"type": "REQUEST_TOTP", "ipc_token": "bad", "origin": "https://login.microsoftonline.com"},
            "tok123",
            accounts,
        )
        self.assertFalse(unauth["ok"])
        self.assertEqual(unauth["error"], "unauthorized")

        bad_origin = app.handle_ipc_json_request(
            {"type": "REQUEST_TOTP", "ipc_token": "tok123", "origin": "https://evil.example.org"},
            "tok123",
            accounts,
        )
        self.assertFalse(bad_origin["ok"])
        self.assertEqual(bad_origin["error"], "origin_not_allowed")

        ok_resp = app.handle_ipc_json_request(
            {
                "type": "REQUEST_TOTP",
                "ipc_token": "tok123",
                "origin": "https://github.com",
                "wait_if_expiring_secs": 0,
            },
            "tok123",
            accounts,
        )
        self.assertTrue(ok_resp["ok"])
        self.assertEqual(ok_resp["account"], "GitHub - alice-dev")
        self.assertEqual(ok_resp["code"], self.acc_gh.get_current_code())

    def test_nmh_framing_and_loopback_forward(self):
        buf = io.BytesIO()
        nmh_host.write_native_message(buf, {"type": "PING"})
        buf.seek(0)
        decoded = nmh_host.read_native_message(buf)
        self.assertEqual(decoded, {"type": "PING"})

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]

            def handle_one():
                conn, _ = srv.accept()
                with conn:
                    raw = conn.recv(4096).split(b"\n", 1)[0]
                    req = json.loads(raw.decode("utf-8"))
                    resp = app.handle_ipc_json_request(req, "secret-tok", [self.acc_ms])
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            t = threading.Thread(target=handle_one, daemon=True)
            t.start()

            with tempfile.TemporaryDirectory() as tmp:
                with open(os.path.join(tmp, "ipc_token"), "w", encoding="utf-8") as f:
                    f.write("secret-tok")
                reply = nmh_host.forward_to_openauth(
                    {"type": "REQUEST_TOTP", "origin": "https://login.microsoftonline.com", "wait_if_expiring_secs": 0},
                    port=port,
                    appdata_dir=tmp,
                )
                self.assertTrue(reply["ok"])
                self.assertEqual(reply["code"], self.acc_ms.get_current_code())

    def test_nmh_manifest_install_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = nmh_host.install_native_messaging_host(
                "abcdefghijklmnopqrstuvwxyz123456",
                appdata_dir=tmp,
                register_os=False,
            )
            self.assertTrue(os.path.exists(manifest_path))
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            self.assertEqual(manifest["name"], nmh_host.NMH_NAME)
            self.assertTrue(os.path.exists(manifest["path"]))
            self.assertEqual(
                manifest["allowed_origins"],
                ["chrome-extension://abcdefghijklmnopqrstuvwxyz123456/"],
            )

    def _make_fake_autologin_plugin(self, mode):
        fake_root = types.SimpleNamespace(after=lambda ms, fn, *a: fn(*a) if ms == 0 else None)
        copied = []
        toasts = []
        fake_app = types.SimpleNamespace(
            root=fake_root,
            accounts=[self.acc_ms],
            config={
                "hotkeys": {
                    "Auto-Login": "ctrl+alt+q",
                    "auto_login_mode": mode,
                    "auto_login_delay": 0.0,
                    "auto_login_ways": 2,
                }
            },
            copy_to_clipboard=lambda c: copied.append(c),
            show_toast=lambda m, d=2500: toasts.append(m),
        )
        return AutoLoginPlugin(fake_app), copied, toasts

    def test_autologin_modes_and_legacy_fallback(self):
        # 1. Explicit legacy mode skips smart UIA and runs legacy macro
        plugin_leg, _, _ = self._make_fake_autologin_plugin("legacy")
        with patch("plugins.auto_login.try_smart_autologin") as mock_uia, \
             patch.object(plugin_leg, "_run_legacy_sequence") as mock_legacy:
            plugin_leg._run_sequence()
            mock_uia.assert_not_called()
            mock_legacy.assert_called_once()

        # 2. Smart mode + STATUS_NOT_FOUND cleanly falls back to legacy macro
        plugin_fb, _, _ = self._make_fake_autologin_plugin("smart")
        with patch("plugins.auto_login.try_smart_autologin", return_value=(STATUS_NOT_FOUND, "no match")), \
             patch.object(plugin_fb, "_run_legacy_sequence") as mock_legacy:
            plugin_fb._run_sequence()
            mock_legacy.assert_called_once()

        # 3. Smart mode + STATUS_HANDLED skips legacy macro
        plugin_ok, _, _ = self._make_fake_autologin_plugin("smart")
        with patch("plugins.auto_login.try_smart_autologin", return_value=(STATUS_HANDLED, "ok")), \
             patch.object(plugin_ok, "_run_legacy_sequence") as mock_legacy:
            plugin_ok._run_sequence()
            mock_legacy.assert_not_called()

        # 4. Smart mode + STATUS_ABORTED skips legacy macro (prevents double-navigation)
        plugin_ab, _, _ = self._make_fake_autologin_plugin("smart")
        with patch("plugins.auto_login.try_smart_autologin", return_value=(STATUS_ABORTED, "timeout")), \
             patch.object(plugin_ab, "_run_legacy_sequence") as mock_legacy:
            plugin_ab._run_sequence()
            mock_legacy.assert_not_called()

    def test_legacy_macro_executes_without_regression(self):
        plugin, copied, _ = self._make_fake_autologin_plugin("legacy")
        sent_keys = []
        fake_kb = types.SimpleNamespace(
            release=lambda k: None,
            send=lambda k: sent_keys.append(k),
        )
        with patch("plugins.auto_login.keyboard", fake_kb), \
             patch("plugins.auto_login.time.sleep", return_value=None), \
             patch.object(plugin, "_get_fresh_code_with_rollover", return_value="123456"):
            plugin._run_legacy_sequence()
        self.assertEqual(copied, ["123456"])
        self.assertEqual(sent_keys, ["tab", "enter", "tab", "enter", "ctrl+v", "enter"])

    def test_browser_extension_manifest_valid(self):
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ext_dir = os.path.join(root_dir, "browser_extension")
        ff_dir = os.path.join(root_dir, "browser_extension_firefox")

        with open(os.path.join(ext_dir, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertIn("nativeMessaging", manifest["permissions"])

        with open(os.path.join(ff_dir, "manifest.json"), "r", encoding="utf-8") as f:
            ff_manifest = json.load(f)
        self.assertEqual(ff_manifest["manifest_version"], 3)
        self.assertEqual(ff_manifest["browser_specific_settings"]["gecko"]["id"], nmh_host.FIREFOX_EXTENSION_ID)
        self.assertEqual(ff_manifest["background"]["scripts"], ["background.js"])

        for fname in ("background.js", "content.js", "popup.html", "popup.js"):
            p_chrome = os.path.join(ext_dir, fname)
            p_ff = os.path.join(ff_dir, fname)
            self.assertTrue(os.path.exists(p_chrome), f"Missing {p_chrome}")
            self.assertTrue(os.path.exists(p_ff), f"Missing {p_ff}")
            with open(p_chrome, "rb") as fc, open(p_ff, "rb") as ff:
                self.assertEqual(fc.read(), ff.read(), f"{fname} diverged between Chrome and Firefox")

    def test_firefox_nmh_manifest_install_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = nmh_host.install_firefox_native_messaging_host(appdata_dir=tmp, register_os=False)
            self.assertTrue(os.path.exists(manifest_path))
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            self.assertEqual(manifest["name"], nmh_host.NMH_NAME)
            self.assertEqual(manifest["allowed_extensions"], [nmh_host.FIREFOX_EXTENSION_ID])
            self.assertTrue(os.path.exists(manifest["path"]))

    def test_github_actions_release_workflow_exists(self):
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        wf_path = os.path.join(root_dir, ".github", "workflows", "release.yml")
        self.assertTrue(os.path.exists(wf_path))
        with open(wf_path, "r", encoding="utf-8") as f:
            wf = f.read()
        for job in ("test:", "build-windows:", "build-macos:", "package-extensions:", "release:"):
            self.assertIn(job, wf)


if __name__ == "__main__":
    unittest.main()
