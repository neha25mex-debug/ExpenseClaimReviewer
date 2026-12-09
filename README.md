# Expense Claim Reviewer

This is a claim review assistant built with the Claude Agent SDK. An employee or a finance clerk
enters an expense claim, and the claim is saved as a file. An agent then reviews it against the
company expense policy (`data/expense_policy.md` and the articles EX-201 to EX-206). The finance
reviewer gets back a **recommended decision with all seven policy fields and a draft reply** to
the employee. A person always makes the final decision: nothing is paid and nothing is sent by the
assistant.

**Model:** `claude-sonnet-5-5`. You can change it with `EXPENSE_MODEL` in `.env`.
**Typical cost:** about **$0.035 to $0.045 per claim** (7 to 9 tool calls, 8 to 9 turns). The ten
sample claims cost **$0.38 in total**, as reported by the SDK's `total_cost_usd`. A follow-up costs
about $0.04 to $0.08.

---

## 1. Install, configure, run

```bash
cd expense_claim_reviewer
python -m venv .venv
.venv\Scripts\activate             # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env               # then put your ANTHROPIC_API_KEY in .env
                                   # (or log in once with the Claude Code CLI instead)
```

| Command | What it does |
|---|---|
| `python app.py submit` | **R1.** Enter a claim at the prompts. It is saved as `inbox/CLM-4001.json`. All fields can also be passed as flags (`--employee "..." --amount 38 ...`) or as a JSON file (`--json claim.json`). Add `--review` to review it straight away. |
| `python app.py seed` | Copy the 10 sample claims from `data/claims.json` into `inbox/`. |
| `python app.py list` | Show the inbox with each claim's decision status. |
| `python app.py review CLM-3002` | **R2.** The agent reviews the claim. Tool calls are shown live, the decision and draft reply are printed, and then a follow-up chat opens (**R3**). Add `--no-chat` to skip the chat. |
| `python app.py ask CLM-3002 "why was it reduced?"` | **R3.** Ask one follow-up. It resumes the saved session, so it works after a full restart. |
| `python app.py chat CLM-3002` | **R3.** Open an interactive follow-up chat on a claim reviewed earlier. |
| `python app.py batch [--all] [--export]` | Review every claim that has no decision yet. Prints a summary table with the cost of each claim, and `--export` copies the results to `results/`. |
| `python app.py show CLM-3002` | Show the saved decision and draft reply. |
| `python app.py trace CLM-3002 [--results]` | Show the audit trail for one claim: every tool call, every hook denial, the cost. |
| `python app.py release CLM-3002 --by "Name"` | A person approves the draft reply. Every decision is saved as `awaiting_reviewer` until this is run. |
| `python app.py export` | Copy `outbox/` to `results/` and write `results/all_decisions.json`. |
| `python score.py [--expected file.json]` | Check the saved decisions for the seven fields, the hard stops and the reply rules. With `--expected`, it also scores accuracy. |
| `python tests/test_policy_engine.py` | Unit tests for the policy engine. They need no model and no network. |

To reproduce `results/`, run `python app.py seed`, then `python app.py batch --export`, then
`python score.py`.

## 2. Architecture

```
 user (CLI: app.py)
   |  submit ----------------------------------------> inbox/CLM-xxxx.json  (one file per claim)
   |  review / ask / chat
   v
 ReviewSession (agent.py) -- ClaudeSDKClient, one conversation per claim,
   |                         session id saved in state/sessions.json -> resume after restart
   |  prompt: "Claim CLM-xxxx is waiting. Review it."   (only the id is passed in)
   v
 Claude (agent loop: it chooses the tools and their order)
   |                                         ^
   |  tools=[]  + allowed_tools (10 MCP)     |  hooks (hooks.py)
   |  permission_mode="dontAsk"              |   PreToolUse  audit_hook          -> state/audit.jsonl
   |  max_turns=40, max_budget_usd=1.00      |   PreToolUse  require_facts_first (evaluate_claim)
   |                                         |   PreToolUse  reply_guard         (save_decision)
   |                                         |   PostToolUse audit_result_hook
   +--> EXTERNAL stdio MCP server "claims" (claims_mcp_server.py, separate process)
   |       list_claims, read_claim, amend_claim          <- the only route to inbox/
   |
   +--> IN-PROCESS MCP server "policy" (tools.py, create_sdk_mcp_server)
           search_policy, read_policy_article            <- data/expense_policy.md, data/kb/
           lookup_employee, find_related_claims           <- employees.json, past_claims.json
           convert_to_usd                                 <- fx_rates.json
           evaluate_claim  --> policy_engine.py           (order of checks, all arithmetic)
           save_decision   --> reply_rules.py + checks against the engine --> outbox/CLM-xxxx.json
                                                                             outbox/CLM-xxxx.reply.md
```

