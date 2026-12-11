"""PMS load-test scenarios (Locust) — covers all 17 backend APIs.

Every simulated user signs in through the real POST /login/microsoft
endpoint (only Microsoft's signature check is simulated; see
run_backend.py), then:
  * Employees  - dashboard, Self Review (open, view, autosave, submit once)
  * Managers   - employee flows + team list, Manager Review of their reports
                 (open, view, autosave, submit, resubmit after a rejection)
  * HR         - roster, any employee's forms, approve/reject Manager
                 Reviews, HR Reviews, form-question editing (add, update,
                 delete, has-answers) and employee records (create, update,
                 delete) — each admin action leaves the data as it found it
  * CDO        - roster, review views, Overall Review approval (locks that
                 employee's period, so later writes for them return 409)

Expected business-rule responses (already submitted, prerequisites missing,
period locked, edit conflict) count as success; anything else is a failure.

Run (see README.md):
  locust -f locustfile.py --host http://127.0.0.1:8100
"""

import itertools
import os
import random
import uuid
from urllib.parse import urlparse

from locust import HttpUser, between, events, task

from common import (
    HR_EVALUATION_TEMPLATE_ID,
    MANAGER_EVALUATION_TEMPLATE_ID,
    OVERALL_REVIEW_TEMPLATE_ID,
    SELF_EVALUATION_TEMPLATE_ID,
)
from pms_client import BY_ROLE, USERS, fill_answers, mint_id_token, mint_token

ALL_EMPLOYEE_IDS = [u["employee_id"] for u in USERS if u["role"] in ("employee", "manager")]
MANAGER_IDS = [u["employee_id"] for u in BY_ROLE["manager"]]
EDITABLE_FORMS = [SELF_EVALUATION_TEMPLATE_ID, MANAGER_EVALUATION_TEMPLATE_ID, HR_EVALUATION_TEMPLATE_ID]

_pools = {role: itertools.cycle(users) for role, users in BY_ROLE.items() if users}

THINK_MIN = float(os.environ.get("LOADTEST_THINK_MIN", "3"))
THINK_MAX = float(os.environ.get("LOADTEST_THINK_MAX", "10"))


@events.test_start.add_listener
def _guard_host(environment, **_):
    host = urlparse(environment.host or "").hostname or ""
    if host not in ("127.0.0.1", "localhost") and os.environ.get("LOADTEST_ALLOW_REMOTE") != "1":
        raise SystemExit(
            f"REFUSING to load test '{environment.host}'. Point --host at run_backend.py "
            "(http://127.0.0.1:8100) or set LOADTEST_ALLOW_REMOTE=1 for a non-production server."
        )


class PMSUser(HttpUser):
    abstract = True
    role = "employee"
    wait_time = between(THINK_MIN, THINK_MAX)

    def on_start(self):
        self.identity = next(_pools[self.role])
        self.headers = {}
        self.templates = {}
        self.login()

    # -- helpers -------------------------------------------------------------
    def login(self):
        with self.client.post(
            "/login/microsoft", json={"id_token": mint_id_token(self.identity["email"])},
            name="POST /login/microsoft", catch_response=True,
        ) as r:
            body = r.json() if r.status_code == 200 else {}
            if body.get("success"):
                r.success()
                self.headers = {"Authorization": f"Bearer {body['token']}"}
                return
            r.failure(f"{r.status_code}: {r.text[:200]}")
        # Keep the simulated user working even if login broke; the failure is recorded above.
        self.headers = {"Authorization": f"Bearer {mint_token(self.identity)}"}

    def get(self, path, name, ok=(200,), **params):
        with self.client.get(path, params=params or None, headers=self.headers, name=name, catch_response=True) as r:
            if r.status_code in ok:
                r.success()
                return r.json() if r.status_code == 200 else None
            r.failure(f"{r.status_code}: {r.text[:200]}")
        return None

    def send(self, method, path, name, body, ok, **params):
        with self.client.request(
            method, path, params=params or None, json=body, headers=self.headers, name=name, catch_response=True
        ) as r:
            if r.status_code in ok:
                r.success()
            else:
                r.failure(f"{r.status_code}: {r.text[:200]}")
            return r.status_code, (r.json() if r.status_code == 200 else None)

    def form(self, template_id, employee_id=None):
        params = {"employee_id": employee_id} if employee_id else {}
        data = self.get(f"/api/forms/{template_id}/full", f"GET /api/forms/{template_id}/full", **params)
        if data:
            self.templates[template_id] = data["template"]
        return data

    @task(1)
    def sign_in_again(self):
        # A page reload / new browser session.
        self.login()


