"""Shared helpers for the PMS load-test kit.

Safety model (every script relies on these checks):
  * The backend's own .env is read with dotenv_values(), never loaded into
    os.environ, so nothing here can accidentally run against the production
    database through an inherited environment variable.
  * The load-test database name must differ from the production
    COSMOS_DATABASE and must contain "loadtest". assert_safe_target() refuses
    anything else before a single write is made.
"""

import json
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

LOADTEST_DIR = Path(__file__).resolve().parent
BACKEND_DIR = LOADTEST_DIR.parent / "backend"
STATE_FILE = LOADTEST_DIR / ".loadtest_state.json"

# Must match main.py.
SELF_EVALUATION_TEMPLATE_ID = 1001
MANAGER_EVALUATION_TEMPLATE_ID = 1002
HR_EVALUATION_TEMPLATE_ID = 1003
OVERALL_REVIEW_TEMPLATE_ID = 1004
SENIOR_HR_DESIGNATION = "Senior Human Resource Executive"
CDO_DESIGNATION = "Chief Delivery Officer"


# Test stand-ins for the Microsoft tenant/app the login endpoint checks
# ID tokens against (see run_backend.py). Never real values.
LOGIN_TENANT = "loadtest-tenant"
LOGIN_CLIENT = "loadtest-client"


def id_token_key(state: dict) -> str:
    # Separate from the app's own JWT secret so an app token can never be
    # replayed as a sign-in token, mirroring the real RS256-vs-HS256 split.
    return state["jwt_secret"] + ":id-token"


def backend_env() -> dict:
    env_path = BACKEND_DIR / ".env"
    if not env_path.exists():
        sys.exit(f"Backend .env not found at {env_path}")
    env = dotenv_values(env_path)
    for key in ("COSMOS_ENDPOINT", "COSMOS_KEY", "COSMOS_DATABASE"):
        if not env.get(key):
            sys.exit(f"{key} is missing from {env_path}")
    return env


def default_loadtest_db_name(prod_db: str) -> str:
    return os.environ.get("LOADTEST_DATABASE") or f"{prod_db}-loadtest"


def assert_safe_target(prod_db: str, target_db: str) -> None:
    if target_db.strip().lower() == prod_db.strip().lower():
        sys.exit(f"REFUSING: target database '{target_db}' is the production database.")
    if "loadtest" not in target_db.lower():
        sys.exit(f"REFUSING: target database '{target_db}' must contain 'loadtest' in its name.")


def read_state() -> dict:
    if not STATE_FILE.exists():
        sys.exit(f"{STATE_FILE.name} not found. Run setup_db.py first.")
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def write_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
