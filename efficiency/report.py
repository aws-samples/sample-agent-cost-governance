"""Print the cohort table, and the ruler its labels were measured with.

One rule shapes this module: **no verdict is ever shown without the baseline, the cohort
size and the tolerance that produced it.** The baseline is a choice, not a fact — change
the cohort and every label can change — so a table that printed only the labels would be a
table a reader could not argue with.

The second rule: the excluded-span line is always printed, whether or not anything was
excluded. Priced Gateway spans carry no ``session.id`` and roll-up is by ``session.id``, so
their cost attributes to no session. Saying so every time is what keeps it a stated
exclusion rather than a quiet one.
"""

from __future__ import annotations

from decimal import Decimal

from efficiency import metric as metric_module
from tools.cost_efficiency import handler as evaluator

HEADER = (f"{'session':<24} {'USD':>10} {'inf%':>6} {'ratio':>7} {'outcome':>8} "
          f"{'value':>6}  label")
RULE = "-" * len(HEADER)

GATEWAY_NOTE = (
    "Gateway spans carry no session.id (measured: every priced Gateway span in the window), "
    "and roll-up is by session.id, so their cost attributes to no session. It is excluded "
    "from every figure above and reported here instead."
)

ESTIMATE_NOTE = (
    "Every figure is the service's own cost ESTIMATE from public list rates: no private "
    "pricing, no savings plans, no credits, and not reconciled to an invoice. Nothing here "
    "recomputes a price."
)


def _short(session_id: str, width: int = 24) -> str:
    """A session id trimmed from the left, because the distinguishing part is the tail."""
    if len(session_id) <= width:
        return session_id
    return "..." + session_id[-(width - 3):]


def _money(value) -> str:
    """Six decimal places, which is the precision the cost attributes carry.

    The sums behind these figures are exact ``Decimal`` arithmetic and run to twenty
    significant figures, because that is what adding sixty-eight float-derived addends
    exactly produces. Rounding belongs at the edge, where a reader compares the number with
    the console.
    """
    if value is None:
        return "-"
    return evaluator.money_text(value)


def render(cohort: metric_module.Cohort, *, window: str = "", evaluator_id: str = "") -> str:
    """The whole report as one string."""
    lines = []
    if window:
        lines.append(f"window        {window}")
    lines.append(f"sessions      {len(cohort.sessions)} "
                 f"({cohort.scored} with an outcome score, {cohort.successful} successful)")
    lines.append(f"baseline      {_money(cohort.baseline)} {cohort.currency}"
                 + (f"  ({cohort.baseline_source})" if cohort.baseline_source else ""))
    lines.append(f"tolerance     {evaluator.decimal_text(cohort.tolerance)}x")
    lines.append(f"evaluator     {evaluator_id or '(none recorded - scored locally)'}")
    lines.append("")
    lines.append(HEADER)
    lines.append(RULE)
    for result in cohort.sessions:
        lines.append(_row(result, cohort.baseline))
    lines.append(RULE)
    lines.append(f"{'total':<24} {_money(cohort.total_cost):>10}")
    lines.append("")
    lines += _cohort_figures(cohort)
    lines.append("")
    lines += _exclusions(cohort)
    lines.append("")
    lines.append(ESTIMATE_NOTE)
    return "\n".join(lines)


def _row(result: metric_module.SessionResult, baseline: Decimal) -> str:
    rollup = result.rollup
    ratio = "-"
    if baseline > 0:
        ratio = f"{format(rollup.cost / baseline, '.2f')}x"
    share = "-"
    if rollup.priced_spans:
        share = format(rollup.inference_share * 100, ".1f")
    outcome = result.outcome.label if result.outcome is not None else "-"
    value = "-" if result.value is None else format(evaluator.quantise(result.value), "f")
    label = result.label or f"({result.source})"
    return (f"{_short(result.session_id):<24} {_money(rollup.cost):>10} {share:>6} "
            f"{ratio:>7} {outcome:>8} {value:>6}  {label}")


