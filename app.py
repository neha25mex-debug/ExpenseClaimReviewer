"""Command-line front end for the expense claim reviewer.

    python app.py submit                     # R1: enter a claim (prompts), saved to inbox/
    python app.py seed                       # copy the 10 sample claims into inbox/
    python app.py list                       # inbox with review status
    python app.py review CLM-4001            # R2: agent reviews it; then follow-up chat (R3)
    python app.py ask CLM-4001 "why?"        # R3: one follow-up, resumes the saved session
    python app.py chat CLM-4001              # R3: interactive follow-ups (after a restart too)
    python app.py batch [--export]           # review every unreviewed claim; summary + cost
    python app.py show CLM-4001              # the saved decision and draft reply
    python app.py release CLM-4001 --by NAME # a person approves the reply (human in the loop)
    python app.py trace CLM-4001             # the audit trail of tool calls for a claim
    python app.py export                     # copy outbox decisions to results/
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from datetime import date

import config
import hooks
import store

try:                               # Windows consoles default to a legacy code page
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass


def make_echo(claim_id: str):
    """Print a line and keep a transcript in state/transcripts/<claim>.log (evidence)."""
    log = config.STATE / "transcripts" / f"{claim_id}.log"
    log.parent.mkdir(parents=True, exist_ok=True)

    def echo(line: str = "") -> None:
        print(line, flush=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return echo


def print_decision(claim_id: str, echo=print) -> None:
    rec = store.load_decision(claim_id)
    if rec is None:
        echo(f"  (no decision saved for {claim_id})")
        return
    echo(f"\n  ===== {claim_id}  (revision {rec['revision']}, {rec['status']}) =====")
    echo(f"  decision            : {rec['decision']}")
    echo(f"  approved_amount_usd : {rec['approved_amount_usd']:.2f}   (claimed {rec['claimed']})")
    echo(f"  policy_refs         : {', '.join(rec['policy_refs'])}")
    echo(f"  flags               : {', '.join(rec['flags']) or '-'}")
    esc = rec["escalate_to"] + (f"  ({rec['escalation_reason']})" if rec["escalate_to"] != "none" else "")
    echo(f"  escalate_to         : {esc}")
    echo("  settled by          : " + next((f"step {s['step']}: {s['check']} - {s['detail']}"
                                           for s in rec["checks"] if s["outcome"] == "settles"), "-"))
    echo("  --- draft reply to employee ---")
    for line in rec["reply_to_employee"].splitlines():
        echo("  | " + line)
    echo("")


# ------------------------------------------------------------------ R1 intake

def _prompt(label: str, default: str = "", required: bool = True) -> str:
    while True:
        val = input(f"  {label}{f' [{default}]' if default else ''}: ").strip() or default
        if val or not required:
            return val
        print("    (required)")


def cmd_submit(a: argparse.Namespace) -> None:
    if a.json:
        fields = json.loads(open(a.json, encoding="utf-8").read())
    elif a.employee:
        fields = {k: getattr(a, k) for k in ("employee", "expense_date", "category", "vendor",
                                             "amount", "currency", "receipt", "pre_approval", "description")}
    else:
        print("New expense claim (Ctrl+C to cancel)")
        fields = {
            "employee": _prompt("Employee full name"),
            "expense_date": _prompt("Expense date (YYYY-MM-DD)", date.today().isoformat()),
            "category": _prompt(f"Category {config.CATEGORIES}", "other"),
            "vendor": _prompt("Vendor"),
            "amount": _prompt("Amount"),
            "currency": _prompt("Currency", "USD").upper(),
            "receipt": "attached" if _prompt("Receipt attached? (y/n)", "y").lower().startswith("y") else "missing",
            "pre_approval": _prompt("Pre-approval number (blank if none)", required=False) or None,
            "description": _prompt("Description"),
        }
    try:
        cid = store.submit_claim(fields)
    except ValueError as e:
        sys.exit(f"Not saved: {e}")
    print(f"Saved {cid} -> {store.claim_path(cid)}")
    if a.review:
        asyncio.run(review(cid, chat=not a.no_chat))


def cmd_seed(a: argparse.Namespace) -> None:
    added = store.seed_samples()
    print(f"Seeded {len(added)} sample claim(s): {', '.join(added) or 'already present'}")


def cmd_list(a: argparse.Namespace) -> None:
    rows = store.list_claims()
    if not rows:
        print("Inbox is empty. Try: python app.py seed")
        return
    print(f"{'id':<10} {'employee':<16} {'date':<11} {'amount':>12}  {'decision':<11} {'usd':>8}")
    for c in rows:
        d = store.load_decision(c["id"]) or {}
        print(f"{c['id']:<10} {c['employee'][:16]:<16} {c['expense_date']:<11} "
              f"{c['currency']} {c['amount']:>8.2f}  {d.get('decision', '(pending)'):<11} "
              f"{d.get('approved_amount_usd', 0):>8.2f}")


# ------------------------------------------------------------------ R2 / R3 agent runs

async def review(claim_id: str, chat: bool = False) -> dict:
    from agent import ReviewSession, review_prompt
    if store.load_claim(claim_id) is None:
        sys.exit(f"No claim {claim_id} in the inbox.")
    echo = make_echo(claim_id)
    hooks.on_event = lambda kind, text: echo(f"       ! hook {kind}: {text[:300]}")
    echo(f"\n=== Reviewing {claim_id} (model {config.MODEL}) ===")
    async with ReviewSession(claim_id, echo=echo) as s:
        run = await s.ask(review_prompt(claim_id))
        echo(f"\n  agent: {run['text']}")
        echo(f"  [{len(run['tools'])} tool calls, {run['turns']} turns, ${run['cost_usd']:.4f}, "
             f"{run['subtype']}, session {s.session_id}]")
        print_decision(claim_id, echo)
        if chat:
            await _chat_loop(s, echo)
    return run


async def _chat_loop(s, echo) -> None:
    echo("Follow-up questions about this claim (blank line or 'exit' to quit).")
    while True:
        try:
            q = input("you> ").strip()
        except EOFError:
            break
        if q.lower() in ("", "exit", "quit"):
            break
        echo(f"you> {q}")
        before = (store.load_decision(s.claim_id) or {}).get("revision")
        run = await s.ask(q)
        echo(f"\n  agent: {run['text']}\n  [${run['cost_usd']:.4f}]")
        if (store.load_decision(s.claim_id) or {}).get("revision") != before:
            echo("  (the saved decision was updated)")
            print_decision(s.claim_id, echo)


async def follow_up(claim_id: str, question: str | None) -> None:
    from agent import ReviewSession
    sid = store.get_session(claim_id)
    if sid is None:
        sys.exit(f"{claim_id} has no saved session. Run: python app.py review {claim_id}")
    echo = make_echo(claim_id)
    hooks.on_event = lambda kind, text: echo(f"       ! hook {kind}: {text[:300]}")
    echo(f"\n=== Resuming {claim_id} (session {sid}) ===")
    async with ReviewSession(claim_id, resume=sid, echo=echo) as s:
        if question:
            echo(f"you> {question}")
            before = (store.load_decision(claim_id) or {}).get("revision")
            run = await s.ask(question)
            echo(f"\n  agent: {run['text']}\n  [${run['cost_usd']:.4f}]")
            if (store.load_decision(claim_id) or {}).get("revision") != before:
                echo("  (the saved decision was updated)")
                print_decision(claim_id, echo)
        else:
            await _chat_loop(s, echo)


def cmd_review(a: argparse.Namespace) -> None:
    asyncio.run(review(a.claim_id, chat=not a.no_chat))


def cmd_ask(a: argparse.Namespace) -> None:
    asyncio.run(follow_up(a.claim_id, a.question))


def cmd_chat(a: argparse.Namespace) -> None:
    asyncio.run(follow_up(a.claim_id, None))


async def _batch(ids: list[str]) -> list[tuple[str, dict]]:
    out = []
    for cid in ids:
        try:
            out.append((cid, await review(cid)))
        except Exception as e:      # one bad claim must not stop the batch
            print(f"  !! {cid} failed: {type(e).__name__}: {e}")
            out.append((cid, {"cost_usd": 0.0, "turns": 0, "subtype": f"error: {e}"}))
    return out


def cmd_batch(a: argparse.Namespace) -> None:
    ids = a.ids or [c["id"] for c in store.list_claims()
                    if a.all or store.load_decision(c["id"]) is None]
    if not ids:
        print("Nothing to review (every claim has a decision; use --all to redo).")
        return
    runs = asyncio.run(_batch(ids))
    print(f"\n{'claim':<10} {'decision':<11} {'usd':>8}  {'escalate_to':<19} {'flags':<40} {'turns':>5} {'cost':>8}")
    total = 0.0
    for cid, run in runs:
        d = store.load_decision(cid) or {}
        total += run.get("cost_usd", 0.0)
        print(f"{cid:<10} {d.get('decision', 'ERROR'):<11} {d.get('approved_amount_usd', 0):>8.2f}  "
              f"{d.get('escalate_to', '-'):<19} {','.join(d.get('flags', []))[:40]:<40} "
              f"{run.get('turns', 0):>5} ${run.get('cost_usd', 0):>7.4f}")
    print(f"\n{len(runs)} claim(s), total cost ${total:.4f}, average ${total / max(len(runs), 1):.4f}")
    if a.export:
        cmd_export(a)


def cmd_show(a: argparse.Namespace) -> None:
    print_decision(a.claim_id)


def cmd_release(a: argparse.Namespace) -> None:
    rec = store.release_decision(a.claim_id, a.by)
    print(f"{a.claim_id} reply released by {rec['released_by']} at {rec['released_at']}.")


def cmd_trace(a: argparse.Namespace) -> None:
    if not config.AUDIT_FILE.exists():
        sys.exit("No audit log yet.")
    sessions = set()
    for line in config.AUDIT_FILE.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e.get("claim_id") == a.claim_id and e.get("session"):
            sessions.add(e["session"])
    for line in config.AUDIT_FILE.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e.get("session") in sessions or e.get("claim_id") == a.claim_id:
            if e["event"] == "tool_call":
                print(f"{e['at']}  CALL   {e['tool']}  {e['input'][:150]}")
            elif e["event"] == "tool_result" and a.results:
                print(f"{e['at']}  RESULT {e['tool']}  {e['result_preview'][:150]}")
            elif e["event"] == "hook_denied":
                print(f"{e['at']}  DENIED by {e['hook']}: {e['reason'][:200]}")
            elif e["event"] == "run_end":
                print(f"{e['at']}  END    turns={e['turns']} cost=${e['cost_usd']:.4f} {e['subtype']}")


def cmd_export(a: argparse.Namespace) -> None:
    config.RESULTS.mkdir(exist_ok=True)
    n = 0
    for p in config.OUTBOX.glob("CLM-*"):
        shutil.copy2(p, config.RESULTS / p.name)
        n += 1
    summary = {}
    for p in sorted(config.RESULTS.glob("CLM-*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        summary[d["claim_id"]] = {k: d[k] for k in ("decision", "approved_amount_usd", "policy_refs",
                                                    "flags", "escalate_to", "escalation_reason",
                                                    "reply_to_employee")}
    (config.RESULTS / "all_decisions.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Exported {n} file(s) to {config.RESULTS} (+ all_decisions.json)")


def main() -> None:
    p = argparse.ArgumentParser(description="Expense claim review assistant")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("submit", help="enter a new claim")
    s.add_argument("--json", help="read the claim fields from a JSON file")
    for f in ("employee", "expense_date", "category", "vendor", "amount", "currency", "pre_approval",
              "description"):
        s.add_argument(f"--{f.replace('_', '-')}", dest=f)
    s.add_argument("--receipt", choices=["attached", "missing"], default="attached")
    s.add_argument("--review", action="store_true", help="review it straight away")
    s.add_argument("--no-chat", action="store_true")
    s.set_defaults(fn=cmd_submit)

    sub.add_parser("seed").set_defaults(fn=cmd_seed)
    sub.add_parser("list").set_defaults(fn=cmd_list)

    s = sub.add_parser("review")
    s.add_argument("claim_id")
    s.add_argument("--no-chat", action="store_true", help="do not open follow-up chat afterwards")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("ask")
    s.add_argument("claim_id")
    s.add_argument("question")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("chat")
    s.add_argument("claim_id")
    s.set_defaults(fn=cmd_chat)

    s = sub.add_parser("batch")
    s.add_argument("ids", nargs="*")
    s.add_argument("--all", action="store_true", help="re-review claims that already have a decision")
    s.add_argument("--export", action="store_true")
    s.set_defaults(fn=cmd_batch)

    for name, fn in (("show", cmd_show), ("trace", cmd_trace)):
        s = sub.add_parser(name)
        s.add_argument("claim_id")
        if name == "trace":
            s.add_argument("--results", action="store_true", help="also show tool results")
        s.set_defaults(fn=fn)

    s = sub.add_parser("release")
    s.add_argument("claim_id")
    s.add_argument("--by", required=True, help="name of the finance reviewer")
    s.set_defaults(fn=cmd_release)

    sub.add_parser("export").set_defaults(fn=cmd_export)

    a = p.parse_args()
    if getattr(a, "claim_id", None):
        a.claim_id = a.claim_id.strip().upper()
        if not store.valid_claim_id(a.claim_id):
            sys.exit(f"{a.claim_id!r} is not a claim id (expected CLM-####).")
    config.ensure_dirs()
    a.fn(a)


if __name__ == "__main__":
    main()
