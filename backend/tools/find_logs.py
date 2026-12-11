"""Search the API-call log records stored in Cosmos DB (container api_logs).

Usage (run from the backend folder; reads the same COSMOS_* settings as the app, incl. .env):

    python tools/find_logs.py --request-id 1042               # one call, by the number shown to the user
                                                              # (numbers are per --env; "tmp-..." IDs
                                                              # appear if the counter was unreachable)
    python tools/find_logs.py --date 2026-12-11 --failures    # all failures that day
    python tools/find_logs.py --in-progress                   # calls that arrived but have no response
                                                              # recorded (still running, or crashed/hung)
    python tools/find_logs.py --date 2026-12-11 --hour 14 --user jane@dataflix.com
    python tools/find_logs.py --date 2026-12-11 --endpoint /api/hr --status-code 500 --full

--date (UTC) defaults to today, except with --request-id, which searches every
retained day. --env defaults to ENVIRONMENT (or "development"). Output is one
summary line per record, oldest first; --full prints whole JSON records.

The same filters work as SQL in the Azure Portal (Data Explorer > api_logs), e.g.
    SELECT * FROM c WHERE c.request_id = "1042" AND c.environment = "production"
(request_id is stored as text; the request_id_counter:<env> document in the same
container is the counter itself - leave it alone.)
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

_SUMMARY_FIELDS = (
    "request_time", "status", "status_code", "http_method", "api_endpoint",
    "duration_ms", "user_id", "request_id", "message",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--request-id")
    parser.add_argument("--date", help="UTC date, YYYY-MM-DD")
    parser.add_argument("--hour", type=int, help="UTC hour 0-23 (needs --date)")
    parser.add_argument("--env", default=os.environ.get("ENVIRONMENT", "development"))
    parser.add_argument("--failures", action="store_true", help="only status=FAILURE")
    parser.add_argument("--in-progress", action="store_true", help="only status=IN_PROGRESS (no response recorded yet)")
    parser.add_argument("--status-code", type=int)
    parser.add_argument("--user", help="user_id (email)")
    parser.add_argument("--endpoint", help="substring of api_endpoint")
    parser.add_argument("--full", action="store_true", help="print full JSON records")
    args = parser.parse_args()

    if args.hour is not None and not args.date:
        parser.error("--hour needs --date")
    if args.hour is not None and not 0 <= args.hour <= 23:
        parser.error("--hour must be 0-23")

    date = args.date
    if date:
        datetime.strptime(date, "%Y-%m-%d")  # validate
    elif not args.request_id:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    where = ["c.environment = @env"]
    params = [{"name": "@env", "value": args.env}]
    if args.request_id:
        where.append("c.request_id = @rid")
        params.append({"name": "@rid", "value": args.request_id})
    if date:
        prefix = f"{date}T{args.hour:02d}" if args.hour is not None else date
        where.append("STARTSWITH(c.request_time, @prefix)")
        params.append({"name": "@prefix", "value": prefix})
    if args.failures:
        where.append('c.status = "FAILURE"')
    if args.in_progress:
        where.append('c.status = "IN_PROGRESS"')
    if args.status_code is not None:
        where.append("c.status_code = @sc")
        params.append({"name": "@sc", "value": args.status_code})
    if args.user:
        where.append("c.user_id = @user")
        params.append({"name": "@user", "value": args.user})
    if args.endpoint:
        where.append("CONTAINS(c.api_endpoint, @ep)")
        params.append({"name": "@ep", "value": args.endpoint})

    select = "c" if args.full else ", ".join(f"c.{f}" for f in _SUMMARY_FIELDS)
    query = f"SELECT {select} FROM c WHERE {' AND '.join(where)}"

    from cosmos_client import get_sync_database

    container = get_sync_database().get_container_client(os.environ.get("LOG_CONTAINER", "api_logs") or "api_logs")
    options = {"query": query, "parameters": params}
    if date and args.hour is not None:
        # One hour = one partition, so this stays a single-partition (cheap) query.
        options["partition_key"] = f"{args.env}:{date}-{args.hour:02d}"
    else:
        options["enable_cross_partition_query"] = True

    records = sorted(container.query_items(**options), key=lambda r: r.get("request_time") or "")
    for rec in records:
        if args.full:
            print(json.dumps({k: v for k, v in rec.items() if not k.startswith("_")}, indent=2, ensure_ascii=False))
        else:
            print(
                f"{rec.get('request_time')} {str(rec.get('status')):11} {rec.get('status_code') or '-'} "
                f"{rec.get('http_method')} {rec.get('api_endpoint')} "
                f"{'-' if rec.get('duration_ms') is None else str(rec.get('duration_ms')) + 'ms'} "
                f"user={rec.get('user_id') or '-'} id={rec.get('request_id')} | {rec.get('message')}"
            )
    print(f"-- {len(records)} record(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
