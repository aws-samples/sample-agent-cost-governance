"""Read each session's outcome score out of the online evaluation result log groups.

Efficiency only means something next to an outcome, so this is the other half of the join.
``Builtin.GoalSuccessRate`` already produces a per-session score with a label and the
judge's reasoning; this module finds it and hands it to the evaluator as a reference input.

**The join key is ``session.id``, verified on both sides.** Every
``gen_ai.evaluation.result`` event in the four result groups carries
``attributes["session.id"]``, and so does every priced span except the Gateway ones.

Three properties of the join this module handles, all of them measured rather than assumed:

1. **One session is scored up to four times, once per runtime.** All four agents share one
   ``session.id``, so each of the four online configs scores the same session from its own
   ``serviceNames`` perspective — and they disagree: over one overlapping population the
   orchestrator's config returned 21 ``Yes`` / 13 ``No`` where ``quant``'s returned
   2 ``Yes`` / 24 ``No``. The orchestrator's is the one that counts, because the
   orchestrator is the only entry point and the one agent that owns the user's goal. It is
   selected on ``aws.evaluation.target.cloud.resource_id`` against the orchestrator's
   runtime ARN from the manifest, NOT on the log-group name, which is a deployment detail.
2. **More than one event per session is normal.** One read of the orchestrator's group held
   67 events over 40 distinct sessions: 15 with one event, 23 with two, 2 with three. The
   scored one wins; where more than one is scored, the latest wins.
3. **Not every session gets a score.** 34 of those 67 events were scored and 33 were
   errors. An unscored session comes back as ``None`` here and the evaluator labels it
   ``Unscored`` with no value, so its datapoint is absent rather than a misleading zero.

**Why ``get_log_events`` and not ``filter_log_events``.** Measured: ``filter_log_events``
returned 0 events against a result group with an explicit window while
``describe_log_streams`` reported a non-empty ``firstEventTimestamp`` and
``lastEventTimestamp`` for the same group. Any read of these groups has to go through the
named stream and page on ``nextForwardToken``, or it reports an empty group that holds data.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from agents.common import contract
from deploy import manifest as manifest_module

# The reserved namespace the service writes results to when a config asks for a dedicated
# log group. Plural, as the namespace is.
RESULT_GROUP_PREFIX = "/aws/bedrock-agentcore/evaluations/results/"

# The attributes a result event carries. Documented at
# https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/results-and-output.html
EVALUATION_NAME_KEY = "gen_ai.evaluation.name"
SCORE_VALUE_KEY = "gen_ai.evaluation.score.value"
SCORE_LABEL_KEY = "gen_ai.evaluation.score.label"
EXPLANATION_KEY = "gen_ai.evaluation.explanation"
TARGET_RESOURCE_KEY = "aws.evaluation.target.cloud.resource_id"
ERROR_TYPE_KEY = "error.type"

# The outcome evaluator this fleet joins on. Named rather than inferred: a second
# session-level evaluator in the same group would otherwise be mixed into the same score.
OUTCOME_EVALUATOR = "Builtin.GoalSuccessRate"


class OutcomeReadError(RuntimeError):
    """The result groups could not be read, with what to do about it."""


@dataclass(frozen=True)
class Outcome:
    """One session's outcome, as the service scored it."""

    session_id: str
    score: Decimal
    label: str
    explanation: str = ""
    judge_cost: Decimal = Decimal(0)
    epoch: float = 0.0
    log_group: str = ""


def result_log_groups(logs, prefix: str = RESULT_GROUP_PREFIX) -> list:
    """Every result group in this account and region, by name prefix, every page.

    ``describe_log_groups`` is used for NAMES here, which is what it answers reliably. It
    is never used for volume: it reports ``storedBytes: 0`` for groups that hold data.
    """
    groups = []
    token = None
    while True:
        request = {"logGroupNamePrefix": prefix}
        if token:
            request["nextToken"] = token
        response = logs.describe_log_groups(**request)
        for group in response.get("logGroups") or []:
            name = group.get("logGroupName")
            if name:
                groups.append(name)
        token = response.get("nextToken")
        if not token:
            return groups


def read_group(logs, group: str) -> list:
    """Every event in one result group, as ``(epoch, parsed record)``.

    Through ``describe_log_streams`` and ``get_log_events``, paged on
    ``nextForwardToken`` — see the module docstring for the measurement that forces it.
    A token that stops advancing is the documented end of the stream.
    """
    found = []
    streams = []
    token = None
    while True:
        request = {"logGroupName": group}
        if token:
            request["nextToken"] = token
        response = logs.describe_log_streams(**request)
        streams.extend(stream.get("logStreamName") for stream in
                       response.get("logStreams") or [])
        token = response.get("nextToken")
        if not token:
            break
    for stream in [name for name in streams if name]:
        forward = None
        while True:
            request = {"logGroupName": group, "logStreamName": stream,
                       "startFromHead": True}
            if forward:
                request["nextToken"] = forward
            response = logs.get_log_events(**request)
            events = response.get("events") or []
            for event in events:
                try:
                    record = json.loads(event.get("message", ""))
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict):
                    found.append((float(event.get("timestamp", 0)) / 1000.0, record))
            nxt = response.get("nextForwardToken")
            if not events or nxt == forward:
                break
            forward = nxt
    return found


