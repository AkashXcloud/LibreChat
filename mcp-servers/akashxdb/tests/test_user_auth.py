"""Unit tests for user_auth.py (per-user AkashX login with the Google ID token).

No AkashX server, Postgres, auth service or network is used: the token table and the refresh
call are replaced by fakes.

  cd mcp-servers/akashxdb
  python -m pytest tests -q
"""
import asyncio
import base64
import sys

import pytest

# the test environment (STARROCKS_HOST etc.) is set in conftest.py

import audit_launcher as launcher
import semantic_scope
import user_auth
from fastmcp.exceptions import ToolError

KEY = bytes(range(32))
KEY_B64 = base64.b64encode(KEY).decode()
NOW = 1_800_000_000
EMAIL = "advisor@akashx.ai"


# ---- token encryption -------------------------------------------------------------------------
def test_encrypt_decrypt_round_trip():
    enc = user_auth.encrypt_value("id-token-value", KEY)
    assert enc != "id-token-value" and "=" not in enc
    assert user_auth.decrypt_value(enc, KEY) == "id-token-value"
    assert user_auth.decrypt_value(None, KEY) is None


def test_decrypt_with_wrong_key_or_tampered_value_fails():
    enc = user_auth.encrypt_value("id-token-value", KEY)
    with pytest.raises(user_auth.UserAuthError):
        user_auth.decrypt_value(enc, bytes(32))
    tampered = enc[:-2] + ("AA" if enc[-2:] != "AA" else "BB")
    with pytest.raises(user_auth.UserAuthError):
        user_auth.decrypt_value(tampered, KEY)
    with pytest.raises(user_auth.UserAuthError):
        user_auth.decrypt_value("short", KEY)


def test_key_must_be_32_bytes_of_base64():
    assert user_auth._load_key(KEY_B64) == KEY
    with pytest.raises(user_auth.UserAuthError):
        user_auth._load_key(base64.b64encode(b"x" * 16).decode())
    with pytest.raises(user_auth.UserAuthError):
        user_auth._load_key("not base64!")


# ---- request identity -------------------------------------------------------------------------
def test_user_from_headers(monkeypatch):
    monkeypatch.setenv("MCP_INTERNAL_API_KEY", "secret")
    good = {"X-MCP-Internal-Key": "secret", "X-AkashX-User-Email": " Advisor@AkashX.ai "}
    assert user_auth.user_from_headers(good) == EMAIL
    for bad in ({**good, "X-MCP-Internal-Key": "wrong"},
                {"X-AkashX-User-Email": EMAIL},
                {**good, "X-AkashX-User-Email": "{{LIBRECHAT_USER_EMAIL}}"},
                {**good, "X-AkashX-User-Email": "not-an-email"}):
        with pytest.raises(user_auth.UserAuthError):
            user_auth.user_from_headers(bad)


def test_no_internal_key_configured_refuses_everyone(monkeypatch):
    monkeypatch.setenv("MCP_INTERNAL_API_KEY", "")
    with pytest.raises(user_auth.UserAuthError):
        user_auth.user_from_headers({"X-MCP-Internal-Key": "", "X-AkashX-User-Email": EMAIL})


def test_db_username_format(monkeypatch):
    monkeypatch.delenv("AKASHX_DB_USER_FORMAT", raising=False)
    assert user_auth.db_username(EMAIL) == EMAIL
    monkeypatch.setenv("AKASHX_DB_USER_FORMAT", "local_part")
    assert user_auth.db_username(EMAIL) == "advisor"


# ---- token store (fake token table + fake auth service) ---------------------------------------
class FakeDB:
    """Stands in for Superset's Postgres: one row of ab_user LEFT JOIN cognate_user_google_tokens."""

    def __init__(self, row):
        self.row, self.updates, self.commits = row, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params):
        if sql.lstrip().upper().startswith("UPDATE"):
            self.updates.append((sql, params))

    def fetchone(self):
        return self.row

    def commit(self):
        self.commits += 1


