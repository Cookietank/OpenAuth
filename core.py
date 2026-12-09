import hashlib
import math
import time
import urllib.parse

import pyotp

ALGORITHMS = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}


class StandardAuthAccount:
    """Represents a single RFC 6238 OATH TOTP account."""

    def __init__(self, uri):
        self.uri = uri

        parsed_uri = urllib.parse.urlparse(uri)
        if parsed_uri.scheme != "otpauth" or parsed_uri.netloc != "totp":
            raise ValueError("Only OATH TOTP is supported.")

        qs = urllib.parse.parse_qs(parsed_uri.query)
        if "secret" not in qs or not qs["secret"][0].strip():
            raise ValueError("No secret key found in the QR code.")

        secret = qs["secret"][0].strip().replace(" ", "").upper()

        # Extract Meta-data robustly (avoids pyotp's strict mismatch error)
        self.issuer = qs.get("issuer", ["Unknown"])[0]
        path_label = urllib.parse.unquote(parsed_uri.path.lstrip("/"))

        # Clean up path label (e.g., "Microsoft:user@domain.com")
        if ":" in path_label:
            parts = path_label.split(":", 1)
            if self.issuer == "Unknown":
                self.issuer = parts[0]
            self.name = parts[1].strip()
        else:
            self.name = path_label

        try:
            interval = int(qs.get("period", [30])[0])
            digits = int(qs.get("digits", [6])[0])
        except ValueError as exc:
            raise ValueError("Invalid period or digits parameter in URI.") from exc

        if interval <= 0:
            raise ValueError("TOTP period must be a positive integer.")
        if digits not in (6, 7, 8):
            raise ValueError("TOTP digits must be 6, 7, or 8.")

        algorithm = qs.get("algorithm", ["SHA1"])[0].upper()
        if algorithm not in ALGORITHMS:
            raise ValueError(f"Unsupported TOTP algorithm: {algorithm}")

        self.interval = interval
        self.digits = digits
        self.algorithm = algorithm

        # Construct TOTP manually to bypass strict pyotp URI parsing checks
        self.totp = pyotp.TOTP(
            secret,
            digits=digits,
            interval=interval,
            digest=ALGORITHMS[algorithm],
        )

        # Validate secret immediately so malformed base32 fails on add_account
        try:
            self.totp.now()
        except Exception as exc:
            raise ValueError(f"Invalid TOTP secret: {exc}") from exc

    def get_current_code(self):
        return self.totp.now()

    def get_epoch(self, now=None):
        ts = time.time() if now is None else now
        return int(ts) // self.interval

    def get_precise_time_remaining(self, now=None):
        ts = time.time() if now is None else now
        return self.interval - (ts % self.interval)

    def get_time_remaining(self, now=None):
        rem = math.ceil(self.get_precise_time_remaining(now))
        return max(1, min(self.interval, rem))
