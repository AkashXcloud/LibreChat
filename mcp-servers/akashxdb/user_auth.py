"""Per-user AkashX login for mcp-server-akashxdb (Google ID token as the password).

Off by default. With AKASHX_AUTH_MODE=google_id_token every tool call runs as the
LibreChat user instead of the shared STARROCKS_USER from .env:

  1. LibreChat sends the user's email and a shared secret in request headers
     (librechat.yaml):  X-AkashX-User-Email: "{{LIBRECHAT_USER_EMAIL}}"
                        X-MCP-Internal-Key:  "${MCP_INTERNAL_API_KEY}"
  2. The secret is checked, then the user's Google tokens are read from Cognate's
     `cognate_user_google_tokens` table (Superset DB, SEMANTIC_MODEL_DSN) and
     decrypted with GOOGLE_TOKEN_ENC_KEY.
  3. If the ID token expires within 5 minutes it is refreshed through the auth
     service (AUTH_SERVER_INTERNAL_URL + INTERNAL_API_KEY) and written back.
  4. Each query opens an AkashX connection as the user: username = the email
     (AKASHX_DB_USER_FORMAT=email) or its part before '@' (=local_part),
     password = the Google ID token, sent by the `authentication_openid_connect_client`
     plugin (same packet as Shabu's login_as_user_check.py).

Fail-closed: in this mode a call without a valid user identity, or without a
usable token, is refused; it never falls back to the shared .env login (users with no
Google login at all may use it only with AKASHX_PASSWORD_USERS=service).
Token values are never logged.

The ID token is a bearer credential, so it should travel over TLS: set AKASHX_DB_SSL_CA
to verify AkashX's certificate, and AKASHX_DB_REQUIRE_TLS=true to never send the token
over an unencrypted connection.
"""
from __future__ import annotations

import base64
import binascii
import contextvars
import hmac
import json
import logging
import os
import re
import struct
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MODE = os.getenv("AKASHX_AUTH_MODE", "service").strip().lower()
ENABLED = MODE == "google_id_token"

EMAIL_HEADER = "x-akashx-user-email"
KEY_HEADER = "x-mcp-internal-key"
OIDC_PLUGIN = "authentication_openid_connect_client"
TABLE = "cognate_user_google_tokens"
REFRESH_MARGIN_S = 300          # refresh 5 minutes before Google's expiry
IV_LEN, TAG_LEN = 12, 16
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class UserAuthError(Exception):
    """A call that cannot run as the user. The message is safe to show to the agent/user."""


class GoogleReloginRequired(UserAuthError):
    """No usable Google token: the user must log in to Superset with Google again."""


class NoGoogleLogin(GoogleReloginRequired):
    """The user has no Google tokens at all (e.g. a username/password user)."""


# Users with NO stored Google tokens (username/password users):
#   "refuse" (default) = refuse (every user must log in with Google)
#   "service"          = use the shared STARROCKS_USER login, as before per-user login existed.
#                        That login may see more than the user's own account would, so only
#                        choose it on purpose (ideally with a read-only STARROCKS_USER).
# Google users whose stored token is unusable are always refused ("log in again"), never
# moved to the shared login, so they cannot see more than their own account allows.
PASSWORD_USERS = os.getenv("AKASHX_PASSWORD_USERS", "refuse").strip().lower() or "refuse"


RELOGIN_MESSAGE = ("your Google login has expired or is missing. Please log out and log in to "
                   "Superset again with Google, then retry.")


# ---- settings -------------------------------------------------------------------------------
def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip().strip('"')


