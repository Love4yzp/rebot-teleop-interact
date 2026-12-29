"""ASGI authentication middleware, persistent password/trigger-key store, HMAC cookies, and Origin validation.

Implements showroom contract §2 plus persistent browser-first admin password auth:
- Default-deny on all /api/*, /ws, /docs, /redoc, /openapi.json routes when auth is active.
- Only GET /api/health, exact public /api/auth/* routes, and static files are public.
- Trigger key / REBOT_TRIGGER_TOKEN permits ONLY the 5 trigger routes (4 exact + /api/runs/{run_id}).
- Admin credentials permit all routes and WebSocket.
- Persistent auth file (<recordings_dir>/auth.json) stores scrypt hashes (never plaintext)
  and an independent random cookie_secret, hot-reloaded on mtime_ns/ino changes.
- Browser sessions use HMAC-derived HttpOnly; SameSite=Strict cookies (never raw secret).
- Cookie-authenticated write requests and /ws enforce exact Origin == Host (or allowlist).
"""
from __future__ import annotations

import hashlib
import hmac
import http.cookies
import json
import logging
import os
import posixpath
import re
import secrets
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from .config import Config
from .models import AuthMode

log = logging.getLogger(__name__)

COOKIE_NAME = "rebot_session"
AUTH_FILE_NAME = "auth.json"
AUTH_FILE_VERSION = 1

PASSWORD_MIN_LEN = 8
PASSWORD_MAX_LEN = 128

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 32 * 1024 * 1024

_TRIGGER_RUN_RE = re.compile(r"^/api/runs/[A-Za-z0-9_-]+$")
_PUBLIC_EXACT: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/health"),
    ("POST", "/api/auth/setup"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("GET", "/api/auth/status"),
})
_TRIGGER_EXACT: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/trigger"),
    ("POST", "/api/actions/stop"),
    ("GET", "/api/state"),
    ("GET", "/api/catalog"),
})
_SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_PROTECTED_PREFIXES: tuple[str, ...] = ("/api", "/ws", "/docs", "/redoc")

RouteClass = Literal["public_static", "public_api", "trigger", "admin"]
Role = Literal["none", "trigger", "admin"]
AuthSource = Literal["none", "bearer", "cookie"]


class AuthError(Exception):
    """Structured auth validation/conflict error for HTTP handlers and CLI."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def hash_secret(secret: str) -> str:
    """Hash a password or trigger key with stdlib hashlib.scrypt and a 16-byte random salt."""
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_secret(secret: str, encoded: Optional[str]) -> bool:
    """Verify a plaintext candidate against a stored scrypt hash in constant time."""
    if not secret or not encoded:
        return False
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    if n <= 0 or r <= 0 or p <= 0 or not salt or not expected:
        return False
    try:
        dk = hashlib.scrypt(
            secret.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=max(_SCRYPT_MAXMEM, 256 * r * n),
            dklen=len(expected),
        )
    except ValueError:
        return False
    return hmac.compare_digest(dk, expected)


def validate_password(password: str) -> str:
    """Validate an admin password (8..128 chars, non-empty after stripping)."""
    if not isinstance(password, str):
        raise AuthError(422, "INVALID_PASSWORD", "密码必须是字符串")
    if "\x00" in password:
        raise AuthError(422, "INVALID_PASSWORD", "密码不能包含空字节")
    stripped = password.strip()
    if not stripped or len(stripped) < PASSWORD_MIN_LEN or len(password) > PASSWORD_MAX_LEN:
        raise AuthError(
            422,
            "INVALID_PASSWORD",
            f"密码长度需为 {PASSWORD_MIN_LEN}–{PASSWORD_MAX_LEN} 位且不能仅包含空白字符",
        )
    return password


def generate_cookie_secret() -> str:
    return secrets.token_hex(32)


def generate_trigger_key() -> tuple[str, str]:
    """Generate a plaintext trigger key `rbt_<32 urlsafe chars>` and its display prefix `rbt_xxxx`."""
    # 24 random bytes encode to exactly 32 URL-safe base64 characters without padding.
    token = secrets.token_urlsafe(24)
    key = f"rbt_{token}"
    prefix = key[:8]
    return key, prefix


def read_auth_file(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("auth.json root must be a JSON object")
    return raw


def write_auth_file(path: Path, payload: dict) -> None:
    """Atomically persist auth.json with fsync and mode 0o600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".auth.", suffix=".json.tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("Failed to clean up temp auth file %s: %s", tmp_path, exc)
        raise


