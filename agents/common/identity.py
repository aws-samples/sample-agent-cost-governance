"""Session identity: the 33–256 bound, enforced on the agent side.

``InvokeAgentRuntimeRequest.runtimeSessionId`` is min 33, max 256, and the service rejects
anything outside that with a 400 before the agent is reached. The driver already generates
within the bounds; this module is the other half, and it exists because of what the
orchestrator does: it forwards a session id that arrived **over the network** into up to
three specialist hops. Without validation here, one 24-character id in a payload becomes
three 400s downstream and a session with no evidence in it (AC-13).

Inbound and outbound are deliberately asymmetric:

* **inbound**, an out-of-bounds id is a turn-level error *and* a compliant id is minted, so
  the session still produces spans and the report says what happened;
* **outbound**, an unvalidated id is never passed to ``invoke_agent_runtime`` — the request
  is not built at all.
"""

from __future__ import annotations

import os
import uuid

from agents.common import contract
from agents.common.steps import StepError

MINTED_PREFIX = "finres"
SOURCE_PAYLOAD = "payload"
SOURCE_RUNTIME_ENV = "runtime_env"
SOURCE_MINTED = "minted"


def validated_session_id(candidate: str, source: str) -> str:
    """The id, or a ``StepError`` naming the length, the bound and the fix."""
    value = str(candidate or "").strip()
    low, high = contract.SESSION_ID_MIN_LENGTH, contract.SESSION_ID_MAX_LENGTH
    if low <= len(value) <= high:
        return value
    raise StepError(
        f"the {source} session id is {len(value)} characters; runtimeSessionId must be "
        f"{low}..{high}.",
        remedy=(
            "The service rejects an out-of-bounds id with a 400 before the agent is "
            f"reached. Send an id of at least {low} characters — the driver generates one, "
            "and this agent mints one when the payload's is unusable."
        ),
        code="session_id_out_of_bounds",
    )


def mint_session_id() -> str:
    """A compliant id, long enough by construction rather than by luck."""
    minted = f"{MINTED_PREFIX}-{uuid.uuid4()}-{uuid.uuid4().hex}"
    return minted[: contract.SESSION_ID_MAX_LENGTH]


def resolve_session_id(payload: dict, environ=None) -> dict:
    """Where this turn's session id came from, and whether it had to be replaced.

    Payload, else the runtime's own session variable, else minted — and in every case the
    result reports the source, because "which id did this session actually use" is the
    first question a failed reconciliation raises.
    """
    environment = environ if environ is not None else os.environ
    candidate = str((payload or {}).get("session_id") or "").strip()
    source = SOURCE_PAYLOAD
    if not candidate:
        candidate = environment.get(contract.ENV_RUNTIME_SESSION_ID, "").strip()
        source = SOURCE_RUNTIME_ENV
    if not candidate:
        return {"session_id": mint_session_id(), "source": SOURCE_MINTED, "error": None}
    try:
        return {"session_id": validated_session_id(candidate, source), "source": source,
                "error": None}
    except StepError as exc:
        return {"session_id": mint_session_id(), "source": SOURCE_MINTED,
                "error": exc.as_dict(), "rejected_length": len(candidate),
                "rejected_source": source}


def mcp_session_id(session_id: str) -> str:
    """The MCP ``Mcp-Session-Id`` for a turn, derived from the validated session id.

    One id, two headers: the service validates ``runtimeSessionId`` against 33–256 and the
    MCP header has no such bound, so deriving the second from the first keeps a single
    identifier across both protocols instead of inventing a parallel one.
    """
    return validated_session_id(session_id, "outbound")
