"""Cost efficiency as an evaluated dimension: one session's cost, scored against its outcome.

This is the Lambda behind a **code-based AgentCore custom evaluator** at ``SESSION``
level. The service calls it with the session's spans and this function answers with a
label, a value and an explanation — the response shape documented at
https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/code-based-evaluators.html

    input   {"evaluationInput": {"sessionSpans": [ ... ]},
             "evaluationReferenceInputs": [ ... ], ...}
    answer  {"label": "Efficient", "value": 1.401, "explanation": "..."}
    or      {"errorCode": "VALIDATION_FAILED", "errorMessage": "..."}

**Why a dollar figure is not the metric.** A cheap session that produced nothing is not
efficient, and an expensive one that delivered the memo may be the best money the fleet
spent. So the score is the outcome divided by the cost ratio, and the label names which of
the four quadrants the session landed in. The pair that makes the point, from one measured
window: a session at 0.514596 USD that succeeded sits beside one at 0.526079 USD that
failed — 2.2% apart in cost, opposite verdicts — and no dollar column can rank them.

Three properties this file holds to, each for a reason:

* **It computes no price.** Every figure is read from ``aws.cost.total``, which the service
  enriched onto the span. There is no rate table here and there must not be one.
* **Money is ``Decimal`` over ``str(value)``,** never float. 158 binary-rounded addends is
  how a session total stops matching the console's.
* **It is a pure function of its input,** with no AWS call, no network and no clock. So it
  is the same code in process and in the Lambda, and the
  zip carries this one file (``deploy/artifacts.py``, ``include_shared=False``).

The attribute keys below are the same strings ``agents/common/contract.py`` defines, spelled
again rather than imported because this file ships alone in its zip.
``python3 -m efficiency --score-locally`` runs this same scoring in process, so the two
cannot drift.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# Read-only, service-written. See
# https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/acv-pass-required-attributes.html
COST_TOTAL_KEY = "aws.cost.total"
COST_CURRENCY_KEY = "aws.cost.currency"
INFERENCE_INPUT_COST_KEY = "aws.cost.inference.token.input"
INFERENCE_OUTPUT_COST_KEY = "aws.cost.inference.token.output"
SESSION_ID_KEY = "session.id"
INPUT_TOKENS_KEY = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS_KEY = "gen_ai.usage.output_tokens"

# The two figures the evaluator cannot derive from one session's spans, and the two
# channels they can arrive on: a reference input per session, or the function's own
# environment. See ``resolve_baseline``.
BASELINE_ENV_VAR = "COST_EFFICIENCY_BASELINE_USD"
TOLERANCE_ENV_VAR = "COST_EFFICIENCY_TOLERANCE"

# Up to half again the baseline still counts as "at baseline". A tolerance has a defensible
# default; a baseline does not, which is why one is defaulted here and the other is refused.
DEFAULT_TOLERANCE = Decimal("1.5")

# A near-zero session cost would otherwise produce an unbounded score. 2.0 reads as "twice
# as efficient as baseline" and is enough for an alarm threshold.
VALUE_CAP = Decimal("2.0")

# Three decimals, because the value is a ratio read by a human and by a CloudWatch alarm,
# not an amount of money.
VALUE_PLACES = Decimal("0.001")

# Six decimals for every amount of money that is PRINTED, which is the precision the cost
# attributes themselves carry (`"aws.cost.total": 0.102234`) and the precision the console
# shows. The sum stays exact — Decimal addition of floats-as-strings accumulates real
# digits, and one measured session summed to 0.06999156824788499939 — so this is a display
# rule and only a display rule. Without it the explanation reports a session cost in
# twenty significant figures, which is both unreadable and impossible to compare with the
# console.
MONEY_PLACES = Decimal("0.000001")

LABEL_EFFICIENT = "Efficient"
LABEL_COSTLY_SUCCESS = "Costly success"
LABEL_CHEAP_FAILURE = "Cheap failure"
LABEL_WASTED_SPEND = "Wasted spend"
# No ``value`` accompanies this one, deliberately: a session whose outcome evaluator
# errored has no efficiency to report, and a 0.0 would be a datapoint claiming the session
# achieved nothing. An absent datapoint is the honest answer.
LABEL_UNSCORED = "Unscored"

LABELS = (LABEL_EFFICIENT, LABEL_COSTLY_SUCCESS, LABEL_CHEAP_FAILURE, LABEL_WASTED_SPEND,
          LABEL_UNSCORED)

# The one error code the public page shows. Every refusal uses it and puts the distinction
# in ``errorMessage``: inventing a vocabulary of codes would publish a contract the service
# has not documented.
ERROR_CODE = "VALIDATION_FAILED"

# Why the excluded-spans line exists at all, carried in the explanation so the omission is
# never silent. Measured: 26 of 26 priced Gateway spans in one window carried no
# session.id, on span attributes or resource attributes, and they were the only priced
# spans in that window without one.
EXCLUSION_REASON = ("priced spans carrying no session.id, which roll-up by session.id "
                    "cannot attribute to a session; Gateway spans are the measured case")


class EvaluatorError(Exception):
    """An input this evaluator refuses to score, with the message the caller receives."""


# --------------------------------------------------------------------------------------
# Reading a span record
# --------------------------------------------------------------------------------------


def span_attributes(record) -> dict:
    """One span's own attributes. This is where every cost attribute is."""
    attributes = (record or {}).get("attributes")
    return attributes if isinstance(attributes, dict) else {}