def _normalize_origin(raw: str) -> Optional[str]:
    """Normalize an Origin string to 'scheme://host[:non-default-port]' or None."""
    if not raw:
        return None
    s = raw.strip()
    if not s or s.lower() == "null":
        return None
    parts = urllib.parse.urlsplit(s)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    if not parts.netloc or "@" in parts.netloc:
        return None
    netloc = parts.netloc.lower()
    if parts.path == "/":
        # Reject Origin with trailing slash as non-canonical
        return None
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    return f"{scheme}://{netloc}"


def _expected_origin_from_scope(scope: dict) -> Optional[str]:
    headers = dict(scope.get("headers") or ())
    raw_host = headers.get(b"host")
    if not raw_host:
        return None
    host = raw_host.decode("latin-1").strip().lower()
    if not host or "/" in host or "@" in host or " " in host:
        return None
    raw_scheme = str(scope.get("scheme", "http")).lower()
    scheme = "https" if raw_scheme in ("https", "wss") else "http"
    if scheme == "http" and host.endswith(":80"):
        host = host[:-3]
    elif scheme == "https" and host.endswith(":443"):
        host = host[:-4]
    return f"{scheme}://{host}"


_PLACEHOLDER_TOKEN_PREFIX = "replace-with-"


def _is_placeholder_token(value: str) -> bool:
    return value.strip().lower().startswith(_PLACEHOLDER_TOKEN_PREFIX)


