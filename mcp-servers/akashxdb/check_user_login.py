"""Check the per-user AkashX login exactly as the MCP server does it (mysql.connector + OIDC plugin).

Use this against the real AkashX before turning on AKASHX_AUTH_MODE=google_id_token:

    export GOOGLE_ID_TOKEN='eyJ...'                       # a fresh Google ID token (< 1 hour old)
    export PROBE_USER='test-advisor-a@cloud-gcp.akashx.ai' # AkashX username (email or part before @)
    python check_user_login.py 127.0.0.1 19030            # host and port (SSH tunnel)

Same check as Shabu's login_as_user_check.py, but through the code path the MCP server uses.
"""
import os
import sys

import mysql.connector

import user_auth

host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
port = int(sys.argv[2]) if len(sys.argv) > 2 else 9030
user = os.environ["PROBE_USER"].strip()
token = os.environ["GOOGLE_ID_TOKEN"].strip()

user_auth.register_oidc_plugin()
conn = mysql.connector.connect(host=host, port=port, user=user, password=token,
                               use_pure=True, connection_timeout=10)
print(f"login name sent: {user}")
cur = conn.cursor()
for sql in ("SELECT current_user()", "SHOW DATABASES"):
    cur.execute(sql)
    print(sql)
    for row in cur.fetchall():
        print("   ", row)
conn.close()
print("OK: login with Google ID token works through mysql.connector")