def config_errors() -> list[str]:
    """Settings missing for per-user mode (empty list = ready)."""
    if not ENABLED:
        return []
    missing = [n for n in ("MCP_INTERNAL_API_KEY", "GOOGLE_TOKEN_ENC_KEY", "SEMANTIC_MODEL_DSN",
                           "AUTH_SERVER_INTERNAL_URL", "INTERNAL_API_KEY") if not _env(n)]
    errors = [f"{n} is not set" for n in missing]
    if _env("GOOGLE_TOKEN_ENC_KEY"):
        try:
            _load_key(_env("GOOGLE_TOKEN_ENC_KEY"))
        except UserAuthError as exc:
            errors.append(str(exc))
    if _env("STARROCKS_FE_ARROW_FLIGHT_SQL_PORT"):
        errors.append("Arrow Flight SQL (STARROCKS_FE_ARROW_FLIGHT_SQL_PORT) is not supported with per-user login")
    if PASSWORD_USERS not in ("service", "refuse"):
        errors.append("AKASHX_PASSWORD_USERS must be 'service' or 'refuse'")
    if _env("AKASHX_DB_USER_FORMAT", "email") not in ("email", "local_part"):
        errors.append("AKASHX_DB_USER_FORMAT must be 'email' or 'local_part'")
    ca = _env("AKASHX_DB_SSL_CA")
    if ca and not os.path.isfile(ca):
        errors.append(f"AKASHX_DB_SSL_CA file not found: {ca}")
    for name in ("AKASHX_DB_REQUIRE_TLS", "AKASHX_DB_SSL_VERIFY_IDENTITY"):
        if _env(name).lower() not in ("", *_TRUE, *_FALSE):
            errors.append(f"{name} must be true or false")
    return errors


_TRUE, _FALSE = ("1", "true", "yes", "on"), ("0", "false", "no", "off")


def _flag(name: str, default: bool) -> bool:
    value = _env(name).lower()
    return default if not value else value in _TRUE


def require_tls() -> bool:
    """Never send the ID token over an unencrypted connection (AKASHX_DB_REQUIRE_TLS)."""
    return _flag("AKASHX_DB_REQUIRE_TLS", False)


def tls_params() -> dict:
    """mysql.connector TLS options for the per-user connections.

    By default mysql.connector already encrypts when AkashX offers TLS, but without checking
    the certificate. AKASHX_DB_SSL_CA turns on certificate (and host name) verification;
    AKASHX_DB_REQUIRE_TLS=true refuses to log in at all without TLS.
    """
    params: dict = {}
    ca = _env("AKASHX_DB_SSL_CA")
    if ca:
        params.update(ssl_ca=ca, ssl_verify_cert=True,
                      ssl_verify_identity=_flag("AKASHX_DB_SSL_VERIFY_IDENTITY", True))
    if require_tls():
        params["ssl_disabled"] = False
    return params


# ---- token encryption (same format as Superset's google_tokens.py and gtok) ------------------
def _load_key(b64: str) -> bytes:
    try:
        key = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise UserAuthError("GOOGLE_TOKEN_ENC_KEY is not valid base64") from exc
    if len(key) != 32:
        raise UserAuthError("GOOGLE_TOKEN_ENC_KEY must be 32 bytes")
    return key


def encrypt_value(value: Optional[str], key: bytes) -> Optional[str]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if value is None:
        return None
    iv = os.urandom(IV_LEN)
    return base64.urlsafe_b64encode(iv + AESGCM(key).encrypt(iv, value.encode(), None)).decode().rstrip("=")


def decrypt_value(value: Optional[str], key: bytes) -> Optional[str]:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not value:
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if len(raw) <= IV_LEN + TAG_LEN:
            raise ValueError("too short")
        return AESGCM(key).decrypt(raw[:IV_LEN], raw[IV_LEN:], None).decode()
    except (binascii.Error, ValueError, InvalidTag, UnicodeDecodeError) as exc:
        raise UserAuthError("a stored Google token could not be decrypted (check GOOGLE_TOKEN_ENC_KEY)") from exc


# ---- request identity -----------------------------------------------------------------------
def normalize_email(value: Any) -> str:
    email = str(value or "").strip().lower()
    if not email or len(email) > 254 or not _EMAIL_RE.match(email):
        raise UserAuthError("the request does not identify a valid user (missing or invalid email).")
    return email


def user_from_headers(headers: dict) -> str:
    """Check the shared secret and return the user's email. Raises UserAuthError."""
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    expected = _env("MCP_INTERNAL_API_KEY")
    given = str(headers.get(KEY_HEADER) or "")
    if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
        raise UserAuthError("this request is not authorized to run as a user.")
    email = headers.get(EMAIL_HEADER) or ""
    if "{{" in str(email):   # placeholder not substituted by LibreChat
        raise UserAuthError("LibreChat did not send the user's email (header placeholder not replaced).")
    return normalize_email(email)


