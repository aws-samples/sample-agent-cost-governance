"""The session plan: how many sessions, which ids, which tenant and user on each.

Separated from the driver because it is the half with a hard contract and no I/O.
``InvokeAgentRuntimeRequest.runtimeSessionId`` is shape ``SessionType`` — minimum 33,
maximum 256 — and an id outside that range is rejected with a 400 before the agent is
reached, so a run that generates one has not discovered anything about cost governance.
The agent validates the same two bounds on the way in (``agents/common/identity.py``);
this is the driver's half of that contract, and it fails while the plan is being built
rather than on the first invocation.
"""

from __future__ import annotations

import urllib.parse
import uuid

from agents.common import contract
from e2e.common import config

# Characters a generated id costs beyond its prefix: "-NNNN-" plus 32 hex characters of
# uuid4. Kept beside the format string below so the two cannot drift.
SESSION_ID_SUFFIX_LENGTH = len("-0000-") + 32

# The ids that travel in the W3C ``baggage`` header, and the session field each comes
# from. The agent's baggage span processor allowlists exactly these keys
# (FINRES_BAGGAGE_SPAN_ATTRIBUTES), so the two lists are the same list.
BAGGAGE_FIELDS = (
    (contract.SESSION_ID_KEY, "session_id"),
    (contract.TENANT_ID_KEY, "tenant_id"),
    (contract.USER_ID_KEY, "user_id"),
)

# What one session profile may set, each falling back to the run-wide flag of the same name.
# A profile that omits a field keeps the flag's value, so a run driven with no profiles is
# planned exactly as it was before profiles existed — which is what keeps every documented
# invocation unaffected.
#
# These four are the fields that change a session's COST, which is why they are the ones a
# profile carries: ``turns`` multiplies everything, ``require_specialists`` decides how many
# specialists (and therefore how many priced primitives) a turn engages, ``prompt`` decides
# the token volume and steers the router, and ``tenant_id`` decides who the cost rolls up to.
# ``label`` carries no behaviour and is recorded so a reader can line a session in the
# console up against the profile that produced it.
PROFILE_FIELDS = ("label", "turns", "prompt", "require_specialists", "tenant_id")


def runtime_bounds() -> tuple:
    """``(min, max, pattern or None)`` for the Runtime data plane.

    A target whose data plane constrains the id more tightly supplies its own triple, which
    is why the bounds are a value passed into :func:`build_plan` rather than two constants
    read inside it.
    """
    return (config.SESSION_ID_MIN_LENGTH, config.SESSION_ID_MAX_LENGTH, None)


def session_id_for(prefix, index, min_length=None, max_length=None, pattern=None) -> str:
    """An id the data plane accepts, or a ``ConfigError`` before any traffic.

    The 32-hex suffix carries the length and keeps the id unique per session; the prefix
    and index stay in front so the id is readable in the console and in span attributes.
    """
    import re

    min_length = config.SESSION_ID_MIN_LENGTH if min_length is None else min_length
    max_length = config.SESSION_ID_MAX_LENGTH if max_length is None else max_length
    session_id = f"{prefix}-{index:04d}-{uuid.uuid4().hex}"
    if not (min_length <= len(session_id) <= max_length):
        raise config.ConfigError(
            f"generated session id is {len(session_id)} characters ({session_id!r}); the "
            f"data plane requires {min_length}-{max_length} (runtimeSessionId). Choose a "
            f"--session-prefix between 1 and {max_length - SESSION_ID_SUFFIX_LENGTH} "
            "characters."
        )
    if pattern and not re.fullmatch(pattern, session_id):
        raise config.ConfigError(
            f"generated session id {session_id!r} does not match the data plane's pattern "
            f"{pattern!r}. Use a --session-prefix of letters, digits, dashes and "
            "underscores only, starting with a letter or digit."
        )
    return session_id


def build_plan(args, run_id, enabled_steps, bounds=None, extra_fields=None,
               profiles=None) -> list:
    """One record per session: its id, its tenant, its user and the steps it may run.

    ``extra_fields`` is how a target records an id this module has no vocabulary for,
    without the shared plan growing a field only one target uses.

    ``profiles`` is one validated object per session, in order, applied over the run-wide
    flags. It is passed in rather than read from a path, because this module is the half
    with a hard contract and no I/O: the driver owns reading and validating the file
    (``activity.load_session_profiles``), this owns what a profile means.
    """
    tenants = [t.strip() for t in (args.tenants or "").split(",") if t.strip()]
    users = [u.strip() for u in (args.users or "").split(",") if u.strip()]
    prefix = args.session_prefix or f"finres-{run_id}"
    if args.sessions_without_tenant > args.sessions:
        raise config.ConfigError(
            f"--sessions-without-tenant ({args.sessions_without_tenant}) exceeds "
            f"--sessions ({args.sessions})."
        )
    profiles = list(profiles or ())
    if profiles and len(profiles) != args.sessions:
        raise config.ConfigError(
            f"--session-profiles carries {len(profiles)} profile(s) and --sessions is "
            f"{args.sessions}. It is one profile per session, in order, so a session in the "
            "console can be read against the profile that produced it."
        )
    # The run-wide fallbacks. Read with getattr because a module owning another target
    # supplies its own parser and need not have grown every flag this one has.
    default_turns = int(getattr(args, "turns", 1) or 1)
    default_prompt = getattr(args, "prompt", "") or ""
    default_required = [role.strip()
                        for role in (getattr(args, "require_specialists", "") or "").split(",")
                        if role.strip()]
    min_length, max_length, pattern = bounds or runtime_bounds()
    plan = []
    for index in range(args.sessions):
        profile = profiles[index] if profiles else {}
        # The no-tenant sessions come first, so a single-session run with
        # --sessions-without-tenant 1 is unambiguous.
        tenant = ""
        if tenants and index >= args.sessions_without_tenant:
            tenant = tenants[(index - args.sessions_without_tenant) % len(tenants)]
        plan.append(
            {
                "session_id": session_id_for(prefix, index, min_length, max_length, pattern),
                "label": profile.get("label") or None,
                "tenant_id": profile.get("tenant_id") or tenant or None,
                "user_id": (users[index % len(users)] if users else None),
                "turns": int(profile.get("turns") or default_turns),
                "prompt": profile.get("prompt") or default_prompt,
                "require_specialists": list(profile.get("require_specialists")
                                            if profile.get("require_specialists") is not None
                                            else default_required),
                "enabled_steps": dict(enabled_steps),
                "enabled_steps_source": "driver --primitives (intent)",
                **(extra_fields or {}),
            }
        )
    return plan


def baggage_header(session, extra=()) -> str:
    """The W3C ``baggage`` header carrying the cost-governance ids.

    Tenant and user travel here as well as in the payload, because the header is what
    reaches spans the agent does not create itself: the container's baggage span processor
    copies the allowlisted keys onto every span started inside it, including the inbound
    SERVER span. The payload copy is the second path, for the attributes the agent stamps
    on its own step spans.

    A session with no tenant id omits the key. Absent means absent — never ``null``, never
    an empty value — because S9 asserts that an omitted tenant reports as unassigned
    rather than as a tenant whose name happens to be empty.
    """
    pairs = []
    for key, field in tuple(BAGGAGE_FIELDS) + tuple(extra):
        value = session.get(field)
        if value:
            pairs.append((key, value))
    return ",".join(
        f"{key}={urllib.parse.quote(str(value), safe='')}" for key, value in pairs
    )