def resource_attributes(record) -> dict:
    """One span's resource attributes, under either spelling the stream uses.

    Read as well as the span's own, and the reason is a retracted finding: a key reported
    absent from one of the two locations without the other being read was wrong. Nothing
    this evaluator sums is here, and checking is how that stays a fact rather than a memory.
    """
    resource = (record or {}).get("resource")
    if isinstance(resource, dict) and isinstance(resource.get("attributes"), dict):
        return resource["attributes"]
    fallback = (record or {}).get("resourceAttributes")
    return fallback if isinstance(fallback, dict) else {}


def attribute(record, key, default=None):
    """A key from the span, falling back to its resource attributes."""
    attributes = span_attributes(record)
    if key in attributes:
        return attributes[key]
    return resource_attributes(record).get(key, default)


def session_spans(event) -> list:
    """``evaluationInput.sessionSpans``, or an EvaluatorError naming the member."""
    spans = ((event or {}).get("evaluationInput") or {}).get("sessionSpans")
    if not isinstance(spans, list) or not spans:
        raise EvaluatorError(
            "evaluationInput.sessionSpans carried no span, so there is no cost to sum. "
            "A session-level evaluator is called with the session's spans; an empty list "
            "means the caller's download found none for this session."
        )
    return [record for record in spans if isinstance(record, dict)]


def money(value) -> Decimal:
    """A cost attribute as Decimal, via ``str`` so no binary rounding is inherited."""
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise EvaluatorError(
            f"{value!r} is on a span as a cost but is not a number, so the session total "
            f"would be wrong rather than missing."
        ) from exc


def is_priced(record) -> bool:
    return span_attributes(record).get(COST_TOTAL_KEY) is not None


def is_inference(record) -> bool:
    """Priced by tokens, which is what makes a span part of the inference subtotal.

    The selector is the itemised token-cost attribute rather than the span name, so the
    subtotal does not depend on a model id appearing in ``chat <model-id>``.
    """
    return span_attributes(record).get(INFERENCE_INPUT_COST_KEY) is not None


