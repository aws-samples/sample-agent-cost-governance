"""Code Interpreter: the sandbox ``quant`` computes in, with its session always stopped.

The numerics do not run in the agent process, and that is the point of the primitive: a
ratio computed in Python inside the container would be free and invisible, while the same
ratio computed in the sandbox is a priced Code Interpreter span attributable to ``quant``.
It is also why ``pandas`` and ``matplotlib`` are not image dependencies — they belong on the
other side of the sandbox boundary, if they are there at all.

**The library probe comes first** because what is available inside the sandbox is not
documented anywhere this repository can cite, so the agent asks and reports the answer
rather than assuming. A chart is drawn when a plotting library is present and reported as
skipped with its reason when it is not; a described chart that was never drawn is worse than
no chart.

``stop_code_interpreter_session`` runs in a ``finally``, and a failure to stop is a warning
only: it must never mask the step's real outcome.

**The result is read from the shape the service documents, not from a guess.** This module
used to search the response for any ``text`` member at any depth and accept it only when it
started with ``{``. That found nothing on any real call — the payload is an event stream, so
there was no ``text`` member to reach — and reported the nothing it found as an empty but
successful result. The documented shape is set out above :func:`result_events`, and the
reader now tells a sandbox traceback from a result it could not read, because those two
have no fix in common.
"""

from __future__ import annotations

import json
import logging

from agents.common import errors
from agents.common.steps import StepError

logger = logging.getLogger("finres.agent.sandbox")

DEFAULT_IDENTIFIER = "aws.codeinterpreter.v1"
SESSION_TIMEOUT_SECONDS = 300
EXECUTE_TOOL = "executeCode"
LANGUAGE = "python"

# Asked once per session. The answer is reported, which is what makes "no chart" a stated
# fact rather than an inference from a missing field.
LIBRARY_PROBE = """
import importlib, json
available = {}
for name in ("pandas", "numpy", "matplotlib"):
    try:
        importlib.import_module(name)
        available[name] = True
    except ImportError:
        available[name] = False
print(json.dumps(available))
"""

RATIOS_TEMPLATE = """
import json
figures = json.loads({figures!r})
revenue = figures.get("revenue") or []
income = figures.get("net_income") or []
answer = {{"margins": [], "growth": []}}
for period, value in enumerate(revenue):
    if value and period < len(income) and income[period] is not None:
        answer["margins"].append(round(income[period] / value, 4))
for period in range(1, len(revenue)):
    previous = revenue[period - 1]
    if previous:
        answer["growth"].append(round((revenue[period] - previous) / previous, 4))
print(json.dumps(answer))
"""

CHART_TEMPLATE = """
import base64, io, json
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
series = json.loads({series!r})
figure, axes = plt.subplots()
axes.bar(list(series), [series[name] for name in series])
axes.set_title("Peer comparison")
buffer = io.BytesIO()
figure.savefig(buffer, format="png")
print(json.dumps({{"png_base64_chars": len(base64.b64encode(buffer.getvalue()))}}))
"""

CHART_SKIPPED_NOTE = (
    "no plotting library is available in the sandbox, so no chart was drawn. The ratios and "
    "growth rates above were still computed there."
)


class Session:
    """One Code Interpreter session, used as a context manager so the stop cannot be missed."""

    def __init__(self, client, *, identifier: str = DEFAULT_IDENTIFIER, name: str = "",
                 timeout: int = SESSION_TIMEOUT_SECONDS, calls=None):
        self.client = client
        self.identifier = identifier
        self.name = name
        self.timeout = timeout
        self.calls = calls
        self.session_id = ""

    def __enter__(self) -> "Session":
        try:
            if self.calls is not None:
                self.calls.record("bedrock-agentcore:StartCodeInterpreterSession")
            started = self.client.start_code_interpreter_session(
                codeInterpreterIdentifier=self.identifier,
                name=self.name,
                sessionTimeoutSeconds=self.timeout,
            )
        except Exception as exc:  # noqa: BLE001
            raise errors.translate(exc, context="start_code_interpreter_session") from exc
        self.session_id = started.get("sessionId", "")
        return self

    def __exit__(self, *_exception) -> bool:
        if not self.session_id:
            return False
        try:
            if self.calls is not None:
                self.calls.record("bedrock-agentcore:StopCodeInterpreterSession")
            self.client.stop_code_interpreter_session(
                codeInterpreterIdentifier=self.identifier, sessionId=self.session_id)
        except Exception as exc:  # noqa: BLE001 — a failed stop never masks the outcome
            logger.warning("could not stop code interpreter session %s: %s",
                           self.session_id, exc)
        return False

    def run(self, code: str) -> dict:
        """One ``executeCode`` call, read back or refused with the reason it was refused."""
        try:
            if self.calls is not None:
                self.calls.record("bedrock-agentcore:InvokeCodeInterpreter")
            answer = self.client.invoke_code_interpreter(
                codeInterpreterIdentifier=self.identifier,
                sessionId=self.session_id,
                name=EXECUTE_TOOL,
                arguments={"language": LANGUAGE, "code": code},
            )
        except Exception as exc:  # noqa: BLE001
            raise errors.translate(exc, context="invoke_code_interpreter") from exc
        return read_result(answer)


