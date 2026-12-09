import hmac
import ipaddress
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from plugin_manager import PluginBase

IS_WIN = sys.platform == "win32"
TAILSCALE_NET = ipaddress.IPv4Network("100.64.0.0/10")
RATE_LIMIT_WINDOW_SECS = 60
RATE_LIMIT_MAX_FAILURES = 5


def _detect_bind_host(config_host="auto"):
    """Determine bind host, preferring Tailscale CGNAT IP and never 0.0.0.0."""
    if config_host and config_host not in ("auto", "0.0.0.0"):
        return config_host

    try:
        kwargs = {"capture_output": True, "text": True, "timeout": 2}
        if IS_WIN:
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        res = subprocess.run(["tailscale", "ip", "-4"], **kwargs)
        if res.returncode == 0:
            candidate = res.stdout.strip().splitlines()[0].strip()
            if ipaddress.IPv4Address(candidate) in TAILSCALE_NET:
                return candidate
    except Exception:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip_str = info[4][0]
            if ipaddress.IPv4Address(ip_str) in TAILSCALE_NET:
                return ip_str
    except Exception:
        pass

    return "127.0.0.1"


class TailscaleAPIHandler(BaseHTTPRequestHandler):
    def _is_rate_limited(self, client_ip):
        now = time.monotonic()
        with self.server.auth_lock:
            attempts = [
                ts for ts in self.server.auth_failures.get(client_ip, [])
                if now - ts < RATE_LIMIT_WINDOW_SECS
            ]
            self.server.auth_failures[client_ip] = attempts
            return len(attempts) >= RATE_LIMIT_MAX_FAILURES

    def _record_failure(self, client_ip):
        now = time.monotonic()
        with self.server.auth_lock:
            attempts = self.server.auth_failures.setdefault(client_ip, [])
            attempts.append(now)

    def do_GET(self):
        client_ip = self.client_address[0]
        if self._is_rate_limited(client_ip):
            self.send_response(429)
            self.end_headers()
            self.wfile.write(b"Too Many Requests")
            return

        plugin = self.server.plugin
        expected_token = plugin.app.config.get("tailscale", {}).get("api_token", "")
        auth_header = self.headers.get("Authorization") or ""

        if not expected_token or not hmac.compare_digest(auth_header, f"Bearer {expected_token}"):
            self._record_failure(client_ip)
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Unauthorized")
            return

        if not plugin.app.accounts:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"No accounts provisioned")
            return

        primary_code = plugin.app.accounts[0].get_current_code()
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(primary_code.encode("utf-8"))

    def log_message(self, format, *args):
        pass


class TailscaleSyncPlugin(PluginBase):
    def setup(self):
        self.server = None
        self._server_lock = threading.Lock()
        self._stopped = False
        threading.Thread(target=self.start_server, daemon=True).start()

    def start_server(self):
        if self._stopped:
            return
        ts_cfg = self.app.config.get("tailscale", {})
        port = int(ts_cfg.get("port", 50051))
        bind_host = _detect_bind_host(ts_cfg.get("bind_host", "auto"))

        try:
            srv = ThreadingHTTPServer((bind_host, port), TailscaleAPIHandler)
            srv.plugin = self
            srv.auth_failures = {}
            srv.auth_lock = threading.Lock()
            with self._server_lock:
                if self._stopped:
                    srv.server_close()
                    return
                self.server = srv
            print(f"Tailscale Sync Server listening on {bind_host}:{port}")
            srv.serve_forever()
        except Exception as exc:
            print(f"Failed to start Tailscale server: {exc}")

    def _stop_server(self):
        with self._server_lock:
            srv = self.server
            self.server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def config_updated(self):
        new_port = int(self.app.config.get("tailscale", {}).get("port", 50051))
        if self.server and self.server.server_port != new_port:
            def restart_srv():
                self._stop_server()
                self.start_server()
            threading.Thread(target=restart_srv, daemon=True).start()

    def teardown(self):
        self._stopped = True
        self._stop_server()
        super().teardown()
