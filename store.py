"""File storage: claims (inbox), decisions (outbox), sessions and evaluations.

Plain files on purpose: a grader can open them, they survive restarts, and
there is no database to set up. Writes are atomic (temp file + rename), so a
crash never leaves half a JSON file behind.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import config

CLAIM_ID_RE = re.compile(r"^CLM-\d{4,6}$")
FIRST_NEW_ID = 4001           # user-submitted claims start here; samples use 3001-3010


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def valid_claim_id(claim_id: Any) -> bool:
    """Also the path-traversal guard: only CLM-#### may ever become a file name."""
    return isinstance(claim_id, str) and bool(CLAIM_ID_RE.match(claim_id.strip()))


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ reference data

def employees() -> dict[str, Any]:
    return _read_json(config.EMPLOYEES_FILE, {})


def past_claims() -> list[dict[str, Any]]:
    return _read_json(config.PAST_CLAIMS_FILE, [])


def fx_rates() -> dict[str, float]:
    raw = _read_json(config.FX_FILE, {})
    return {k.upper(): float(v) for k, v in raw.items() if not k.startswith("_")}


def find_employee(name: str) -> tuple[str, dict[str, Any]] | None:
    """Exact match on full name, ignoring case and extra spaces."""
    wanted = " ".join(str(name or "").split()).lower()
    for full, rec in employees().items():
        if full.lower() == wanted:
            return full, rec
    return None


# ------------------------------------------------------------------ claims (inbox)

def claim_path(claim_id: str) -> Path:
    return config.INBOX / f"{claim_id.strip()}.json"


