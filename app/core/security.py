"""Login throttling, TOTP multi-factor auth, security headers, public-endpoint rate limits."""
import base64
import hashlib
import hmac
import struct
import time
from datetime import datetime, timedelta, timezone

from app.core.common import new_id, now_iso

MAX_FAILURES = 5
IP_MAX_FAILURES = 30
WINDOW = timedelta(minutes=15)


def _recent(data, key, now):
    cutoff = (now - WINDOW).isoformat(timespec="seconds")
    return sorted(a["at"] for a in data["login_attempts"] if a["key"] == key and a["at"] >= cutoff)


def lockout_remaining(data, username, ip, now=None):
    """Seconds until another attempt is allowed (0 = allowed)."""
    now = now or datetime.now(timezone.utc)
    for key, limit in ((f"user:{username.casefold()}|{ip}", MAX_FAILURES), (f"ip:{ip}", IP_MAX_FAILURES)):
        attempts = _recent(data, key, now)
        if len(attempts) >= limit:
            unlock = datetime.fromisoformat(attempts[-limit]) + WINDOW
            return max(1, int((unlock - now).total_seconds()))
    return 0


def record_failure(store, username, ip, now=None):
    now = now or datetime.now(timezone.utc)

    def op(data):
        cutoff = (now - WINDOW).isoformat(timespec="seconds")
        data["login_attempts"][:] = [a for a in data["login_attempts"] if a["at"] >= cutoff]
        stamp = now.isoformat(timespec="seconds")
        for key in (f"user:{username.casefold()}|{ip}", f"ip:{ip}"):
            data["login_attempts"].append({"id": new_id(), "key": key, "at": stamp})
    store.update(op)


def clear_failures(store, username, ip):
    key = f"user:{username.casefold()}|{ip}"
    store.update(lambda d: d["login_attempts"].__setitem__(
        slice(None), [a for a in d["login_attempts"] if a["key"] != key]))


def rate_limited(store, bucket, limit, window_minutes=60, now=None):
    """Count-and-record limiter for public endpoints. Returns True if the call must be refused."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=window_minutes)).isoformat(timespec="seconds")

    def op(data):
        day_ago = (now - timedelta(days=1)).isoformat(timespec="seconds")
        data["login_attempts"][:] = [a for a in data["login_attempts"] if a["at"] >= day_ago]
        if sum(1 for a in data["login_attempts"] if a["key"] == f"rl:{bucket}" and a["at"] >= cutoff) >= limit:
            return True
        data["login_attempts"].append({"id": new_id(), "key": f"rl:{bucket}", "at": now.isoformat(timespec="seconds")})
        return False
    return store.update(op)


# ---------------------------------------------------------------- TOTP (RFC 6238)
def new_totp_secret():
    return base64.b32encode(hashlib.sha256(new_id().encode() + str(time.time_ns()).encode()).digest()[:20]).decode()


def _hotp(secret, counter):
    key = base64.b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_now(secret, at=None):
    return _hotp(secret, int((at or time.time()) // 30))


def verify_totp(secret, code, last_step=0, at=None):
    """Return the accepted time-step (> last_step, so a code cannot be replayed) or None."""
    code = (code or "").strip().replace(" ", "")
    if not (code.isdigit() and len(code) == 6):
        return None
    step = int((at or time.time()) // 30)
    for candidate in (step - 1, step, step + 1):
        if candidate > last_step and hmac.compare_digest(_hotp(secret, candidate), code):
            return candidate
    return None


def provisioning_uri(secret, username, issuer="Absher"):
    from urllib.parse import quote
    return f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret}&issuer={quote(issuer)}"


# ------------------------------------------------------------------ headers
def install_headers(app):
    @app.after_request
    def headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'")
        if app.config.get("SESSION_COOKIE_SECURE"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if "Cache-Control" not in response.headers and response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-store"  # patient data must not sit in shared caches
        return response
