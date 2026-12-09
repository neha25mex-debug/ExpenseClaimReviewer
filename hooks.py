"""Hooks: Python that runs around every tool call, outside the model's control.

1. audit_hook (PreToolUse, every tool)      -> state/audit.jsonl, one line per call
2. audit_result_hook (PostToolUse)          -> logs a short preview of each result
3. require_facts_first (evaluate_claim)     -> deny unless, in THIS conversation, the agent
                                               has read the claim, looked up the employee and
                                               consulted the policy
4. reply_guard (save_decision)              -> deny a reply that breaks a hard stop or reply rule

A denial's reason goes back to the model, which fixes its call and tries again.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from claude_agent_sdk import HookMatcher

import reply_rules
import store

# session id -> {(short tool name, claim id or None)}. In memory on purpose:
# after a restart the agent must re-read the claim before it may re-evaluate it.
LEDGER: dict[str, set[tuple[str, str | None]]] = defaultdict(set)
# Optional live callback (the CLI prints hook denials as they happen).
on_event = None


def _short(tool_name: str) -> str:
    return (tool_name or "").split("__")[-1]


def _deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _emit(kind: str, text: str) -> None:
    if on_event:
        on_event(kind, text)


async def audit_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    tool_input = input_data.get("tool_input") or {}
    claim_id = tool_input.get("claim_id")
    store.append_audit({"event": "tool_call", "session": input_data.get("session_id"),
                        "tool": input_data.get("tool_name"), "claim_id": claim_id,
                        "input": json.dumps(tool_input, default=str)[:600]})
    name = _short(input_data.get("tool_name", ""))
    LEDGER[input_data.get("session_id") or "?"].add(
        (name, None if name in ("search_policy", "read_policy_article", "lookup_employee") else claim_id))
    return {}


async def audit_result_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    resp = input_data.get("tool_response")
    store.append_audit({"event": "tool_result", "session": input_data.get("session_id"),
                        "tool": input_data.get("tool_name"),
                        "result_preview": json.dumps(resp, default=str)[:300]})
    return {}


async def require_facts_first(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    claim_id = (input_data.get("tool_input") or {}).get("claim_id")
    done = LEDGER[input_data.get("session_id") or "?"]
    missing = []
    if ("read_claim", claim_id) not in done:
        missing.append(f"read_claim({claim_id})")
    if ("lookup_employee", None) not in done:
        missing.append("lookup_employee")
    if ("search_policy", None) not in done and ("read_policy_article", None) not in done:
        missing.append("search_policy or read_policy_article")
    if missing:
        reason = ("Gather the facts through tools before evaluating. Still needed in this "
                  "conversation: " + ", ".join(missing) + ".")
        store.append_audit({"event": "hook_denied", "hook": "require_facts_first", "claim_id": claim_id,
                            "reason": reason})
        _emit("deny", reason)
        return _deny(reason)
    return {}


async def reply_guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
    args = input_data.get("tool_input") or {}
    claim = store.load_claim(str(args.get("claim_id", "")))
    if claim is None:
        return {}          # the tool itself returns a helpful error
    problems = reply_rules.check_reply(claim, str(args.get("reply_to_employee", "")), args.get("decision"))
    if not problems:
        return {}
    reason = "Reply blocked by policy guard. Rewrite and call save_decision again:\n- " + "\n- ".join(problems)
    store.append_audit({"event": "hook_denied", "hook": "reply_guard", "claim_id": claim["id"],
                        "reason": reason})
    _emit("deny", reason)
    return _deny(reason)


def build_hooks() -> dict[str, list[HookMatcher]]:
    return {
        "PreToolUse": [
            HookMatcher(hooks=[audit_hook]),
            HookMatcher(matcher="mcp__policy__evaluate_claim", hooks=[require_facts_first]),
            HookMatcher(matcher="mcp__policy__save_decision", hooks=[reply_guard]),
        ],
        "PostToolUse": [HookMatcher(hooks=[audit_result_hook])],
    }
