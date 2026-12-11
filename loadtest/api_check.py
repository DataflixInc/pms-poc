"""Functional check of all 17 PMS APIs against the load-test backend.

Walks one employee through the full review cycle (Self Review -> Manager
Review -> HR rejection -> resubmission -> approval -> HR Review -> CDO
Overall Review -> period locked), and exercises login, the HR roster, form
editing and employee records, plus the permission and business-rule checks
around each step. Prints PASS/FAIL per check and the time per call.

Run against a FRESH load-test database (python setup_db.py --reset) and a
running run_backend.py:
  python api_check.py [--host http://127.0.0.1:8100]
"""

import argparse
import statistics
import sys
import time
import uuid
from collections import defaultdict

import jwt
import requests

from pms_client import BY_ROLE, USERS, fill_answers, mint_id_token

results = []  # (area, check, ok, detail)
timings = defaultdict(list)


class Client:
    def __init__(self, host, token=None):
        self.host = host
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    def call(self, method, path, label, body=None, **params):
        start = time.perf_counter()
        r = requests.request(method, self.host + path, json=body, params=params or None, headers=self.headers)
        timings[label].append(time.perf_counter() - start)
        try:
            data = r.json()
        except ValueError:
            data = None
        return r.status_code, data


def check(area, name, condition, detail=""):
    results.append((area, name, bool(condition), detail))
    print(f"  [{'PASS' if condition else 'FAIL'}] {area}: {name}" + (f"  ({detail})" if detail and not condition else ""))


def expect(area, name, got, want, data=None):
    check(area, name, got == want, f"expected {want}, got {got}: {str(data)[:160]}")


