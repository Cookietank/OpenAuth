import json
import os
import re
import socket
import stat
import struct
import sys

NMH_NAME = "com.cookietank.openauth"
FIREFOX_EXTENSION_ID = "openauth@cookietank.github.io"
IPC_PORT = 50052
MAX_NATIVE_MESSAGE_BYTES = 1_048_576
DEFAULT_ALLOWED_ORIGINS = (
    "login.microsoftonline.com",
    "login.live.com",
    "login.microsoft.com",
    "accounts.google.com",
    "github.com",
)


def get_appdata_dir():
    if sys.platform == "win32":
        return os.path.join(os.getenv("APPDATA", ""), "OpenAuth")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/OpenAuth")
    return os.path.abspath("OpenAuth_Data")


def read_ipc_token(appdata_dir=None):
    base_dir = appdata_dir or get_appdata_dir()
    token_path = os.path.join(base_dir, "ipc_token")
    try:
        with open(token_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def read_native_message(stream):
    raw_len = stream.read(4)
    if not raw_len or len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > MAX_NATIVE_MESSAGE_BYTES:
        return None
    payload = stream.read(msg_len)
    if not payload or len(payload) < msg_len:
        return None
    return json.loads(payload.decode("utf-8"))


def write_native_message(stream, obj):
    encoded = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    stream.write(struct.pack("<I", len(encoded)))
    stream.write(encoded)
    stream.flush()


def forward_to_openauth(message, port=IPC_PORT, appdata_dir=None, timeout=8.0):
    payload = dict(message) if isinstance(message, dict) else {}
    if "ipc_token" not in payload:
        payload["ipc_token"] = read_ipc_token(appdata_dir)

    wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.sendall(wire)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
        raw_reply = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8")
        return json.loads(raw_reply)
    except OSError:
        return {"ok": False, "error": "openauth_not_running"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def run_nmh_loop(stdin=None, stdout=None, port=IPC_PORT, appdata_dir=None):
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer

    while True:
        msg = read_native_message(in_stream)
        if msg is None:
            break
        resp = forward_to_openauth(msg, port=port, appdata_dir=appdata_dir)
        write_native_message(out_stream, resp)


def build_manifest(host_path, extension_ids):
    return {
        "name": NMH_NAME,
        "description": "OpenAuth Native Messaging Host for Smart Auto-Login",
        "path": host_path,
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/" for eid in extension_ids],
    }


def build_firefox_manifest(host_path, extension_ids=None):
    return {
        "name": NMH_NAME,
        "description": "OpenAuth Native Messaging Host for Smart Auto-Login",
        "path": host_path,
        "type": "stdio",
        "allowed_extensions": extension_ids or [FIREFOX_EXTENSION_ID],
    }


def _ensure_launcher_script(base_dir):
    os.makedirs(base_dir, exist_ok=True)
    app_py_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")

    if sys.platform == "win32":
        launcher_path = os.path.join(base_dir, "openauth_nmh.bat")
        if getattr(sys, "frozen", False):
            launcher_cmd = f'@echo off\r\n"{sys.executable}" --nmh\r\n'
        else:
            launcher_cmd = f'@echo off\r\n"{sys.executable}" "{app_py_path}" --nmh\r\n'
        with open(launcher_path, "w", encoding="utf-8") as f:
            f.write(launcher_cmd)
    else:
        launcher_path = os.path.join(base_dir, "openauth_nmh.sh")
        if getattr(sys, "frozen", False):
            launcher_cmd = f'#!/bin/sh\nexec "{sys.executable}" --nmh\n'
        else:
            launcher_cmd = f'#!/bin/sh\nexec "{sys.executable}" "{app_py_path}" --nmh\n'
        with open(launcher_path, "w", encoding="utf-8") as f:
            f.write(launcher_cmd)
        os.chmod(launcher_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)

    return launcher_path


def install_native_messaging_host(extension_id, appdata_dir=None, register_os=True):
    clean_id = (extension_id or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9]{16,64}", clean_id):
        raise ValueError("Invalid Extension ID. Expected an alphanumeric Chrome/Edge extension ID.")

    base_dir = appdata_dir or get_appdata_dir()
    launcher_path = _ensure_launcher_script(base_dir)

    manifest_path = os.path.join(base_dir, f"{NMH_NAME}.json")
    manifest = build_manifest(launcher_path, [clean_id])
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    if register_os:
        if sys.platform == "win32":
            import winreg
            for subkey in (
                rf"Software\Google\Chrome\NativeMessagingHosts\{NMH_NAME}",
                rf"Software\Microsoft\Edge\NativeMessagingHosts\{NMH_NAME}",
            ):
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, manifest_path)
        elif sys.platform == "darwin":
            import shutil
            for target_dir in (
                os.path.expanduser("~/Library/Application Support/Google/Chrome/NativeMessagingHosts"),
                os.path.expanduser("~/Library/Application Support/Microsoft Edge/NativeMessagingHosts"),
            ):
                os.makedirs(target_dir, exist_ok=True)
                shutil.copy2(manifest_path, os.path.join(target_dir, f"{NMH_NAME}.json"))

    return manifest_path


def install_firefox_native_messaging_host(appdata_dir=None, register_os=True, extension_id=FIREFOX_EXTENSION_ID):
    base_dir = appdata_dir or get_appdata_dir()
    launcher_path = _ensure_launcher_script(base_dir)

    manifest_path = os.path.join(base_dir, f"{NMH_NAME}.firefox.json")
    manifest = build_firefox_manifest(launcher_path, [extension_id])
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    if register_os:
        if sys.platform == "win32":
            import winreg
            subkey = rf"Software\Mozilla\NativeMessagingHosts\{NMH_NAME}"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, manifest_path)
        elif sys.platform == "darwin":
            import shutil
            target_dir = os.path.expanduser("~/Library/Application Support/Mozilla/NativeMessagingHosts")
            os.makedirs(target_dir, exist_ok=True)
            shutil.copy2(manifest_path, os.path.join(target_dir, f"{NMH_NAME}.json"))
        else:
            import shutil
            target_dir = os.path.expanduser("~/.mozilla/native-messaging-hosts")
            os.makedirs(target_dir, exist_ok=True)
            shutil.copy2(manifest_path, os.path.join(target_dir, f"{NMH_NAME}.json"))

    return manifest_path
