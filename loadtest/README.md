# PMS load test

Load tests the PMS backend at roughly 80 concurrent users without touching
production data and without sending email.

## How it stays safe

| Concern | Protection |
|---|---|
| Production data | Tests run against a separate database (`<prod>-loadtest`) in the same Cosmos account. Production is only **read** once, to copy its container layout and form templates. Every script refuses to write to a database that is the production one or that lacks `loadtest` in its name. |
| Emails | `run_backend.py` blanks the SendGrid settings **and** replaces the send function with a no-op. |
| Tokens | A new random JWT secret is generated for the test, so test tokens are rejected by production. |
| Wrong target | `locustfile.py` refuses any `--host` other than localhost unless `LOADTEST_ALLOW_REMOTE=1`. |
| Cost | The test database copies production's throughput settings, so it is billed while it exists. Run `teardown_db.py` when finished. |

## What is simulated

| User type | Count (80 total) | Behaviour |
|---|---|---|
| Employee | ~69 | Dashboard, open Self Review, autosave drafts, submit once |
| Manager | 8 | Employee flows + team list, open/autosave/submit Manager Review for reports |
| HR | 2 | HR roster, open any employee's forms, approve Manager Reviews, submit HR Reviews |
| CDO | 1 | Roster and read-only review views |

Each simulated user waits 3–10 seconds between actions (configurable), which is
an aggressive model of real usage during a review deadline.

The CDO's Overall Review approval is not exercised because it locks an
employee's review period.

## Steps (PowerShell, from `codebase\loadtest`)

```powershell
# 1. One-time setup
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r ..\backend\requirements.txt -r requirements.txt

# 2. Create and seed the load-test database (prints what it copies from prod)
python setup_db.py

# 3. Terminal 1: start the backend against the load-test database
python run_backend.py --workers 4

# 4. Terminal 2: run Locust (web UI at http://localhost:8089)
locust -f locustfile.py --host http://127.0.0.1:8100
```

Headless runs with saved reports:

```powershell
mkdir results -Force

# Baseline: 80 users, normal think time, 10 minutes
locust -f locustfile.py --host http://127.0.0.1:8100 --headless -u 80 -r 5 -t 10m --csv results\baseline --html results\baseline.html

# Deadline rush: same users acting every 1-2 seconds
$env:LOADTEST_THINK_MIN="1"; $env:LOADTEST_THINK_MAX="2"
locust -f locustfile.py --host http://127.0.0.1:8100 --headless -u 80 -r 10 -t 10m --csv results\rush --html results\rush.html

# Headroom: 2x expected users
locust -f locustfile.py --host http://127.0.0.1:8100 --headless -u 160 -r 10 -t 10m --csv results\stress --html results\stress.html
```

To rerun with a clean slate (submissions are one-time per review period):

```powershell
python setup_db.py --reset
```

When finished:

```powershell
python teardown_db.py
```

## Suggested pass criteria

| Metric | Target |
|---|---|
| p95 response time, reads | < 1 s |
| p95 response time, saves and submits | < 2 s |
| Failure rate (Locust "Failures") | 0% |
| Cosmos 429 (throttled) responses | 0, or rare and absorbed by retries |
| Normalized RU consumption | Below 80% sustained |

Watch Cosmos in the Azure Portal while a run is active: **Cosmos account →
Insights → Requests** (filter status code 429) and **Throughput →
Normalized RU Consumption**, filtered to the load-test database.

## What this does not measure

The backend runs on your machine, not on the production App Service. The
results reflect application code and Cosmos DB behaviour, which are the likely
bottlenecks. They do not reflect App Service CPU size, instance count, or
network latency to users. Running Locust on the same machine as the backend
also adds some overhead, so treat the numbers as conservative.