def make_store(monkeypatch, row, refresh=None):
    monkeypatch.setenv("GOOGLE_TOKEN_ENC_KEY", KEY_B64)
    db = FakeDB(row)
    store = user_auth.TokenStore(now=lambda: NOW)
    store._connect = lambda: db
    calls = []

    def fake_refresh(refresh_token):
        calls.append(refresh_token)
        if refresh is None:
            raise AssertionError("refresh must not be called")
        return refresh(refresh_token)

    store._refresh = fake_refresh
    return store, db, calls


def token_row(id_token="id-1", refresh_token="rt-1", expires_at=NOW + 3600, active=True):
    enc = lambda v: user_auth.encrypt_value(v, KEY) if v else None  # noqa: E731
    return (5, 5, enc(id_token), enc(refresh_token), expires_at, active)


def test_fresh_token_is_returned_and_cached(monkeypatch):
    store, db, calls = make_store(monkeypatch, token_row())
    assert store.get_id_token(EMAIL) == "id-1"
    db.row = None   # a second call must come from the cache
    assert store.get_id_token(EMAIL) == "id-1"
    assert calls == [] and db.updates == []


def test_expiring_token_is_refreshed_and_written_back(monkeypatch):
    new = {"id_token": "id-2", "access_token": "at-2", "expires_at": NOW + 3600}
    store, db, calls = make_store(monkeypatch, token_row(expires_at=NOW + 60), refresh=lambda rt: new)
    assert store.get_id_token(EMAIL) == "id-2"
    assert calls == ["rt-1"]
    (sql, params), = db.updates
    assert "SET id_token" in sql and db.commits == 1
    assert user_auth.decrypt_value(params[0], KEY) == "id-2"   # stored encrypted, not in clear
    assert params[2] == NOW + 3600


def test_revoked_refresh_token_is_cleared_and_user_must_log_in_again(monkeypatch):
    store, db, calls = make_store(monkeypatch, token_row(expires_at=NOW - 10), refresh=lambda rt: None)
    with pytest.raises(user_auth.GoogleReloginRequired) as err:
        store.get_id_token(EMAIL)
    assert not isinstance(err.value, user_auth.NoGoogleLogin)   # a Google user is never moved to the shared login
    (sql, _), = db.updates
    assert "SET refresh_token = NULL" in sql and db.commits == 1


def test_expired_token_without_refresh_token_needs_relogin(monkeypatch):
    store, _, calls = make_store(monkeypatch, token_row(refresh_token=None, expires_at=NOW - 10))
    with pytest.raises(user_auth.GoogleReloginRequired):
        store.get_id_token(EMAIL)
    assert calls == []


def test_user_without_google_tokens_is_a_password_user(monkeypatch):
    store, db, _ = make_store(monkeypatch, (5, None, None, None, None, True))
    with pytest.raises(user_auth.NoGoogleLogin):
        store.get_id_token(EMAIL)
    db.row = token_row()   # remembered for a minute: no DB query on every call
    with pytest.raises(user_auth.NoGoogleLogin):
        store.get_id_token(EMAIL)


def test_unknown_or_inactive_user_is_refused(monkeypatch):
    store, _, _ = make_store(monkeypatch, None)
    with pytest.raises(user_auth.UserAuthError, match="does not exist"):
        store.get_id_token(EMAIL)
    store, _, _ = make_store(monkeypatch, token_row(active=False))
    with pytest.raises(user_auth.UserAuthError, match="inactive"):
        store.get_id_token(EMAIL)


def test_undecryptable_token_falls_back_to_refresh(monkeypatch):
    new = {"id_token": "id-2", "expires_at": NOW + 3600}
    row = list(token_row())
    row[2] = user_auth.encrypt_value("id-1", bytes(32))   # written with another key
    store, _, calls = make_store(monkeypatch, tuple(row), refresh=lambda rt: new)
    assert store.get_id_token(EMAIL) == "id-2" and calls == ["rt-1"]