class EmployeeFlows(PMSUser):
    """Self Review flows, shared by employees and managers."""

    abstract = True

    def on_start(self):
        super().on_start()
        self.self_review_done = False

    @task(5)
    def dashboard(self):
        data = self.get("/api/employees/results", "GET /api/employees/results")
        if data and data["self_assessment"]["submitted"]:
            self.self_review_done = True

    @task(3)
    def open_self_review(self):
        self.form(SELF_EVALUATION_TEMPLATE_ID)

    @task(1)
    def view_self_submission(self):
        self.get("/api/forms/1001/submission", "GET /api/forms/1001/submission")

    @task(4)
    def autosave_self_review(self):
        if self.self_review_done or SELF_EVALUATION_TEMPLATE_ID not in self.templates:
            return
        body = {"answers": fill_answers(self.templates[SELF_EVALUATION_TEMPLATE_ID], random.uniform(0.2, 0.9))}
        self.send("PUT", "/api/forms/1001/draft", "PUT /api/forms/1001/draft", body, ok=(200, 409))

    @task(1)
    def submit_self_review(self):
        if self.self_review_done or SELF_EVALUATION_TEMPLATE_ID not in self.templates:
            return
        body = {"answers": fill_answers(self.templates[SELF_EVALUATION_TEMPLATE_ID])}
        status, _ = self.send("POST", "/api/forms/1001/submit", "POST /api/forms/1001/submit", body, ok=(200, 409))
        if status in (200, 409):
            self.self_review_done = True


class EmployeeUser(EmployeeFlows):
    role = "employee"
    weight = 1  # fills whatever -u leaves after the fixed_count classes below


class ManagerUser(EmployeeFlows):
    role = "manager"
    fixed_count = len(BY_ROLE["manager"])

    def on_start(self):
        super().on_start()
        self.reviewed = set()
        self.rejected = set()

    def pending_reviews(self):
        return [r for r in self.identity["report_ids"] if r not in self.reviewed or r in self.rejected]

    @task(4)
    def team(self):
        data = self.get("/api/manager/team", "GET /api/manager/team")
        if data:
            self.rejected = {
                e["employee_id"] for e in data["manager_team"]["team"] if e.get("approval_status") == "rejected"
            }

    @task(3)
    def open_manager_review(self):
        if self.identity["report_ids"]:
            self.form(MANAGER_EVALUATION_TEMPLATE_ID, random.choice(self.identity["report_ids"]))

    @task(1)
    def view_manager_submission(self):
        if self.identity["report_ids"]:
            self.get(
                "/api/forms/1002/submission", "GET /api/forms/1002/submission",
                employee_id=random.choice(self.identity["report_ids"]),
            )

    @task(3)
    def autosave_manager_review(self):
        pending = self.pending_reviews()
        if not pending or MANAGER_EVALUATION_TEMPLATE_ID not in self.templates:
            return
        body = {"answers": fill_answers(self.templates[MANAGER_EVALUATION_TEMPLATE_ID], random.uniform(0.2, 0.9))}
        self.send(
            "PUT", "/api/forms/1002/draft", "PUT /api/forms/1002/draft", body, ok=(200, 409),
            employee_id=random.choice(pending),
        )

    @task(1)
    def submit_manager_review(self):
        pending = self.pending_reviews()
        if not pending or MANAGER_EVALUATION_TEMPLATE_ID not in self.templates:
            return
        report = random.choice(pending)
        body = {"answers": fill_answers(self.templates[MANAGER_EVALUATION_TEMPLATE_ID])}
        status, _ = self.send(
            "POST", "/api/forms/1002/submit", "POST /api/forms/1002/submit", body, ok=(200, 409),
            employee_id=report,
        )
        if status in (200, 409):
            self.reviewed.add(report)
            self.rejected.discard(report)