def login(host, user):
    status, data = Client(host).call("POST", "/login/microsoft", "POST /login/microsoft",
                                     {"id_token": mint_id_token(user["email"])})
    return status, data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:8100")
    host = parser.parse_args().host

    manager = BY_ROLE["manager"][0]
    other_manager = BY_ROLE["manager"][1]
    employee = next(u for u in USERS if u["employee_id"] in manager["report_ids"] and u["role"] == "employee")
    outsider = next(u for u in USERS if u["employee_id"] in other_manager["report_ids"])
    hr, cdo = BY_ROLE["hr"][0], BY_ROLE["cdo"][0]
    E = employee["employee_id"]

    # ------------------------------------------------------------------ login
    print("\nLogin")
    sessions = {}
    for label, user in (("employee", employee), ("manager", manager), ("hr", hr), ("cdo", cdo), ("outsider", outsider)):
        status, data = login(host, user)
        ok = status == 200 and data.get("success")
        check("login", f"{label} signs in", ok, str(data)[:160])
        sessions[label] = Client(host, data["token"] if ok else None)
        if ok:
            claims = jwt.decode(data["token"], options={"verify_signature": False})
            want = {"employee": (False, False, False), "manager": (False, False, True),
                    # Nobody reports to the seeded HR users; HR and managers report to the CDO.
                    "hr": (True, False, False), "cdo": (True, True, True), "outsider": (False, False, False)}[label]
            got = (claims["is_hr"], claims["is_cdo"], claims["has_team"])
            check("login", f"{label} token has correct roles (is_hr, is_cdo, has_team)", got == want, f"{got} != {want}")
    status, data = Client(host).call("POST", "/login/microsoft", "POST /login/microsoft",
                                     {"id_token": mint_id_token("nobody@loadtest.invalid")})
    check("login", "unknown account is refused", status == 200 and data.get("success") is False, str(data))
    status, data = Client(host).call("POST", "/login/microsoft", "POST /login/microsoft",
                                     {"id_token": mint_id_token(employee["email"], key="forged-key")})
    check("login", "forged sign-in token is refused", status == 200 and data.get("success") is False, str(data))
    emp, mgr, hrc, cdoc, out = (sessions[k] for k in ("employee", "manager", "hr", "cdo", "outsider"))

    # ------------------------------------------------------------------ auth
    print("\nAuthentication and permissions")
    expect("auth", "no token -> 401", Client(host).call("GET", "/api/employees/results", "GET /api/employees/results")[0], 401)
    expect("auth", "invalid token -> 401",
           Client(host, "not-a-token").call("GET", "/api/employees/results", "GET /api/employees/results")[0], 401)
    expect("auth", "employee -> HR roster 403", emp.call("GET", "/api/hr/employees", "GET /api/hr/employees")[0], 403)
    expect("auth", "employee -> HR forms 403", emp.call("GET", "/api/hr/forms", "GET /api/hr/forms")[0], 403)
    expect("auth", "employee -> approval 403", emp.call("POST", "/api/forms/1002/approval",
           "POST /api/forms/1002/approval", {"status": "approved"}, employee_id=E)[0], 403)
    expect("auth", "employee -> create employee 403", emp.call("POST", "/api/hr/employees", "POST /api/hr/employees",
           {"name": "x", "work_email": "x@loadtest.invalid", "employee_id": "X1", "manager_employee_id": manager["employee_id"]})[0], 403)
    expect("auth", "unknown form -> 404", emp.call("GET", "/api/forms/9999/full", "GET /api/forms/{id}/full")[0], 404)

    # ------------------------------------------------------------------ self review
    print("\nSelf Review (employee)")
    status, data = emp.call("GET", "/api/employees/results", "GET /api/employees/results")
    expect("self", "dashboard loads", status, 200, data)
    check("self", "dashboard shows manager name", data and data.get("manager_name") == manager["name"], str(data and data.get("manager_name")))
    check("self", "dashboard shows not submitted", data and data["self_assessment"]["submitted"] is False)
    status, full = emp.call("GET", "/api/forms/1001/full", "GET /api/forms/{id}/full")
    expect("self", "form loads", status, 200, full)
    self_template = full["template"]
    check("self", "form has questions", len(self_template["questions"]) > 0)
    expect("self", "autosave draft", emp.call("PUT", "/api/forms/1001/draft", "PUT /api/forms/{id}/draft",
           {"answers": fill_answers(self_template, 0.5)})[0], 200)
    status, full = emp.call("GET", "/api/forms/1001/full", "GET /api/forms/{id}/full")
    check("self", "draft is returned on reload", full["submission"].get("draft_answers"))
    status, data = emp.call("GET", "/api/employees/results", "GET /api/employees/results")
    check("self", "dashboard shows draft in progress", data["self_assessment"]["has_draft"] is True)
    expect("self", "cannot draft someone else's Self Review", emp.call("PUT", "/api/forms/1001/draft",
           "PUT /api/forms/{id}/draft", {"answers": {}}, employee_id=outsider["employee_id"])[0], 403)
    expect("self", "cannot submit someone else's Self Review", emp.call("POST", "/api/forms/1001/submit",
           "POST /api/forms/{id}/submit", {"answers": {}}, employee_id=outsider["employee_id"])[0], 403)
    answers = fill_answers(self_template)
    text_q = next((q for q in self_template["questions"] if q.get("type") in ("text", "textarea")
                   and q.get("required", True) and q["question"] not in ("Employee Name", "Designation", "Department", "Date")), None)
    if text_q:
        blank = dict(answers, **{str(text_q["question_number"]): "   "})
        expect("self", "blank required answer rejected", emp.call("POST", "/api/forms/1001/submit",
               "POST /api/forms/{id}/submit", {"answers": blank})[0], 400)
    expect("self", "submit Self Review", emp.call("POST", "/api/forms/1001/submit", "POST /api/forms/{id}/submit",
           {"answers": answers})[0], 200)
    expect("self", "second submit refused", emp.call("POST", "/api/forms/1001/submit", "POST /api/forms/{id}/submit",
           {"answers": answers})[0], 409)
    status, sub = emp.call("GET", "/api/forms/1001/submission", "GET /api/forms/{id}/submission")
    check("self", "submission endpoint shows submitted", status == 200 and sub["submitted"] is True, str(sub)[:160])
    status, full = emp.call("GET", "/api/forms/1001/full", "GET /api/forms/{id}/full")
    check("self", "draft cleared after submit", full["submission"]["submitted"] is True and "draft_answers" not in full["submission"])
    status, team = emp.call("GET", "/api/manager/team", "GET /api/manager/team")
    check("self", "employee with no reports gets an empty team", status == 200 and team["manager_team"]["team"] == [])

    # ------------------------------------------------------------------ manager review
    print("\nManager Review (manager, HR)")
    expect("manager", "HR Review blocked before Manager Review", hrc.call("POST", "/api/forms/1003/submit",
           "POST /api/forms/{id}/submit", {"answers": {}}, employee_id=E)[0], 400)
    status, team = mgr.call("GET", "/api/manager/team", "GET /api/manager/team")
    entry = next((e for e in team["self_team"]["team"] if e["employee_id"] == E), None) if status == 200 else None
    check("manager", "team lists the report with Self Review submitted", entry and entry["submitted"] is True)
    check("manager", "team lists every report", status == 200 and len(team["manager_team"]["team"]) == len(manager["report_ids"]))
    status, full = mgr.call("GET", "/api/forms/1002/full", "GET /api/forms/{id}/full", employee_id=E)
    expect("manager", "open report's Manager Review", status, 200, full)
    mgr_template = full["template"]
    expect("manager", "cannot open a non-report's review", mgr.call("GET", "/api/forms/1002/full",
           "GET /api/forms/{id}/full", employee_id=outsider["employee_id"])[0], 403)
    expect("manager", "Manager Review needs an employee", mgr.call("POST", "/api/forms/1002/submit",
           "POST /api/forms/{id}/submit", {"answers": {}})[0], 403)
    expect("manager", "cannot review a non-report", mgr.call("POST", "/api/forms/1002/submit",
           "POST /api/forms/{id}/submit", {"answers": fill_answers(mgr_template)}, employee_id=outsider["employee_id"])[0], 403)
    expect("manager", "autosave Manager Review draft", mgr.call("PUT", "/api/forms/1002/draft",
           "PUT /api/forms/{id}/draft", {"answers": fill_answers(mgr_template, 0.5)}, employee_id=E)[0], 200)
    status, team = mgr.call("GET", "/api/manager/team", "GET /api/manager/team")
    entry = next(e for e in team["manager_team"]["team"] if e["employee_id"] == E)
    check("manager", "team shows draft in progress", entry.get("has_draft") is True)
    expect("manager", "submit Manager Review", mgr.call("POST", "/api/forms/1002/submit",
           "POST /api/forms/{id}/submit", {"answers": fill_answers(mgr_template)}, employee_id=E)[0], 200)
    status, sub = mgr.call("GET", "/api/forms/1002/submission", "GET /api/forms/{id}/submission", employee_id=E)
    check("manager", "submission shows pending approval", status == 200 and sub["submitted"] and sub["approval_status"] is None)

    print("\nApproval workflow (HR, manager)")
    expect("approval", "reject without reason refused", hrc.call("POST", "/api/forms/1002/approval",
           "POST /api/forms/1002/approval", {"status": "rejected"}, employee_id=E)[0], 400)
    expect("approval", "HR rejects Manager Review", hrc.call("POST", "/api/forms/1002/approval",
           "POST /api/forms/1002/approval", {"status": "rejected", "reason": "Please add examples."}, employee_id=E)[0], 200)
    status, team = mgr.call("GET", "/api/manager/team", "GET /api/manager/team")
    entry = next(e for e in team["manager_team"]["team"] if e["employee_id"] == E)
    check("approval", "manager sees Rejected", entry.get("approval_status") == "rejected")
    expect("approval", "cannot decide again until resubmitted", hrc.call("POST", "/api/forms/1002/approval",
           "POST /api/forms/1002/approval", {"status": "approved"}, employee_id=E)[0], 409)
    expect("approval", "manager resubmits", mgr.call("POST", "/api/forms/1002/submit",
           "POST /api/forms/{id}/submit", {"answers": fill_answers(mgr_template)}, employee_id=E)[0], 200)
    expect("approval", "HR approves", hrc.call("POST", "/api/forms/1002/approval",
           "POST /api/forms/1002/approval", {"status": "approved"}, employee_id=E)[0], 200)
    status, sub = hrc.call("GET", "/api/forms/1002/submission", "GET /api/forms/{id}/submission", employee_id=E)
    check("approval", "history records submit, reject, resubmit, approve",
          status == 200 and [h["event"] for h in sub["history"]][:1] == ["submitted"] and len(sub["history"]) >= 4,
          str([h.get("event") for h in (sub or {}).get("history", [])]))

    # ------------------------------------------------------------------ HR review + overall
    print("\nHR Review and Overall Review (HR, CDO)")
    expect("overall", "Overall Review blocked before HR Review", cdoc.call("POST", "/api/forms/1004/submit",
           "POST /api/forms/{id}/submit", {"answers": {}}, employee_id=E)[0], 400)
    expect("hr-review", "CDO cannot submit HR Review", cdoc.call("POST", "/api/forms/1003/submit",
           "POST /api/forms/{id}/submit", {"answers": {}}, employee_id=E)[0], 403)
    expect("overall", "HR cannot approve Overall Review", hrc.call("POST", "/api/forms/1004/submit",
           "POST /api/forms/{id}/submit", {"answers": {}}, employee_id=E)[0], 403)
    status, full = hrc.call("GET", "/api/forms/1003/full", "GET /api/forms/{id}/full", employee_id=E)
    hr_template = full["template"]
    expect("hr-review", "submit HR Review", hrc.call("POST", "/api/forms/1003/submit",
           "POST /api/forms/{id}/submit", {"answers": fill_answers(hr_template)}, employee_id=E)[0], 200)
    status, data = hrc.call("POST", "/api/forms/1003/submit", "POST /api/forms/{id}/submit",
                            {"answers": fill_answers(hr_template)}, employee_id=E)
    check("hr-review", "HR can edit its own HR Review", status == 200 and "updated" in data.get("message", ""), str(data))

    print("\nHR roster")
    status, roster = hrc.call("GET", "/api/hr/employees", "GET /api/hr/employees")
    expect("roster", "HR roster loads", status, 200, roster)
    row = next((e for e in roster["employees"] if e["employee_id"] == E), None)
    check("roster", "roster shows the full cycle for the employee",
          row and row["self_assessment"]["submitted"] and row["manager_evaluation"]["approval_status"] == "approved"
          and row["hr_evaluation"]["submitted"] and not row["overall_review"]["submitted"], str(row)[:200])
    check("roster", "roster excludes the HR caller", all(e["email"] != hr["email"] for e in roster["employees"]))
    check("roster", "roster lists everyone else", len(roster["employees"]) == len(USERS) - 1, len(roster["employees"]))
    status, roster2 = hrc.call("GET", "/api/hr/employees", "GET /api/hr/employees", include_self="true")
    check("roster", "include_self adds the HR caller", status == 200 and any(e["email"] == hr["email"] for e in roster2["employees"]))
    expect("roster", "HR can view a past period", hrc.call("GET", "/api/hr/employees", "GET /api/hr/employees",
           review_period_id="Jan 2026 - Jun 2026")[0], 200)
    expect("roster", "invalid period refused", hrc.call("GET", "/api/hr/employees", "GET /api/hr/employees",
           review_period_id="not-a-period")[0], 400)
    expect("roster", "CDO cannot view a past period", cdoc.call("GET", "/api/hr/employees", "GET /api/hr/employees",
           review_period_id="Jan 2026 - Jun 2026")[0], 403)
    expect("roster", "CDO can view the current roster", cdoc.call("GET", "/api/hr/employees", "GET /api/hr/employees")[0], 200)

    print("\nOverall Review and period lock (CDO)")
    status, full = cdoc.call("GET", "/api/forms/1004/full", "GET /api/forms/{id}/full", employee_id=E)
    expect("overall", "CDO approves Overall Review", cdoc.call("POST", "/api/forms/1004/submit",
           "POST /api/forms/{id}/submit", {"answers": fill_answers(full["template"])}, employee_id=E)[0], 200)
    status, data = emp.call("GET", "/api/employees/results", "GET /api/employees/results")
    check("overall", "employee sees review complete", data["overall_review"]["submitted"] is True)
    status, full = emp.call("GET", "/api/forms/1001/full", "GET /api/forms/{id}/full")
    check("overall", "forms report the period as locked", full["submission"]["locked"] is True)
    expect("overall", "locked: HR Review edit refused", hrc.call("POST", "/api/forms/1003/submit",
           "POST /api/forms/{id}/submit", {"answers": fill_answers(hr_template)}, employee_id=E)[0], 409)
    expect("overall", "locked: approval refused", hrc.call("POST", "/api/forms/1002/approval",
           "POST /api/forms/1002/approval", {"status": "approved"}, employee_id=E)[0], 409)
    expect("overall", "locked: draft refused", mgr.call("PUT", "/api/forms/1002/draft", "PUT /api/forms/{id}/draft",
           {"answers": {}}, employee_id=E)[0], 409)

    # ------------------------------------------------------------------ form editing
    print("\nForm editing (HR)")
    status, forms = hrc.call("GET", "/api/hr/forms", "GET /api/hr/forms")
    check("forms", "list forms", status == 200 and len(forms["forms"]) == 4, str(forms)[:120])
    expect("forms", "CDO can list forms", cdoc.call("GET", "/api/hr/forms", "GET /api/hr/forms")[0], 200)
    text = f"API check question {uuid.uuid4().hex[:6]}"
    status, form = hrc.call("POST", "/api/hr/forms/1003/questions", "POST /api/hr/forms/{id}/questions",
                            {"question": text, "type": "textarea", "section": "Check", "required": False})
    expect("forms", "add question", status, 200, form)
    qn = next(q["question_number"] for q in form["questions"] if q["question"] == text)
    status, data = hrc.call("GET", f"/api/hr/forms/1003/questions/{qn}/has-answers",
                            "GET /api/hr/forms/{id}/questions/{n}/has-answers")
    check("forms", "new question has no answers", status == 200 and data["has_answers"] is False, str(data))
    status, data = hrc.call("GET", "/api/hr/forms/1001/questions/1/has-answers",
                            "GET /api/hr/forms/{id}/questions/{n}/has-answers")
    check("forms", "answered question reports answers", status == 200 and data["has_answers"] is True, str(data))
    status, form = hrc.call("PUT", f"/api/hr/forms/1003/questions/{qn}", "PUT /api/hr/forms/{id}/questions/{n}",
                            {"question": text + " v2", "type": "radio", "options": ["Yes", "No"], "required": False})
    check("forms", "update question (text and type)", status == 200 and any(q["question"] == text + " v2" for q in form["questions"]))
    expect("forms", "radio with one option refused", hrc.call("POST", "/api/hr/forms/1003/questions",
           "POST /api/hr/forms/{id}/questions", {"question": "Bad", "type": "radio", "options": ["Only"]})[0], 400)
    expect("forms", "reserved question name refused", hrc.call("POST", "/api/hr/forms/1003/questions",
           "POST /api/hr/forms/{id}/questions", {"question": "Review Period", "type": "textarea"})[0], 400)
    system_q = next(q for q in forms["forms"][0]["questions"] if q.get("is_system"))
    expect("forms", "system question cannot be deleted", hrc.call("DELETE",
           f"/api/hr/forms/{forms['forms'][0]['template_id']}/questions/{system_q['question_number']}",
           "DELETE /api/hr/forms/{id}/questions/{n}")[0], 400)
    expect("forms", "delete question", hrc.call("DELETE", f"/api/hr/forms/1003/questions/{qn}",
           "DELETE /api/hr/forms/{id}/questions/{n}")[0], 200)
    expect("forms", "deleting again -> 404", hrc.call("DELETE", f"/api/hr/forms/1003/questions/{qn}",
           "DELETE /api/hr/forms/{id}/questions/{n}")[0], 404)
    expect("forms", "employee cannot add questions", emp.call("POST", "/api/hr/forms/1003/questions",
           "POST /api/hr/forms/{id}/questions", {"question": "x", "type": "textarea"})[0], 403)

    # ------------------------------------------------------------------ employee records
    print("\nEmployee records (HR)")
    suffix = uuid.uuid4().hex[:6]
    boss = {"name": f"Check Manager {suffix}", "work_email": f"chk-m-{suffix}@loadtest.invalid",
            "employee_id": f"CHKM{suffix}", "designation": "Engineering Manager", "department": "QA",
            "location": "Test", "manager_employee_id": cdo["employee_id"]}
    report = {"name": f"Check Report {suffix}", "work_email": f"chk-r-{suffix}@loadtest.invalid",
              "employee_id": f"CHKR{suffix}", "designation": "Software Engineer", "department": "QA",
              "location": "Test", "manager_employee_id": boss["employee_id"]}
    expect("employees", "create manager", hrc.call("POST", "/api/hr/employees", "POST /api/hr/employees", boss)[0], 200)
    expect("employees", "create report", hrc.call("POST", "/api/hr/employees", "POST /api/hr/employees", report)[0], 200)
    expect("employees", "duplicate email refused", hrc.call("POST", "/api/hr/employees", "POST /api/hr/employees",
           dict(report, employee_id=f"CHKX{suffix}"))[0], 409)
    expect("employees", "duplicate employee ID refused", hrc.call("POST", "/api/hr/employees", "POST /api/hr/employees",
           dict(report, work_email=f"chk-x-{suffix}@loadtest.invalid"))[0], 409)
    expect("employees", "missing manager refused", hrc.call("POST", "/api/hr/employees", "POST /api/hr/employees",
           dict(report, employee_id=f"CHKY{suffix}", work_email=f"chk-y-{suffix}@loadtest.invalid", manager_employee_id=None))[0], 400)
    expect("employees", "unknown manager refused", hrc.call("POST", "/api/hr/employees", "POST /api/hr/employees",
           dict(report, employee_id=f"CHKZ{suffix}", work_email=f"chk-z-{suffix}@loadtest.invalid", manager_employee_id="NOPE"))[0], 400)
    expect("employees", "CDO cannot create employees", cdoc.call("POST", "/api/hr/employees", "POST /api/hr/employees",
           dict(report, employee_id=f"CHKW{suffix}", work_email=f"chk-w-{suffix}@loadtest.invalid"))[0], 403)
    status, data = login(host, {"email": report["work_email"]})
    check("employees", "new employee can sign in", status == 200 and data.get("success"), str(data)[:120])
    update = {k: v for k, v in report.items() if k != "employee_id"}
    update["designation"] = "Senior Software Engineer"
    expect("employees", "update employee", hrc.call("PUT", f"/api/hr/employees/{report['employee_id']}",
           "PUT /api/hr/employees/{id}", update)[0], 200)
    expect("employees", "self as manager refused", hrc.call("PUT", f"/api/hr/employees/{report['employee_id']}",
           "PUT /api/hr/employees/{id}", dict(update, manager_employee_id=report["employee_id"]))[0], 400)
    expect("employees", "update unknown -> 404", hrc.call("PUT", "/api/hr/employees/NOPE", "PUT /api/hr/employees/{id}", update)[0], 404)
    expect("employees", "delete manager", hrc.call("DELETE", f"/api/hr/employees/{boss['employee_id']}",
           "DELETE /api/hr/employees/{id}")[0], 200)
    status, roster = hrc.call("GET", "/api/hr/employees", "GET /api/hr/employees")
    row = next((e for e in roster["employees"] if e["employee_id"] == report["employee_id"]), None)
    check("employees", "deleted manager is removed from their reports", row and row["manager_ids"] == [], str(row and row["manager_ids"]))
    check("employees", "update was saved", row and row["designation"] == "Senior Software Engineer")
    expect("employees", "delete report", hrc.call("DELETE", f"/api/hr/employees/{report['employee_id']}",
           "DELETE /api/hr/employees/{id}")[0], 200)
    expect("employees", "delete again -> 404", hrc.call("DELETE", f"/api/hr/employees/{report['employee_id']}",
           "DELETE /api/hr/employees/{id}")[0], 404)
    expect("employees", "HR cannot delete itself", hrc.call("DELETE", f"/api/hr/employees/{hr['employee_id']}",
           "DELETE /api/hr/employees/{id}")[0], 400)

    # ------------------------------------------------------------------ summary
    passed = sum(ok for *_, ok, _ in results)
    print(f"\n{passed}/{len(results)} checks passed")
    print(f"\n{'API':<52}{'calls':>6}{'median ms':>11}{'max ms':>9}")
    for label in sorted(timings):
        t = timings[label]
        print(f"{label:<52}{len(t):>6}{statistics.median(t) * 1000:>11.0f}{max(t) * 1000:>9.0f}")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