# ---- refusal paths in the tool-call middleware ------------------------------------------------
@pytest.fixture
def per_user(monkeypatch):
    """Per-user mode on, configured, with a request from EMAIL."""
    monkeypatch.setattr(user_auth, "ENABLED", True)
    monkeypatch.setattr(launcher, "USER_AUTH_ERRORS", [])
    monkeypatch.setattr(launcher, "get_http_headers", lambda include_all=False: {"x-akashx-user-email": EMAIL})
    monkeypatch.setattr(user_auth, "user_from_headers", lambda headers: headers["x-akashx-user-email"])


def call_tool(token_result):
    """Runs the middleware; returns (user, service) as seen by the tool, or raises ToolError."""
    def get_id_token(email):
        if isinstance(token_result, Exception):
            raise token_result
        return token_result

    user_auth.store.get_id_token, original = get_id_token, user_auth.store.get_id_token

    async def call_next(context):
        return user_auth.current_user(), user_auth.in_service_context()

    try:
        return asyncio.run(launcher.UserAuthMiddleware().on_call_tool(None, call_next))
    finally:
        user_auth.store.get_id_token = original


def test_password_users_are_refused_by_default():
    assert user_auth.PASSWORD_USERS == "refuse"


def test_google_user_runs_as_themselves(per_user):
    assert call_tool("id-token") == (EMAIL, False)


def test_password_user_is_refused_with_refuse(per_user, monkeypatch):
    monkeypatch.setattr(user_auth, "PASSWORD_USERS", "refuse")
    with pytest.raises(ToolError, match="log in"):
        call_tool(user_auth.NoGoogleLogin(user_auth.RELOGIN_MESSAGE))


def test_password_user_gets_the_shared_login_only_with_service(per_user, monkeypatch):
    monkeypatch.setattr(user_auth, "PASSWORD_USERS", "service")
    assert call_tool(user_auth.NoGoogleLogin(user_auth.RELOGIN_MESSAGE)) == (None, True)


def test_google_user_with_expired_login_is_refused_even_with_service(per_user, monkeypatch):
    monkeypatch.setattr(user_auth, "PASSWORD_USERS", "service")
    with pytest.raises(ToolError, match="log in"):
        call_tool(user_auth.GoogleReloginRequired(user_auth.RELOGIN_MESSAGE))


def test_unexpected_errors_are_refused_without_details(per_user):
    with pytest.raises(ToolError) as err:
        call_tool(RuntimeError("password=hunter2"))
    assert "hunter2" not in str(err.value)


def test_not_configured_refuses_every_call(per_user, monkeypatch):
    monkeypatch.setattr(launcher, "USER_AUTH_ERRORS", ["GOOGLE_TOKEN_ENC_KEY is not set"])
    with pytest.raises(ToolError, match="not configured"):
        call_tool("id-token")


def test_bad_password_users_setting_is_a_config_error(monkeypatch):
    monkeypatch.setattr(user_auth, "ENABLED", True)
    monkeypatch.setattr(user_auth, "PASSWORD_USERS", "allow")
    assert any("AKASHX_PASSWORD_USERS" in e for e in user_auth.config_errors())


# ---- TLS ------------------------------------------------------------------------------------------
def test_tls_is_off_by_default(monkeypatch):
    for name in ("AKASHX_DB_SSL_CA", "AKASHX_DB_REQUIRE_TLS", "AKASHX_DB_SSL_VERIFY_IDENTITY"):
        monkeypatch.delenv(name, raising=False)
    assert user_auth.tls_params() == {} and not user_auth.require_tls()


