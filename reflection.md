# Reflection

## Which results am I least sure of, and why?

**CLM-3010 (approve $300.00).** The engine is only as good as the facts the model gives it. The
outcome depends on the model marking the EUR 45 hotel dinner as `covered_by_per_diem: true`. The
description makes that clear: five per-diem days from 15 to 19 February, and a dinner on the
17th. But a vaguer description ("dinner during the trip") could be read either way, and nothing in
code checks that the dinner's date falls inside the per-diem days. The fix would be to make the
agent pass dates (`per_diem_from` and `per_diem_to` on the per-diem item, `date` on the meal) and
let the engine decide whether they overlap.

**CLM-3003 (escalate to manager).** I am confident in the decision. Less so in what the reply
should say. The draft tells the employee that $960 is reimbursable and that the claim goes over
their monthly cap. It is their own spending, so this is allowed, but it does reveal the
calculation before the manager has decided. A stricter reading of "say what happens next" might
leave the figure out.

**CLM-3004 (needs_info).** This one is correct, but only because Lucas has no pre-approvals.
Under my interpretation, an employee who cites the wrong PA number but has a valid one of the
right type on their own record is accepted (see the README). A grader could reasonably prefer
`needs_info` in that case.

## One thing I enforce in code that I first tried to enforce in the prompt

**Payment language in the reply.** The system prompt says, in plain words, never to say or imply
that the claim has been or will be paid. In the batch run the model still drafted a sentence for
CLM-3008 containing "is reimbursed". The `reply_guard` hook denied the save, the model received
the reason, and the rewritten reply passed. This is in `evidence/batch_run_all_samples.txt`.

The same thing happened with the order of operations. The prompt says to read the claim and the
policy before evaluating. After a restart, the resumed agent went straight from `amend_claim` to
`evaluate_claim`, trusting its memory of the earlier conversation. The `require_facts_first` hook
denied the call, and the agent then looked up the employee and the policy again
(`evidence/session_demo.txt`). The prompt states the rule, and only the code makes it hold.

The reverse case: escalation replies first said "I've passed it to the finance controller",
which is wrong, because the assistant only recommends. I fixed that in the prompt only. It is
tone, not a hard stop, and a regex for it would be fragile.

## What I would change before letting it tell employees about their claims directly

1. **Remove the "a person approves" gap carefully, or keep it.** Today every reply is
   `awaiting_reviewer`. Before sending directly, I would allow it only for `needs_info` replies,
   which are low risk and have structured `what_is_needed` text. Approvals, rejections and
   escalations would still go through a reviewer.
2. **Generate replies from templates.** The engine's `explanation_for_reply` and
   `what_is_needed` fields would fill the template, and the model would only polish the wording.
   Regexes catch forbidden words but not tone or a subtly wrong fact.
3. **Check the receipts themselves.** "Receipt: attached" is just a field the employee set.
   OCR'ing the receipt and checking the vendor, the date, the amount and any itemised alcohol
   against the claim would close the biggest trust gap.
4. **Use live data instead of fixed files.** That means the month-to-date spend after earlier
   approvals in the same batch, the real FX rates for the quarter, and a duplicate check across
   pending claims, not only `past_claims.json`.
5. **Build an evaluation set.** I would want a held-out set of a few hundred labelled claims run on
   every prompt or model change, with `score.py` as the gate, before trusting it unsupervised.