def db_username(email: str) -> str:
    return email.split("@", 1)[0] if _env("AKASHX_DB_USER_FORMAT", "email") == "local_part" else email


# ---- current user (set per tool call, visible in the worker thread) -------------------------
_current = contextvars.ContextVar("akashx_user_email", default=None)
_thread = threading.local()


def current_user() -> Optional[str]:
    return getattr(_thread, "email", None) or _current.get()


def run_as(email: str, fn: Callable, *args: Any, **kwargs: Any) -> Any:
    """Run a sync function as `email` (used inside the worker thread)."""
    previous = getattr(_thread, "email", None)
    _thread.email = email
    token = _current.set(email)
    try:
        return fn(*args, **kwargs)
    finally:
        _thread.email = previous
        _current.reset(token)


async def run_as_async(email: str, coro_fn: Callable, *args: Any, **kwargs: Any) -> Any:
    token = _current.set(email)
    try:
        return await coro_fn(*args, **kwargs)
    finally:
        _current.reset(token)


_service_ctx = contextvars.ContextVar("akashx_service_login", default=False)


class use_service:
    """`with use_service():` this tool call uses the shared service login (password users)."""

    def __enter__(self):
        self._token = _service_ctx.set(True)
        return self

    def __exit__(self, *exc):
        _service_ctx.reset(self._token)
        return False


def in_service_context() -> bool:
    return _service_ctx.get() or getattr(_thread, "service", False)


class use_user:
    """`with use_user(email):` makes `email` the current user for this task (and threads it starts)."""

    def __init__(self, email: str) -> None:
        self.email, self._token = email, None

    def __enter__(self):
        self._token = _current.set(self.email)
        return self

    def __exit__(self, *exc):
        _current.reset(self._token)
        return False


# Server-internal calls (no user, outside any tool call) that may use the shared service
# login: the fork's tool registry reading mcp_meta.mcp_tools at startup. User queries never do.
SERVICE_LOGIN_FUNCS = {f.strip() for f in _env(
    "AKASHX_SERVICE_LOGIN_FUNCS", "reload_dynamic_tools,refresh_toolset").split(",") if f.strip()}


def _run_as_service(fn: Callable, *args: Any, **kwargs: Any) -> Any:
    """Run fn in this thread as a server-internal call (passed on from the thread that started it)."""
    previous = getattr(_thread, "service", False)
    _thread.service = True
    try:
        return fn(*args, **kwargs)
    finally:
        _thread.service = previous


def _is_service_call() -> bool:
    """True when the DB call comes from an allowed server-internal function (see SERVICE_LOGIN_FUNCS)."""
    if in_service_context():
        return True
    frame = sys._getframe(1)
    while frame is not None:
        if (frame.f_code.co_name in SERVICE_LOGIN_FUNCS
                and str(frame.f_globals.get("__name__", "")).startswith("mcp_server_starrocks")):
            return True
        frame = frame.f_back
    return False


_propagation_installed = False


def _install_user_propagation() -> None:
    """Carry the current user into threads the server starts itself.

    mcp-server-akashxdb may run a query in a thread pool or a new thread (e.g. for a
    query timeout). Thread-locals do not follow, and ThreadPoolExecutor / threading.Thread
    do not copy contextvars, so the DB connection would not know the user. While a user
    is set, work submitted to a ThreadPoolExecutor (also asyncio's run_in_executor) or a
    new threading.Thread runs as that user. Nothing changes when no user is set.
    """
    global _propagation_installed
    if _propagation_installed:
        return
    import concurrent.futures

    orig_submit = concurrent.futures.ThreadPoolExecutor.submit

    def submit(self, fn, /, *args, **kwargs):
        email = current_user()
        if email:
            return orig_submit(self, run_as, email, fn, *args, **kwargs)
        if _is_service_call():
            return orig_submit(self, _run_as_service, fn, *args, **kwargs)
        return orig_submit(self, fn, *args, **kwargs)

    concurrent.futures.ThreadPoolExecutor.submit = submit

    orig_thread_init = threading.Thread.__init__

    def thread_init(self, *args, **kwargs):
        orig_thread_init(self, *args, **kwargs)
        target = getattr(self, "_target", None)
        if target is None:
            return
        email = current_user()
        if email:
            self._target = lambda *a, **k: run_as(email, target, *a, **k)
        elif _is_service_call():
            self._target = lambda *a, **k: _run_as_service(target, *a, **k)

    threading.Thread.__init__ = thread_init
    _propagation_installed = True


