"""Shared test environment, set once before any test module imports audit_launcher."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["STARROCKS_HOST"] = "akashx.invalid"   # configured, never contacted
os.environ["STARROCKS_DB"] = ""                    # empty means no default database
os.environ["SEMANTIC_MODEL_ID"] = ""               # the default: no semantic model
os.environ.pop("MCP_AUDIT_LOG", None)
os.environ.pop("AKASHX_PASSWORD_USERS", None)      # test the built-in default