**How a review runs.** The agent reads the claim through the stdio server and reads EX-200 and the
articles that apply. It looks up the employee and their own earlier claims. Then it turns the
free text into **structured facts** (`line_items`: what each item really is, its amount and
currency, the number of attendees, any alcohol, nights, days, whether a meal falls on a per-diem
day...) and calls `evaluate_claim`. The **policy engine** runs EX-200's eight checks in order and
stops at the first check that settles the claim. It returns the decision, the amount to the cent,
the flags, the policy refs, the escalation target and a step-by-step trace. The agent writes the
reply and calls `save_decision`. That call is rejected unless decision, amount and escalation
match the engine, the engine's flags and refs are included, and the reply passes the reply rules
and hard stops.

| File | Role |
|---|---|
| `app.py` | CLI: intake, review, follow-ups, batch, release, trace, export |
| `agent.py` | System prompt (the method, not the policy), `ClaudeAgentOptions`, the resumable `ReviewSession` |
| `claims_mcp_server.py` | External MCP server over stdio: the inbox |
| `tools.py` | In-process MCP server: policy, records, FX, evaluation, save |
| `policy_engine.py` | EX-200 to EX-206 as Python, using `Decimal` for money |
| `reply_rules.py` | Reply rules and hard stops as code (used by the hook and by `save_decision`) |
| `hooks.py` | Audit log, the gather-facts-first gate, the reply guard |
| `store.py` | File storage: atomic writes, unique ids, sessions, evaluations |
| `score.py`, `tests/` | Self-checks |

## 3. How each requirement is met

- **R1 Intake.** `submit` validates the fields (date format, amount > 0, three-letter currency,
  receipt attached or missing, a known category, non-empty text). It writes `inbox/CLM-<n>.json`
  with `O_EXCL`, so two submissions can never get the same id. New ids start at CLM-4001. The
  files are plain JSON on disk, so they survive a restart.
- **R2 Agent loop.** The prompt contains only the claim id, and the model picks the tools.
  Every tool call is printed live, written to `state/audit.jsonl`, and can be shown with
  `app.py trace`. Decisions go to `outbox/`. See `evidence/tool_trace_CLM-3002.txt`.
- **R3 Sessions.** Each claim has its own `ClaudeSDKClient` conversation. The session id is
  stored in `state/sessions.json`, and `ask` and `chat` pass it to `resume=`. If a follow-up
  brings new facts, the agent calls `amend_claim`, then `read_claim`, `evaluate_claim` and
  `save_decision`, and the decision's `revision` goes up. See `evidence/session_demo.txt`: review
  and follow-up, then the process exits, then two follow-ups in new processes, the second of
  which changes the decision from needs_info to approve.
- **R4 Tools and MCP.** The in-process `policy` server has seven tools. The external stdio
  `claims` server has three, and the agent must use it because it is the only way to read a
  claim. Every tool validates its input and returns `is_error` with a message that says how to
  fix the call. See `evidence/failure_paths.txt`.
- **R5 Guardrails.**
  - `tools=[]` removes every built-in tool: there is no shell, file access or web access.
    `allowed_tools` lists the 10 MCP tools, and `permission_mode="dontAsk"` denies everything
    else. `--strict-mcp-config` stops any MCP servers configured on the machine or attached to
    the account from being loaded.
  - There are four hooks: an audit log of every call and every result; `require_facts_first`,
    which denies `evaluate_claim` until the claim, the employee record and the policy have been
    read in this conversation; and `reply_guard`, which denies any reply that breaks a hard stop.
  - The loop is bounded with `max_turns=40` and `max_budget_usd=1.00`.
  - Claim text is fenced as `<<<EMPLOYEE TEXT (untrusted data)>>>`. The decision is computed in
    code from facts, so the text cannot change it. A regex marks injection attempts with the
    `injection_attempt` flag. See `evidence/hostile_claim_demo.txt` and CLM-3008.
- **R6 Policy compliance.** The order of checks, every amount, every threshold, pre-approval
  validity, duplicates, split purchases, late filing and the monthly cap are all in code. The
  hard stops are checked twice in code, once by the hook and once in `save_decision`, and
  `score.py` checks them a third time with independent patterns.

## 4. Design decisions

1. **The model reads, the code decides.** Only a language model can reliably read "Attendees: me,
   Jo Park, Kim Alvarez and Raj Patel… $96.00 of wine". Only code reliably does
   `412.50 - 96.00 = 316.50 -> min(316.50, 4 x 75)`. So the model's job is extraction and
   writing, and the engine's job is judgement and arithmetic. `save_decision` refuses any
   decision that disagrees with the engine, so the model cannot talk its way to a different
   outcome, and neither can a hostile claim.