# ---- Google ID tokens from Cognate's table ---------------------------------------------------
class TokenStore:
    """Reads, decrypts, caches and refreshes users' Google ID tokens."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self._cache: dict[str, tuple[str, int]] = {}
        self._no_login: dict[str, float] = {}      # email -> time we saw no token row
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock_for(self, email: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(email, threading.Lock())

    def _fresh(self, expires_at: Any) -> bool:
        try:
            return int(expires_at) - self._now() > REFRESH_MARGIN_S
        except (TypeError, ValueError):
            return False

    def forget(self, email: str) -> None:
        self._cache.pop(email, None)

    def get_id_token(self, email: str) -> str:
        email = normalize_email(email)
        hit = self._cache.get(email)
        if hit and self._fresh(hit[1]):
            return hit[0]
        seen = self._no_login.get(email)
        if seen and self._now() - seen < 60:         # don't query the DB on every call
            raise NoGoogleLogin(RELOGIN_MESSAGE)
        with self._lock_for(email):          # one DB read / refresh per user at a time
            hit = self._cache.get(email)
            if hit and self._fresh(hit[1]):
                return hit[0]
            try:
                token, expires_at = self._load(email)
            except NoGoogleLogin:
                self._no_login[email] = self._now()
                raise
            self._no_login.pop(email, None)
            self._cache[email] = (token, expires_at)
            return token

    # -- database
    def _connect(self):
        import psycopg

        return psycopg.connect(_env("SEMANTIC_MODEL_DSN"), connect_timeout=10)

    def _load(self, email: str) -> tuple[str, int]:
        key = _load_key(_env("GOOGLE_TOKEN_ENC_KEY"))
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT u.id, t.user_id, t.id_token, t.refresh_token, t.expires_at, u.active "
                f"FROM ab_user u LEFT JOIN {TABLE} t ON t.user_id = u.id "
                f"WHERE lower(u.email) = %s ORDER BY u.active DESC, t.changed_on DESC NULLS LAST LIMIT 1",
                (email,),
            )
            row = cur.fetchone()
            if not row:
                raise UserAuthError("this user does not exist in Superset.")
            _, token_user, enc_id, enc_refresh, expires_at, active = row
            if active is False:
                raise UserAuthError("this user is inactive in Superset.")
            if token_user is None:
                raise NoGoogleLogin(RELOGIN_MESSAGE)        # e.g. a username/password user
            if not enc_id:
                raise GoogleReloginRequired(RELOGIN_MESSAGE)
            user_id = token_user
            if self._fresh(expires_at):
                try:
                    return decrypt_value(enc_id, key), int(expires_at)
                except UserAuthError:
                    logger.warning("[user_auth] stored ID token for user_id=%s could not be decrypted; refreshing", user_id)
            try:
                refresh_token = decrypt_value(enc_refresh, key)
            except UserAuthError:
                refresh_token = None
            if not refresh_token:
                raise GoogleReloginRequired(RELOGIN_MESSAGE)
            data = self._refresh(refresh_token)
            if data is None:   # revoked: stop retrying with this refresh token
                cur.execute(f"UPDATE {TABLE} SET refresh_token = NULL, changed_on = %s WHERE user_id = %s",
                            (_utcnow(), user_id))
                conn.commit()
                raise GoogleReloginRequired(RELOGIN_MESSAGE)
            cur.execute(
                f"UPDATE {TABLE} SET id_token = %s, access_token = %s, expires_at = %s, changed_on = %s "
                f"WHERE user_id = %s",
                (encrypt_value(data["id_token"], key), encrypt_value(data.get("access_token"), key),
                 int(data["expires_at"]), _utcnow(), user_id),
            )
            conn.commit()
            logger.info("[user_auth] Google ID token refreshed for user_id=%s", user_id)
            return data["id_token"], int(data["expires_at"])

    # -- auth service
    def _refresh(self, refresh_token: str) -> Optional[dict]:
        """New tokens from the auth service; None when Google says the refresh token is revoked."""
        url = _env("AUTH_SERVER_INTERNAL_URL").rstrip("/") + "/api/auth/google/refresh"
        req = urllib.request.Request(
            url, method="POST", data=json.dumps({"refresh_token": refresh_token}).encode(),
            headers={"Content-Type": "application/json", "X-Internal-Api-Key": _env("INTERNAL_API_KEY")})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read() or b"{}")
            except ValueError:
                body = {}
            if exc.code == 401 and body.get("error") == "google_relogin_required":
                return None
            logger.warning("[user_auth] token refresh failed: HTTP %s %s", exc.code, body.get("error", ""))
            raise UserAuthError("the Google token could not be refreshed right now; please retry.") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            logger.warning("[user_auth] auth service not reachable: %s", type(exc).__name__)
            raise UserAuthError("the login service is not reachable right now; please retry.") from exc
        if not data.get("id_token") or not data.get("expires_at"):
            raise UserAuthError("the login service returned no ID token; please retry.")
        return data


def _utcnow():
    import datetime

    return datetime.datetime.utcnow()


store = TokenStore()


# ---- mysql.connector plugin: send the ID token like Shabu's pymysql script -------------------
def _lenenc(data: bytes) -> bytes:
    n = len(data)
    if n < 251:
        return bytes([n]) + data
    if n < 1 << 16:
        return b"\xfc" + struct.pack("<H", n) + data
    return b"\xfd" + struct.pack("<I", n)[:3] + data


def oidc_auth_packet(token: str) -> bytes:
    """Payload sent after the server's auth switch: 0x01 + length-encoded token."""
    return b"\x01" + _lenenc(token.encode("utf-8"))


