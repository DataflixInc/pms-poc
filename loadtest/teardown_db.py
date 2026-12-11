"""Delete the load-test database created by setup_db.py (stops RU billing).

Usage:
  python teardown_db.py          # asks for confirmation
  python teardown_db.py --yes
"""

import argparse

from azure.cosmos import CosmosClient
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from common import STATE_FILE, assert_safe_target, backend_env, read_state


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = parser.parse_args()

    env = backend_env()
    state = read_state()
    target = state["database"]
    assert_safe_target(env["COSMOS_DATABASE"], target)

    if not args.yes:
        answer = input(f"Delete load-test database '{target}'? Type its name to confirm: ")
        if answer.strip() != target:
            raise SystemExit("Aborted.")

    client = CosmosClient(url=env["COSMOS_ENDPOINT"], credential=env["COSMOS_KEY"])
    try:
        client.delete_database(target)
        print(f"Deleted '{target}'.")
    except CosmosResourceNotFoundError:
        print(f"'{target}' did not exist.")
    STATE_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