def read_all(logs, groups=None, printer=print) -> list:
    """Every result event across every result group."""
    try:
        groups = list(groups) if groups is not None else result_log_groups(logs)
        found = []
        for group in groups:
            events = read_group(logs, group)
            printer(f"  {group}: {len(events)} result event(s)")
            found.extend((epoch, record, group) for epoch, record in events)
        return found
    except Exception as exc:  # noqa: BLE001 - re-raised with the guidance attached
        raise OutcomeReadError(
            f"the evaluation result groups under {RESULT_GROUP_PREFIX} could not be read: "
            f"{exc}. They are created by the service when an online evaluation config asks "
            f"for a dedicated log group, so an empty list means [primitives].evaluation is "
            f"false or no session has been scored yet."
        ) from exc


def read_from_file(path) -> list:
    """Result events from a local JSON file. Makes no AWS call."""
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        payload = payload.get("events", payload.get("results", []))
    found = []
    for item in payload:
        if isinstance(item, str):
            found.append((0.0, json.loads(item), ""))
        elif isinstance(item, dict) and isinstance(item.get("message"), str):
            found.append((float(item.get("timestamp", 0)) / 1000.0,
                          json.loads(item["message"]), ""))
        elif isinstance(item, dict):
            found.append((float(item.get("timestamp", 0)) / 1000.0, item, ""))
    return found


def _decimal(value, default=Decimal(0)) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


def attributes_of(record: dict) -> dict:
    attributes = record.get("attributes")
    return attributes if isinstance(attributes, dict) else {}


def orchestrator_runtime_arn(manifest: dict) -> str:
    """The ARN that selects the orchestrator's results, or ``""``."""
    return manifest_module.runtime_arn(manifest, contract.ROLE_ORCHESTRATOR) or ""


def is_orchestrators(record: dict, runtime_arn: str) -> bool:
    """Was this result produced by the config watching the orchestrator?

    ``startswith`` rather than equality, and the reason is in the observed value: the
    result event carries
    ``arn:...:runtime/<name>-<id>/runtime-endpoint/DEFAULT:DEFAULT`` where the manifest
    records ``arn:...:runtime/<name>-<id>``. With no ARN recorded this returns True for
    everything rather than silently dropping every result — a manifest with no orchestrator
    runtime is a different problem, and the runner reports it.
    """
    if not runtime_arn:
        return True
    target = str(attributes_of(record).get(TARGET_RESOURCE_KEY) or "")
    return target.startswith(runtime_arn)


def outcomes_by_session(events, runtime_arn: str = "",
                        evaluator_name: str = OUTCOME_EVALUATOR) -> dict:
    """``{session_id: Outcome}`` — the orchestrator's latest scored result per session.

    An event is kept only when it carries a score label: the unscored ones are the
    service's errors (``ValidationException`` for a span bundle with no ``invoke_agent``
    span, ``LogEventMissingException`` for a span whose conversation event was not in a
    named group), and reading an error event as a zero would publish a failure that never
    happened.
    """
    chosen = {}
    for epoch, record, group in events:
        attributes = attributes_of(record)
        session_id = str(attributes.get(contract.SESSION_ID_KEY) or "")
        if not session_id:
            continue
        if evaluator_name and attributes.get(EVALUATION_NAME_KEY) != evaluator_name:
            continue
        if not is_orchestrators(record, runtime_arn):
            continue
        label = attributes.get(SCORE_LABEL_KEY)
        if label in (None, ""):
            continue
        previous = chosen.get(session_id)
        if previous is not None and previous.epoch >= epoch:
            continue
        chosen[session_id] = Outcome(
            session_id=session_id,
            score=_decimal(attributes.get(SCORE_VALUE_KEY)),
            label=str(label),
            explanation=str(attributes.get(EXPLANATION_KEY) or ""),
            judge_cost=_decimal(attributes.get(contract.COST_TOTAL_KEY)),
            epoch=epoch,
            log_group=group,
        )
    return chosen


def errors_by_session(events, runtime_arn: str = "") -> dict:
    """``{session_id: [error type, ...]}`` for the events that carry no score.

    Printed by the report, because "this session has no efficiency figure" and "the judge
    refused this session's span bundle" are different findings and only one of them is the
    runner's problem.
    """
    found = {}
    for _epoch, record, _group in events:
        attributes = attributes_of(record)
        session_id = str(attributes.get(contract.SESSION_ID_KEY) or "")
        if not session_id or not is_orchestrators(record, runtime_arn):
            continue
        if attributes.get(SCORE_LABEL_KEY) not in (None, ""):
            continue
        kind = str(attributes.get(ERROR_TYPE_KEY) or "unscored")
        found.setdefault(session_id, [])
        if kind not in found[session_id]:
            found[session_id].append(kind)
    return found


def plan() -> list:
    """Every read ``main`` would make for outcomes. Builds no client."""
    return [
        ("logs:DescribeLogGroups",
         f"names under {RESULT_GROUP_PREFIX}, every page (names only — storedBytes is 0 "
         f"for groups that hold data)"),
        ("logs:GetLogEvents",
         "every result stream, paged on nextForwardToken. NOT filter_log_events: it "
         "returned 0 events against a result group that describe_log_streams reported as "
         "non-empty for the same window"),
        ("(selection)",
         f"keep {OUTCOME_EVALUATOR} results whose "
         f"{TARGET_RESOURCE_KEY} is the orchestrator's runtime, latest scored per session"),
    ]
