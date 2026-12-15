"""The step contract: ``ok | skipped | error``, with a call count, always reported.

Three rules, carried from the path that proved them:

1. **Each step is individually toggleable**, from the ``[primitives]`` key in the config,
   reaching the container as the ``FINRES_STEP_*`` variable in the shared vocabulary.
2. **A disabled step is reported ``skipped``, never omitted.** This is the rule everything
   else leans on: the assertions have to tell "switched off" from "span went missing", and
   they can only do that if the absence of a span is paired with an explicit statement
   about whether the step ran. It is also why the toggles are a feature rather than a
   workaround — S8 drives them by name.
3. **A failing step fails loudly but locally.** The span is marked ``ERROR``, the result
   carries an actionable message, and the session continues. One broken primitive must not
   destroy a five-turn session's worth of evidence.

The call count is the fourth thing every result carries, because "reported ``ok``" and "made
one call" are different claims: a step that short-circuits and reports success with zero
calls is exactly the defect check 3 exists to catch.
"""

from __future__ import annotations

import logging
import os
import time

from agents import roles
from agents.common import contract, telemetry

logger = logging.getLogger("finres.agent.steps")

# The step-result vocabulary, owned by the contract because the run manifest and the span
# checks read exactly these three strings back out of what this module writes.
STATUS_OK = contract.STATUS_OK
STATUS_SKIPPED = contract.STATUS_SKIPPED
STATUS_ERROR = contract.STATUS_ERROR

SPAN_PREFIX = "finres.step."

# Span attribute keys for the step's own bookkeeping. Namespaced under `finres.` so nothing
# here can collide with a service-emitted or ADOT-emitted attribute.
STEP_KEY = "finres.step"
STEP_STATUS_KEY = "finres.step.status"
STEP_CALLS_KEY = "finres.step.calls"
STEP_ERROR_CODE_KEY = "finres.step.error.code"
TURN_KEY = "finres.turn"
ROLE_KEY = "finres.role"

_TRUE = {"1", "true", "yes", "on", "enabled"}
_FALSE = {"0", "false", "no", "off", "disabled", ""}


class StepError(Exception):
    """A step-scoped failure carrying an operator-actionable message, not a traceback."""

    def __init__(self, message: str, remedy: str = "", code: str = ""):
        super().__init__(message)
        self.message = message
        self.remedy = remedy
        self.code = code

    def as_dict(self) -> dict:
        return {"message": self.message, "remedy": self.remedy, "code": self.code}


class CallLog:
    """What a step actually called, in order. ``len`` is the call count it reports."""

    def __init__(self):
        self.labels: list = []

    def record(self, label: str) -> str:
        self.labels.append(label)
        return label

    @property
    def count(self) -> int:
        return len(self.labels)


def env_flag(name: str, default: bool, environ=None) -> bool:
    """A step toggle. An unparseable value disables the step and says so."""
    raw = (environ if environ is not None else os.environ).get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    logger.warning("%s=%r is not a boolean; treating the step as disabled.", name, raw)
    return False


def step_enabled(step: str, environ=None, default: bool = True) -> bool:
    """Whether one step's ``FINRES_STEP_*`` variable allows it to run.

    A step with no variable — ``route`` — is always enabled: it is the orchestrator's own
    decision and has no primitive to switch off.
    """
    name = contract.STEP_ENV_VARS.get(step)
    if not name:
        return True
    return env_flag(name, default, environ)


def enabled_steps(steps, environ=None) -> dict:
    return {step: step_enabled(step, environ) for step in steps}


def skipped(step: str) -> dict:
    """The result for a switched-off step: present, explicit, and saying how to enable it."""
    variable = contract.STEP_ENV_VARS.get(step, "")
    result = {"status": STATUS_SKIPPED, "calls": 0, "call_labels": []}
    if variable:
        result["reason"] = f"{variable} is not enabled"
        result["enable_with"] = f"{variable}=true"
    else:
        result["reason"] = f"the {step} step was not requested this turn"
    return result


PROBE_REASON = "this turn is the provisioning reachability probe, so no step ran"


def probe_result(role: str, arguments: dict) -> dict:
    """The answer a specialist gives ``deploy apply``'s reachability probe.

    Every step the role runs is reported ``skipped`` with the probe as its reason, so the
    probe's answer has the shape a turn's answer has and no reader needs a special case.
    No step runs, which is the point: the probe makes no model call, no primitive call and
    no Memory write, and still proves that the gateway's path reaches this container.
    """
    return {
        "role": role,
        "session_id": str(arguments.get("session_id") or ""),
        "turn_index": arguments.get("turn_index"),
        "probe": True,
        "steps": {step: {"status": STATUS_SKIPPED, "calls": 0, "call_labels": [],
                         "reason": PROBE_REASON}
                  for step in roles.role(role).steps},
    }


def run_step(step: str, runner, *, enabled: bool = True, attributes: dict = None,
             span=None) -> dict:
    """Run one step inside its own span and return a result. Never raises.

    ``runner`` takes a :class:`CallLog` and returns the step's detail. Everything else —
    status, call count, duration, span attributes, error translation — is the same for every
    step and every role, which is the whole reason this function exists rather than four
    copies of it.
    """
    base = {STEP_KEY: step, **(attributes or {})}
    open_span = span or telemetry.step_span
    if not enabled:
        with open_span(SPAN_PREFIX + step, {**base, STEP_STATUS_KEY: STATUS_SKIPPED}):
            pass
        return skipped(step)

    calls = CallLog()
    started = time.time()
    with open_span(SPAN_PREFIX + step, base) as active:
        try:
            detail = runner(calls)
        except StepError as exc:
            logger.error("step %s failed: %s | remedy: %s", step, exc.message, exc.remedy)
            active.set_attribute(STEP_STATUS_KEY, STATUS_ERROR)
            active.set_attribute(STEP_CALLS_KEY, calls.count)
            active.set_attribute(STEP_ERROR_CODE_KEY, exc.code or "unknown")
            telemetry.mark_error(active, exc.message)
            return _result(STATUS_ERROR, calls, started, error=exc.as_dict())
        except Exception as exc:  # noqa: BLE001 — last resort, still step-scoped
            logger.exception("step %s raised an unexpected error", step)
            active.set_attribute(STEP_STATUS_KEY, STATUS_ERROR)
            active.set_attribute(STEP_CALLS_KEY, calls.count)
            active.record_exception(exc)
            telemetry.mark_error(active, str(exc))
            return _result(STATUS_ERROR, calls, started,
                           error={"message": str(exc), "code": type(exc).__name__,
                                  "remedy": ""})
        active.set_attribute(STEP_STATUS_KEY, STATUS_OK)
        active.set_attribute(STEP_CALLS_KEY, calls.count)
        return _result(STATUS_OK, calls, started, detail=detail)


def _result(status: str, calls: CallLog, started: float, detail=None, error=None) -> dict:
    result = {
        "status": status,
        "calls": calls.count,
        "call_labels": list(calls.labels),
        "duration_s": round(time.time() - started, 3),
    }
    if error is not None:
        result["error"] = error
    else:
        result["detail"] = detail
    return result


def summarise(turns: list, steps) -> dict:
    """Per-step status counts across a session, so a report can be read at a glance."""
    summary = {}
    for step in steps:
        counts = {STATUS_OK: 0, STATUS_SKIPPED: 0, STATUS_ERROR: 0}
        for turn in turns:
            status = (turn.get("steps") or {}).get(step, {}).get("status")
            if status in counts:
                counts[status] += 1
        summary[step] = counts
    return summary
