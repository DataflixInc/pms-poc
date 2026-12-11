"""Search the API-call log archive in Azure Blob Storage.

Usage (run from the backend folder; reads the same LOG_STORAGE_* settings as the app, incl. .env):

    python tools/find_logs.py --request-id 3f9c...            # one call, by the ID shown to the user
    python tools/find_logs.py --date 2026-12-11 --failures    # all failures that day
    python tools/find_logs.py --date 2026-12-11 --hour 14 --user jane@dataflix.com
    python tools/find_logs.py --date 2026-12-11 --endpoint /api/hr --status-code 500 --full

--date defaults to today (UTC). With --request-id and no --date, today and
yesterday are searched. --env defaults to ENVIRONMENT (or "development").
Output is one summary line per record; --full prints whole JSON records.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()


def _container():
    from azure.storage.blob import BlobServiceClient

    conn = os.environ.get("LOG_STORAGE_CONNECTION_STRING", "").strip()
    account_url = os.environ.get("LOG_STORAGE_ACCOUNT_URL", "").strip()
    if conn:
        service = BlobServiceClient.from_connection_string(conn)
    elif account_url:
        from azure.identity import DefaultAzureCredential

        service = BlobServiceClient(account_url=account_url, credential=DefaultAzureCredential())
    else:
        sys.exit("Set LOG_STORAGE_CONNECTION_STRING or LOG_STORAGE_ACCOUNT_URL (see .env.example).")
    return service.get_container_client(os.environ.get("LOG_CONTAINER", "api-logs") or "api-logs")


def _matches(rec: dict, args) -> bool:
    if args.request_id and rec.get("request_id") != args.request_id:
        return False
    if args.failures and rec.get("status") != "FAILURE":
        return False
    if args.status_code and rec.get("status_code") != args.status_code:
        return False
    if args.user and (rec.get("user_id") or "").lower() != args.user.lower():
        return False
    if args.endpoint and args.endpoint not in (rec.get("api_endpoint") or ""):
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--request-id")
    parser.add_argument("--date", help="UTC date, YYYY-MM-DD")
    parser.add_argument("--hour", type=int, help="UTC hour 0-23 (narrows the blobs read)")
    parser.add_argument("--env", default=os.environ.get("ENVIRONMENT", "development"))
    parser.add_argument("--failures", action="store_true", help="only status=FAILURE")
    parser.add_argument("--status-code", type=int)
    parser.add_argument("--user", help="user_id (email)")
    parser.add_argument("--endpoint", help="substring of api_endpoint")
    parser.add_argument("--full", action="store_true", help="print full JSON records")
    args = parser.parse_args()

    today = datetime.now(timezone.utc).date()
    if args.date:
        days = [datetime.strptime(args.date, "%Y-%m-%d").date()]
    elif args.request_id:
        days = [today, today - timedelta(days=1)]
    else:
        days = [today]

    container = _container()
    env = "".join(c if c.isalnum() or c in "_-" else "_" for c in args.env)
    found = 0
    for day in days:
        prefix = f"logs/{env}/{day:%Y/%m/%d}/"
        if args.hour is not None:
            prefix += f"{args.hour:02d}-"
        for blob in container.list_blobs(name_starts_with=prefix):
            text = container.get_blob_client(blob.name).download_blob().readall().decode("utf-8")
            for line in text.splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not _matches(rec, args):
                    continue
                found += 1
                if args.full:
                    print(json.dumps(rec, indent=2, ensure_ascii=False))
                else:
                    print(
                        f"{rec.get('request_time')} {rec.get('status'):7} {rec.get('status_code')} "
                        f"{rec.get('http_method')} {rec.get('api_endpoint')} {rec.get('duration_ms')}ms "
                        f"user={rec.get('user_id') or '-'} id={rec.get('request_id')} | {rec.get('message')}"
                    )
    print(f"-- {found} record(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
