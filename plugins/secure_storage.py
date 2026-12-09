import hashlib
import json
import os
import subprocess
import sys
from plugin_manager import PluginBase

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

try:
    import keyring
except ImportError:
    keyring = None


class SecureStoragePlugin(PluginBase):
    SERVICE_NAME = "ModularDesktopAuthenticator"
    ACCOUNT_KEY = "TOTP_Secrets"

    def setup(self):
        self.load_accounts()

    def on_accounts_changed(self):
        self.save_accounts()

    # =========================================================
    # LEGACY MAC HARDWARE-KEY MIGRATION (READ-ONLY)
    # =========================================================
    def _get_mac_secrets_path(self):
        appdata = os.path.expanduser('~/Library/Application Support/OpenAuth')
        return os.path.join(appdata, "secrets.dat")

    def _get_mac_hardware_key(self):
        try:
            out = subprocess.check_output(['ioreg', '-rd1', '-c', 'IOPlatformExpertDevice']).decode('utf-8')
            for line in out.split('\n'):
                if 'IOPlatformUUID' in line:
                    uuid = line.split('=')[1].strip(' "')
                    return hashlib.sha256(uuid.encode('utf-8')).digest()
        except Exception:
            pass
        return hashlib.sha256(b"fallback_mac_key_999").digest()

    def _xor_crypt(self, data_bytes, key_bytes):
        key_len = len(key_bytes)
        return bytes([b ^ key_bytes[i % key_len] for i, b in enumerate(data_bytes)])

    def _migrate_legacy_mac_secrets(self):
        secrets_path = self._get_mac_secrets_path()
        if not os.path.exists(secrets_path):
            return []
        try:
            with open(secrets_path, "rb") as f:
                encrypted = f.read()
            key = self._get_mac_hardware_key()
            decrypted = self._xor_crypt(encrypted, key).decode('utf-8')
            uris = json.loads(decrypted)
            if isinstance(uris, list):
                return uris
        except Exception as exc:
            print(f"Failed to migrate legacy Mac secrets: {exc}")
        return []

    # =========================================================
    # CORE LOAD & SAVE LOGIC (OS KEYRING / KEYCHAIN)
    # =========================================================
    def load_accounts(self):
        uris = []
        migrated = False

        if (IS_WIN or IS_MAC) and keyring is not None:
            try:
                stored_data = keyring.get_password(self.SERVICE_NAME, self.ACCOUNT_KEY)
                if stored_data:
                    uris = json.loads(stored_data)
                elif IS_MAC:
                    uris = self._migrate_legacy_mac_secrets()
                    if uris:
                        migrated = True
            except Exception as exc:
                print(f"Failed to load accounts securely: {exc}")

        for uri in uris:
            self.app.add_account(uri, save=False, refresh=False)

        if migrated:
            self.save_accounts()
            try:
                os.remove(self._get_mac_secrets_path())
            except Exception:
                pass

    def save_accounts(self):
        uris = [acc.uri for acc in self.app.accounts]

        if (IS_WIN or IS_MAC) and keyring is not None:
            try:
                keyring.set_password(self.SERVICE_NAME, self.ACCOUNT_KEY, json.dumps(uris))
            except Exception as exc:
                print(f"Failed to save accounts securely: {exc}")