def register_oidc_plugin() -> None:
    """Make mysql.connector (pure-Python mode) know `authentication_openid_connect_client`."""
    name = f"mysql.connector.plugins.{OIDC_PLUGIN}"
    if name in sys.modules:
        return
    try:
        from mysql.connector.plugins import MySQLAuthPlugin
    except ImportError as exc:   # plugin API added in mysql-connector-python 8.1
        raise UserAuthError("per-user login needs mysql-connector-python 8.1 or newer on the MCP server.") from exc

    class OpenIdConnectClient(MySQLAuthPlugin):
        @property
        def name(self) -> str:
            return OIDC_PLUGIN

        @property
        def requires_ssl(self) -> bool:
            return require_tls()

        def auth_response(self, auth_data: bytes, **kwargs: Any) -> Optional[bytes]:
            # The token is a bearer credential: with AKASHX_DB_REQUIRE_TLS it is never sent in clear.
            if self.requires_ssl and not getattr(self, "_ssl_enabled", False):
                raise UserAuthError("AkashX did not offer TLS, so the Google token was not sent "
                                    "(AKASHX_DB_REQUIRE_TLS=true).")
            return oidc_auth_packet(self._password)

        def auth_switch_response(self, sock: Any, auth_data: bytes, **kwargs: Any) -> bytes:
            sock.send(self.auth_response(auth_data))
            return bytes(sock.recv())

    module = types.ModuleType(name)
    module.AUTHENTICATION_PLUGIN_CLASS = "OpenIdConnectClient"
    module.OpenIdConnectClient = OpenIdConnectClient
    sys.modules[name] = module


def connect_as(email: str, base_params: dict):
    """A new AkashX connection logged in as `email` with their Google ID token."""
    import mysql.connector

    register_oidc_plugin()
    token = store.get_id_token(email)
    params = {k: v for k, v in base_params.items()
              if k in ("host", "port", "database", "connection_timeout", "charset", "collation")}
    params.update(user=db_username(email), password=token, use_pure=True)  # custom plugins need pure mode
    params.update(tls_params())
    try:
        return mysql.connector.connect(**params)
    except mysql.connector.Error as exc:
        if getattr(exc, "errno", None) == 1045:   # access denied: maybe a stale token
            store.forget(email)
            raise UserAuthError(f"AkashX refused the login for {email} (access denied). The user may have no "
                                f"AkashX account, or the Google token was not accepted.") from exc
        raise


