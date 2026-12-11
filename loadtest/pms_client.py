"""Helpers shared by locustfile.py and api_check.py (no Locust imports here)."""

import random
import time

import jwt

from common import LOGIN_CLIENT, LOGIN_TENANT, id_token_key, read_state

STATE = read_state()
USERS = STATE["users"]
BY_ROLE = {role: [u for u in USERS if u["role"] == role] for role in ("employee", "manager", "hr", "cdo")}
HAS_TEAM = {u["employee_id"]: bool(u["report_ids"]) for u in USERS}


def mint_id_token(email: str, *, key: str = None) -> str:
    """A test stand-in for the Microsoft ID token the frontend posts to /login/microsoft."""
    now = int(time.time())
    return jwt.encode(
        {
            "preferred_username": email,
            "email": email,
            "aud": LOGIN_CLIENT,
            "iss": f"https://login.microsoftonline.com/{LOGIN_TENANT}/v2.0",
            "iat": now,
            "exp": now + 3600,
        },
        key or id_token_key(STATE),
        algorithm="HS256",
    )


def mint_token(u: dict) -> str:
    """An app token with the same claims main.py's _issue_token produces (fallback only)."""
    now = int(time.time())
    return jwt.encode(
        {
            "email": u["email"],
            "name": u["name"],
            "designation": u["designation"],
            "department": u["department"],
            "employee_id": u["employee_id"],
            "has_team": HAS_TEAM[u["employee_id"]],
            "is_hr": u["role"] in ("hr", "cdo"),
            "is_cdo": u["role"] == "cdo",
            "auth_method": "manual",
            "view": True,
            "edit": True,
            "settings": True,
            "iat": now,
            "exp": now + 24 * 3600,
        },
        STATE["jwt_secret"],
        algorithm="HS256",
    )


def fill_answers(template: dict, fraction: float = 1.0) -> dict:
    """Plausible answers for a template's questions (fraction < 1 = partial draft)."""
    questions = template.get("questions", [])
    if fraction < 1.0:
        questions = questions[: max(1, int(len(questions) * fraction))]
    answers = {}
    for q in questions:
        key = str(q["question_number"])
        qtype = q.get("type")
        options = q.get("options") or []
        if q.get("question") == "Review Period":
            answers[key] = template.get("review_period") or (options[0] if options else "")
        elif qtype == "radio" and options:
            answers[key] = "Meets" if "Meets" in options else random.choice(options)
        elif qtype == "slider":
            answers[key] = q.get("max", 10)
        elif qtype == "repeatable_text":
            answers[key] = [{"name": "Load test project"}]
        elif qtype == "date":
            answers[key] = "2026-11-01"
        else:
            answers[key] = "Load test answer. " * random.randint(3, 15)
        if q.get("has_comment"):
            answers[f"{key}_comment"] = "Load test comment."
    return answers