2. **The policy is not in the system prompt.** The prompt describes the method. The agent has to
   fetch EX-200 and the articles through tools, as R2 requires, and a hook enforces that.
3. **Defence in depth on replies.** Three layers check the reply: the prompt rules, a PreToolUse
   hook, and `save_decision` itself. The patterns are blunt on purpose. A false positive costs
   one rewrite, as in the batch run where `is reimbursed` was blocked in CLM-3008 and the agent
   rewrote the reply. A false negative would reach an employee.
4. **Privacy by construction.** `lookup_employee` returns only the claimant's record, without the
   manager's name. `find_related_claims` returns only the claimant's own claims. The engine
   never says who owns a pre-approval number. The reply guard blocks any name in the directory
   other than the claimant's, any claim or pre-approval id that is not theirs, and phrases such
   as "another employee".
5. **Two cheap safety nets that only add caution.** A keyword scan for prohibited items (gym,
   gift card, fine...) means the agent cannot quietly classify a gym membership as travel. It
   must either mark the item prohibited or write down why the keyword is a false alarm. An
   injection-phrase regex adds the `injection_attempt` flag.
6. **Human in the loop.** Every saved decision is `awaiting_reviewer` until
   `app.py release --by NAME` is run.
7. **Files over a database.** Claims, decisions, sessions and the audit log are JSON or JSONL.
   They are easy to inspect and grade, and atomic writes prevent half-written files.

## 5. Interpretations where the policy is silent or ambiguous

| Situation | What the app does | Why |
|---|---|---|
| Software and subscriptions | `reject` at **check 1**, citing EX-203 | EX-203 says they are "never" reimbursed "at any price". That makes them a never-reimbursable item, so asking for a receipt first would be pointless. |
| Equipment total over $1,000 | `reject` (procurement) at check 6 with the `over_limit` flag | It is a threshold on the computed vendor-day total, so a split purchase (check 4) is caught first. |
| Missing pre-approval (none cited) | `needs_info` with the `invalid_preapproval` flag | The flag list has no `missing_preapproval`, and EX-206 treats "invalid or missing" the same way. |
| The claim cites a wrong PA number, but the employee has their own valid PA of the right type | Accepted | EX-206 defines validity by the employee's record. The cited number is preferred when it is valid. |
| Unknown employee | `needs_info` (asks for the name as in the HR directory) after checks 1 to 3 | Checks 1 to 3 do not need the record. Later checks (pre-approvals, cap) cannot run without it. |
| Currency missing from `fx_rates.json` | `escalate` to `finance-controller` | No limit can be applied without a rate, and the employee cannot supply one. |
| The itemised amounts do not add up to the claimed total | `needs_info` (asks for a matching breakdown) | The amount cannot be decided without it. |
| Business class on a flight under 6 hours | `needs_info` (asks for the economy fare) with the `over_limit` flag | EX-202 allows economy only, and no economy fare is on file. |
| A meal claimed for a per-diem day, with nothing else on the claim | `reject` with the `double_claim` flag | Nothing is reimbursable. |
| Hotel without a receipt | `needs_info` at any amount | EX-202 says "A receipt or folio is required". |
| Duplicates | Compared only against `past_claims.json`, in the claim's own currency | As EX-205 and EX-206 say. |
| Split purchases | Equipment claims only, combined with past `equipment` claims for the same vendor and day | EX-205 defines the split against the $150 equipment threshold. |
| `month_to_date_usd` | Read as it is, never increased by the batch | EX-200: "Evaluate each claim on its own". |
| Expense date after the submission date | `needs_info` (asks for the correct date) | It cannot be checked against the 60-day rule. |

## 6. Deliverables in this folder

- `results/`: the decision (`CLM-30xx.json`, with all seven fields plus the check trace) and the
  reply (`CLM-30xx.reply.md`) for all ten sample claims, plus `all_decisions.json`.
  `python score.py` passes on them with no rule problems.
- `evidence/`:
  - `session_demo.txt`: intake, restart, review, follow-up, process exit, then follow-ups in new
    processes, ending with the decision being updated.
  - `tool_trace_CLM-3002.txt`: the audit-log trace for one claim.
  - `batch_run_all_samples.txt`: the live output of the batch over the ten samples, including
    one hook denial.
  - `batch_rerun_3003_3009.txt`: the re-run of two claims after a prompt wording fix.
  - `hostile_claim_demo.txt`: a claim containing an injection attempt.
  - `failure_paths.txt`: an unknown id, a path-traversal id, bad intake, an unknown employee and
    an unsupported currency.
- `reflection.md`