def whole(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------------------
# The roll-up
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rollup:
    """What one session's spans add up to, and what was left out of the total."""

    session_id: str
    currency: str
    spans: int
    priced_spans: int
    cost: Decimal
    inference_cost: Decimal
    input_tokens: int
    output_tokens: int
    excluded_spans: int
    excluded_cost: Decimal

    @property
    def inference_share(self) -> Decimal:
        """Inference as a fraction of session cost, or 0 when the session cost nothing."""
        if self.cost == 0:
            return Decimal(0)
        return self.inference_cost / self.cost


def session_id_from(records, reference_session_id: str = "") -> str:
    """Which session these spans are, refusing rather than guessing when it is ambiguous.

    A session-level evaluator is called per session, so one id is the normal case. More
    than one means the caller's span download mixed two sessions, and summing both would
    report a number under one session's name that belongs to two.
    """
    found = []
    for record in records:
        value = attribute(record, SESSION_ID_KEY)
        if value and str(value) not in found:
            found.append(str(value))
    if reference_session_id and reference_session_id in found:
        return reference_session_id
    if not found:
        raise EvaluatorError(
            f"no span carried {SESSION_ID_KEY}, so there is no session to roll cost up "
            f"to. Cost attribution is by {SESSION_ID_KEY}: every AgentCore resource in a "
            f"session must stamp it."
        )
    if len(found) > 1:
        raise EvaluatorError(
            f"the spans carried {len(found)} distinct {SESSION_ID_KEY} values "
            f"({', '.join(sorted(found)[:4])}...), so a single session total would be a "
            f"sum over more than one session. Pass one session's spans per call."
        )
    return found[0]


def roll_up(records, session_id: str) -> Rollup:
    """Sum ``aws.cost.total`` for one session, and count what was excluded from it.

    The excluded set is every priced span carrying no ``session.id``. It is counted and
    totalled rather than dropped, because a per-session figure that silently loses a
    primitive is the defect this evaluator exists to catch.
    """
    cost = Decimal(0)
    inference_cost = Decimal(0)
    excluded_cost = Decimal(0)
    priced_spans = 0
    excluded_spans = 0
    input_tokens = 0
    output_tokens = 0
    currencies = []
    mine = []
    for record in records:
        if str(attribute(record, SESSION_ID_KEY) or "") == session_id:
            mine.append(record)
        elif is_priced(record) and not attribute(record, SESSION_ID_KEY):
            excluded_spans += 1
            excluded_cost += money(span_attributes(record)[COST_TOTAL_KEY])
    for record in mine:
        attributes = span_attributes(record)
        if attributes.get(COST_TOTAL_KEY) is None:
            continue
        priced_spans += 1
        amount = money(attributes[COST_TOTAL_KEY])
        cost += amount
        unit = str(attributes.get(COST_CURRENCY_KEY) or "")
        if unit and unit not in currencies:
            currencies.append(unit)
        if is_inference(record):
            inference_cost += amount
            input_tokens += whole(attributes.get(INPUT_TOKENS_KEY))
            output_tokens += whole(attributes.get(OUTPUT_TOKENS_KEY))
    if len(currencies) > 1:
        raise EvaluatorError(
            f"the session's priced spans carried {len(currencies)} currencies "
            f"({', '.join(sorted(currencies))}), so their sum is not an amount of money. "
            f"Every priced span in one session is expected to carry the same "
            f"{COST_CURRENCY_KEY}."
        )
    return Rollup(
        session_id=session_id,
        currency=currencies[0] if currencies else "",
        spans=len(mine),
        priced_spans=priced_spans,
        cost=cost,
        inference_cost=inference_cost,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        excluded_spans=excluded_spans,
        excluded_cost=excluded_cost,
    )


# --------------------------------------------------------------------------------------
# The baseline and the outcome, which do not come from the spans
# --------------------------------------------------------------------------------------


def reference_session_id(event) -> str:
    """The session a reference input names, or ``""``.

    The caller's own statement of which session it is asking about, and the tie-breaker
    when a bundle carries more than one. It is only honoured if that session actually
    appears in the spans — see ``session_id_from`` — so a reference input naming a session
    whose spans were not passed is a refusal rather than a zero-cost result.
    """
    for entry in (event or {}).get("evaluationReferenceInputs") or []:
        if not isinstance(entry, dict):
            continue
        named = ((entry.get("context") or {}).get("spanContext") or {}).get("sessionId")
        if named:
            return str(named)
    return ""


def reference_document(event, session_id: str = "") -> dict:
    """The caller's per-session reference input, parsed, or ``{}``.

    The API offers exactly two channels into a code-based evaluator — the spans, and
    ``evaluationReferenceInputs`` — so a figure that is not on one session's spans has to
    arrive on the second. One ``assertions`` entry carries it as a compact JSON document:

        {"outcome_score": 1.0, "outcome_label": "Yes",
         "baseline_cost_usd": "0.081722", "tolerance": 1.5, "currency": "USD"}

    ``assertions`` rather than ``expectedResponse`` because this is what the session is
    expected to satisfy, where ``expectedResponse.text`` is the ground-truth answer text a
    comparison evaluator comes for; re-purposing that member would mislead a reader.
    """
    entries = (event or {}).get("evaluationReferenceInputs") or []
    chosen = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        context = ((entry.get("context") or {}).get("spanContext") or {})
        named = str(context.get("sessionId") or "")
        if session_id and named == session_id:
            chosen = entry
            break
        if not named and chosen is None:
            chosen = entry
    if chosen is None:
        return {}
    for assertion in chosen.get("assertions") or []:
        text = (assertion or {}).get("text")
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def resolve_baseline(reference: dict, environ=None) -> tuple:
    """``(baseline, tolerance)`` from the reference input, then from the environment.

    Refusing is the third branch and it is deliberate. An evaluator that invented a
    baseline would emit a label that looks like a verdict and means nothing, and the label
    is what an operator acts on. ``[efficiency].baseline_cost_usd`` fills the environment,
    which is also the path that keeps this evaluator usable in an online config, where no
    reference input is available.
    """
    environ = environ if environ is not None else os.environ
    raw = reference.get("baseline_cost_usd")
    if raw in (None, ""):
        raw = environ.get(BASELINE_ENV_VAR, "")
    if raw in (None, ""):
        raise EvaluatorError(
            f"no baseline cost was supplied, so there is nothing to score this session's "
            f"cost against. Pass baseline_cost_usd in the reference input's assertion, or "
            f"set {BASELINE_ENV_VAR} on this function "
            f"([efficiency].baseline_cost_usd in the deployer's config). This evaluator "
            f"refuses to invent one: a label computed against a made-up ruler reads as a "
            f"verdict and carries no information."
        )
    baseline = money(raw)
    if baseline <= 0:
        raise EvaluatorError(
            f"the baseline cost is {baseline}, so the cost ratio is undefined. A baseline "
            f"is the median cost of comparable sessions that succeeded and is therefore "
            f"positive."
        )
    tolerance_raw = reference.get("tolerance")
    if tolerance_raw in (None, ""):
        tolerance_raw = environ.get(TOLERANCE_ENV_VAR, "")
    tolerance = money(tolerance_raw) if tolerance_raw not in (None, "") else DEFAULT_TOLERANCE
    if tolerance <= 0:
        raise EvaluatorError(
            f"the tolerance is {tolerance}; it multiplies the baseline, so it is positive."
        )
    return baseline, tolerance


def resolve_outcome(reference: dict) -> tuple:
    """``(score, label)`` for the session's outcome, or ``(None, "")`` when it has none.

    ``Builtin.GoalSuccessRate`` is binary today — the observed label vocabulary is exactly
    ``Yes`` -> 1.0 and ``No`` -> 0.0 — but the score stays a multiplier rather than a
    boolean so a graded quality evaluator can be substituted without changing the formula.
    """
    raw = reference.get("outcome_score")
    label = str(reference.get("outcome_label") or "")
    if raw in (None, ""):
        return None, label
    score = money(raw)
    if score < 0:
        raise EvaluatorError(
            f"the outcome score is {score}; it is a multiplier on achieved goal and is "
            f"therefore not negative."
        )
    return score, label


# --------------------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------------------


def verdict(outcome_score, cost: Decimal, baseline: Decimal, tolerance: Decimal) -> tuple:
    """``(value, label)`` — goal achieved per unit of baseline cost, and its quadrant.

    ``value`` is 1.0 when a session succeeded at exactly baseline cost, 0.5 when it
    succeeded at twice baseline, and 0.0 for every failure however cheap. A failure has no
    efficiency to score, and ``value`` is the figure a CloudWatch alarm reads, where a
    monotone 0..2 scale is usable. The triage information is not lost — it is the
    difference between ``Cheap failure`` and ``Wasted spend``, which is what an operator
    acts on.
    """
    ratio = cost / baseline
    if outcome_score is None:
        return None, LABEL_UNSCORED
    at_baseline = ratio <= tolerance
    if outcome_score == 0:
        return Decimal(0), LABEL_CHEAP_FAILURE if at_baseline else LABEL_WASTED_SPEND
    scored = VALUE_CAP if ratio == 0 else min(VALUE_CAP, outcome_score / ratio)
    return scored, LABEL_EFFICIENT if at_baseline else LABEL_COSTLY_SUCCESS


def cost_ratio(cost: Decimal, baseline: Decimal) -> Decimal:
    return cost / baseline


def decimal_text(value: Decimal) -> str:
    """A Decimal as a plain string, never in scientific notation.

    Used where the exact value is what matters — the baseline a reference input carries,
    so the ruler travels without a rounding.
    """
    return format(Decimal(value).normalize(), "f")


def money_text(value) -> str:
    """An amount of money for a human to read: six decimal places, exactly.

    See ``MONEY_PLACES``. Fixed width rather than stripped of trailing zeros, so a column
    of these lines up and a figure can be compared with the console's digit for digit.
    """
    return format(Decimal(value).quantize(MONEY_PLACES), "f")


def quantise(value: Decimal) -> Decimal:
    return Decimal(value).quantize(VALUE_PLACES)


def explain(rollup: Rollup, baseline: Decimal, tolerance: Decimal, outcome_score,
            outcome_label: str, value, label: str) -> str:
    """The arithmetic in words, so the console shows the figures and not only the verdict.

    Every number a reader would need to check this result against the console's session
    total is in here, including the span counts: ``sessionSpans`` is documented as
    truncated above 6 MB, and a truncated input has to be visible in the result rather
    than silently producing a low cost.
    """
    unit = rollup.currency or "USD"
    ratio = cost_ratio(rollup.cost, baseline)
    parts = [
        f"Session {rollup.session_id} cost {money_text(rollup.cost)} {unit}, summed from "
        f"{COST_TOTAL_KEY} over {rollup.priced_spans} priced span(s) of {rollup.spans} "
        f"read.",
        f"Inference was {money_text(rollup.inference_cost)} {unit}, "
        f"{format(rollup.inference_share * 100, '.1f')}% of the session, over "
        f"{rollup.input_tokens} input and {rollup.output_tokens} output tokens; the rest "
        f"is the primitives the session held.",
        f"Against a baseline of {money_text(baseline)} {unit} the cost ratio is "
        f"{format(ratio, '.2f')}x, and the tolerance is {decimal_text(tolerance)}x.",
    ]
    if value is None:
        parts.append(
            f"No outcome score was supplied for this session, so there is no efficiency to "
            f"report and no value is returned: {label}. A zero here would claim the "
            f"session achieved nothing, which is a different finding from not knowing."
        )
    else:
        named = f"{outcome_label} " if outcome_label else ""
        parts.append(
            f"Its outcome score is {named}{decimal_text(outcome_score)}, so "
            f"value = outcome / cost ratio = {decimal_text(quantise(value))} "
            f"(capped at {decimal_text(VALUE_CAP)}): {label}."
        )
    if rollup.excluded_spans:
        parts.append(
            f"Excluded from the total: {rollup.excluded_spans} span(s) worth "
            f"{money_text(rollup.excluded_cost)} {unit} — {EXCLUSION_REASON}."
        )
    else:
        parts.append(f"Nothing was excluded: every priced span read carried "
                     f"{SESSION_ID_KEY}.")
    parts.append("Cost is an AWS estimate from public list rates, not an invoice.")
    return " ".join(parts)


def evaluate(event, environ=None) -> dict:
    """The whole evaluator as one pure function, raising ``EvaluatorError`` on a refusal."""
    records = session_spans(event)
    session_id = session_id_from(records, reference_session_id(event))
    reference = reference_document(event, session_id)
    rollup = roll_up(records, session_id)
    baseline, tolerance = resolve_baseline(reference, environ)
    outcome_score, outcome_label = resolve_outcome(reference)
    value, label = verdict(outcome_score, rollup.cost, baseline, tolerance)
    answer = {
        "label": label,
        "explanation": explain(rollup, baseline, tolerance, outcome_score, outcome_label,
                               value, label),
    }
    if value is not None:
        # float at the boundary and nowhere earlier: the response is JSON, which has no
        # Decimal, and a ratio quantised to three places survives the conversion exactly.
        answer["value"] = float(quantise(value))
    return answer


def handler(event, _context=None):
    """One invocation. Every refusal is the documented error response, never a traceback."""
    try:
        return evaluate(event)
    except EvaluatorError as exc:
        return {"errorCode": ERROR_CODE, "errorMessage": str(exc)}
