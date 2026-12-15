"""Which MCP revision the wire carries: negotiated, or pinned, but never assumed.

Three wire positions have to agree about one value — the ``MCP-Protocol-Version`` header on
a gateway call, ``mcpProtocolVersion`` on ``InvokeAgentRuntime``, and ``protocolVersion`` in
the MCP ``initialize`` body — so the value is resolved here and read from here by both
transports rather than spelled in either.

**Why this is not a constant.** It was one. It said ``2025-06-18``, and every tool call
against a gateway that accepts only ``2025-03-26`` came back as JSON-RPC ``-32600
Unsupported protocol version`` with the revisions it does accept listed in
``error.data.supported``. Changing the constant to the older revision would swap one brittle
assumption for another: a gateway that accepts the newer one would then be spoken to in an
older protocol for no reason a reader could see, and the next revision bump would fail the
same way. The server states what it accepts, so the client reads it.

**What happens on a refusal.** The preferred revision goes out first. A refusal carrying a
supported list becomes the highest revision both sides speak, the call is retried once, and
the choice is remembered for the life of the process, so no later call pays for the same
round trip. A refusal advertising nothing this client speaks is a loud failure naming both
lists: proceeding silently, or downgrading silently to a revision nobody has run this client
against, is how a protocol mismatch stops being an error in a log and becomes a wrong number
in a cost report.

**The pin.** ``[runtime].mcp_protocol_version`` reaches a runtime as
``FINRES_MCP_PROTOCOL_VERSION`` and means "send exactly this and negotiate nothing", for an
operator who needs one determined revision on the wire. A pinned revision the server refuses
is an error naming the key, never a downgrade: an operator who asked for determinism gets
it, including when determinism is the thing that is wrong. The pin is shape-checked and not
value-checked, because a stage may accept a revision newer than anything below and pinning
it is exactly what the key is for.

**One process, one negotiated revision.** The state below is module-level and per-process,
which is the right granularity because each container speaks MCP to one peer: ``market_data``
to the tool gateway, the orchestrator to the Runtime data plane. :func:`reset` exists for
tests, as ``runtime_invoke.reset_initialized`` does, and nothing in an agent calls it.
"""

from __future__ import annotations

import logging
import os
import re

from agents.common import contract
from agents.common.steps import StepError

logger = logging.getLogger("finres.agent.mcp")

# The revision this client prefers, and every revision it can speak, newest first. Both are
# published values: a reader forking this repository gets the newest protocol by default,
# and the fallback is a revision this client has actually been run against rather than
# whatever a server happens to offer.
PREFERRED_VERSION = "2025-06-18"
SPEAKABLE_VERSIONS = ("2025-06-18", "2025-03-26")

# An MCP revision is a date, and the shape is all that is checked. A server may advertise a
# revision newer than anything above, and an operator may pin one; neither is this module's
# business to second-guess, and a shape check still catches the typo and the pasted URL.
VERSION_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")

# JSON-RPC's "invalid request" code, which is what a gateway refusing a revision answers
# with. The revisions it does accept travel in `error.data.supported`.
UNSUPPORTED_VERSION_CODE = -32600
SUPPORTED_FIELD = "supported"

# How the resolved revision is reported into a step result, and from there into the run
# manifest. The names are owned by the contract because two layers read them.
VERSION_FIELD = contract.MCP_PROTOCOL_VERSION_FIELD
SOURCE_FIELD = contract.MCP_PROTOCOL_SOURCE_FIELD

# Where the revision on the wire came from. Recorded beside it, because "2025-03-26 because
# the gateway asked for it" and "2025-03-26 because an operator pinned it" are different
# facts about a run.
SOURCE_PREFERRED = "preferred"
SOURCE_PINNED = "pinned"
SOURCE_NEGOTIATED = "negotiated"

# The one revision this process negotiated, if a peer refused the preferred one. A dict
# rather than a module global so the reset below cannot leave a stale name bound.
_NEGOTIATED: dict = {}


def reset() -> None:
    """Forget the negotiated revision. Called by tests; never by an agent."""
    _NEGOTIATED.clear()