# The response shape, from the two sources that document it rather than from the envelope
# this reader happened to receive. botocore's own service model for ``bedrock-agentcore``
# (apiVersion 2024-02-28) declares ``InvokeCodeInterpreterResponse`` with a required
# ``stream`` payload, an event stream whose ``result`` event carries:
#
#   content           a list of blocks — "standard output from the code execution, such as
#                     print statements, console output, and text representations of results"
#   structuredContent taskId, taskStatus, stdout, stderr, exitCode, executionTime
#   isError           "If true, the content contains error messages or exception
#                     information. If false, the content contains successful execution
#                     results."
#
# The developer guide says the same in prose, and says which member to prefer: "For
# successful code execution, the output will be in content[0].text and also in
# structuredContent.stdout. Check isError field to see if there was an error."
# <https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/code-interpreter-building-agents.html>
#
# Two consequences for this reader. The stream has to be iterated — it is the payload, not a
# nested dict, which is why walking the response for a ``text`` member found nothing. And
# ``structuredContent.stdout`` is read before the ``content`` blocks, because it holds what
# the program printed and nothing else: that is what makes a marker around the templates'
# JSON unnecessary rather than merely untidy.
STREAM_KEY = "stream"
RESULT_KEY = "result"
EXCERPT_CHARS = 300


def result_events(answer) -> list:
    """The ``result`` events in the response's stream, materialised so they can be re-read.

    An event stream is a one-shot iterator, so a reader that walked it lazily would leave
    nothing behind for an error message to quote — which is the other half of why an empty
    result used to be undiagnosable.
    """
    stream = answer.get(STREAM_KEY) if isinstance(answer, dict) else None
    if stream is None:
        return []
    events = []
    for event in stream:
        result = event.get(RESULT_KEY) if isinstance(event, dict) else None
        if isinstance(result, dict):
            events.append(result)
    return events


def printed_json(result: dict):
    """The JSON object one ``result`` event printed, or ``None`` if none of it is one.

    ``structuredContent.stdout`` first, then the ``content`` text blocks. In both the object
    is located wherever it sits rather than at position zero: requiring it first was the
    original defect, and the templates print JSON unconditionally but need not print it
    alone.
    """
    structured = result.get("structuredContent") or {}
    candidates = [structured.get("stdout")]
    candidates.extend(block.get("text") for block in (result.get("content") or [])
                      if isinstance(block, dict))
    for text in candidates:
        if not isinstance(text, str):
            continue
        found = _json_object_in(text)
        if found is not None:
            return found
    return None


def _json_object_in(text: str):
    """The first complete JSON object in ``text``, from wherever it starts."""
    decoder = json.JSONDecoder()
    for start, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def error_text(events: list) -> str:
    """The sandbox's own words for why it failed: its stderr, else its content text."""
    for result in events:
        structured = result.get("structuredContent") or {}
        stderr = structured.get("stderr") or ""
        if stderr.strip():
            return stderr.strip()
    texts = [block.get("text") or "" for result in events
             for block in (result.get("content") or []) if isinstance(block, dict)]
    joined = "\n".join(text for text in texts if text.strip()).strip()
    return joined or "the result reported an error and carried no message with it"