class HRUser(PMSUser):
    role = "hr"
    fixed_count = len(BY_ROLE["hr"])

    @task(5)
    def roster(self):
        self.get("/api/hr/employees", "GET /api/hr/employees")

    @task(1)
    def directory(self):
        self.get("/api/hr/employees", "GET /api/hr/employees?include_self", include_self="true")

    @task(4)
    def open_employee_review(self):
        template_id = random.choice(
            [SELF_EVALUATION_TEMPLATE_ID, MANAGER_EVALUATION_TEMPLATE_ID, HR_EVALUATION_TEMPLATE_ID]
        )
        self.form(template_id, random.choice(ALL_EMPLOYEE_IDS))

    @task(2)
    def decide_manager_review(self):
        # 404 = nothing submitted yet, 409 = already rejected/locked: expected states.
        body = (
            {"status": "rejected", "reason": "Load test: please revise."}
            if random.random() < 0.2
            else {"status": "approved"}
        )
        self.send(
            "POST", "/api/forms/1002/approval", "POST /api/forms/1002/approval", body,
            ok=(200, 404, 409), employee_id=random.choice(ALL_EMPLOYEE_IDS),
        )

    @task(1)
    def submit_hr_review(self):
        if HR_EVALUATION_TEMPLATE_ID not in self.templates:
            return
        # 400 = Self/Manager Review not in yet, 409 = locked: expected states.
        body = {"answers": fill_answers(self.templates[HR_EVALUATION_TEMPLATE_ID])}
        self.send(
            "POST", "/api/forms/1003/submit", "POST /api/forms/1003/submit", body, ok=(200, 400, 409),
            employee_id=random.choice(ALL_EMPLOYEE_IDS),
        )

    @task(1)
    def forms_page(self):
        data = self.get("/api/hr/forms", "GET /api/hr/forms")
        if data and data["forms"]:
            form = random.choice(data["forms"])
            question = random.choice(form["questions"])
            self.get(
                f"/api/hr/forms/{form['template_id']}/questions/{question['question_number']}/has-answers",
                "GET /api/hr/forms/{id}/questions/{n}/has-answers",
                ok=(200, 404),
            )

    @task(1)
    def edit_form_question(self):
        # Add -> update -> delete a throwaway question, so the forms end as they started.
        template_id = random.choice(EDITABLE_FORMS)
        text = f"Load test question {uuid.uuid4().hex[:8]}"
        question = {"question": text, "type": "textarea", "section": "Load test", "required": False}
        status, form = self.send(
            "POST", f"/api/hr/forms/{template_id}/questions", "POST /api/hr/forms/{id}/questions",
            question, ok=(200, 409),
        )
        if status != 200:
            return
        number = next(q["question_number"] for q in form["questions"] if q["question"] == text)
        path = f"/api/hr/forms/{template_id}/questions/{number}"
        self.send("PUT", path, "PUT /api/hr/forms/{id}/questions/{n}", dict(question, question=text + " (edited)"),
                  ok=(200, 409))
        for _ in range(3):  # retry on an edit conflict with the other HR user, so nothing is left behind
            status, _ = self.send("DELETE", path, "DELETE /api/hr/forms/{id}/questions/{n}", None, ok=(200, 409))
            if status == 200:
                break

    @task(1)
    def manage_employee_record(self):
        # Create -> update -> delete a throwaway employee, so the roster ends as it started.
        suffix = uuid.uuid4().hex[:8]
        employee_id = f"LTT{suffix}"
        record = {
            "name": f"LoadTest Temp {suffix}",
            "work_email": f"lt-tmp-{suffix}@loadtest.invalid",
            "employee_id": employee_id,
            "designation": "Software Engineer",
            "department": "Engineering",
            "location": "Load Test",
            "manager_employee_id": random.choice(MANAGER_IDS),
        }
        status, _ = self.send("POST", "/api/hr/employees", "POST /api/hr/employees", record, ok=(200,))
        if status != 200:
            return
        update = {k: v for k, v in record.items() if k != "employee_id"}
        update["designation"] = "Senior Software Engineer"
        self.send("PUT", f"/api/hr/employees/{employee_id}", "PUT /api/hr/employees/{id}", update, ok=(200,))
        self.send("DELETE", f"/api/hr/employees/{employee_id}", "DELETE /api/hr/employees/{id}", None, ok=(200,))


class CDOUser(PMSUser):
    role = "cdo"
    fixed_count = len(BY_ROLE["cdo"])

    def on_start(self):
        super().on_start()
        self.ready_for_approval = []

    @task(3)
    def roster(self):
        data = self.get("/api/hr/employees", "GET /api/hr/employees")
        if data:
            self.ready_for_approval = [
                e["employee_id"] for e in data["employees"]
                if e["hr_evaluation"]["submitted"]
                and not e["overall_review"]["submitted"]
                and e["manager_evaluation"]["approval_status"] != "rejected"
            ]

    @task(2)
    def open_employee_review(self):
        template_id = random.choice([MANAGER_EVALUATION_TEMPLATE_ID, HR_EVALUATION_TEMPLATE_ID])
        self.form(template_id, random.choice(ALL_EMPLOYEE_IDS))

    @task(1)
    def approve_overall_review(self):
        if not self.ready_for_approval:
            return
        employee_id = self.ready_for_approval.pop()
        data = self.form(OVERALL_REVIEW_TEMPLATE_ID, employee_id)
        if not data:
            return
        # 400 = prerequisites changed since the roster loaded, 409 = already approved.
        body = {"answers": fill_answers(data["template"])}
        self.send(
            "POST", "/api/forms/1004/submit", "POST /api/forms/1004/submit", body, ok=(200, 400, 409),
            employee_id=employee_id,
        )
