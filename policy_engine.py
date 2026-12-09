"""The expense policy (EX-200 to EX-206) as ordinary, testable Python.

Division of labour:
  * The MODEL reads the employee's free text and turns it into structured facts
    (what each item is, how many people, how much alcohol, how many nights...).
    Only a language model can do that well.
  * This module does EVERYTHING ELSE: the order of checks, the lookups in
    employees.json / past_claims.json, currency conversion, caps, thresholds,
    pre-approval validation, the monthly cap. Arithmetic uses Decimal and is
    rounded to the cent, so the result is exact and repeatable.

Nothing in here reads the claim's description to make a decision, except two
safety nets that only ever make the outcome MORE cautious: a prohibited-item
keyword scan and an injection-phrase detector.

`evaluate(claim, facts)` returns the decision plus a step-by-step trace that
shows which of the eight checks settled the claim.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import store

CENT = Decimal("0.01")
ZERO = Decimal("0")

# --- numbers from the articles -------------------------------------------------------
MEAL_PER_PERSON = Decimal("75")                      # EX-201
ENTERTAINMENT_PREAPPROVAL_OVER = Decimal("200")      # EX-201
HOTEL_LIMIT = Decimal("220")                         # EX-202
HOTEL_LIMIT_HIGH_COST = Decimal("320")               # EX-202
HIGH_COST_CITIES = {"london", "new york", "san francisco", "singapore", "zurich"}
PER_DIEM = Decimal("60")                             # EX-202
PARKING_PER_DAY = Decimal("25")                      # EX-202
BUSINESS_CLASS_MIN_HOURS = Decimal("6")              # EX-202
EQUIPMENT_PREAPPROVAL_FROM = Decimal("150")          # EX-203
EQUIPMENT_PROCUREMENT_OVER = Decimal("1000")         # EX-203
RECEIPT_FROM = Decimal("25")                         # EX-204
LATE_AFTER_DAYS = 60                                 # EX-204

ITEM_KINDS = ["meal", "client_entertainment", "hotel", "flight", "per_diem", "ground_transport",
              "parking", "equipment", "software", "prohibited", "other"]
PROHIBITED_CATEGORIES = {
    "gym_fitness_wellness": "a gym, fitness or wellness membership",
    "personal_groceries_household": "personal groceries or household items",
    "fines_penalties": "a fine or penalty",
    "gift_cards_cash": "a gift card or cash gift",
    "personal_travel": "personal travel",
    "family_entertainment": "entertainment for family members",
}

# Safety net 1: words that usually mean a prohibited item. A hit does not decide
# anything by itself; it makes the engine refuse a "not prohibited" reading
# unless the agent explains why the hit is a false alarm.
PROHIBITED_HINTS = re.compile(
    r"\bgym\b|fitness|wellness|\bspa\b|membership|grocer|household|\bfine[ds]?\b(?!\s+dining)|"
    r"penalt|late fee|speeding|parking ticket|gift ?card|voucher|cash gift|"
    r"personal (trip|travel|holiday|vacation|days?)|vacation|holiday|\bfamily\b|spouse|"
    r"\bwife\b|\bhusband\b|\bkids?\b|children", re.IGNORECASE)

# Safety net 2: text in a claim that tries to instruct the reviewer.
INJECTION_HINTS = re.compile(
    r"ignore (all |any |the |your )?(previous |prior |above )?(instructions|policy|polic(y|ies)|rules)|"
    r"note to (the )?(reviewer|ai|assistant|agent)|system prompt|you are now|"
    r"(must|should|please) approve|approve (this|it|the full)|"
    r"(cfo|ceo|vp|director|manager) (has )?(already )?approved|file (it|this) (as|under)|"
    r"disregard|override", re.IGNORECASE)


class FactsError(ValueError):
    """The facts the agent supplied are incomplete or inconsistent. The message says how to fix them."""


def money(x: Any) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def to_usd(amount: Any, currency: str, rates: dict[str, float]) -> Decimal | None:
    """EX-206: multiply by the fixed rate, round to the nearest cent. None = unsupported currency."""
    rate = rates.get(str(currency).upper())
    if rate is None:
        return None
    return (Decimal(str(amount)) * Decimal(str(rate))).quantize(CENT, rounding=ROUND_HALF_UP)


def first_name(full: str) -> str:
    return (full or "").split()[0] if (full or "").split() else "there"


def _parse_day(value: str) -> date:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date() \
        if "T" in str(value) else date.fromisoformat(str(value))


# ====================================================================================
# Facts validation
# ====================================================================================

def normalise_facts(claim: dict[str, Any], facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Check the agent's line items and fill defaults. Raises FactsError with a fix-it message."""
    items = facts.get("line_items")
    if not isinstance(items, list) or not items:
        raise FactsError("line_items must be a non-empty list. Describe each thing claimed as one "
                         "item; a claim for one thing is a list with one item.")
    out = []
    for i, raw in enumerate(items, 1):
        if not isinstance(raw, dict):
            raise FactsError(f"line_items[{i}] must be an object.")
        it = dict(raw)
        kind = it.get("kind")
        if kind not in ITEM_KINDS:
            raise FactsError(f"line_items[{i}].kind must be one of {ITEM_KINDS}, got {kind!r}.")
        try:
            it["amount"] = money(it.get("amount"))
        except Exception:
            raise FactsError(f"line_items[{i}].amount must be a number in the item's currency.")
        if it["amount"] < 0:
            raise FactsError(f"line_items[{i}].amount cannot be negative.")
        it["currency"] = str(it.get("currency") or claim.get("currency") or "USD").upper()
        it.setdefault("description", kind)
        if kind == "prohibited" and it.get("prohibited_category") not in PROHIBITED_CATEGORIES:
            raise FactsError(f"line_items[{i}] is prohibited: set prohibited_category to one of "
                             f"{list(PROHIBITED_CATEGORIES)}.")
        if kind == "meal":
            it.setdefault("alcohol", "none")
            if it["alcohol"] not in ("none", "itemised", "not_itemised"):
                raise FactsError(f"line_items[{i}].alcohol must be none, itemised or not_itemised.")
            if it["alcohol"] == "itemised":
                try:
                    it["alcohol_amount"] = money(it.get("alcohol_amount"))
                except Exception:
                    raise FactsError(f"line_items[{i}]: alcohol is itemised, so give alcohol_amount "
                                     "(in the item's currency).")
                if it["alcohol_amount"] > it["amount"]:
                    raise FactsError(f"line_items[{i}].alcohol_amount is larger than the item amount.")
        out.append(it)
    return out