def _clean_token(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned or None


def safe_compare_secret(provided: str, expected: str) -> bool:
    """Constant-time comparison safe for arbitrary non-ASCII inputs."""
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _derive_cookie_key(secret: str) -> bytes:
    return hashlib.sha256(b"rebot-cookie-key-v1:" + secret.encode("utf-8")).digest()


def mint_session_cookie(secret: str, ttl_s: int, now: Optional[float] = None) -> str:
    """Create '<exp>.<hmac_hex>' without embedding the raw secret."""
    exp = int(now if now is not None else time.time()) + max(1, int(ttl_s))
    key = _derive_cookie_key(secret)
    msg = f"rebot-session-v1:{exp}".encode("utf-8")
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_session_cookie(
    secret: Optional[str],
    cookie_value: Optional[str],
    now: Optional[float] = None,
) -> bool:
    if not secret or not cookie_value:
        return False
    parts = cookie_value.split(".")
    if len(parts) != 2:
        return False
    exp_str, sig = parts
    if not exp_str or not exp_str.isascii() or not exp_str.isdigit():
        return False
    if not sig:
        return False
    exp = int(exp_str)
    cur = int(now if now is not None else time.time())
    if exp <= cur:
        return False
    key = _derive_cookie_key(secret)
    msg = f"rebot-session-v1:{exp_str}".encode("utf-8")
    expected_sig = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return safe_compare_secret(sig, expected_sig)


def build_set_cookie_header(value: str, max_age: int, secure: bool = False) -> str:
    parts = [
        f"{COOKIE_NAME}={value}",
        "Path=/",
        f"Max-Age={max(0, int(max_age))}",
        "HttpOnly",
        "SameSite=Strict",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def build_clear_cookie_header(secure: bool = False) -> str:
    return build_set_cookie_header("", max_age=0, secure=secure)


class LoginRateLimiter:
    """Lightweight per-client-IP sliding-window failed-login rate limiter."""

    def __init__(
        self,
        max_failures: int = 10,
        window_s: float = 60.0,
        max_tracked_ips: int = 1024,
    ):
        self.max_failures = max(1, int(max_failures))
        self.window_s = max(1.0, float(window_s))
        self.max_tracked_ips = max(16, int(max_tracked_ips))
        self._lock = threading.Lock()
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()

    def _prune_locked(self, dq: deque[float], now: float) -> None:
        cutoff = now - self.window_s
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def check(self, client_ip: str, now: Optional[float] = None) -> tuple[bool, int]:
        """Return (allowed, retry_after_s)."""
        ts = time.monotonic() if now is None else now
        key = client_ip or "unknown"
        with self._lock:
            dq = self._failures.get(key)
            if dq is None:
                return True, 0
            self._prune_locked(dq, ts)
            if not dq:
                self._failures.pop(key, None)
                return True, 0
            if len(dq) >= self.max_failures:
                retry_after = max(1, int(self.window_s - (ts - dq[0])) + 1)
                return False, retry_after
            return True, 0

    def record_failure(self, client_ip: str, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else now
        key = client_ip or "unknown"
        with self._lock:
            dq = self._failures.get(key)
            if dq is None:
                while len(self._failures) >= self.max_tracked_ips:
                    self._failures.popitem(last=False)
                dq = deque()
                self._failures[key] = dq
            else:
                self._failures.move_to_end(key)
            self._prune_locked(dq, ts)
            dq.append(ts)

    def clear(self, client_ip: str) -> None:
        key = client_ip or "unknown"
        with self._lock:
            self._failures.pop(key, None)


class AuthConfig:
    """Thread-safe, hot-reloading authentication manager backed by env vars + recordings/auth.json."""

    def __init__(
        self,
        *,
        trigger_token: Optional[str],
        admin_token: Optional[str],
        require_auth: bool,
        allowed_origins: frozenset[str],
        cookie_ttl_s: int = 7 * 86400,
        auth_file: Path,
        login_max_failures: int = 10,
        login_window_s: float = 60.0,
    ):
        self.trigger_token = trigger_token
        self.admin_token = admin_token
        self.require_auth = bool(require_auth)
        self.allowed_origins = allowed_origins
        self.cookie_ttl_s = max(60, int(cookie_ttl_s))
        self.auth_file = Path(auth_file)
        self.rate_limiter = LoginRateLimiter(
            max_failures=login_max_failures,
            window_s=login_window_s,
        )

        self._lock = threading.RLock()
        self._file_sig: Optional[tuple[int, int, int]] = None
        self._admin_password_hash: Optional[str] = None
        self._cookie_secret: Optional[str] = None
        self._trigger_key_hash: Optional[str] = None
        self._trigger_key_prefix: Optional[str] = None
        self._updated_at: Optional[str] = None
        self._cache_salt = os.urandom(16)
        self._verified_trigger_cache: Optional[tuple[str, bytes]] = None

        self._reload_if_changed_locked()

    @classmethod
    def from_config(cls, cfg: Config) -> "AuthConfig":
        trigger = _clean_token(cfg.trigger_token)
        admin = _clean_token(cfg.admin_token)
        if trigger is not None and not trigger.isascii():
            raise ValueError("REBOT_TRIGGER_TOKEN must contain ASCII characters only")
        if admin is not None and not admin.isascii():
            raise ValueError("REBOT_ADMIN_TOKEN must contain ASCII characters only")
        if trigger is not None and _is_placeholder_token(trigger):
            raise ValueError(
                f"REBOT_TRIGGER_TOKEN must not use a placeholder value starting with "
                f"{_PLACEHOLDER_TOKEN_PREFIX!r}; set a real secret"
            )
        if admin is not None and _is_placeholder_token(admin):
            raise ValueError(
                f"REBOT_ADMIN_TOKEN must not use a placeholder value starting with "
                f"{_PLACEHOLDER_TOKEN_PREFIX!r}; set a real secret"
            )
        if admin and trigger and safe_compare_secret(admin, trigger):
            raise ValueError("REBOT_ADMIN_TOKEN and REBOT_TRIGGER_TOKEN must not be equal")
        origins: set[str] = set()
        for entry in cfg.allowed_origins:
            norm = _normalize_origin(entry)
            if norm:
                origins.add(norm)
        return cls(
            trigger_token=trigger,
            admin_token=admin,
            require_auth=bool(cfg.require_auth),
            allowed_origins=frozenset(origins),
            cookie_ttl_s=max(60, int(cfg.auth_cookie_ttl_s)),
            auth_file=Path(cfg.recordings_dir) / AUTH_FILE_NAME,
        )

    # ------------------------------------------------------------------
    # Hot reload & persistence
    # ------------------------------------------------------------------

    def _clear_file_state_locked(self) -> None:
        self._file_sig = None
        self._admin_password_hash = None
        self._cookie_secret = None
        self._trigger_key_hash = None
        self._trigger_key_prefix = None
        self._updated_at = None
        self._verified_trigger_cache = None

    def _reload_if_changed_locked(self) -> None:
        try:
            st = os.stat(self.auth_file)
        except FileNotFoundError:
            if self._file_sig is not None:
                self._clear_file_state_locked()
            return
        except OSError as exc:
            log.warning("Failed to stat auth file %s: %s", self.auth_file, exc)
            return

        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        if sig == self._file_sig:
            return

        try:
            data = read_auth_file(self.auth_file)
        except Exception as exc:
            log.error("Failed to reload auth file %s: %s", self.auth_file, exc)
            return

        if not data:
            self._clear_file_state_locked()
            return

        pw_hash = data.get("admin_password_hash")
        cookie_sec = data.get("cookie_secret")
        tk_hash = data.get("trigger_key_hash")
        tk_prefix = data.get("trigger_key_prefix")
        updated = data.get("updated_at")

        self._admin_password_hash = pw_hash if isinstance(pw_hash, str) and pw_hash else None
        self._cookie_secret = cookie_sec if isinstance(cookie_sec, str) and cookie_sec else None
        self._trigger_key_hash = tk_hash if isinstance(tk_hash, str) and tk_hash else None
        self._trigger_key_prefix = tk_prefix if isinstance(tk_prefix, str) and tk_prefix else None
        self._updated_at = updated if isinstance(updated, str) and updated else None
        self._file_sig = sig
        self._verified_trigger_cache = None

    def _persist_locked(self) -> None:
        payload = {
            "version": AUTH_FILE_VERSION,
            "admin_password_hash": self._admin_password_hash,
            "cookie_secret": self._cookie_secret or generate_cookie_secret(),
            "trigger_key_hash": self._trigger_key_hash,
            "trigger_key_prefix": self._trigger_key_prefix,
            "updated_at": _now_iso(),
        }
        self._cookie_secret = payload["cookie_secret"]
        self._updated_at = payload["updated_at"]
        write_auth_file(self.auth_file, payload)
        try:
            st = os.stat(self.auth_file)
            self._file_sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            self._file_sig = None

    # ------------------------------------------------------------------
    # State properties
    # ------------------------------------------------------------------

    def _auth_mode_locked(self) -> AuthMode:
        if self._admin_password_hash is not None:
            return "password"
        if self.admin_token is not None:
            return "token"
        if self.require_auth:
            return "setup_required"
        if self.trigger_token is not None:
            return "token"
        return "open"

    def _cookie_signing_secret_locked(self) -> Optional[str]:
        if self._admin_password_hash is not None:
            return self._cookie_secret
        if self.admin_token is not None:
            return self.admin_token
        return None

    @property
    def auth_mode(self) -> AuthMode:
        with self._lock:
            self._reload_if_changed_locked()
            return self._auth_mode_locked()

    @property
    def password_configured(self) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            return self._admin_password_hash is not None

    @property
    def trigger_key_configured(self) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            return self._trigger_key_hash is not None

    @property
    def trigger_key_prefix(self) -> Optional[str]:
        with self._lock:
            self._reload_if_changed_locked()
            return self._trigger_key_prefix

    @property
    def any_trigger_secret_configured(self) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            return self._trigger_key_hash is not None or self.trigger_token is not None

    def status_dict(self, authenticated: bool) -> dict:
        with self._lock:
            self._reload_if_changed_locked()
            mode = self._auth_mode_locked()
            return {
                "auth_mode": mode,
                "authenticated": True if mode == "open" else bool(authenticated),
                "setup_required": mode == "setup_required",
                "password_configured": self._admin_password_hash is not None,
                "env_admin_token_active": self.admin_token is not None,
                "trigger_key_configured": self._trigger_key_hash is not None,
                "trigger_key_prefix": self._trigger_key_prefix,
                "env_trigger_token_active": self.trigger_token is not None,
            }

    # ------------------------------------------------------------------
    # Verification & mutations
    # ------------------------------------------------------------------

    def verify_trigger_key(self, candidate: str) -> bool:
        if not candidate:
            return False
        with self._lock:
            self._reload_if_changed_locked()
            stored = self._trigger_key_hash
            if not stored:
                return False
            cand_digest = hmac.new(
                self._cache_salt, candidate.encode("utf-8"), hashlib.sha256
            ).digest()
            if (
                self._verified_trigger_cache is not None
                and self._verified_trigger_cache[0] == stored
                and hmac.compare_digest(self._verified_trigger_cache[1], cand_digest)
            ):
                return True
        # Run scrypt outside self._lock to avoid blocking concurrent requests
        ok = verify_secret(candidate, stored)
        if ok:
            with self._lock:
                if self._trigger_key_hash == stored:
                    self._verified_trigger_cache = (stored, cand_digest)
        return ok

    def verify_admin_credential(self, secret: str) -> bool:
        """Verify an admin password (scrypt) or env REBOT_ADMIN_TOKEN."""
        if not secret:
            return False
        with self._lock:
            self._reload_if_changed_locked()
            pw_hash = self._admin_password_hash
            env_admin = self.admin_token
        if env_admin and safe_compare_secret(secret, env_admin):
            return True
        if pw_hash and verify_secret(secret, pw_hash):
            return True
        return False

    def mint_cookie(self, now: Optional[float] = None) -> str:
        with self._lock:
            self._reload_if_changed_locked()
            secret = self._cookie_signing_secret_locked()
            if not secret:
                raise AuthError(409, "NOT_CONFIGURED", "尚未配置管理员凭据")
            return mint_session_cookie(secret, self.cookie_ttl_s, now=now)

    def verify_cookie(self, cookie_value: Optional[str], now: Optional[float] = None) -> bool:
        if not cookie_value:
            return False
        with self._lock:
            self._reload_if_changed_locked()
            if self._auth_mode_locked() == "setup_required":
                return False
            secret = self._cookie_signing_secret_locked()
        return verify_session_cookie(secret, cookie_value, now=now)

    def setup_password(self, password: str) -> tuple[dict, str]:
        """Initial password setup. Refuses with 409 if password or env admin token already exists."""
        validated = validate_password(password)
        pw_hash = hash_secret(validated)
        with self._lock:
            self._reload_if_changed_locked()
            if self._admin_password_hash is not None or self.admin_token is not None:
                raise AuthError(
                    409,
                    "ALREADY_CONFIGURED",
                    "管理员凭据已配置，如需重置请使用 CLI 工具",
                )
            self._admin_password_hash = pw_hash
            self._cookie_secret = generate_cookie_secret()
            self._persist_locked()
            cookie_val = mint_session_cookie(self._cookie_secret, self.cookie_ttl_s)
            return self.status_dict(authenticated=True), cookie_val

    def change_password(self, current_password: str, new_password: str) -> tuple[dict, str]:
        """Change password (or set initial password using env admin token), rotating cookie_secret."""
        validated_new = validate_password(new_password)
        with self._lock:
            self._reload_if_changed_locked()
            pw_hash = self._admin_password_hash
            env_admin = self.admin_token
            if pw_hash is None and env_admin is None:
                raise AuthError(409, "NOT_CONFIGURED", "尚未设置管理员密码，请先初始化设置")
        # Verify outside lock (scrypt)
        ok = False
        if env_admin and safe_compare_secret(current_password, env_admin):
            ok = True
        elif pw_hash and verify_secret(current_password, pw_hash):
            ok = True
        if not ok:
            raise AuthError(401, "INVALID_CURRENT_PASSWORD", "当前密码不正确")

        new_hash = hash_secret(validated_new)
        with self._lock:
            self._reload_if_changed_locked()
            self._admin_password_hash = new_hash
            self._cookie_secret = generate_cookie_secret()
            self._persist_locked()
            cookie_val = mint_session_cookie(self._cookie_secret, self.cookie_ttl_s)
            return self.status_dict(authenticated=True), cookie_val

    def create_trigger_key(self) -> tuple[str, str]:
        """Generate and persist a new UI trigger key (scrypt hash + display prefix)."""
        key, prefix = generate_trigger_key()
        tk_hash = hash_secret(key)
        with self._lock:
            self._reload_if_changed_locked()
            self._trigger_key_hash = tk_hash
            self._trigger_key_prefix = prefix
            self._verified_trigger_cache = None
            if not self._cookie_secret:
                self._cookie_secret = generate_cookie_secret()
            self._persist_locked()
        return key, prefix

    def revoke_trigger_key(self) -> dict:
        """Revoke the UI-generated trigger key (does not affect REBOT_TRIGGER_TOKEN env var)."""
        with self._lock:
            self._reload_if_changed_locked()
            self._trigger_key_hash = None
            self._trigger_key_prefix = None
            self._verified_trigger_cache = None
            if self.auth_file.exists():
                self._persist_locked()
            return self.status_dict(authenticated=True)


def _aggressive_norm(raw: str) -> str:
    norm = raw
    for _ in range(3):
        dec = urllib.parse.unquote(norm)
        if dec == norm:
            break
        norm = dec
    norm = norm.replace("\\", "/").lower()
    norm = re.sub(r"/+", "/", norm)
    if not norm.startswith("/"):
        norm = "/" + norm
    return posixpath.normpath(norm)


def _is_protected_norm(norm: str) -> bool:
    for prefix in _PROTECTED_PREFIXES:
        if norm == prefix or norm.startswith(prefix + "/"):
            return True
    return norm == "/openapi.json"


def classify_request(scope: dict) -> RouteClass:
    """Classify an ASGI scope conservatively (path variants fall into 'admin')."""
    scope_type = scope.get("type")
    if scope_type == "websocket":
        return "admin"

    method = str(scope.get("method", "")).upper()
    path = str(scope.get("path", ""))
    raw_path_bytes = scope.get("raw_path")
    raw_path = raw_path_bytes.decode("latin-1") if raw_path_bytes is not None else path

    norm_raw = _aggressive_norm(raw_path)
    norm_path = _aggressive_norm(path)
    if not _is_protected_norm(norm_raw) and not _is_protected_norm(norm_path):
        return "public_static"

    is_clean = (
        raw_path == path
        and "%" not in raw_path
        and "//" not in raw_path
        and "\\" not in raw_path
        and "/./" not in raw_path
        and "/../" not in raw_path
        and not raw_path.endswith("/.")
        and not raw_path.endswith("/..")
    )
    if not is_clean:
        return "admin"

    if (method, path) in _PUBLIC_EXACT:
        return "public_api"
    if (method, path) in _TRIGGER_EXACT:
        return "trigger"
    if method == "GET" and _TRIGGER_RUN_RE.fullmatch(path):
        return "trigger"
    return "admin"


def _get_header(scope: dict, name: bytes) -> Optional[str]:
    target = name.lower()
    for k, v in scope.get("headers") or ():
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def _get_cookie(scope: dict, name: str) -> Optional[str]:
    raw = _get_header(scope, b"cookie")
    if not raw:
        return None
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(raw)
    except http.cookies.CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None else None


def authenticate_scope(scope: dict, auth_cfg: AuthConfig) -> tuple[Role, AuthSource]:
    """Authenticate an HTTP or WebSocket scope.

    If an Authorization header is present, evaluate it strictly without falling
    back to cookies.
    """
    mode = auth_cfg.auth_mode
    if mode == "setup_required":
        return "none", "none"

    auth_header = _get_header(scope, b"authorization")
    if auth_header is not None:
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return "none", "bearer"
        token = parts[1].strip()
        if not token:
            return "none", "bearer"
        if auth_cfg.admin_token and safe_compare_secret(token, auth_cfg.admin_token):
            return "admin", "bearer"
        if auth_cfg.trigger_token and safe_compare_secret(token, auth_cfg.trigger_token):
            return "trigger", "bearer"
        if auth_cfg.verify_trigger_key(token):
            return "trigger", "bearer"
        return "none", "bearer"

    cookie_val = _get_cookie(scope, COOKIE_NAME)
    if cookie_val is not None:
        if auth_cfg.verify_cookie(cookie_val):
            return "admin", "cookie"
        return "none", "cookie"

    return "none", "none"


def is_origin_allowed_for_cookie(scope: dict, auth_cfg: AuthConfig) -> bool:
    raw_origin = _get_header(scope, b"origin")
    origin = _normalize_origin(raw_origin or "")
    if origin is None:
        return False
    expected = _expected_origin_from_scope(scope)
    if expected is not None and origin == expected:
        return True
    return origin in auth_cfg.allowed_origins


async def _send_json_error(send, status_code: int, code: str, message: str) -> None:
    body = json.dumps({"code": code, "message": message}, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status_code,
        "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class AuthMiddleware:
    """Outermost ASGI middleware enforcing showroom contract §2 & browser password auth."""

    def __init__(self, app, auth_cfg: AuthConfig):
        self.app = app
        self.auth_cfg = auth_cfg

    async def __call__(self, scope, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        mode = self.auth_cfg.auth_mode
        if mode == "open":
            if not self.auth_cfg.any_trigger_secret_configured:
                await self.app(scope, receive, send)
                return

            # Open admin mode WITH a UI-generated trigger key configured:
            # - Public routes & static files pass.
            # - Trigger routes require valid Bearer trigger key (except same-origin browser stop).
            # - Admin routes & WS remain open for browser UI unless an Authorization header is sent
            #   with a trigger key (403) or invalid bearer (401).
            route_class = classify_request(scope)
            if route_class in ("public_static", "public_api"):
                await self.app(scope, receive, send)
                return

            auth_header = _get_header(scope, b"authorization")
            if scope_type == "websocket":
                if auth_header is not None:
                    role, _ = authenticate_scope(scope, self.auth_cfg)
                    if role == "none":
                        await send({"type": "websocket.close", "code": 4401, "reason": "UNAUTHORIZED"})
                        return
                    if role != "admin":
                        await send({"type": "websocket.close", "code": 4403, "reason": "FORBIDDEN"})
                        return
                await self.app(scope, receive, send)
                return

            if route_class == "admin":
                if auth_header is not None:
                    role, _ = authenticate_scope(scope, self.auth_cfg)
                    if role == "none":
                        await _send_json_error(send, 401, "UNAUTHORIZED", "需要有效凭据")
                        return
                    if role != "admin":
                        await _send_json_error(send, 403, "FORBIDDEN", "需要管理员凭据")
                        return
                await self.app(scope, receive, send)
                return

            # route_class == "trigger" in open mode with trigger key configured
            if auth_header is not None:
                role, _ = authenticate_scope(scope, self.auth_cfg)
                if role == "none":
                    await _send_json_error(send, 401, "UNAUTHORIZED", "需要有效凭据")
                    return
                await self.app(scope, receive, send)
                return

            method = str(scope.get("method", "")).upper()
            path = str(scope.get("path", ""))
            if method == "POST" and path == "/api/actions/stop" and is_origin_allowed_for_cookie(
                scope, self.auth_cfg
            ):
                await self.app(scope, receive, send)
                return

            await _send_json_error(send, 401, "UNAUTHORIZED", "需要有效凭据")
            return

        # Allow genuine CORS preflight OPTIONS strictly for explicitly allowlisted origins
        if scope_type == "http" and str(scope.get("method", "")).upper() == "OPTIONS":
            origin = _normalize_origin(_get_header(scope, b"origin") or "")
            acrm = (_get_header(scope, b"access-control-request-method") or "").strip()
            if origin is not None and acrm and origin in self.auth_cfg.allowed_origins:
                await self.app(scope, receive, send)
                return

        route_class = classify_request(scope)
        if route_class in ("public_static", "public_api"):
            await self.app(scope, receive, send)
            return

        role, source = authenticate_scope(scope, self.auth_cfg)

        if scope_type == "websocket":
            if role == "none":
                await send({"type": "websocket.close", "code": 4401, "reason": "UNAUTHORIZED"})
                return
            if role != "admin":
                await send({"type": "websocket.close", "code": 4403, "reason": "FORBIDDEN"})
                return
            if source == "cookie" and not is_origin_allowed_for_cookie(scope, self.auth_cfg):
                await send({"type": "websocket.close", "code": 4403, "reason": "FORBIDDEN"})
                return
            await self.app(scope, receive, send)
            return

        # HTTP request
        if role == "none":
            await _send_json_error(send, 401, "UNAUTHORIZED", "需要有效凭据")
            return
        if route_class == "admin" and role != "admin":
            await _send_json_error(send, 403, "FORBIDDEN", "需要管理员凭据")
            return
        method = str(scope.get("method", "")).upper()
        if source == "cookie" and method not in _SAFE_METHODS:
            if not is_origin_allowed_for_cookie(scope, self.auth_cfg):
                await _send_json_error(send, 403, "FORBIDDEN", "不允许的跨源请求")
                return

        await self.app(scope, receive, send)