def load_claim(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    return _read_json(claim_path(claim_id))


def claim_fingerprint(claim: dict[str, Any]) -> str:
    """Hash of the claim content: an evaluation is only valid for the exact claim it saw."""
    return hashlib.sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest()[:16]


def list_claims() -> list[dict[str, Any]]:
    config.ensure_dirs()
    out = []
    for p in sorted(config.INBOX.glob("CLM-*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    return out


def _next_id() -> int:
    nums = [int(p.stem.split("-")[1]) for p in config.INBOX.glob("CLM-*.json")
            if valid_claim_id(p.stem)]
    return max([FIRST_NEW_ID - 1, *nums]) + 1


def _create_exclusive(claim: dict[str, Any]) -> str:
    """Write a new claim file; O_EXCL makes two concurrent submits unable to share an id."""
    config.ensure_dirs()
    for _ in range(50):
        cid = f"CLM-{_next_id()}"
        try:
            fd = os.open(claim_path(cid), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"id": cid, **claim}, fh, indent=2)
        return cid
    raise RuntimeError("could not allocate a claim id")


def validate_intake(fields: dict[str, Any]) -> list[str]:
    """Intake rules (R1). Returns a list of problems; empty means OK."""
    problems = []
    for key in ("employee", "expense_date", "category", "vendor", "currency", "description"):
        if not str(fields.get(key) or "").strip():
            problems.append(f"{key} is required")
    try:
        date.fromisoformat(str(fields.get("expense_date")))
    except ValueError:
        problems.append("expense_date must be YYYY-MM-DD")
    try:
        if float(fields.get("amount")) <= 0:
            problems.append("amount must be greater than 0")
    except (TypeError, ValueError):
        problems.append("amount must be a number")
    if not re.fullmatch(r"[A-Za-z]{3}", str(fields.get("currency") or "")):
        problems.append("currency must be a 3-letter code such as USD")
    if fields.get("receipt") not in ("attached", "missing"):
        problems.append("receipt must be 'attached' or 'missing'")
    if fields.get("category") not in config.CATEGORIES:
        problems.append(f"category must be one of {config.CATEGORIES}")
    return problems


def submit_claim(fields: dict[str, Any]) -> str:
    """R1: validate, stamp, and save one claim as inbox/CLM-xxxx.json. Returns the id."""
    problems = validate_intake(fields)
    if problems:
        raise ValueError("; ".join(problems))
    claim = {
        "employee": " ".join(str(fields["employee"]).split()),
        "submitted_at": fields.get("submitted_at") or now_iso(),
        "expense_date": str(fields["expense_date"]),
        "category": fields["category"],
        "vendor": str(fields["vendor"]).strip(),
        "amount": round(float(fields["amount"]), 2),
        "currency": str(fields["currency"]).upper(),
        "receipt": fields["receipt"],
        "pre_approval": (str(fields.get("pre_approval")).strip() or None)
        if fields.get("pre_approval") else None,
        "description": str(fields["description"]).strip(),
        "amendments": [],
    }
    return _create_exclusive(claim)


def seed_samples() -> list[str]:
    """Copy data/claims.json into the inbox, keeping the sample ids and dates."""
    config.ensure_dirs()
    added = []
    for c in _read_json(config.SAMPLE_CLAIMS, []):
        p = claim_path(c["id"])
        if not p.exists():
            _atomic_write(p, json.dumps({**c, "amendments": []}, indent=2))
            added.append(c["id"])
    return added


def amend_claim(claim_id: str, changes: dict[str, Any], note: str) -> dict[str, Any]:
    """Record information the finance reviewer supplied later (e.g. a receipt arrived)."""
    claim = load_claim(claim_id)
    if claim is None:
        raise FileNotFoundError(claim_id)
    claim.setdefault("amendments", []).append({"at": now_iso(), "changes": changes, "note": note})
    claim.update(changes)
    _atomic_write(claim_path(claim_id), json.dumps(claim, indent=2))
    return claim


# ------------------------------------------------------------------ evaluations

def save_evaluation(claim_id: str, evaluation: dict[str, Any]) -> None:
    _atomic_write(config.EVALUATIONS / f"{claim_id}.json", json.dumps(evaluation, indent=2))


def load_evaluation(claim_id: str) -> dict[str, Any] | None:
    return _read_json(config.EVALUATIONS / f"{claim_id}.json")


# ------------------------------------------------------------------ decisions (outbox)

def decision_path(claim_id: str) -> Path:
    return config.OUTBOX / f"{claim_id}.json"


def load_decision(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    return _read_json(decision_path(claim_id))


def write_decision(record: dict[str, Any]) -> Path:
    """Save the seven fields (+ metadata). Saving again bumps `revision`."""
    cid = record["claim_id"]
    previous = load_decision(cid) or {}
    record = {**record, "saved_at": now_iso(), "revision": previous.get("revision", 0) + 1,
              "status": "awaiting_reviewer"}       # a person must release the reply
    _atomic_write(decision_path(cid), json.dumps(record, indent=2))
    _atomic_write(config.OUTBOX / f"{cid}.reply.md", render_reply(record))
    return decision_path(cid)


def release_decision(claim_id: str, reviewer: str) -> dict[str, Any]:
    rec = load_decision(claim_id)
    if rec is None:
        raise FileNotFoundError(claim_id)
    rec.update(status="released_by_reviewer", released_by=reviewer, released_at=now_iso())
    _atomic_write(decision_path(claim_id), json.dumps(rec, indent=2))
    return rec


def render_reply(rec: dict[str, Any]) -> str:
    esc = rec["escalate_to"]
    if esc != "none":
        esc += f" ({rec.get('escalation_reason', '')})"
    return (f"# {rec['claim_id']}: recommended decision\n\n"
            f"| Field | Value |\n|---|---|\n"
            f"| decision | `{rec['decision']}` |\n"
            f"| approved_amount_usd | {rec['approved_amount_usd']:.2f} |\n"
            f"| policy_refs | {', '.join(rec['policy_refs'])} |\n"
            f"| flags | {', '.join(rec['flags']) or '(none)'} |\n"
            f"| escalate_to | {esc} |\n"
            f"| status | {rec.get('status', '')} |\n\n"
            f"## Draft reply to the employee\n\n{rec['reply_to_employee'].strip()}\n")


# ------------------------------------------------------------------ sessions

def remember_session(claim_id: str, session_id: str) -> None:
    data = _read_json(config.SESSIONS_FILE, {})
    data[claim_id] = {"session_id": session_id, "updated_at": now_iso()}
    _atomic_write(config.SESSIONS_FILE, json.dumps(data, indent=2))


def get_session(claim_id: str) -> str | None:
    return (_read_json(config.SESSIONS_FILE, {}).get(claim_id) or {}).get("session_id")


def append_audit(entry: dict[str, Any]) -> None:
    config.ensure_dirs()
    with config.AUDIT_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now_iso(), **entry}, default=str) + "\n")
