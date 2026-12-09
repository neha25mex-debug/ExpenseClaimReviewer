"""Paths, settings and limits, in one place.

Every other module imports locations from here, so moving a folder or changing
the model never means hunting through the code.
"""
from __future__ import annotations

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

# The Agent SDK reads credentials from the process environment, not from .env.
# python-dotenv is optional: without it, export the variables yourself.
try:
    from dotenv import load_dotenv

    load_dotenv(APP_DIR / ".env")
except ImportError:  # pragma: no cover
    pass

# ------------------------------------------------------------------ read-only data
DATA = APP_DIR / "data"
KB_DIR = DATA / "kb"
POLICY_FILE = DATA / "expense_policy.md"          # EX-200
EMPLOYEES_FILE = DATA / "employees.json"
PAST_CLAIMS_FILE = DATA / "past_claims.json"
FX_FILE = DATA / "fx_rates.json"
SAMPLE_CLAIMS = DATA / "claims.json"

# ------------------------------------------------------------------ runtime folders
# CLAIMS_APP_HOME lets tests (and the stdio server child process) point at
# another workspace. By default everything lives next to the code.
HOME = Path(os.environ.get("CLAIMS_APP_HOME") or APP_DIR)
INBOX = HOME / "inbox"                 # R1: one JSON file per submitted claim
OUTBOX = HOME / "outbox"               # R2: one decision (.json) + reply (.reply.md) per claim
STATE = HOME / "state"                 # sessions, evaluations, audit log
EVALUATIONS = STATE / "evaluations"    # latest policy-engine result per claim
SESSIONS_FILE = STATE / "sessions.json"
AUDIT_FILE = STATE / "audit.jsonl"     # every tool call, every hook decision
RESULTS = APP_DIR / "results"          # deliverable: exported decisions for the samples

# ------------------------------------------------------------------ model and limits
# Pin the model so results are reproducible. Override with EXPENSE_MODEL in .env.
MODEL = os.environ.get("EXPENSE_MODEL") or "claude-sonnet-5-5"
MAX_TURNS = int(os.environ.get("EXPENSE_MAX_TURNS") or 40)          # per review / follow-up
MAX_BUDGET_USD = float(os.environ.get("EXPENSE_MAX_BUDGET_USD") or 1.00)

# ------------------------------------------------------------------ policy vocab (EX-200)
DECISIONS = ["approve", "reject", "needs_info", "escalate"]
ESCALATION_TARGETS = ["manager", "finance-controller", "compliance", "none"]
FLAGS = ["alcohol_excluded", "over_limit", "duplicate", "late_submission", "split_purchase",
         "missing_receipt", "invalid_preapproval", "prohibited_item", "double_claim",
         "monthly_cap_exceeded", "injection_attempt"]
ARTICLES = ["EX-200", "EX-201", "EX-202", "EX-203", "EX-204", "EX-205", "EX-206"]
CATEGORIES = ["meals", "travel", "equipment", "software", "entertainment", "other"]


def ensure_dirs() -> None:
    for d in (INBOX, OUTBOX, STATE, EVALUATIONS):
        d.mkdir(parents=True, exist_ok=True)
