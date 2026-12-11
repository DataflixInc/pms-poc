"""Run the unmodified PMS backend against the load-test database.

Overrides, applied before main.py is imported (and re-applied in every
uvicorn worker, because each worker imports this module):
  * COSMOS_DATABASE -> the load-test database (never prod; checked)
  * JWT_SECRET      -> the load-test secret from .loadtest_state.json
  * SendGrid        -> keys blanked AND the send function replaced with a
                       no-op, so no email can leave even if config changes
  * Microsoft login -> the real /login/microsoft endpoint runs, but the
                       Microsoft signature check is replaced with a check of
                       test ID tokens signed with a load-test-only key
                       (see LOGIN_* below and mint_id_token in locustfile.py)

Usage:
  python run_backend.py                # 127.0.0.1:8100, 1 worker
  python run_backend.py --workers 4    # closer to a gunicorn deployment
"""

import argparse
import logging
import os
import sys

import jwt

from common import (
    BACKEND_DIR,
    LOADTEST_DIR,
    LOGIN_CLIENT,
    LOGIN_TENANT,
    assert_safe_target,
    backend_env,
    id_token_key,
    read_state,
)

_state = read_state()
_env = backend_env()
assert_safe_target(_env["COSMOS_DATABASE"], _state["database"])

# Set before main.py runs load_dotenv(); load_dotenv does not override keys
# already present in os.environ, so these win over backend/.env.
os.environ["COSMOS_DATABASE"] = _state["database"]
os.environ["JWT_SECRET"] = _state["jwt_secret"]
os.environ["SENDGRID_API_KEY"] = ""
os.environ["SENDGRID_FROM_EMAIL"] = ""
os.environ["AZURE_TENANT_ID"] = LOGIN_TENANT
os.environ["AZURE_CLIENT_ID"] = LOGIN_CLIENT
# Every simulated user signs in from this one machine, which the per-IP login
# limit would otherwise throttle.
os.environ["RATE_LIMIT_ENABLED"] = "false"

sys.path.insert(0, str(BACKEND_DIR))

import email_service  # noqa: E402

_email_log = logging.getLogger("pms.loadtest")


def _blocked_send(api_key, from_email, to_email, subject, html_body, plain_text_body):
    _email_log.debug("Load test: email suppressed (to=%s, subject=%s)", to_email, subject)


email_service._send_via_sendgrid = _blocked_send

import main as _main  # noqa: E402
from main import app  # noqa: E402,F401


def _verify_test_id_token(id_token: str) -> dict:
    # Stands in for Microsoft's RS256 check only; everything after it in
    # /login/microsoft (user lookup, team lookup, token issue) is real.
    return jwt.decode(
        id_token,
        id_token_key(_state),
        algorithms=["HS256"],
        audience=LOGIN_CLIENT,
        issuer=f"https://login.microsoftonline.com/{LOGIN_TENANT}/v2.0",
    )


_main._verify_microsoft_id_token = _verify_test_id_token

if os.environ["COSMOS_DATABASE"] != _state["database"]:
    raise SystemExit("REFUSING: COSMOS_DATABASE was changed during import.")


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    print(f"PMS backend -> database '{_state['database']}', email disabled, http://{args.host}:{args.port}")
    uvicorn.run(
        "run_backend:app",
        host=args.host,
        port=args.port,
        workers=args.workers,
        app_dir=str(LOADTEST_DIR),
        log_level="warning",
    )
