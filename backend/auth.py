"""ASGI authentication middleware, HMAC session cookies, and Origin validation.

Implements showroom contract §2:
- Default-deny on all /api/*, /ws, /docs, /redoc, /openapi.json routes.
- Only GET /api/health, exact /api/auth/* routes, and static files are public.
- Trigger token permits ONLY the 5 trigger routes (4 exact + /api/runs/{run_id}).
- Admin token permits all routes and WebSocket.
- Browser sessions use HMAC-derived HttpOnly; SameSite=Strict cookies (never raw token).
- Cookie-authenticated write requests and /ws enforce exact Origin == Host (or allowlist).
"""
from __future__ import annotations

import hashlib
import hmac
import http.cookies
import json
import logging
import posixpath
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Literal, Optional

from .config import Config
from .models import AuthMode

log = logging.getLogger(__name__)

COOKIE_NAME = "rebot_session"

_TRIGGER_RUN_RE = re.compile(r"^/api/runs/[A-Za-z0-9_-]+$")
_PUBLIC_EXACT: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/health"),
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


def _derive_cookie_key(admin_token: str) -> bytes:
    return hashlib.sha256(b"rebot-cookie-key-v1:" + admin_token.encode("utf-8")).digest()


def mint_session_cookie(admin_token: str, ttl_s: int, now: Optional[float] = None) -> str:
    """Create '<exp>.<hmac_hex>' without embedding the raw admin token."""
    exp = int(now if now is not None else time.time()) + max(1, int(ttl_s))
    key = _derive_cookie_key(admin_token)
    msg = f"rebot-session-v1:{exp}".encode("utf-8")
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_session_cookie(
    admin_token: Optional[str],
    cookie_value: Optional[str],
    now: Optional[float] = None,
) -> bool:
    if not admin_token or not cookie_value:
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
    key = _derive_cookie_key(admin_token)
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


@dataclass(frozen=True)
class AuthConfig:
    trigger_token: Optional[str]
    admin_token: Optional[str]
    require_auth: bool
    allowed_origins: frozenset[str]
    cookie_ttl_s: int = 7 * 86400

    @property
    def auth_mode(self) -> AuthMode:
        if not self.admin_token and not self.trigger_token:
            return "open"
        return "token"

    @classmethod
    def from_config(cls, cfg: Config) -> "AuthConfig":
        trigger = _clean_token(cfg.trigger_token)
        admin = _clean_token(cfg.admin_token)
        if cfg.require_auth and not admin:
            raise ValueError("REBOT_REQUIRE_AUTH=1 requires a non-empty REBOT_ADMIN_TOKEN")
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
        )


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
        return "none", "bearer"

    cookie_val = _get_cookie(scope, COOKIE_NAME)
    if cookie_val is not None:
        if verify_session_cookie(auth_cfg.admin_token, cookie_val):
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
    """Outermost ASGI middleware enforcing showroom contract §2."""

    def __init__(self, app, auth_cfg: AuthConfig):
        self.app = app
        self.auth_cfg = auth_cfg

    async def __call__(self, scope, receive, send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        if self.auth_cfg.auth_mode == "open":
            await self.app(scope, receive, send)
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
