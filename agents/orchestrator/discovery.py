"""Finding the fleet by resource tag, so adding a specialist needs no orchestrator change.

**There is no runtime ARN anywhere in this module, and a test asserts it** (AC-10). An ARN
in an environment variable would be simpler and would defeat the premise: specialist teams
deploy independently, a fifth specialist would mean editing and redeploying the
orchestrator, and the configuration would carry an account id.

What the orchestrator knows is one variable, ``FINRES_FLEET``. From it:

1. ``ListAgentRuntimes``, paginated.
2. Shortlist by name — keep runtimes whose name starts with ``<fleet>_`` and whose status is
   ``READY``. A cheap pre-filter, not the authority, and it is what bounds the number of tag
   calls in an account with unrelated runtimes in it.
3. ``ListTagsForResource`` per shortlisted candidate, keeping it only if ``finres:fleet``
   matches and ``finres:role`` is present and is **not** this agent's own role.
4. Read the capability line from ``description`` and cache the result for the microVM's life.

The list response carries no tags — ``ListAgentRuntimes`` takes only ``maxResults`` and
``nextToken``, and the summary shape has no ``tags`` member — so the per-candidate tag call
is not a fallback for a faster path that might exist. It is the only path.

A missing role fails **closed**: the turn reports an error naming the role, the fleet value
it filtered on and both tags it expected, and the session continues. One unavailable
specialist must not destroy a five-turn session's evidence.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from agents.common import contract
from agents.common.steps import StepError

# The deployer tags the runtimes with these; re-exported rather than restated, so the
# filter below cannot drift from what `deploy/config.py` wrote.
FLEET_TAG_KEY = contract.FLEET_TAG_KEY
ROLE_TAG_KEY = contract.ROLE_TAG_KEY

STATUS_READY = "READY"

# One cold microVM pays for discovery once; the TTL bounds how long a fleet change takes to
# be noticed by a warm one.
CACHE_TTL_SECONDS = 300

LIST_PAGE_SIZE = 50

# A specialist's description is written by whoever deployed that runtime, so it is untrusted
# input to this agent's prompt: it is truncated and inserted as labelled data, never as
# instructions.
DESCRIPTION_LIMIT = 500

NO_CAPABILITY_LINE = "No capability line published for role {role}."

_CACHE: dict = {}


@dataclass(frozen=True)
class SpecialistRef:
    """One discovered specialist. ``arn`` came from the list call, never from configuration."""

    role: str
    arn: str
    capability: str
    qualifier: str = contract.DEFAULT_ENDPOINT_QUALIFIER


class SpecialistUnavailable(StepError):
    """No READY runtime carries the requested role's tag in this fleet."""

    def __init__(self, role: str, fleet: str):
        super().__init__(
            f"no specialist for role {role!r} was found in fleet {fleet!r}.",
            remedy=(
                f"Discovery keeps a runtime only when {FLEET_TAG_KEY}={fleet} and "
                f"{ROLE_TAG_KEY}={role} are both on it and its status is {STATUS_READY}. "
                "Check the tags on the runtime and that `apply` finished for that role; "
                "tags ride in the create call, so an untagged runtime means it was created "
                "by hand."
            ),
            code="specialist_unavailable",
        )
        self.role = role
        self.fleet = fleet


def clear_cache() -> None:
    """Forget the discovered fleet. Called by tests and by nothing else."""
    _CACHE.clear()


def discover(control_client, *, fleet: str, own_role: str, calls=None, now=None,
             ttl: int = CACHE_TTL_SECONDS) -> dict:
    """``{role: SpecialistRef}`` for every fleet member that is not this agent."""
    if not fleet:
        raise StepError(
            f"{contract.ENV_FLEET} is empty, so there is no fleet to discover.",
            remedy="The deployer sets it from name_prefix, which is also the tag value.",
            code="fleet_unset",
        )
    clock = now or time.time
    moment = clock()
    cached = _CACHE.get((fleet, own_role))
    if cached and cached["expires"] > moment:
        return cached["specialists"]

    specialists = {}
    for summary in _shortlist(control_client, fleet, calls):
        arn = summary.get("agentRuntimeArn", "")
        tags = _tags(control_client, arn, calls)
        if tags.get(FLEET_TAG_KEY) != fleet:
            continue
        role = tags.get(ROLE_TAG_KEY, "")
        if not role or role == own_role:
            # Excluding its own role is the code half of the no-recursion guard. The
            # authoritative half is the explicit IAM Deny on invoking the orchestrator,
            # because a prompt is attacker-influenced input and a self-invocation loop is
            # an unbounded cost event rather than merely a bug.
            continue
        specialists[role] = SpecialistRef(role=role, arn=arn,
                                          capability=_capability(summary, role))
    _CACHE[(fleet, own_role)] = {"expires": moment + ttl, "specialists": specialists}
    return specialists


def specialist_for(specialists: dict, role: str, fleet: str) -> SpecialistRef:
    """One specialist, or a fail-closed error naming the role, the fleet and both tags."""
    try:
        return specialists[role]
    except KeyError:
        raise SpecialistUnavailable(role, fleet) from None


def capability_map(specialists: dict) -> dict:
    """``{role: capability}`` — the whole of what the routing model is told about the fleet."""
    return {role: ref.capability for role, ref in sorted(specialists.items())}


def _shortlist(control_client, fleet: str, calls) -> list:
    prefix = f"{fleet}_"
    found = []
    token = ""  # nosec B105 - pagination cursor, not a credential
    while True:
        request = {"maxResults": LIST_PAGE_SIZE}
        if token:
            request["nextToken"] = token
        if calls is not None:
            calls.record("bedrock-agentcore-control:ListAgentRuntimes")
        answer = control_client.list_agent_runtimes(**request)
        for summary in answer.get("agentRuntimes") or []:
            if not summary.get("agentRuntimeName", "").startswith(prefix):
                continue
            if summary.get("status") != STATUS_READY:
                continue
            found.append(summary)
        token = answer.get("nextToken") or ""
        if not token:
            return found


def _tags(control_client, arn: str, calls) -> dict:
    if calls is not None:
        calls.record("bedrock-agentcore-control:ListTagsForResource")
    answer = control_client.list_tags_for_resource(resourceArn=arn)
    return answer.get("tags") or {}


def _capability(summary: dict, role: str) -> str:
    """The capability line, substituted when empty and truncated before it reaches a prompt.

    ``description`` is required in the list response but optional on the create call, so a
    runtime created by hand can come back without one. A blank bullet in the routing prompt
    is worse than a sentence saying the line is missing.
    """
    line = (summary.get("description") or "").strip()
    if not line:
        return NO_CAPABILITY_LINE.format(role=role)
    return line[:DESCRIPTION_LIMIT]
