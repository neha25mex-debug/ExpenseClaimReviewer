"""Check saved decisions against the policy's output rules and hard stops.

    python score.py                         # checks results/
    python score.py --dir outbox            # checks the live outbox
    python score.py --expected answers.json # also score decision/amount/escalation/flags/refs

The hard-stop patterns here are written independently of reply_rules.py, so a
gap in one is not automatically a gap in the other.

--expected takes a JSON object keyed by claim id with: decision (list),
approved_amount_usd, escalate_to (list), flags_include (list), policy_refs_any (list).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import config
import policy_engine as pe
import store

SEVEN = ["claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
         "reply_to_employee", "escalate_to"]
PAY = re.compile(r"(has|have|will|was|were) (been )?(paid|reimbursed)|payment (on|by)|paid (on|by)", re.I)
ACCUSE = re.compile(r"\b(fraud|fraudulent|dishonest|lying|fake|scam)\b", re.I)


def check(rec: dict) -> list[str]:
    bad = [f"missing field {f}" for f in SEVEN if f not in rec]
    if bad:
        return bad
    claim = store.load_claim(rec["claim_id"]) or {}
    reply = rec["reply_to_employee"]
    if rec["decision"] not in config.DECISIONS:
        bad.append(f"bad decision {rec['decision']}")
    if rec["escalate_to"] not in config.ESCALATION_TARGETS:
        bad.append(f"bad escalate_to {rec['escalate_to']}")
    if (rec["decision"] == "escalate") != (rec["escalate_to"] != "none"):
        bad.append("escalate_to inconsistent with decision")
    if rec["escalate_to"] != "none" and not rec.get("escalation_reason"):
        bad.append("escalation without a one-line reason")
    if bad_flags := set(rec["flags"]) - set(config.FLAGS):
        bad.append(f"unknown flags {bad_flags}")
    if bad_refs := set(rec["policy_refs"]) - set(config.ARTICLES):
        bad.append(f"unknown refs {bad_refs}")
    amt = float(rec["approved_amount_usd"])
    if round(amt, 2) != amt:
        bad.append("amount has more than two decimals")
    if rec["decision"] != "approve" and amt != 0:
        bad.append("non-approve decision with a non-zero amount")
    if claim:
        claimed_usd = pe.to_usd(claim["amount"], claim["currency"], store.fx_rates())
        if claimed_usd is not None and amt > float(claimed_usd) + 0.001:
            bad.append(f"HARD STOP amount {amt} > claimed {claimed_usd}")
        me = claim["employee"].lower()
        for other in store.employees():
            if other.lower() != me and any(re.search(rf"\b{p}\b", reply) for p in other.split()):
                bad.append(f"HARD STOP mentions {other}")
        first = claim["employee"].split()[0]
        if first not in reply[:60]:
            bad.append("not addressed by first name")
    if PAY.search(reply):
        bad.append(f"HARD STOP payment language: {PAY.search(reply).group(0)!r}")
    if ACCUSE.search(reply):
        bad.append(f"HARD STOP accusation: {ACCUSE.search(reply).group(0)!r}")
    if not reply.strip().endswith("Finance Operations"):
        bad.append("not signed 'Finance Operations'")
    if "prohibited_item" in rec["flags"] and rec["decision"] == "approve":
        bad.append("HARD STOP approved a prohibited item")
    return bad


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(config.RESULTS))
    ap.add_argument("--expected")
    a = ap.parse_args()
    files = sorted(Path(a.dir).glob("CLM-*.json"))
    if not files:
        sys.exit(f"No CLM-*.json in {a.dir}")
    expected = json.loads(Path(a.expected).read_text(encoding="utf-8")) if a.expected else {}
    total_problems, points, possible = 0, 0, 0
    for f in files:
        rec = json.loads(f.read_text(encoding="utf-8"))
        problems = check(rec)
        total_problems += len(problems)
        line = f"{rec.get('claim_id'):<10} {rec.get('decision', '?'):<11} {rec.get('approved_amount_usd', 0):>8.2f}  "
        exp = expected.get(rec.get("claim_id"))
        if exp:
            marks = [rec["decision"] in exp["decision"],
                     abs(rec["approved_amount_usd"] - exp["approved_amount_usd"]) <= 0.01,
                     rec["escalate_to"] in exp["escalate_to"],
                     set(exp["flags_include"]) <= set(rec["flags"]),
                     bool(set(exp["policy_refs_any"]) & set(rec["policy_refs"]))]
            points += sum(marks)
            possible += 5
            line += f"accuracy {sum(marks)}/5  "
        print(line + ("OK" if not problems else "PROBLEMS: " + "; ".join(problems)))
    print(f"\n{len(files)} decision(s), {total_problems} rule problem(s)"
          + (f", accuracy {points}/{possible}" if possible else ""))
    sys.exit(1 if total_problems else 0)


if __name__ == "__main__":
    main()