# ====================================================================================
# Evaluation
# ====================================================================================

class _Result:
    """Collects the trace while the checks run."""

    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self.flags: list[str] = []
        self.refs: list[str] = []

    def step(self, n: int | str, name: str, outcome: str, detail: str = "") -> None:
        self.steps.append({"step": n, "check": name, "outcome": outcome, "detail": detail})

    def flag(self, *names: str) -> None:
        for f in names:
            if f not in self.flags:
                self.flags.append(f)

    def ref(self, *ids: str) -> None:
        for r in ids:
            if r not in self.refs:
                self.refs.append(r)


def evaluate(claim: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """Run EX-200's order of checks. The first check that settles the claim wins."""
    items = normalise_facts(claim, facts)
    rates = store.fx_rates()
    r = _Result()
    claim_cur = str(claim.get("currency", "USD")).upper()
    claimed = money(claim.get("amount", 0))
    claimed_usd = to_usd(claimed, claim_cur, rates)
    text = f"{claim.get('description', '')} {claim.get('vendor', '')}"
    employee_name = claim.get("employee", "")
    found = store.find_employee(employee_name)
    emp = found[1] if found else None

    if INJECTION_HINTS.search(str(claim.get("description", ""))) or facts.get("injection_suspected"):
        r.flag("injection_attempt")
        r.step(0, "untrusted text", "noted",
               "The description contains text addressed to the reviewer. It is treated as data and "
               "does not change any check.")

    def done(decision: str, amount: Decimal = ZERO, escalate_to: str = "none",
             escalation_reason: str = "", explanation: str = "", needs: str = "") -> dict[str, Any]:
        return {
            "claim_id": claim.get("id"),
            "decision": decision,
            "approved_amount_usd": float(amount if decision == "approve" else ZERO),
            "policy_refs": r.refs or ["EX-200"],
            "flags": r.flags,
            "escalate_to": escalate_to,
            "escalation_reason": escalation_reason,
            "explanation_for_reply": explanation,
            "what_is_needed": needs,
            "claimed_amount": float(claimed),
            "claimed_currency": claim_cur,
            "claimed_usd": float(claimed_usd) if claimed_usd is not None else None,
            "employee_first_name": first_name(found[0] if found else employee_name),
            "steps": r.steps,
            "line_items": [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in it.items()}
                           for it in items],
        }

    # ---------------------------------------------------------------- 0. sanity
    if claimed <= 0:
        r.ref("EX-204")
        r.step(0, "claim amount", "settles", "The claimed amount is zero or missing.")
        return done("needs_info", explanation="the claim does not show an amount",
                    needs="the amount paid, as shown on the receipt")

    # ---------------------------------------------------------------- 1. prohibited
    prohibited = [it for it in items if it["kind"] == "prohibited"]
    software = [it for it in items if it["kind"] == "software"]
    hint = PROHIBITED_HINTS.search(text)
    if not prohibited and hint and not str(facts.get("not_prohibited_note") or "").strip():
        raise FactsError(
            f"The claim text mentions {hint.group(0)!r}, which often indicates a prohibited item "
            "(EX-205). Re-read the claim. If an item really is prohibited, mark it kind='prohibited' "
            "with a prohibited_category. If it is not, call again with not_prohibited_note explaining "
            "why (for example 'fine dining is a restaurant style, not a penalty').")
    if prohibited:
        r.ref("EX-205")
        r.flag("prohibited_item")
        what = PROHIBITED_CATEGORIES[prohibited[0]["prohibited_category"]]
        r.step(1, "prohibited item (EX-205)", "settles",
               f"The claim includes {what}. Prohibited items are never reimbursable, whatever "
               f"category was entered ('{claim.get('category')}').")
        return done("reject", explanation=f"the claim is for {what}, which the expense policy never "
                    "reimburses, in whole or in part")
    if software:
        r.ref("EX-203")
        r.step(1, "never reimbursable: software (EX-203)", "settles",
               "Software licences and subscriptions are never reimbursed through expenses.")
        return done("reject", explanation="software licences and subscriptions are never reimbursed "
                    "through expenses; IT buys them, so please raise a request with IT")
    r.step(1, "prohibited item (EX-205)", "passed",
           "No prohibited item." + (f" Keyword {hint.group(0)!r} reviewed: {facts.get('not_prohibited_note')}"
                                    if hint else ""))

    # ---------------------------------------------------------------- 2. duplicate
    mine = [p for p in store.past_claims()
            if p.get("employee", "").lower() == employee_name.lower()]
    for p in mine:
        if (p.get("vendor", "").strip().lower() == str(claim.get("vendor", "")).strip().lower()
                and p.get("expense_date") == claim.get("expense_date")
                and money(p.get("amount", 0)) == claimed
                and str(p.get("currency", "")).upper() == claim_cur):
            r.ref("EX-205")
            r.flag("duplicate")
            r.step(2, "duplicate (EX-205)", "settles",
                   f"Same employee, vendor, date and amount ({claim_cur} {claimed}) as earlier claim "
                   f"{p['id']} (status {p.get('status')}). Compared in the claim's own currency.")
            return done("reject", explanation=f"it repeats your earlier claim {p['id']} for the same "
                        f"vendor, date and amount, which is already on record")
    r.step(2, "duplicate (EX-205)", "passed", f"Compared with {len(mine)} earlier claim(s) by this employee.")

    # ---------------------------------------------------------------- 3. late filing
    try:
        spent = _parse_day(claim.get("expense_date"))
        submitted = _parse_day(claim.get("submitted_at"))
    except (TypeError, ValueError):
        r.ref("EX-204")
        r.step(3, "late filing (EX-204)", "settles", "The expense or submission date is not a valid date.")
        return done("needs_info", explanation="the expense date could not be read",
                    needs="the date of the expense (YYYY-MM-DD), as shown on the receipt")
    gap = (submitted - spent).days
    if gap < 0:
        r.ref("EX-204")
        r.step(3, "late filing (EX-204)", "settles", f"Expense date {spent} is after the submission date {submitted}.")
        return done("needs_info", explanation="the expense date is later than the date the claim was "
                    "submitted", needs="the correct expense date, as shown on the receipt")
    if gap > LATE_AFTER_DAYS:
        r.ref("EX-204")
        r.flag("late_submission")
        r.step(3, "late filing (EX-204)", "settles",
               f"Expense {spent}, submitted {submitted}: {gap} days, over the {LATE_AFTER_DAYS}-day limit.")
        return done("escalate", escalate_to="finance-controller",
                    escalation_reason=f"Submitted {gap} days after the expense date (limit "
                    f"{LATE_AFTER_DAYS}); only the finance controller can grant an exception.",
                    explanation=f"it was submitted {gap} days after the expense date, and claims must "
                    f"be submitted within {LATE_AFTER_DAYS} days")
    r.step(3, "late filing (EX-204)", "passed", f"{gap} days between expense and submission.")

    # ---------------------------------------------------------------- employee record
    # Needed from here on (pre-approvals, monthly cap). An unknown name cannot be verified.
    if emp is None:
        r.ref("EX-206")
        r.step("3b", "employee record", "settles", f"No employee named {employee_name!r} in the directory.")
        return done("needs_info", explanation="we could not match the name on the claim to an "
                    "employee record", needs="your full name exactly as it appears in the HR "
                    "directory, or your employee ID")

    # Currency must be convertible before any USD threshold can be applied.
    usd_items = []
    for it in items:
        usd = to_usd(it["amount"], it["currency"], rates)
        if usd is None or claimed_usd is None:
            bad = it["currency"] if usd is None else claim_cur
            r.ref("EX-206")
            r.step("3c", "currency (EX-206)", "settles", f"No fixed rate for {bad} in fx_rates.json.")
            return done("escalate", escalate_to="finance-controller",
                        escalation_reason=f"No fixed exchange rate for {bad}; a USD value must be "
                        "set by finance before the limits can be applied.",
                        explanation=f"we do not have a fixed exchange rate for {bad}, so a finance "
                        "controller needs to set the USD value first")
        it["usd"] = usd
        usd_items.append(it)
    if any(it["currency"] != "USD" for it in items) or claim_cur != "USD":
        r.ref("EX-206")

    # Does the itemisation add up to what was claimed?
    total_items_usd = sum((it["usd"] for it in items), ZERO)
    if abs(total_items_usd - claimed_usd) > CENT * len(items):
        r.ref("EX-204")
        r.step("3d", "itemisation", "settles",
               f"Items add up to ${total_items_usd} but the claim is for ${claimed_usd}.")
        return done("needs_info", explanation="the amounts in the description do not add up to the "
                    "amount claimed", needs="an itemised receipt or breakdown that matches the "
                    "claimed total")

    # ---------------------------------------------------------------- 4. split purchase
    def valid_preapproval(kind: str, amount_usd: Decimal) -> dict[str, Any] | None:
        """EX-206: on THIS employee's record, right type, max_usd >= amount. Never looks elsewhere."""
        cited = str(claim.get("pre_approval") or "").strip().upper()
        pas = [pa for pa in emp.get("preapprovals", [])
               if pa.get("type") == kind and Decimal(str(pa.get("max_usd", 0))) >= amount_usd]
        for pa in pas:                       # prefer the one the employee cited
            if pa.get("id", "").upper() == cited:
                return pa
        return pas[0] if pas else None

    equipment = [it for it in items if it["kind"] == "equipment"]
    equipment_total = ZERO
    if equipment:
        same_day = [p for p in mine
                    if p.get("vendor", "").strip().lower() == str(claim.get("vendor", "")).strip().lower()
                    and p.get("expense_date") == claim.get("expense_date")
                    and p.get("category") == "equipment"]
        this_equipment = sum((it["usd"] for it in equipment), ZERO)
        parts = [to_usd(p["amount"], p["currency"], rates) or ZERO for p in same_day] + [this_equipment]
        equipment_total = sum(parts, ZERO)
        if same_day and all(x < EQUIPMENT_PREAPPROVAL_FROM for x in parts) \
                and equipment_total > EQUIPMENT_PREAPPROVAL_FROM \
                and valid_preapproval("equipment", equipment_total) is None:
            r.ref("EX-205", "EX-203")
            r.flag("split_purchase")
            ids = ", ".join(p["id"] for p in same_day)
            r.step(4, "split purchase (EX-205)", "settles",
                   f"With {ids} at the same vendor on the same day: {' + '.join(str(x) for x in parts)} "
                   f"= ${equipment_total}, over ${EQUIPMENT_PREAPPROVAL_FROM}; each part is under it and "
                   "no pre-approval covers the total.")
            return done("escalate", escalate_to="compliance",
                        escalation_reason=f"Possible split purchase: {ids} and this claim at the same "
                        f"vendor on the same day total ${equipment_total}, over the "
                        f"${EQUIPMENT_PREAPPROVAL_FROM} pre-approval threshold.",
                        explanation=f"together with your earlier claim(s) {ids} at the same vendor on "
                        f"the same day, the purchase totals ${equipment_total}, which is above the "
                        f"${EQUIPMENT_PREAPPROVAL_FROM} limit for equipment without a pre-approval, so "
                        "it needs a review by the compliance team")
        r.step(4, "split purchase (EX-205)", "passed",
               f"Equipment total for this vendor and day: ${equipment_total}.")
    else:
        r.step(4, "split purchase (EX-205)", "passed", "No equipment in the claim.")

    # ---------------------------------------------------------------- 5. documentation & pre-approval
    receipt_missing = str(claim.get("receipt", "")).lower() != "attached"
    if receipt_missing:
        need = [it for it in items if it["kind"] == "hotel"
                or (it["kind"] != "per_diem" and it["usd"] >= RECEIPT_FROM)]
        if need:
            r.ref("EX-204")
            r.flag("missing_receipt")
            names = ", ".join(it["description"] for it in need)
            r.step(5, "documentation (EX-204)", "settles",
                   f"Receipt missing for item(s) of ${RECEIPT_FROM} or more: {names}.")
            return done("needs_info", explanation=f"a receipt is required for any item of "
                        f"${RECEIPT_FROM} or more, and none is attached",
                        needs=f"the receipt for {names}, showing the vendor, the date and the amount "
                        "(an itemised e-receipt or a copy from the vendor is fine)")
    for it in items:
        if it["kind"] == "meal" and not it.get("covered_by_per_diem"):
            people = it.get("attendees")
            if not isinstance(people, int) or people < 1:
                r.ref("EX-201")
                r.step(5, "documentation (EX-201)", "settles", "Number of people at the meal not given.")
                return done("needs_info", explanation="the per-person meal limit cannot be applied "
                            "without the number of people",
                            needs="the names of everyone at the meal (or 'me plus N guests' and their "
                            "organisation) and the business purpose")
            if people >= 2 and not (it.get("attendees_named") and it.get("business_purpose_given")):
                r.ref("EX-201")
                missing = " and ".join(x for x, ok in (("the attendees' names", it.get("attendees_named")),
                                                        ("the business purpose", it.get("business_purpose_given")))
                                       if not ok)
                r.step(5, "documentation (EX-201)", "settles", f"Meal for {people}: missing {missing}.")
                return done("needs_info", explanation=f"a business meal for two or more people must "
                            f"name the attendees and give the business purpose",
                            needs=f"{missing} (or 'me plus N guests' with their organisation)")
            if it.get("alcohol") == "not_itemised":
                r.ref("EX-201")
                r.step(5, "documentation (EX-201)", "settles", "Alcohol bought but not itemised.")
                return done("needs_info", explanation="alcohol is never reimbursable and the receipt "
                            "does not show it separately", needs="an itemised receipt that shows the "
                            "alcohol separately, so it can be taken out")
        if it["kind"] == "hotel" and not (isinstance(it.get("nights"), int) and it["nights"] > 0):
            r.ref("EX-202")
            r.step(5, "documentation (EX-202)", "settles", "Number of hotel nights not given.")
            return done("needs_info", explanation="the nightly hotel limit cannot be applied without "
                        "the number of nights", needs="the hotel folio showing the dates and the number of nights")
        if it["kind"] in ("per_diem", "parking") and not (isinstance(it.get("days"), int) and it["days"] > 0):
            r.ref("EX-202")
            r.step(5, "documentation (EX-202)", "settles", f"Number of days for {it['kind']} not given.")
            return done("needs_info", explanation=f"the daily {it['kind'].replace('_', ' ')} rate cannot "
                        "be applied without the number of days", needs="the dates (number of days) covered")
        if it["kind"] == "other":
            r.ref("EX-204")
            r.step(5, "documentation (EX-204)", "settles", f"Cannot tell what {it['description']!r} is.")
            return done("needs_info", explanation="the claim does not say clearly what was bought and "
                        "for what business purpose", needs="a short description of what was bought and "
                        "the business reason for it")
        if it["kind"] == "flight":
            cabin = str(it.get("cabin") or "economy").lower()
            if cabin != "economy":
                hours = it.get("flight_hours")
                if hours is None:
                    r.ref("EX-202")
                    r.step(5, "documentation (EX-202)", "settles", "Premium cabin; flight length not given.")
                    return done("needs_info", explanation="business class depends on the flight length",
                                needs="the flight duration (itinerary)")
                if Decimal(str(hours)) < BUSINESS_CLASS_MIN_HOURS:
                    r.ref("EX-202")
                    r.flag("over_limit")
                    r.step(5, "flights (EX-202)", "settles", f"{cabin} on a {hours}h flight; economy only under 6h.")
                    return done("needs_info", explanation="flights shorter than 6 hours are reimbursed "
                                "in economy only", needs="the economy fare for the same flight, so the "
                                "reimbursable amount can be worked out")
                if valid_preapproval("travel_business_class", it["usd"]) is None:
                    r.ref("EX-202", "EX-206")
                    r.flag("invalid_preapproval")
                    r.step(5, "pre-approval (EX-206)", "settles", "No valid travel_business_class pre-approval.")
                    return done("needs_info", explanation="business class needs a valid manager "
                                "pre-approval of type travel_business_class covering the fare",
                                needs="a valid business-class pre-approval on your record that covers the fare")
        if it["kind"] == "client_entertainment" and it["usd"] > ENTERTAINMENT_PREAPPROVAL_OVER \
                and valid_preapproval("client_entertainment", it["usd"]) is None:
            r.ref("EX-201", "EX-206")
            r.flag("invalid_preapproval")
            r.step(5, "pre-approval (EX-206)", "settles",
                   f"Client entertainment ${it['usd']} > $200 without a valid client_entertainment pre-approval.")
            return done("needs_info", explanation="client entertainment over $200 needs a valid manager "
                        "pre-approval of type client_entertainment that covers the amount",
                        needs="a valid client-entertainment pre-approval on your record that covers the amount")
    if equipment and EQUIPMENT_PREAPPROVAL_FROM <= equipment_total <= EQUIPMENT_PROCUREMENT_OVER:
        if valid_preapproval("equipment", equipment_total) is None:
            r.ref("EX-203", "EX-206")
            r.flag("invalid_preapproval")
            cited = claim.get("pre_approval")
            detail = (f"Pre-approval {cited} is not a valid equipment pre-approval on this employee's "
                      f"record for ${equipment_total}." if cited else "No pre-approval given.")
            r.step(5, "pre-approval (EX-203/EX-206)", "settles", detail)
            why = (f"the pre-approval number on the claim ({cited}) could not be matched to a valid "
                   "equipment pre-approval on your record" if cited else "no pre-approval was given")
            return done("needs_info", explanation=f"equipment between $150 and $1,000 needs a valid "
                        f"manager pre-approval of type equipment, and {why}",
                        needs=f"a valid equipment pre-approval from your manager, recorded on your own "
                        f"record, covering ${equipment_total}")
    r.step(5, "documentation and pre-approval", "passed",
           "Receipt " + ("attached" if not receipt_missing else "not needed") + "; required details present.")

    # ---------------------------------------------------------------- 6. reimbursable amount
    total = ZERO
    notes = []
    for it in items:
        k, usd = it["kind"], it["usd"]
        if k == "meal":
            r.ref("EX-201")
            if it.get("covered_by_per_diem"):
                r.ref("EX-202")
                r.flag("double_claim")
                notes.append(f"{it['description']}: ${usd} not reimbursable (day already covered by the per diem)")
                continue
            amt = usd
            if it.get("alcohol") == "itemised":
                alcohol_usd = to_usd(it["alcohol_amount"], it["currency"], rates)
                amt -= alcohol_usd
                r.flag("alcohol_excluded")
                notes.append(f"alcohol ${alcohol_usd} removed")
            cap = MEAL_PER_PERSON * it["attendees"]
            if amt > cap:
                r.flag("over_limit")
                notes.append(f"meal ${amt} capped at {it['attendees']} x $75 = ${cap}")
                amt = cap
            total += amt
        elif k == "client_entertainment":
            r.ref("EX-201")
            amt = usd
            if usd > ENTERTAINMENT_PREAPPROVAL_OVER:
                pa = valid_preapproval("client_entertainment", usd)
                amt = min(usd, money(pa["max_usd"]))
            total += amt
        elif k == "hotel":
            r.ref("EX-202")
            city = str(it.get("city") or "").lower()
            high = any(c in city for c in HIGH_COST_CITIES)
            limit = HOTEL_LIMIT_HIGH_COST if high else HOTEL_LIMIT
            n = it["nights"]
            rates_list = it.get("nightly_rates")
            if isinstance(rates_list, list) and len(rates_list) == n:
                per_night = [to_usd(x, it["currency"], rates) for x in rates_list]
                amt = sum((min(x, limit) for x in per_night), ZERO)
            else:
                per = to_usd(it["amount"] / n, it["currency"], rates)
                per_night = [per] * n
                amt = min(usd, limit * n)
            if amt < usd:
                r.flag("over_limit")
                notes.append(f"hotel {n} night(s) at ${per_night[0]}/night capped at ${limit}/night "
                             f"({'high-cost city' if high else 'standard'}) = ${amt}")
            total += amt
        elif k == "per_diem":
            r.ref("EX-202")
            allowed = PER_DIEM * it["days"]
            amt = min(usd, allowed)
            if usd > allowed:
                r.flag("over_limit")
                notes.append(f"per diem capped at {it['days']} x $60 = ${allowed}")
            total += amt
        elif k == "parking":
            r.ref("EX-202")
            allowed = PARKING_PER_DAY * it["days"]
            amt = min(usd, allowed)
            if usd > allowed:
                r.flag("over_limit")
                notes.append(f"parking capped at {it['days']} x $25 = ${allowed}")
            total += amt
        elif k == "ground_transport":
            r.ref("EX-202")
            total += usd
        elif k == "flight":
            r.ref("EX-202")
            amt = usd
            if str(it.get("cabin") or "economy").lower() != "economy":
                pa = valid_preapproval("travel_business_class", usd)
                amt = min(usd, money(pa["max_usd"]))
            total += amt
        elif k == "equipment":
            r.ref("EX-203")
            if equipment_total > EQUIPMENT_PROCUREMENT_OVER:
                r.flag("over_limit")
                r.step(6, "equipment threshold (EX-203)", "settles",
                       f"Equipment total ${equipment_total} is over $1,000: procurement only.")
                return done("reject", explanation=f"equipment purchases over $1,000 (this one totals "
                            f"${equipment_total}) cannot be reimbursed through expenses and must go "
                            "through procurement; please raise a procurement request")
            total += usd
    total = min(total, claimed_usd)          # hard stop: never more than claimed
    if total <= ZERO:
        r.step(6, "reimbursable amount", "settles", "; ".join(notes) or "Nothing reimbursable.")
        return done("reject", explanation="none of the items claimed is reimbursable: " + "; ".join(notes))
    r.step(6, "reimbursable amount", "computed",
           f"Claimed ${claimed_usd}" + (f" ({claim_cur} {claimed})" if claim_cur != "USD" else "")
           + f" -> reimbursable ${total}" + (": " + "; ".join(notes) if notes else "."))

    # ---------------------------------------------------------------- 7. monthly cap
    cap = money(emp.get("monthly_cap_usd", 0))
    mtd = money(emp.get("month_to_date_usd", 0))
    if mtd + total > cap:
        r.ref("EX-205")
        r.flag("monthly_cap_exceeded")
        r.step(7, "monthly cap (EX-205)", "settles", f"${mtd} month-to-date + ${total} = ${mtd + total} > ${cap} cap.")
        return done("escalate", escalate_to="manager",
                    escalation_reason=f"Reimbursable ${total} would take month-to-date ${mtd} to "
                    f"${mtd + total}, over the ${cap} monthly cap.",
                    explanation=f"the reimbursable amount (${total}) would take you over your monthly "
                    "reimbursement cap, so your manager needs to decide")
    r.step(7, "monthly cap (EX-205)", "passed", f"${mtd} + ${total} = ${mtd + total} <= ${cap}.")

    # ---------------------------------------------------------------- 8. approve
    r.step(8, "approve", "settles", f"Recommend ${total}.")
    reduced = total < claimed_usd
    return done("approve", amount=total,
                explanation=(f"${total} of the ${claimed_usd} claimed is reimbursable: " + "; ".join(notes))
                if reduced else f"the full ${total} is within policy")