def _cohort_figures(cohort: metric_module.Cohort) -> list:
    """The two figures no single session can produce."""
    lines = ["cohort figures"]
    average = cohort.average_session_cost
    per_success = cohort.cost_per_successful_session
    lines.append(f"  average session cost          "
                 f"{_money(average)} {cohort.currency}")
    if per_success is None:
        lines.append("  cost per successful session   - (no session in this cohort "
                     "succeeded, so there is no cost per success to report)")
    else:
        lines.append(f"  cost per successful session   {_money(per_success)} "
                     f"{cohort.currency}  "
                     f"({cohort.successful} of {len(cohort.sessions)} succeeded)")
        if average and average > 0:
            lines.append(f"  the ratio between them        "
                         f"{format(per_success / average, '.2f')}x — this is the hiding the "
                         f"public guidance warns about: dividing by all attempts rather "
                         f"than by the ones that worked")
    return lines


def _exclusions(cohort: metric_module.Cohort) -> list:
    lines = ["excluded from every figure above"]
    if cohort.excluded_spans:
        lines.append(f"  {cohort.excluded_spans} priced span(s), "
                     f"{_money(cohort.excluded_cost)} {cohort.currency}, carrying no "
                     f"session.id")
    else:
        lines.append("  nothing: every priced span in the window carried session.id")
    lines.append("  " + GATEWAY_NOTE)
    lines.append("  Not computed, and not claimed: cost per turn (the span stream carries "
                 "no turn marker that holds), and per-agent cost inside a session.")
    return lines


def as_json(cohort: metric_module.Cohort, *, window: str = "",
            evaluator_id: str = "") -> dict:
    """The same report as a document, for a reader who wants to chart it."""
    return {
        "kind": "cost-efficiency-report",
        "window": window,
        "evaluator_id": evaluator_id,
        "currency": cohort.currency,
        "baseline_cost": evaluator.money_text(cohort.baseline),
        "baseline_source": cohort.baseline_source,
        "tolerance": evaluator.decimal_text(cohort.tolerance),
        "cohort": {
            "sessions": len(cohort.sessions),
            "scored": cohort.scored,
            "successful": cohort.successful,
            "total_cost": evaluator.money_text(cohort.total_cost),
            "average_session_cost": _money(cohort.average_session_cost),
            "cost_per_successful_session": _money(cohort.cost_per_successful_session),
            "excluded_spans": cohort.excluded_spans,
            "excluded_cost": evaluator.money_text(cohort.excluded_cost),
            "excluded_reason": GATEWAY_NOTE,
        },
        "sessions": [
            {
                "session_id": result.session_id,
                "cost": evaluator.money_text(result.rollup.cost),
                "inference_cost": evaluator.money_text(result.rollup.inference_cost),
                "inference_share": format(result.rollup.inference_share, ".4f"),
                "input_tokens": result.rollup.input_tokens,
                "output_tokens": result.rollup.output_tokens,
                "spans": result.rollup.spans,
                "priced_spans": result.rollup.priced_spans,
                "outcome_label": result.outcome.label if result.outcome else "",
                "outcome_score": (evaluator.decimal_text(result.outcome.score)
                                  if result.outcome else ""),
                "judge_cost": (evaluator.money_text(result.outcome.judge_cost)
                               if result.outcome else ""),
                "value": (None if result.value is None
                          else float(evaluator.quantise(result.value))),
                "label": result.label,
                "source": result.source,
                "explanation": result.explanation,
                "outcome_errors": list(result.errors),
            }
            for result in cohort.sessions
        ],
        "not_computed": [
            "cost per turn: the span stream carries no turn marker that survives this "
            "fleet, so the denominator would have to come from the caller's own driver",
            "per-agent cost inside a session: it depends on aws.client.cloud.resource_id, "
            "which this metric does not read and does not need",
        ],
        "note": ESTIMATE_NOTE,
    }
