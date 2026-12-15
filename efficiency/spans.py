"""Read a cohort's cost-enriched spans out of CloudWatch Logs for one explicit window.

One of the two modules here that talks to AWS, which is why it is its own module: every
figure downstream is a pure function of the records this returns, so the whole report is
reproducible offline by passing ``--spans-file``.

Four rules this module holds to, each of which has already cost someone a wrong answer:

* **The window is explicit at both ends.** ``filter_log_events`` without a ``startTime``
  returns the OLDEST events first, so a read with no start time against a long-lived group
  returns a page of history and looks like a successful read of the wrong window.
* **The window is widened at both ends.** 60 seconds before, because the clock the driver
  read and the clock the service stamped are not the same clock. 2100 seconds after,
  because a session's compute cost is written when its microVM stops — 15 to 35 minutes
  after the session ends — and a window that closes with the traffic loses exactly the
  spans that make per-session compute visible. 2100 is the documented ceiling, and the
  figure matters: a 1200-second tail was measured losing 123 priced compute spans from one
  ten-session window, the newest of them 33.2 minutes after the traffic stopped.
* **``describe_log_groups`` is never consulted for volume.** It reports ``storedBytes: 0``
  for groups that hold data, so "is there anything in here" has to be answered by querying
  events.
* **Every page is read.** A rare priced span name has been missed by stopping at the first
  page.

The spans themselves are returned **unchanged**, because they are passed straight to
``Evaluate`` as ``sessionSpans``. The log event's own timestamp is carried alongside each
record rather than written into it, which is what lets the runner refuse to score a session
whose spans are still arriving.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from agents.common import contract
from deploy import agentcore
from deploy import manifest as manifest_module

# See the module docstring for why each end moves. The tail is 2100s and not 1200s because
# 1200 was measured to truncate it: the ten-session window closing at 2026-12-01T23:00:56Z
# had 123 priced AgentCore.Runtime spans arrive after +1200s, the newest at 23:34:09Z —
# 33.2 minutes after the traffic stopped, inside the documented 15-to-35-minute band and
# outside the read. It cost two sessions 0.006859 and 0.030529 USD of their own compute.
# 2100s is the documented ceiling, and it is what [efficiency].settle_seconds already uses.
WIDEN_BEFORE_SECONDS = 60
WIDEN_AFTER_SECONDS = 2100

LOGS_SERVICE = "logs"


class SpanReadError(RuntimeError):
    """The spans could not be read, with what to do about it."""


@dataclass(frozen=True)
class SpanEvent:
    """One span, and when its log event was written.

    ``record`` is the span exactly as the stream holds it — nothing is normalised, renamed
    or dropped, because this object is what becomes ``sessionSpans`` on the ``Evaluate``
    call and the evaluator reads the service's own attribute names.
    """

    epoch: float
    record: dict = field(default_factory=dict)

    @property
    def session_id(self) -> str:
        attributes = self.record.get("attributes") or {}
        if contract.SESSION_ID_KEY in attributes:
            return str(attributes[contract.SESSION_ID_KEY] or "")
        resource = (self.record.get("resource") or {}).get("attributes") or {}
        return str(resource.get(contract.SESSION_ID_KEY) or "")


def window(start_epoch, end_epoch=None) -> tuple:
    """``(start_ms, end_ms)`` for one cohort, widened as the docstring explains."""
    if start_epoch is None:
        raise SpanReadError(
            "a span read needs a start time: pass --start. Without one, "
            "filter_log_events returns the oldest events in the group, which reads as a "
            "successful read of the wrong window."
        )
    start_ms = int((float(start_epoch) - WIDEN_BEFORE_SECONDS) * 1000)
    finish = float(end_epoch) if end_epoch else time.time()
    return start_ms, int((finish + WIDEN_AFTER_SECONDS) * 1000)


def log_groups(cfg, manifest: dict) -> list:
    """The span group, plus each agent's own runtime group.

    The cost attributes are all on the ``aws/spans`` records, so a cost-only read could
    name one group. The runtime groups are read as well because the same span bundle is
    what gets passed to ``Evaluate``, and a built-in evaluator scoring that bundle needs
    the log event carrying the span's conversation content — which ADOT sends to the
    emitting agent's own group, not to ``aws/spans``. Naming only the span group is what
    produced ``LogEventMissingException`` on result events for the life of this fleet.

    A role with no recorded runtime ARN contributes nothing rather than a guessed name: the
    generated runtime id is in the ARN and cannot be derived from the role.
    """
    groups = [cfg.observability.span_log_group]
    for role in contract.ROLES:
        runtime_arn = manifest_module.runtime_arn(manifest, role)
        if not runtime_arn:
            continue
        group = agentcore.runtime_log_group(runtime_arn)
        if group not in groups:
            groups.append(group)
    return groups


def read(logs, group: str, start_ms: int, end_ms: int, printer=print) -> list:
    """Every JSON event in one group for the window, as ``SpanEvent``, every page."""
    events, malformed = [], 0
    try:
        paginator = logs.get_paginator("filter_log_events")
        for page in paginator.paginate(logGroupName=group, startTime=start_ms,
                                       endTime=end_ms):
            for event in page.get("events", []):
                try:
                    record = json.loads(event.get("message", ""))
                except (ValueError, TypeError):
                    malformed += 1
                    continue
                if isinstance(record, dict):
                    events.append(SpanEvent(float(event.get("timestamp", 0)) / 1000.0,
                                            record))
    except Exception as exc:  # noqa: BLE001 - re-raised with the guidance attached
        raise SpanReadError(
            f"{group!r} could not be read for the window: {exc}. It is "
            f"[observability].span_log_group for the span group, and the four agent groups "
            f"come from the runtime ARNs the manifest records."
        ) from exc
    if malformed:
        printer(f"  {group}: {malformed} event(s) were not JSON and were skipped")
    return events


def read_all(logs, groups, start_epoch, end_epoch=None, printer=print) -> list:
    """Every span event across every group, with nothing deduplicated.

    Deliberately not deduplicated. One span has records in two places: the priced record in
    ``aws/spans``, and in the emitting agent's own group the log event carrying that span's
    conversation content. Both are passed to ``Evaluate``, because a built-in evaluator
    scoring the same bundle needs the second one. It cannot double-count a cost: the
    evaluator sums only records carrying ``aws.cost.total``, and the conversation event
    carries none.
    """
    start_ms, end_ms = window(start_epoch, end_epoch)
    events = []
    for group in groups:
        found = read(logs, group, start_ms, end_ms, printer=printer)
        printer(f"  {group}: {len(found)} record(s)")
        events.extend(found)
    return events


def read_from_file(path) -> list:
    """Span events from a local JSON file. Makes no AWS call.

    Accepts a bare list, an object with a ``spans`` or ``events`` key, and the
    CloudWatch-Logs event shape where each record is a JSON string under ``message`` — so
    a saved window can be replayed without reformatting. An event carrying its own
    ``timestamp`` keeps it; one that does not gets ``0.0``, and the settle check then
    reports itself as not applicable rather than silently passing.
    """
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        payload = payload.get("spans", payload.get("events", []))
    events = []
    for item in payload:
        if isinstance(item, str):
            events.append(SpanEvent(0.0, json.loads(item)))
        elif isinstance(item, dict) and isinstance(item.get("message"), str):
            events.append(SpanEvent(float(item.get("timestamp", 0)) / 1000.0,
                                    json.loads(item["message"])))
        elif isinstance(item, dict):
            events.append(SpanEvent(0.0, item))
    return events


def by_session(events, wanted=()) -> dict:
    """``{session_id: [SpanEvent, ...]}`` for the sessions asked for, or for all of them.

    Events carrying no ``session.id`` are kept against **every** session, and that is the
    whole of how the Gateway gap stays visible: a priced Gateway span carries no session id
    at all, so the local roll-up has to see it in order to report it as excluded. It is
    never added to a session total — the roll-up excludes any priced span without a session
    id — so carrying it into each bundle counts it in no session's cost.

    The bundle is what the **runner** rolls up, not what goes on the ``Evaluate`` call:
    the service refuses a ``sessionSpans`` payload that is not one session's, and a span
    with no session id counts against that rule. ``apply_service_results`` sends
    :func:`own` for that reason, with the measurement.
    """
    wanted = {str(value) for value in wanted or ()}
    grouped = {}
    unattributed = []
    for event in events:
        session_id = event.session_id
        if not session_id:
            # Only the PRICED ones are carried forward. An unpriced record with no session
            # id adds nothing to any figure, and ``sessionSpans`` is truncated above 6 MB,
            # so carrying the window's whole unattributed tail into every bundle would
            # spend the payload budget on records the evaluator ignores.
            if (event.record.get("attributes") or {}).get(
                    contract.COST_TOTAL_KEY) is not None:
                unattributed.append(event)
            continue
        if wanted and session_id not in wanted:
            continue
        grouped.setdefault(session_id, []).append(event)
    for session_id in grouped:
        grouped[session_id].extend(unattributed)
    return grouped


def own(events, session_id: str) -> list:
    """Only the events carrying this session's id. Two callers, two reasons.

    ``by_session`` deliberately carries the window's priced-but-unattributed spans into
    every bundle so the roll-up can report them as excluded. That makes the bundle the
    wrong thing to time: one late Gateway span would otherwise make every session in the
    window look as though its own spans were still arriving.

    It is also the wrong thing to **send**. ``Evaluate`` refuses a bundle that is not one
    session's — *"EvaluationInput has spans from more than one session, please submit each
    session separately"* — and a span with no session id counts against that rule.
    """
    return [event for event in events if event.session_id == session_id]


def newest_epoch(events) -> float:
    """When the newest of these events was written, or ``0.0`` when none carries a time."""
    return max((event.epoch for event in events), default=0.0)


def records(events) -> list:
    """The spans, unchanged, in the shape ``Evaluate`` takes them."""
    return [event.record for event in events]


def settling(events, settle_seconds: int, now=None) -> bool:
    """Is this session's cost still arriving?

    True when the newest span is younger than ``settle_seconds``. Runtime compute is
    written after the agent's machine stops and arrives about 15 to 35 minutes after the
    session ends, and it was a double-digit share of every multi-turn session measured, so
    a session scored before it settles reports a cost that is **wrong**, not incomplete.

    ``0.0`` means no event carried a timestamp — a file read — and the answer is False with
    the report saying the check did not apply, rather than a pass nobody checked.
    """
    newest = newest_epoch(events)
    if newest <= 0:
        return False
    return (float(now if now is not None else time.time()) - newest) < settle_seconds


def plan(cfg, manifest: dict) -> list:
    """Every read ``main`` would make. Builds no client."""
    groups = log_groups(cfg, manifest)
    return [
        ("logs:FilterLogEvents",
         f"{', '.join(groups)} — one explicit window, widened "
         f"-{WIDEN_BEFORE_SECONDS}s/+{WIDEN_AFTER_SECONDS}s, every page"),
        ("(not called)",
         "logs:DescribeLogGroups for volume: it reports storedBytes 0 for groups that "
         "hold data, so it answers nothing this runner asks"),
    ]