def test_tls_with_ca_verifies_the_certificate(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    monkeypatch.setenv("AKASHX_DB_SSL_CA", str(ca))
    monkeypatch.setenv("AKASHX_DB_REQUIRE_TLS", "true")
    monkeypatch.delenv("AKASHX_DB_SSL_VERIFY_IDENTITY", raising=False)
    assert user_auth.tls_params() == {"ssl_ca": str(ca), "ssl_verify_cert": True,
                                      "ssl_verify_identity": True, "ssl_disabled": False}
    monkeypatch.setenv("AKASHX_DB_SSL_VERIFY_IDENTITY", "false")
    assert user_auth.tls_params()["ssl_verify_identity"] is False


def test_tls_config_errors(monkeypatch):
    monkeypatch.setattr(user_auth, "ENABLED", True)
    monkeypatch.setenv("AKASHX_DB_SSL_CA", "/no/such/ca.pem")
    monkeypatch.setenv("AKASHX_DB_REQUIRE_TLS", "maybe")
    errors = " ".join(user_auth.config_errors())
    assert "AKASHX_DB_SSL_CA" in errors and "AKASHX_DB_REQUIRE_TLS" in errors


def test_token_is_never_sent_without_tls_when_required(monkeypatch):
    user_auth.register_oidc_plugin()
    plugin_cls = sys.modules[f"mysql.connector.plugins.{user_auth.OIDC_PLUGIN}"].OpenIdConnectClient
    monkeypatch.setenv("AKASHX_DB_REQUIRE_TLS", "true")
    plain = plugin_cls("user", "id-token", ssl_enabled=False)
    with pytest.raises(user_auth.UserAuthError, match="TLS"):
        plain.auth_response(b"")
    secure = plugin_cls("user", "id-token", ssl_enabled=True)
    assert secure.auth_response(b"") == user_auth.oidc_auth_packet("id-token")
    monkeypatch.setenv("AKASHX_DB_REQUIRE_TLS", "false")
    assert plain.auth_response(b"") == user_auth.oidc_auth_packet("id-token")


def test_oidc_packet_format():
    assert user_auth.oidc_auth_packet("abc") == b"\x01\x03abc"
    long = "x" * 300
    assert user_auth.oidc_auth_packet(long)[:4] == b"\x01\xfc\x2c\x01"


# ---- per-user caches --------------------------------------------------------------------------
def test_per_user_dict_keeps_users_apart():
    d = user_auth.PerUserDict()
    user_auth.run_as("a@x.io", d.__setitem__, "t", "A")
    user_auth.run_as("b@x.io", d.__setitem__, "t", "B")
    assert user_auth.run_as("a@x.io", d.get, "t") == "A"
    assert user_auth.run_as("b@x.io", d.get, "t") == "B"
    assert d.get("t") is None   # no user: nothing


def test_semantic_scope_notes_are_cached_per_user(monkeypatch):
    model = "-- Ontology view: tickets\nCREATE TABLE salesdb.ov_tickets (id INT);\n"
    monkeypatch.setattr(semantic_scope, "_cache", {})
    monkeypatch.setattr(semantic_scope, "_fetch_definition", lambda mid: ("m", model))
    profiled = []

    def fake_profile(rows, entity, db_type):
        user = user_auth.current_user()
        profiled.append(user)
        return type("C", (), {"note": f"{user} sees 5 rows"})()

    monkeypatch.setattr(semantic_scope, "_profile", fake_profile)
    a = user_auth.run_as("a@x.io", semantic_scope.load_scope, "7", None, "a@x.io")
    b = user_auth.run_as("b@x.io", semantic_scope.load_scope, "7", None, "b@x.io")
    assert "a@x.io" in str(a.notes) and "b@x.io" in str(b.notes)
    user_auth.run_as("a@x.io", semantic_scope.load_scope, "7", None, "a@x.io")   # cached
    assert profiled == ["a@x.io", "b@x.io"]


def test_wrapper_loads_the_scope_with_the_callers_user(monkeypatch):
    monkeypatch.setattr(user_auth, "ENABLED", True)
    monkeypatch.setattr(launcher, "get_http_headers", lambda include_all=False: {"x-semantic-model-id": "7"})
    seen = []
    scope = semantic_scope.Scope("7", "m", semantic_scope.SemanticModel.parse(
        "CREATE TABLE salesdb.orders (id INT);"), {})
    monkeypatch.setattr(launcher.semantic_scope, "load_scope",
                        lambda mid, client, user="": seen.append(user) or scope)

    def read_query(query: str) -> str:
        return "rows"

    async def go():
        with user_auth.use_user(EMAIL):
            return await launcher._wrap("read_query", read_query)(query="SELECT id FROM salesdb.orders")

    assert asyncio.run(go()) == "rows" and seen == [EMAIL]