def pinned_version(environ=None) -> str:
    """``FINRES_MCP_PROTOCOL_VERSION``, or ``""`` when nothing is pinned."""
    environment = environ if environ is not None else os.environ
    value = (environment.get(contract.ENV_MCP_PROTOCOL_VERSION) or "").strip()
    if not value:
        return ""
    if not VERSION_PATTERN.fullmatch(value):
        raise StepError(
            f"{contract.ENV_MCP_PROTOCOL_VERSION}={value!r} is not an MCP revision. A "
            "revision is a date of the form YYYY-MM-DD.",
            remedy=(
                f"It comes from [runtime].mcp_protocol_version. Remove it to negotiate the "
                f"revision with the server, which is the default and needs no value, or "
                f"pin one of {', '.join(SPEAKABLE_VERSIONS)}."
            ),
            code="mcp_protocol_pin_invalid",
        )
    return value


def version(environ=None) -> str:
    """The revision the next call sends: the pin, else what was negotiated, else preferred."""
    return pinned_version(environ) or _NEGOTIATED.get("version") or PREFERRED_VERSION


def source(environ=None) -> str:
    """Where that revision came from, as one of the three ``SOURCE_*`` values."""
    if pinned_version(environ):
        return SOURCE_PINNED
    if _NEGOTIATED.get("version"):
        return SOURCE_NEGOTIATED
    return SOURCE_PREFERRED


def describe(environ=None) -> dict:
    """The revision and its source, as a step result stamps them for the run manifest."""
    return {VERSION_FIELD: version(environ), SOURCE_FIELD: source(environ)}


def advertised(error: dict) -> list:
    """The revisions a refusal says the server accepts, in the order it listed them."""
    data = (error or {}).get("data") or {}
    listed = data.get(SUPPORTED_FIELD)
    if isinstance(listed, str):
        listed = [listed]
    return [str(item).strip() for item in (listed or []) if str(item).strip()]


def refuses_version(error: dict) -> bool:
    """Whether a JSON-RPC error object is a refusal of the revision we asked for.

    Both halves are required: ``-32600`` alone is "invalid request", which a malformed
    ``tools/call`` also earns, and negotiating in answer to that would retry a broken
    request with a different header and report the wrong cause. The ``supported`` member is
    what makes it a statement about revisions. An empty list there still counts — the server
    has said "not this one, and nothing else either", which is a loud failure below rather
    than something to be read as silence.
    """
    if not isinstance(error, dict) or error.get("code") != UNSUPPORTED_VERSION_CODE:
        return False
    return SUPPORTED_FIELD in (error.get("data") or {})


def negotiate(error: dict, *, requested: str, peer: str, environ=None) -> str:
    """The revision to retry with, remembered for the rest of this process.

    Raises rather than returning when there is nothing honest to retry with: a pin the
    server refuses, or a supported list this client cannot speak.
    """
    listed = advertised(error)
    named = ", ".join(listed) or "(nothing it named)"
    pin = pinned_version(environ)
    if pin:
        raise StepError(
            f"{peer} refused MCP revision {pin!r}, which is pinned, and accepts {named}.",
            remedy=(
                "[runtime].mcp_protocol_version pins the revision and disables negotiation, "
                "so this was not downgraded. Set it to a revision the server accepts, or "
                "remove it to negotiate — negotiation is the default and needs no value."
            ),
            code="mcp_protocol_pin_refused",
        )
    mutual = sorted(set(listed) & set(SPEAKABLE_VERSIONS), reverse=True)
    if not mutual:
        raise StepError(
            f"{peer} refused MCP revision {requested!r} and accepts {named}, none of which "
            f"this client speaks. It speaks {', '.join(SPEAKABLE_VERSIONS)}.",
            remedy=(
                "Nothing was downgraded, deliberately: speaking an untested revision would "
                "produce turns that look successful and spans whose figures nobody can "
                "stand behind. Add the server's revision to SPEAKABLE_VERSIONS in "
                "agents/common/mcp_protocol.py once this client has been run against it."
            ),
            code="mcp_protocol_unsupported",
        )
    chosen = mutual[0]
    _NEGOTIATED["version"] = chosen
    logger.warning(
        "%s refused MCP revision %s and advertised %s; negotiated %s for this process.",
        peer, requested, listed, chosen)
    return chosen