def describe(events: list) -> str:
    """What the sandbox actually returned, short enough to put in an error message."""
    if not events:
        return "no result event at all"
    described = []
    for result in events:
        structured = result.get("structuredContent") or {}
        fields = [f"isError={bool(result.get('isError'))}"]
        for name in ("taskStatus", "exitCode"):
            if structured.get(name) is not None:
                fields.append(f"{name}={structured[name]!r}")
        for name in ("stdout", "stderr"):
            fields.append(f"{name}={_excerpt(structured.get(name))}")
        texts = " ".join(str(block.get("text") or "")
                         for block in (result.get("content") or [])
                         if isinstance(block, dict))
        fields.append(f"content={_excerpt(texts)}")
        described.append(", ".join(fields))
    return "; ".join(described)


def _excerpt(text) -> str:
    if not isinstance(text, str) or not text:
        return "''"
    if len(text) > EXCERPT_CHARS:
        return f"{text[:EXCERPT_CHARS]!r} (truncated from {len(text)} characters)"
    return repr(text)


EXECUTION_FAILED_REMEDY = (
    "The sandbox ran and refused the code, so this is neither a permissions problem nor a "
    "reader problem: the traceback above is the sandbox's own. The code came from a template "
    "in this module, so that template is what to fix. The step is skippable with its toggle "
    "while it is investigated."
)
UNREADABLE_REMEDY = (
    "The call succeeded and the sandbox returned a result, so nothing is wrong with the "
    "role's permissions or with the code that ran — this reader did not find a JSON object "
    "where the documented shape puts one. Compare what arrived, quoted above, against "
    "structuredContent.stdout and content[].text as the header comment in this module "
    "documents them; a shape change belongs in that comment and in the fixtures before it "
    "belongs in the reader. The step is skippable with its toggle while it is investigated."
)


def read_result(answer) -> dict:
    """What the sandbox printed, or a ``StepError`` naming which half of it failed.

    The two failures this separates used to be the same empty dict. Code that raised inside
    the sandbox comes back with ``isError`` set and a traceback; a response this reader does
    not recognise comes back without one. The first is fixed in a template and the second in
    this reader, so reporting either as an empty success — as this module did — hid both.
    Neither is raised past the step: ``run_step`` turns a ``StepError`` into a reported
    ``error`` and the session carries on.
    """
    events = result_events(answer)
    failed = [result for result in events if result.get("isError")]
    if failed:
        logger.error("the sandbox returned an error result: %s", describe(failed))
        raise StepError(
            f"the code raised inside the sandbox: {error_text(failed)}",
            remedy=EXECUTION_FAILED_REMEDY,
            code="sandbox_execution_failed",
        )
    for result in events:
        printed = printed_json(result)
        if printed is not None:
            return {"raw": events, "printed": printed}
    logger.error("could not read the sandbox result: %s", describe(events))
    raise StepError(
        "the sandbox ran without error and this reader found no JSON object in what it "
        f"returned, which was: {describe(events)}",
        remedy=UNREADABLE_REMEDY,
        code="sandbox_result_unreadable",
    )


def analyse(client, *, figures: dict, peers: dict, identifier: str = DEFAULT_IDENTIFIER,
            name: str = "", calls=None) -> dict:
    """The whole quant step: probe, ratios, chart or a stated skip. One session for all three.

    Only the printed value reaches the detail, deliberately: the raw result events stay on
    each :meth:`Session.run` return, and :func:`read_result` has already quoted them into
    the ``StepError`` and the log by the time anything here could have discarded them. What
    this must never go back to is reading ``["printed"]`` out of a result that failed —
    ``read_result`` raises instead of returning an empty dict so that cannot happen again.
    """
    with Session(client, identifier=identifier, name=name, calls=calls) as session:
        libraries = session.run(LIBRARY_PROBE)["printed"]
        ratios = session.run(RATIOS_TEMPLATE.format(figures=json.dumps(figures)))["printed"]
        result = {"session_id": session.session_id, "libraries": libraries,
                  "ratios": ratios}
        if libraries.get("matplotlib") and peers:
            result["chart"] = session.run(
                CHART_TEMPLATE.format(series=json.dumps(peers)))["printed"]
        else:
            result["chart"] = {"skipped": True, "reason": CHART_SKIPPED_NOTE}
        return result
