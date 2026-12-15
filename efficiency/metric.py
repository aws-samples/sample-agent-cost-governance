"""The cohort arithmetic: the baseline, cost per successful session, and the join.

The per-session score is **not** redefined here. Every scoring function is imported from
``tools.cost_efficiency.handler`` — the evaluator's own Lambda — so the figure this runner
prints and the figure the service returns come from one definition. What this module adds
is the two things one session's spans cannot answer:

* **the baseline**, which is a property of the cohort, not of a session; and
* **cost per successful session**, which is the public documentation's first recommendation
  for reading cost against outcomes and only means anything over a set:
  https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/acv-read-cost-against-outcomes.html
  "Divide an agent's cost by the number of tasks that succeeded, rather than by all
  attempts, so failed and retried work is not hidden."
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal

from efficiency import spans as spans_module
from tools.cost_efficiency import handler as evaluator

# Where a row's label came from, so the report never shows a service verdict and a locally
# computed one in the same column without saying which is which.
SOURCE_EVALUATOR = "evaluator"
SOURCE_LOCAL = "local"
SOURCE_SETTLING = "settling"
SOURCE_ERROR = "error"

CURRENCY_FALLBACK = "USD"


@dataclass
class SessionResult:
    """One row of the report."""

    session_id: str
    rollup: object
    outcome: object = None
    value: object = None
    label: str = ""
    explanation: str = ""
    source: str = SOURCE_LOCAL
    newest_epoch: float = 0.0
    errors: tuple = ()

    @property
    def succeeded(self) -> bool:
        return self.outcome is not None and self.outcome.score > 0

    @property
    def scored(self) -> bool:
        return self.outcome is not None


@dataclass
class Cohort:
    """Every session in one window, and the ruler its labels were measured with."""

    sessions: list = field(default_factory=list)
    baseline: Decimal = Decimal(0)
    tolerance: Decimal = Decimal(0)
    baseline_source: str = ""
    currency: str = CURRENCY_FALLBACK

    @property
    def total_cost(self) -> Decimal:
        return sum((result.rollup.cost for result in self.sessions), Decimal(0))

    @property
    def successful(self) -> int:
        return len([result for result in self.sessions if result.succeeded])

    @property
    def scored(self) -> int:
        return len([result for result in self.sessions if result.scored])

    @property
    def excluded_spans(self) -> int:
        """Priced spans with no ``session.id``, counted once rather than once per session.

        They are carried into every session's bundle so the evaluator can report them, so
        summing the per-session counts would multiply them by the cohort size.
        """
        return max((result.rollup.excluded_spans for result in self.sessions), default=0)

    @property
    def excluded_cost(self) -> Decimal:
        return max((result.rollup.excluded_cost for result in self.sessions),
                   default=Decimal(0))

    @property
    def cost_per_successful_session(self):
        """Total cohort cost divided by the sessions that succeeded, or ``None``.

        ``None`` rather than zero when nothing succeeded: a cohort with no success has no
        cost per success, and printing 0 would read as "free".
        """
        if not self.successful:
            return None
        return self.total_cost / self.successful

    @property
    def average_session_cost(self):
        if not self.sessions:
            return None
        return self.total_cost / len(self.sessions)


def median(values) -> Decimal:
    """The middle value, averaging the two middle ones for an even count."""
    ordered = sorted(values)
    if not ordered:
        return Decimal(0)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def baseline_from(results) -> Decimal:
    """The median cost of the sessions that succeeded, or ``Decimal(0)`` when none did.

    Median rather than mean because the distribution is long-tailed and the mean is dragged
    by the tail; successful-only because the baseline should describe what the work costs
    when it goes right. ``Decimal(0)`` is returned rather than guessed at, and the caller
    decides what to do about it — ``__main__`` falls back to the configured baseline and
    says so, which is what keeps the ruler visible.
    """
    costs = [result.rollup.cost for result in results
             if result.outcome is not None and result.outcome.score > 0]
    return median(costs)


def reference_input(session_id: str, outcome, baseline: Decimal, tolerance: Decimal,
                    currency: str = CURRENCY_FALLBACK) -> dict:
    """One ``EvaluationReferenceInput`` carrying everything the session's spans cannot.

    ``assertions`` rather than ``expectedResponse``: this is what the session is expected
    to satisfy, where ``expectedResponse.text`` is the ground-truth answer text a
    comparison evaluator comes for. The payload is one compact JSON document, which is the
    shape ``tools/cost_efficiency/handler.py::reference_document`` parses.
    """
    body = {
        "baseline_cost_usd": evaluator.decimal_text(baseline),
        "tolerance": evaluator.decimal_text(tolerance),
        "currency": currency,
    }
    if outcome is not None:
        body["outcome_score"] = evaluator.decimal_text(outcome.score)
        body["outcome_label"] = outcome.label
    return {
        "context": {"spanContext": {"sessionId": session_id}},
        "assertions": [{"text": json.dumps(body, sort_keys=True)}],
    }


def score_locally(rollup, outcome, baseline: Decimal, tolerance: Decimal) -> tuple:
    """``(value, label, explanation)`` from the evaluator's own functions.

    Used for the dry-run and ``--score-locally`` paths, and for the cohort figures. It is
    the same code the Lambda runs, which is the point of importing it rather than
    reimplementing the ratio here.
    """
    score = outcome.score if outcome is not None else None
    value, label = evaluator.verdict(score, rollup.cost, baseline, tolerance)
    explanation = evaluator.explain(rollup, baseline, tolerance, score,
                                    outcome.label if outcome is not None else "",
                                    value, label)
    return value, label, explanation


def build(bundles: dict, outcomes: dict, errors: dict, *, baseline: Decimal,
          tolerance: Decimal, settle_seconds: int, now=None) -> Cohort:
    """Roll every session up and score it locally. Makes no AWS call.

    This is the whole report minus the ``Evaluate`` calls: ``__main__`` runs this first,
    because the baseline is a cohort figure and the reference input each ``Evaluate`` call
    carries cannot be built until it is known.
    """
    results = []
    for session_id in sorted(bundles):
        events = bundles[session_id]
        # Timed on the session's OWN spans: the bundle also carries the window's
        # unattributed priced spans, and one late Gateway span must not make every session
        # in the window look unsettled.
        mine = spans_module.own(events, session_id)
        newest = spans_module.newest_epoch(mine)
        try:
            rollup = evaluator.roll_up(spans_module.records(events), session_id)
        except evaluator.EvaluatorError as exc:
            results.append(SessionResult(session_id=session_id, rollup=_empty_rollup(
                session_id), label="", explanation=str(exc), source=SOURCE_ERROR,
                newest_epoch=newest, errors=tuple(errors.get(session_id, ()))))
            continue
        result = SessionResult(
            session_id=session_id, rollup=rollup, outcome=outcomes.get(session_id),
            newest_epoch=newest, errors=tuple(errors.get(session_id, ())))
        if spans_module.settling(mine, settle_seconds, now=now):
            result.source = SOURCE_SETTLING
            result.label = ""
            result.explanation = (
                f"not scored: the newest span for this session is younger than "
                f"{settle_seconds}s. Runtime compute is written after the agent's machine "
                f"stops and arrives 15 to 35 minutes after the session ends, so a figure "
                f"read now would be wrong rather than incomplete.")
        else:
            value, label, explanation = score_locally(rollup, result.outcome, baseline,
                                                      tolerance)
            result.value, result.label, result.explanation = value, label, explanation
        results.append(result)
    currency = next((result.rollup.currency for result in results
                     if getattr(result.rollup, "currency", "")), CURRENCY_FALLBACK)
    return Cohort(sessions=results, baseline=baseline, tolerance=tolerance,
                  currency=currency)


def rescore(cohort: Cohort, baseline: Decimal, tolerance: Decimal) -> Cohort:
    """The same cohort against a different ruler, for the second pass over a derived baseline."""
    for result in cohort.sessions:
        if result.source in (SOURCE_SETTLING, SOURCE_ERROR):
            continue
        value, label, explanation = score_locally(result.rollup, result.outcome, baseline,
                                                  tolerance)
        result.value, result.label, result.explanation = value, label, explanation
    cohort.baseline = baseline
    cohort.tolerance = tolerance
    return cohort


def _empty_rollup(session_id: str):
    return evaluator.Rollup(session_id=session_id, currency="", spans=0, priced_spans=0,
                            cost=Decimal(0), inference_cost=Decimal(0), input_tokens=0,
                            output_tokens=0, excluded_spans=0, excluded_cost=Decimal(0))