# ---- per-user caches (upstream caches are shared by all callers) ------------------------------
class PerUserDict(dict):
    """dict whose keys are silently scoped to the current user."""

    def _k(self, key):
        return (current_user() or "", key)

    def __getitem__(self, key):
        return super().__getitem__(self._k(key))

    def __setitem__(self, key, value):
        super().__setitem__(self._k(key), value)

    def __delitem__(self, key):
        super().__delitem__(self._k(key))

    def __contains__(self, key):
        return super().__contains__(self._k(key))

    def get(self, key, default=None):
        return super().get(self._k(key), default)

    def pop(self, key, *default):
        return super().pop(self._k(key), *default)


class PerUserSummaryManager:
    """One upstream DatabaseSummaryManager per user."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory, self._by_user, self._lock = factory, {}, threading.Lock()

    def _mine(self):
        with self._lock:
            user = current_user() or ""
            if user not in self._by_user:
                self._by_user[user] = self._factory()
            return self._by_user[user]

    def __getattr__(self, name):
        return getattr(self._mine(), name)


# ---- install into the upstream server ---------------------------------------------------------
def _base_params(client: Any) -> dict:
    """Host/port/default database: the client's own settings, else STARROCKS_* from the environment."""
    params = dict(getattr(client, "connection_params", None) or {})
    params.setdefault("host", _env("STARROCKS_HOST", "localhost"))
    params.setdefault("port", int(_env("STARROCKS_PORT", "9030") or 9030))
    params.setdefault("database", _env("STARROCKS_DB") or None)
    params.setdefault("connection_timeout", int(_env("STARROCKS_CONNECTION_TIMEOUT", "10") or 10))
    params["port"] = int(params["port"])
    return params


def install(server_module: Any) -> None:
    """Route every DB call through the current user's login. No-op unless ENABLED."""
    if not ENABLED:
        return
    client = server_module.db_client
    if not hasattr(client, "_get_connection"):
        raise RuntimeError("per-user login: this mcp-server-akashxdb version has no db_client._get_connection")
    base = _base_params(client)
    service_pooled = getattr(type(client), "_get_pooled_connection", None)

    def get_connection():
        email = current_user()
        if email:
            return connect_as(email, base)
        if service_pooled is not None and _is_service_call():
            # A username/password user, or the server's own setup (tool registry): shared login.
            logger.info("[user_auth] call uses the service login (STARROCKS_USER)")
            return service_pooled(client)
        import traceback
        logger.warning("[user_auth] DB connection requested without a user in thread %s; call path:\n%s",
                       threading.current_thread().name, "".join(traceback.format_stack(limit=14)))
        raise UserAuthError("no user for this call (per-user login is on).")

    client._get_connection = get_connection
    if hasattr(client, "_get_pooled_connection"):
        client._get_pooled_connection = get_connection
    _install_user_propagation()

    # Upstream caches are shared by all callers: keep them per user.
    if hasattr(server_module, "global_table_overview_cache"):
        server_module.global_table_overview_cache = PerUserDict()
    if hasattr(server_module, "db_summary_manager"):
        try:
            from mcp_server_starrocks.db_summary_manager import DatabaseSummaryManager
            server_module.db_summary_manager = PerUserSummaryManager(lambda: DatabaseSummaryManager(client))
        except ImportError:
            logger.warning("[user_auth] DatabaseSummaryManager not found; db_summary cache left as is")
    # The background health check has no user, so it cannot log in: turn it off.
    if hasattr(server_module, "start_connection_health_checker"):
        server_module.start_connection_health_checker = lambda *a, **k: logger.info(
            "[user_auth] connection health checker disabled in per-user mode")
    tls = ("required" if require_tls() else "if offered") + (
        ", certificate verified" if _env("AKASHX_DB_SSL_CA") else ", certificate not verified")
    logger.info("[user_auth] per-user AkashX login enabled (username format: %s, AkashX %s:%s, TLS %s, "
                "password users: %s)", _env("AKASHX_DB_USER_FORMAT", "email"), base["host"], base["port"],
                tls, PASSWORD_USERS)
