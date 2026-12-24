import hashlib
import hmac
import os
import secrets
import threading
import time
from urllib.parse import urlparse

COOKIE_NAME = "jessi_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60  # 30 days
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 300  # 5 minutes

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient", "testserver"}
_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "tailscale-user-login",
    "tailscale-user-name",
)

_rate_lock = threading.Lock()
_failed_attempts: dict[str, list[float]] = {}
_lockouts: dict[str, float] = {}


def get_configured_pin() -> str:
    return os.getenv("MOBILE_ACCESS_PIN", "").strip()


def is_pin_enabled() -> bool:
    return bool(get_configured_pin())


def require_local_auth() -> bool:
    return os.getenv("AUTH_REQUIRE_LOCAL", "false").lower() in ("1", "true", "yes")


def _extract_hostname(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    return raw.split(":", 1)[0]


def is_local_request(conn) -> bool:
    client = getattr(conn, "client", None)
    client_host = (getattr(client, "host", "") or "").strip().lower()
    if client_host not in _LOCAL_HOSTS:
        return False

    headers = getattr(conn, "headers", {}) or {}
    for hdr in _PROXY_HEADERS:
        if (headers.get(hdr) or "").strip():
            return False

    host_header = headers.get("host") or ""
    if host_header:
        hostname = _extract_hostname(host_header)
        if hostname not in _LOCAL_HOSTS:
            return False

    origin = (headers.get("origin") or "").strip()
    if origin:
        try:
            origin_host = (urlparse(origin).hostname or "").lower()
        except Exception:
            origin_host = ""
        if origin_host not in _LOCAL_HOSTS:
            return False

    return True


def is_https_request(request) -> bool:
    if getattr(getattr(request, "url", None), "scheme", "") == "https":
        return True
    headers = getattr(request, "headers", {}) or {}
    return (headers.get("x-forwarded-proto") or "").strip().lower() == "https"


def _signing_key(pin: str) -> bytes:
    extra = os.getenv("AUTH_SECRET", "").strip()
    seed = f"jessi-mobile-auth-v1:{pin}:{extra}".encode("utf-8")
    return hashlib.sha256(seed).digest()


def create_session_token(pin: str | None = None) -> str:
    active_pin = get_configured_pin() if pin is None else pin.strip()
    issued_at = str(int(time.time()))
    nonce = secrets.token_hex(16)
    payload = f"{issued_at}.{nonce}"
    sig = hmac.new(_signing_key(active_pin), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: str, pin: str | None = None) -> bool:
    active_pin = get_configured_pin() if pin is None else pin.strip()
    if not active_pin or not token:
        return False
    parts = token.strip().split(".")
    if len(parts) != 3:
        return False
    issued_str, nonce, provided_sig = parts
    try:
        issued_at = int(issued_str)
    except ValueError:
        return False
    now = int(time.time())
    if issued_at > now + 60 or (now - issued_at) > SESSION_TTL_SECONDS:
        return False
    payload = f"{issued_str}.{nonce}"
    expected_sig = hmac.new(_signing_key(active_pin), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, provided_sig)


def verify_pin(candidate: str) -> bool:
    active_pin = get_configured_pin()
    if not active_pin:
        return True
    return hmac.compare_digest(active_pin, (candidate or "").strip())


def extract_token(conn) -> str:
    cookies = getattr(conn, "cookies", None) or {}
    cookie_token = (cookies.get(COOKIE_NAME) or "").strip()
    if cookie_token:
        return cookie_token

    headers = getattr(conn, "headers", None) or {}
    auth_header = (headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()

    query_params = getattr(conn, "query_params", None) or {}
    qp_token = (query_params.get("token") or "").strip()
    if qp_token:
        return qp_token

    return ""


def is_authorized(conn) -> bool:
    if not is_pin_enabled():
        return True
    if not require_local_auth() and is_local_request(conn):
        return True
    token = extract_token(conn)
    return verify_session_token(token)


def get_client_ip(request) -> str:
    headers = getattr(request, "headers", None) or {}
    forwarded = (headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    client = getattr(request, "client", None)
    return (getattr(client, "host", "") or "unknown").strip()


def check_rate_limit(ip: str) -> int:
    now = time.time()
    with _rate_lock:
        until = _lockouts.get(ip, 0.0)
        if until > now:
            return max(1, int(until - now))
        if until:
            _lockouts.pop(ip, None)
        return 0


def record_failed_attempt(ip: str) -> int:
    now = time.time()
    with _rate_lock:
        attempts = [t for t in _failed_attempts.get(ip, []) if now - t < LOCKOUT_SECONDS]
        attempts.append(now)
        _failed_attempts[ip] = attempts
        if len(attempts) >= MAX_FAILED_ATTEMPTS:
            _lockouts[ip] = now + LOCKOUT_SECONDS
            _failed_attempts.pop(ip, None)
            return LOCKOUT_SECONDS
        return 0


def clear_failed_attempts(ip: str) -> None:
    with _rate_lock:
        _failed_attempts.pop(ip, None)
        _lockouts.pop(ip, None)


def reset_rate_limiter() -> None:
    with _rate_lock:
        _failed_attempts.clear()
        _lockouts.clear()
