"""``python3 -m efficiency`` — read a window, score each session, print the table.

    python3 -m efficiency --config config/prod.toml \
        --start 2026-12-01T22:14:42Z --end 2026-12-01T23:00:56Z

``--dry-run`` means what it means everywhere else in this repository: print what would
happen and **construct no AWS client at all**. ``deploy/aws.py`` raises ``DryRunViolation``
if a client is requested while the flag is set.

The order of work is forced by the metric, not chosen:

1. read the window's spans, and each session's outcome;
2. roll each session up and derive the cohort baseline — the median cost of the sessions
   that succeeded, which is a property of the cohort and cannot be known per session;
3. call ``Evaluate`` once per session, carrying that session's outcome and that baseline as
   a reference input, because those are the two figures the session's own spans do not hold;
4. print the table with the baseline, the cohort size and the tolerance beside it.

Step 3 is skipped under ``--score-locally``, which runs the evaluator's own scoring
functions in process instead. That is the path for a reader reproducing the report from a
saved window, and for any run made before ``python3 -m deploy apply`` has created the
evaluator. Every row then says ``local`` in its label column, so a locally computed verdict
is never mistaken for one the service returned.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from decimal import Decimal
from pathlib import Path

from deploy import aws
from deploy import config as config_module
from deploy import manifest as manifest_module
from efficiency import metric as metric_module
from efficiency import outcomes as outcomes_module
from efficiency import report as report_module
from efficiency import spans as spans_module
from tools.cost_efficiency import handler as evaluator

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = "config/example.toml"

DATA_PLANE_SERVICE = "bedrock-agentcore"
LOGS_SERVICE = "logs"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m efficiency",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help="the TOML configuration to read (default: %(default)s)")
    parser.add_argument("--account", default="",
                        help="the 12-digit account id; otherwise FINRES_ACCOUNT_ID, "
                             "otherwise sts:GetCallerIdentity on a non-dry-run path")
    parser.add_argument("--manifest", default="",
                        help="where the resource manifest is read (default: the path the "
                             "name table derives). It carries the evaluator id and the "
                             "orchestrator's runtime ARN, neither of which is derivable")
    parser.add_argument("--start", default="",
                        help="window start, ISO-8601 (2026-12-01T22:14:42Z) or epoch "
                             "seconds. Required for a real read: filter_log_events with no "
                             "start time returns the oldest events in the group")
    parser.add_argument("--end", default="",
                        help="window end, same formats. Defaults to now")
    parser.add_argument("--session", action="append", default=[],
                        help="score only this session id; repeatable. Default is every "
                             "session in the window")
    parser.add_argument("--spans-file", default="",
                        help="read spans from a JSON file instead of CloudWatch, and "
                             "construct no client for them")
    parser.add_argument("--results-file", default="",
                        help="read evaluation result events from a JSON file instead of "
                             "CloudWatch")
    parser.add_argument("--baseline", default="",
                        help="override the baseline, as a decimal string. Default is the "
                             "median cost of the cohort's successful sessions, falling "
                             "back to [efficiency].baseline_cost_usd")
    parser.add_argument("--score-locally", action="store_true",
                        help="run the evaluator's scoring functions in process instead of "
                             "calling Evaluate. Every row is labelled `local`")
    parser.add_argument("--json", default="",
                        help="also write the report to this path as JSON")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and construct no AWS client at all")
    return parser


def parse_time(value: str, label: str):
    """ISO-8601 or epoch seconds, or ``None`` for an empty value."""
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    text = value.strip().replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise SystemExit(
            f"{label}: {value!r} is neither epoch seconds nor ISO-8601 like "
            f"2026-12-01T22:14:42Z."
        ) from None


def describe_window(start, end) -> str:
    def shown(value):
        if value is None:
            return "now"
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    return f"{shown(start)} -> {shown(end)}"


def print_plan(cfg, names, manifest: dict) -> int:
    print(f"\n==== plan: region {cfg.region}, prefix {names.prefix} ====")
    print(f"\n-- evaluator (created by `python3 -m deploy apply`)")
    recorded = manifest_module.evaluator_id(manifest)
    print(f"  evaluator id   {recorded or '(not recorded yet; apply creates it)'}")
    print(f"  evaluator name {names.evaluator}  -> lambda {names.evaluator_lambda}")
    print("\n-- read the spans")
    for api, detail in spans_module.plan(cfg, manifest):
        print(f"  {api:<28} {detail}")
    print("\n-- read the outcomes")
    for api, detail in outcomes_module.plan():
        print(f"  {api:<28} {detail}")
    print("\n-- score")
    print(f"  {'bedrock-agentcore:Evaluate':<28} "
          f"POST /evaluations/evaluate/{{evaluatorId}}, once per session, carrying that "
          f"session's spans as sessionSpans and one reference input holding its outcome "
          f"score and the cohort baseline")
    print(f"  {'(baseline)':<28} the median cost of the cohort's successful sessions; "
          f"[efficiency].baseline_cost_usd = {cfg.efficiency.baseline_cost_usd} is the "
          f"fallback")
    print(f"  {'(tolerance)':<28} {cfg.efficiency.tolerance}x")
    print(f"  {'(settle)':<28} a session whose newest span is younger than "
          f"{cfg.efficiency.settle_seconds}s is not scored: Runtime compute arrives 15 to "
          f"35 minutes after a session ends")
    print("\n-- not called, deliberately")
    print("  CreateOnlineEvaluationConfig  the evaluator is driven ON DEMAND. Online is "
          "supported and not used: an online score fires at the session timeout, before "
          "compute cost exists, and only online evaluations count toward agent cost")
    print("\nNothing was sent.")
    return 0


def evaluate_session(data_plane, evaluator_id: str, records: list,
                     reference: dict) -> dict:
    """One ``Evaluate`` call. Returns the single session-level result, or ``{}``.

    ``evaluatorId`` is a path parameter, so one call scores with one evaluator; and a
    session-level evaluator produces one result, so the documented 10-result cap does not
    bind here.
    """
    response = data_plane.evaluate(
        evaluatorId=evaluator_id,
        evaluationInput={"sessionSpans": records},
        evaluationReferenceInputs=[reference],
    )
    results = response.get("evaluationResults") or []
    return results[0] if results else {}


def apply_service_results(cohort, data_plane, evaluator_id: str, bundles: dict,
                          printer=print) -> None:
    """Replace each row's locally computed verdict with the one the service returned.

    **Only the session's own spans go on the call.** ``Evaluate`` validates that the
    bundle is one session's and refuses a mixed one, and a span carrying no ``session.id``
    counts against that rule. Measured on this fleet, same session, same evaluator, two
    calls differing only in whether the window's 66 priced Gateway spans were included:
    110 own spans returned ``Efficient`` / 1.0, and 176 returned ``ValidationException:
    EvaluationInput has spans from more than one session, please submit each session
    separately``.

    So the Gateway gap is reported by the runner, which sees the whole window, and not by
    the evaluator, which is only ever shown one session. ``cohort.excluded_spans`` and
    ``cohort.excluded_cost`` come from the local roll-up over the full bundle, so the
    ``excluded`` line in the report is unaffected by what is sent here.
    """
    for result in cohort.sessions:
        if result.source in (metric_module.SOURCE_SETTLING, metric_module.SOURCE_ERROR):
            printer(f"  [skip  ] {result.session_id}: {result.explanation}")
            continue
        reference = metric_module.reference_input(
            result.session_id, result.outcome, cohort.baseline, cohort.tolerance,
            cohort.currency)
        returned = evaluate_session(
            data_plane, evaluator_id,
            spans_module.records(spans_module.own(bundles[result.session_id],
                                                  result.session_id)),
            reference)
        if returned.get("errorCode"):
            result.source = metric_module.SOURCE_ERROR
            result.label = ""
            result.value = None
            result.explanation = (f"{returned['errorCode']}: "
                                  f"{returned.get('errorMessage', '')}")
            printer(f"  [error ] {result.session_id}: {result.explanation}")
            continue
        result.source = metric_module.SOURCE_EVALUATOR
        result.label = returned.get("label") or result.label
        result.explanation = returned.get("explanation") or result.explanation
        value = returned.get("value")
        result.value = None if value is None else Decimal(str(value))
        printer(f"  [scored] {result.session_id}: {result.label}")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    offline = bool(args.spans_file)

    try:
        cfg = config_module.load(args.config, dry_run=args.dry_run or offline)
    except config_module.ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    for relaxation in cfg.relaxations:
        print(f"NOTE  {relaxation}", file=sys.stderr)

    if args.dry_run:
        aws.set_dry_run(True)
        account = args.account or config_module.ACCOUNT_PLACEHOLDER
        print(f"DRY RUN  no AWS client is constructed; names are rendered with "
              f"{account!r} because the account id is only resolved on a real run.")
    elif offline:
        # --spans-file promises a read with no AWS call, so it sets the same guard
        # --dry-run does rather than relying on every branch below being right.
        aws.set_dry_run(True)
        account = args.account or config_module.ACCOUNT_PLACEHOLDER
    else:
        try:
            account = config_module.resolve_account(allow_sts=True, explicit=args.account)
        except config_module.ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2
        config_module.apply_endpoint_overrides(config_module.endpoint_overrides(cfg))

    names = config_module.names(cfg, account)
    manifest_path = args.manifest or str(REPO_ROOT / names.manifest)
    manifest = manifest_module.load(manifest_path)

    if args.dry_run:
        return print_plan(cfg, names, manifest)

    start = parse_time(args.start, "--start")
    end = parse_time(args.end, "--end")

    print(f"\n==== cost efficiency: {describe_window(start, end)} ====")
    print("\n-- spans")
    if args.spans_file:
        events = spans_module.read_from_file(args.spans_file)
        print(f"  {args.spans_file}: {len(events)} record(s), no AWS call")
    else:
        logs = aws.client(LOGS_SERVICE, cfg.region)
        try:
            events = spans_module.read_all(logs, spans_module.log_groups(cfg, manifest),
                                           start, end)
        except spans_module.SpanReadError as exc:
            print(f"\n{exc}", file=sys.stderr)
            return 1
    bundles = spans_module.by_session(events, args.session)
    if not bundles:
        print("\nNo session in this window carried a priced span. Nothing to score.")
        return 1
    print(f"  {len(bundles)} session(s) in the window")

    print("\n-- outcomes")
    if args.results_file:
        result_events = outcomes_module.read_from_file(args.results_file)
        print(f"  {args.results_file}: {len(result_events)} result event(s), no AWS call")
    elif args.spans_file:
        result_events = []
        print("  skipped: spans were read from a file and no --results-file was given, so "
              "every session is reported Unscored rather than given an invented outcome")
    else:
        try:
            result_events = outcomes_module.read_all(aws.client(LOGS_SERVICE, cfg.region))
        except outcomes_module.OutcomeReadError as exc:
            print(f"\n{exc}", file=sys.stderr)
            return 1
    runtime_arn = outcomes_module.orchestrator_runtime_arn(manifest)
    if not runtime_arn:
        print("  WARNING  the manifest records no orchestrator runtime, so results are "
              "NOT filtered to the orchestrator's config. All four configs score the same "
              "session from their own perspective and they disagree; run `deploy apply` "
              "first, or pass --manifest.")
    found = outcomes_module.outcomes_by_session(result_events, runtime_arn)
    errors = outcomes_module.errors_by_session(result_events, runtime_arn)
    print(f"  {len(found)} session(s) with a scored outcome, "
          f"{len(errors)} with an unscored result event")

    tolerance = Decimal(str(cfg.efficiency.tolerance))
    configured = Decimal(cfg.efficiency.baseline_cost_usd)
    cohort = metric_module.build(bundles, found, errors, baseline=configured,
                                 tolerance=tolerance,
                                 settle_seconds=cfg.efficiency.settle_seconds)
    baseline, source = _resolve_baseline(args.baseline, cohort, configured)
    metric_module.rescore(cohort, baseline, tolerance)
    cohort.baseline_source = source

    evaluator_id = manifest_module.evaluator_id(manifest) or ""
    if args.score_locally or offline:
        print("\n-- score (locally: the evaluator's own functions, in process)")
        for result in cohort.sessions:
            print(f"  [{result.source:<9}] {result.session_id}: "
                  f"{result.label or result.explanation}")
    elif not evaluator_id:
        print("\nThe manifest records no cost-efficiency evaluator, so there is nothing to "
              "call. Run `python3 -m deploy apply` to create it, or pass --score-locally "
              "to compute the same figures in process.", file=sys.stderr)
        return 1
    else:
        print(f"\n-- score (Evaluate, evaluator {evaluator_id})")
        apply_service_results(cohort, aws.client(DATA_PLANE_SERVICE, cfg.region),
                              evaluator_id, bundles)

    print("\n==== report ====\n")
    print(report_module.render(cohort, window=describe_window(start, end),
                               evaluator_id="" if (args.score_locally or offline)
                               else evaluator_id))
    if args.json:
        document = report_module.as_json(
            cohort, window=describe_window(start, end),
            evaluator_id="" if (args.score_locally or offline) else evaluator_id)
        Path(args.json).write_text(json.dumps(document, indent=2, sort_keys=True),
                                   encoding="utf-8")
        print(f"\nreport written to {args.json}")
    return 0


def _resolve_baseline(override: str, cohort, configured: Decimal) -> tuple:
    """``(baseline, how it was chosen)`` — and the choice is always printed.

    Order: an explicit ``--baseline``, then the median cost of this cohort's successful
    sessions, then ``[efficiency].baseline_cost_usd``. The derived one is preferred because
    a baseline from a different cohort labels this one against a ruler it never saw; the
    configured one is the fallback for a cohort in which nothing succeeded, and that case
    is named rather than hidden.
    """
    if override:
        return Decimal(override), "--baseline"
    derived = metric_module.baseline_from(cohort.sessions)
    if derived > 0:
        # Quantised where it is chosen, not where it is printed: this figure goes into
        # every reference input and into the docs, so the ruler itself is a clean
        # six-decimal amount rather than the twenty-figure exact median of two sums.
        return (derived.quantize(evaluator.MONEY_PLACES),
                f"median of the {cohort.successful} successful session(s) in this cohort")
    return configured, ("[efficiency].baseline_cost_usd — no session in this cohort "
                        "succeeded, so no baseline could be derived from it")


if __name__ == "__main__":
    raise SystemExit(main())
