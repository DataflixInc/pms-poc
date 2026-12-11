"""Create an isolated load-test database next to the production one.

What it does:
  1. Reads the production database's container definitions (partition key,
     indexing policy, throughput) and the form templates. READ-ONLY on prod.
  2. Creates <prod>-loadtest in the same Cosmos account with identical
     containers, so query costs and RU limits behave like production.
  3. Copies the real form templates and seeds synthetic users
     (CDO, HR, managers, employees) with @loadtest.invalid emails.
  4. Writes .loadtest_state.json (database name, a fresh JWT secret used only
     by the load-test backend, and the seeded users) for the other scripts.

Usage:
  python setup_db.py                 # 80 users, copy prod throughput
  python setup_db.py --users 120
  python setup_db.py --throughput 1000   # override RU/s per container
  python setup_db.py --reset         # delete and rebuild the load-test DB
"""

import argparse
import math
import secrets

from azure.cosmos import CosmosClient, PartitionKey, ThroughputProperties
from azure.cosmos.exceptions import CosmosHttpResponseError, CosmosResourceNotFoundError

from common import (
    CDO_DESIGNATION,
    SENIOR_HR_DESIGNATION,
    assert_safe_target,
    backend_env,
    default_loadtest_db_name,
    write_state,
)

SYSTEM_FIELDS = {"_rid", "_self", "_etag", "_attachments", "_ts"}
DEPARTMENTS = ["Engineering", "Data", "Delivery", "QA", "Operations"]


def read_throughput(resource):
    """Return ThroughputProperties mirroring prod, or None (serverless/shared)."""
    try:
        props = resource.get_throughput()
    except (CosmosHttpResponseError, CosmosResourceNotFoundError):
        return None
    content = (props.properties or {}).get("content", {})
    autoscale = content.get("offerAutopilotSettings")
    if autoscale and autoscale.get("maxThroughput"):
        return ThroughputProperties(auto_scale_max_throughput=autoscale["maxThroughput"])
    if content.get("offerThroughput"):
        return ThroughputProperties(offer_throughput=content["offerThroughput"])
    return None


def describe(tp) -> str:
    if tp is None:
        return "none (serverless or shared)"
    if getattr(tp, "auto_scale_max_throughput", None):
        return f"autoscale max {tp.auto_scale_max_throughput} RU/s"
    return f"{tp.offer_throughput} RU/s"


def partition_key_from(props: dict) -> PartitionKey:
    pk = props["partitionKey"]
    paths = pk["paths"]
    if len(paths) == 1:
        return PartitionKey(path=paths[0])
    return PartitionKey(path=paths, kind="MultiHash")


