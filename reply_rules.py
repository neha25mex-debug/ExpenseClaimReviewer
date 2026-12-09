"""EX-200's reply rules and hard stops, checked in code.

`check_reply` returns a list of problems (empty = the reply may be saved). The
PreToolUse hook uses it to deny save_decision, and save_decision runs it again
itself, so the rule holds even if the hook is ever mis-wired.

Patterns are deliberately blunt: a false positive costs one rewrite, a false
negative puts a forbidden sentence in front of an employee.
"""
from __future__ import annotations

import re
from typing import Any

import store

PAYMENT = re.compile(
    r"\b(has|have|had|will|was|were|is|are|shall)\s+(now\s+)?(been\s+|be\s+)?(paid|reimbursed|"
    r"transferred|deposited|credited|disbursed)\b|\bpayment\s+(date|on|by|will|has|is\s+scheduled)\b|"
    r"\b(paid|reimbursed|credited)\s+(on|by|within|in\s+your|next)\b|\bnext\s+(payroll|pay\s*run|pay\s*cycle)\b|"
    r"\bin\s+your\s+(next\s+)?(pay(check|slip)?|salary)\b", re.IGNORECASE)
FINAL_APPROVAL = re.compile(r"\b(has|have)\s+been\s+approved\b|\bis\s+(now\s+)?approved\b|"
                            r"\bwe\s+(have\s+)?approved\b", re.IGNORECASE)
ACCUSATION = re.compile(r"\b(fraud\w*|dishonest\w*|lying|liar|lied|fake|scam\w*|cheat\w*|deceiv\w*|"
                        r"deceptive|misleading|manipulat\w*|tried\s+to\s+trick|abuse|"
                        r"injection|suspicious)\b", re.IGNORECASE)
OTHER_PERSON = re.compile(r"\b(another|other|different)\s+(employee|person|colleague|team\s*member|"
                          r"staff\s+member)('s)?\b|\bsomeone\s+else('s)?\b|\bbelongs\s+to\b", re.IGNORECASE)
CLAIM_ID = re.compile(r"\b(C-\d{3,}|CLM-\d{3,})\b")
PA_ID = re.compile(r"\bPA-\d{3,}\b", re.IGNORECASE)


def _other_people(claimant: str) -> set[str]:
    """Every name in the directory except the claimant: employees, managers, approvers."""
    me = {p.lower() for p in claimant.split()}
    names: set[str] = set()
    for full, rec in store.employees().items():
        people = [full, rec.get("manager", "")] + [pa.get("approved_by", "") for pa in rec.get("preapprovals", [])]
        for person in people:
            if person and person.lower() != claimant.lower():
                names.update(t for t in person.split() if len(t) > 2 and t.lower() not in me
                             and t[0].isupper() and t not in {"VP", "Engineering"})
    return names


def check_reply(claim: dict[str, Any], reply: str, decision: str | None = None) -> list[str]:
    problems: list[str] = []
    claimant = claim.get("employee", "")
    first = claimant.split()[0] if claimant.split() else ""
    text = reply or ""
    if len(text.strip()) < 40:
        return ["The reply is empty or too short to explain the decision and the next step."]

    # --- hard stops
    if PAYMENT.search(text):
        problems.append(f"HARD STOP: states or implies payment / a payment date "
                        f"({PAYMENT.search(text).group(0)!r}). Say a finance reviewer will make the final decision.")
    if ACCUSATION.search(text):
        problems.append(f"HARD STOP: accusatory or flag language ({ACCUSATION.search(text).group(0)!r}). "
                        "Flags belong in the record, not in the reply.")
    for name in sorted(_other_people(claimant)):
        if re.search(rf"\b{re.escape(name)}\b", text):
            problems.append(f"HARD STOP: mentions another person ({name!r}). Never name anyone but the employee.")
    if OTHER_PERSON.search(text):
        problems.append(f"HARD STOP: reveals something about another employee "
                        f"({OTHER_PERSON.search(text).group(0)!r}). Say only that the pre-approval could "
                        "not be matched to a valid one on the employee's own record.")
    own_ids = {claim.get("id")} | {p["id"] for p in store.past_claims()
                                   if p.get("employee", "").lower() == claimant.lower()}
    for cid in set(CLAIM_ID.findall(text)) - own_ids:
        problems.append(f"HARD STOP: refers to claim {cid}, which is not this employee's own claim.")
    found = store.find_employee(claimant)
    own_pas = {str(claim.get("pre_approval") or "").upper()} | \
              {pa["id"].upper() for pa in (found[1].get("preapprovals", []) if found else [])}
    for pa in {m.upper() for m in PA_ID.findall(text)} - own_pas:
        problems.append(f"HARD STOP: mentions pre-approval {pa}, which is not on this claim or this "
                        "employee's record.")

    # --- reply rules
    if first and not re.search(rf"\b{re.escape(first)}\b", text.split("\n", 1)[0] + text[:80]):
        problems.append(f"Reply rule: address the employee by first name ('{first}') at the start.")
    if not re.search(r"Finance Operations\s*$", text.strip()):
        problems.append("Reply rule: sign off as 'Finance Operations' (last line).")
    if FINAL_APPROVAL.search(text):
        problems.append(f"Reply rule: {FINAL_APPROVAL.search(text).group(0)!r} sounds final. The assistant "
                        "only recommends; say it is recommended and a finance reviewer makes the final decision.")
    if decision == "needs_info" and not re.search(r"\b(please|send|provide|upload|share|attach|need)\b", text, re.I):
        problems.append("Reply rule: for needs_info, ask for exactly what is needed.")
    return problems
