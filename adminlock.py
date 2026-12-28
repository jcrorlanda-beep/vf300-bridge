"""Admin PIN for the bridge window. Locked, the window shows only a status dashboard; settings, the punch table,
exports and the queue reset need the PIN. The PIN is stored as a salted PBKDF2 hash in config.json. It guards the
window only: anyone who can open config.json can read the settings there, so keep the PC's Windows login private.
Forgotten PIN: "Forgot PIN" takes a Bearer token the site accepts (only a site admin can make one) and sets a new PIN."""
from __future__ import annotations

import hashlib
import hmac
import os

ITERATIONS = 200_000
MIN_LEN = 4
IDLE_LOCK_MINUTES = 5


def hash_pin(pin: str, salt: bytes | None = None) -> str:
    pin = (pin or "").strip()
    if len(pin) < MIN_LEN:
        raise ValueError(f"The PIN must have at least {MIN_LEN} characters.")
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def check_pin(pin: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", (pin or "").strip().encode("utf-8"), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(got.hex(), digest)
    except (ValueError, TypeError):
        return False