def build_users(total: int) -> list:
    """1 CDO, 2 HR, ~1 manager per 10 people, the rest employees."""
    hr_count = 2
    manager_count = max(1, math.ceil(total / 10))
    employee_count = max(1, total - 1 - hr_count - manager_count)

    users = []

    def add(role, designation, manager_ids):
        n = len(users) + 1
        users.append(
            {
                "role": role,
                "email": f"lt-{n:04d}@loadtest.invalid",
                "name": f"LoadTest {role.title()} {n:04d}",
                "employee_id": f"LT{n:04d}",
                "designation": designation,
                "department": DEPARTMENTS[n % len(DEPARTMENTS)],
                "manager_ids": manager_ids,
            }
        )
        return users[-1]

    cdo = add("cdo", CDO_DESIGNATION, [])
    for _ in range(hr_count):
        add("hr", SENIOR_HR_DESIGNATION, [cdo["employee_id"]])
    managers = [add("manager", "Engineering Manager", [cdo["employee_id"]]) for _ in range(manager_count)]
    for i in range(employee_count):
        add("employee", "Software Engineer", [managers[i % manager_count]["employee_id"]])

    # Who reports to whom (used by the locustfile, not stored in Cosmos).
    for u in users:
        u["report_ids"] = [r["employee_id"] for r in users if u["employee_id"] in r["manager_ids"]]
    return users


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--users", type=int, default=80, help="total synthetic users to seed (default 80)")
    parser.add_argument("--database", help="load-test database name (default <prod>-loadtest)")
    parser.add_argument(
        "--throughput",
        default="copy",
        help="'copy' (mirror prod, default), 'none' (no explicit throughput), or an RU/s number per container",
    )
    parser.add_argument("--reset", action="store_true", help="delete and recreate the load-test database first")
    args = parser.parse_args()

    env = backend_env()
    prod_name = env["COSMOS_DATABASE"]
    target_name = args.database or default_loadtest_db_name(prod_name)
    assert_safe_target(prod_name, target_name)

    client = CosmosClient(url=env["COSMOS_ENDPOINT"], credential=env["COSMOS_KEY"])
    prod_db = client.get_database_client(prod_name)

    existing = {d["id"] for d in client.list_databases()}
    if target_name in existing:
        if not args.reset:
            raise SystemExit(f"'{target_name}' already exists. Use --reset to rebuild it, or teardown_db.py.")
        print(f"Deleting existing load-test database '{target_name}' ...")
        client.delete_database(target_name)

    # --- Read prod layout (read-only) ---------------------------------------
    db_throughput = read_throughput(prod_db) if args.throughput == "copy" else None
    containers = []
    for c in prod_db.list_containers():
        cclient = prod_db.get_container_client(c["id"])
        if args.throughput == "copy":
            tp = read_throughput(cclient)
        elif args.throughput == "none":
            tp = None
        else:
            tp = ThroughputProperties(offer_throughput=int(args.throughput))
        containers.append((c, tp))

    print(f"Production database '{prod_name}': shared throughput = {describe(db_throughput)}")
    for c, tp in containers:
        print(f"  container {c['id']:<12} pk={c['partitionKey']['paths']}  throughput={describe(tp)}")

    # --- Create load-test DB --------------------------------------------------
    print(f"\nCreating '{target_name}' ...")
    target_db = (
        client.create_database(target_name, offer_throughput=db_throughput)
        if db_throughput
        else client.create_database(target_name)
    )
    for c, tp in containers:
        kwargs = {"id": c["id"], "partition_key": partition_key_from(c)}
        if c.get("indexingPolicy"):
            kwargs["indexing_policy"] = c["indexingPolicy"]
        if tp is not None:
            kwargs["offer_throughput"] = tp
        target_db.create_container(**kwargs)
        print(f"  created {c['id']}")

    # --- Copy templates -------------------------------------------------------
    templates_src = prod_db.get_container_client("templates")
    templates_dst = target_db.get_container_client("templates")
    count = 0
    for item in templates_src.read_all_items():
        templates_dst.upsert_item({k: v for k, v in item.items() if k not in SYSTEM_FIELDS})
        count += 1
    print(f"Copied {count} form templates.")

    # --- Seed users -----------------------------------------------------------
    users = build_users(args.users)
    users_dst = target_db.get_container_client("users")
    for u in users:
        users_dst.upsert_item(
            {
                "id": u["email"],
                "work_email": u["email"],
                "employee_id": u["employee_id"],
                "name": u["name"],
                "designation": u["designation"],
                "department": u["department"],
                "location": "Load Test",
                "password_hash": None,
                "assigned_employees": u["manager_ids"],
            }
        )
    by_role = {}
    for u in users:
        by_role[u["role"]] = by_role.get(u["role"], 0) + 1
    print(f"Seeded {len(users)} users: {by_role}")

    write_state(
        {
            "prod_database": prod_name,
            "database": target_name,
            # Fresh secret: tokens minted for the load test are useless against prod.
            "jwt_secret": secrets.token_urlsafe(48),
            "users": users,
        }
    )
    print("\nDone. State written to .loadtest_state.json")
    print("REMINDER: provisioned throughput on this database is billed hourly. Run teardown_db.py when finished.")


if __name__ == "__main__":
    main()
