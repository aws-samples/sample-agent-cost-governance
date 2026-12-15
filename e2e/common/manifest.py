"""The RUN manifest: what traffic was sent, and what the agents reported doing.

This is not the resource manifest. ``deploy/manifest.py`` records what exists in the
account; this module records one run of traffic. Conflating the two is the trap the
predecessor module's own docstring warned about, which is why they are two files with two
owners: the deployer writes that one, the driver writes this one.

The manifest is what the assertions reconcile the span stream against. Without it there is
nothing to compare spans to, so three things are recorded explicitly rather than inferred:

* **``enabled_steps`` is the union across the fleet** of what configuration permitted. Four
  runtimes can each have a different ``FINRES_STEP_*`` set, and S8 deliberately varies them
  per runtime, so a single per-session map would hide exactly what that case is measuring.
  The union answers "could this primitive have run at all in this session".
* **``reported`` is what actually happened**, per turn, from the orchestrator's own
  response: ``{turn, dispatched, transport, steps: {name: {status, calls}}}``. Check 3
  asserts against this rather than against ``turns x a constant``, because a freely routed
  turn legitimately skips specialists and arithmetic would fail a correct run.
* **A manifest with no ``reported`` block loads and is flagged.** It is never silently
  defaulted: :func:`flags` returns :data:`FLAG_NO_REPORTED` naming the sessions, and check 3
  WARNs instead of falling back to the arithmetic the block replaced. A silent fallback
  would reintroduce the false failures by the back door.
"""

from __future__ import annotations

import json
import os
import time

from agents.common import contract

MANIFEST_VERSION = 3
KIND = "run-manifest"

MANIFEST_PATH_ENV_VAR = "FINRES_RUN_MANIFEST"
DEFAULT_MANIFEST_PATH = "run-manifest.json"

# The per-turn record's keys, named once so the writer and the readers cannot disagree.
REPORTED = "reported"
REPORTED_TURN = "turn"
REPORTED_DISPATCHED = "dispatched"
REPORTED_TRANSPORT = "transport"
REPORTED_STEPS = "steps"
REPORTED_STATUS = "status"
REPORTED_CALLS = "calls"

# The step-result and transport vocabularies the agent writes. Re-exported from the
# contract, not restated: these are the values this module's readers compare against, so a
# second copy here is the one way the writer and the readers could disagree.
STATUS_OK = contract.STATUS_OK
STATUS_SKIPPED = contract.STATUS_SKIPPED
STATUS_ERROR = contract.STATUS_ERROR
STATUSES = contract.STATUSES

TRANSPORT_RUNTIME = contract.TRANSPORT_RUNTIME
TRANSPORT_GATEWAY = contract.TRANSPORT_GATEWAY

# Which MCP revision carried this run's traffic. The agents stamp it on the hop that sent
# it — the gateway step and the dispatch to a specialist — and the driver folds the set up
# to the run, because "which protocol was on the wire" is a fact about the run and a reader
# should not have to dig through one turn's step detail to find it. It is recorded rather
# than asserted: the point is that a run record says what happened, including a downgrade.
MCP_PROTOCOL = "mcp_protocol"
MCP_PROTOCOL_VERSION_FIELD = contract.MCP_PROTOCOL_VERSION_FIELD
MCP_PROTOCOL_SOURCE_FIELD = contract.MCP_PROTOCOL_SOURCE_FIELD

# Flags a load reports rather than fixing. Each one means "an assertion downstream will be
# weaker than it looks, and here is why".
FLAG_NO_REPORTED = "no-reported-block"
FLAG_NO_SESSIONS = "no-sessions"
FLAG_PARTIAL_REPORTED = "partial-reported-block"


class ManifestError(RuntimeError):
    """The manifest could not be read, or says something structurally impossible."""


def default_path() -> str:
    return os.environ.get(MANIFEST_PATH_ENV_VAR) or DEFAULT_MANIFEST_PATH


def new_manifest(run_id: str, **fields) -> dict:
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "kind": KIND,
        "run_id": run_id,
        "cost_total_key": contract.COST_TOTAL_KEY,
        "cost_currency_key": contract.COST_CURRENCY_KEY,
        "sessions": [],
    }
    manifest.update({key: value for key, value in fields.items() if value is not None})
    return manifest


def load(path=None) -> dict:
    """Load a run manifest and attach :func:`flags`. Never defaults a missing block."""
    path = path or default_path()
    if not os.path.isfile(path):
        raise ManifestError(
            f"run manifest not found: {path}. The driver writes it "
            "(python3 -m e2e.drive.activity --manifest <path>)."
        )
    with open(path, encoding="utf-8") as handle:
        try:
            manifest = json.load(handle)
        except ValueError as exc:
            raise ManifestError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ManifestError(f"{path} does not contain a manifest object.")
    manifest.setdefault("sessions", [])
    manifest["flags"] = flags(manifest)
    return manifest


def save(manifest: dict, path=None) -> str:
    path = path or default_path()
    manifest["manifest_version"] = MANIFEST_VERSION
    manifest["kind"] = KIND
    manifest["written_at"] = time.time()
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, default=str)
    return path


# --------------------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------------------


def sessions(manifest: dict) -> list:
    return [s for s in (manifest or {}).get("sessions") or [] if isinstance(s, dict)]


def session_ids(manifest: dict) -> list:
    return [str(s["session_id"]) for s in sessions(manifest) if s.get("session_id")]


def session_for(manifest: dict, session_id: str) -> dict:
    for session in sessions(manifest):
        if str(session.get("session_id")) == str(session_id):
            return session
    return {}


def new_session(session_id: str, turns: int, enabled_steps: dict, **fields) -> dict:
    """One session's record, with its ``reported`` list present and empty from the start."""
    session = {
        "session_id": session_id,
        "turns": int(turns),
        "enabled_steps": dict(enabled_steps or {}),
        REPORTED: [],
    }
    session.update({key: value for key, value in fields.items()})
    return session


def enabled_steps_union(per_runtime) -> dict:
    """The union across the fleet of what configuration permitted.

    ``per_runtime`` is either a map of ``{runtime: {step: bool}}`` or an iterable of
    ``{step: bool}`` maps. A step is in the union when **any** runtime was allowed to run
    it, because the question the union answers is "could this primitive have run at all in
    this session" — and under S8's per-runtime overrides the answer differs per runtime.
    """
    maps = list(per_runtime.values()) if isinstance(per_runtime, dict) else list(per_runtime)
    union: dict = {}
    for one in maps:
        for step, enabled in (one or {}).items():
            union[step] = bool(union.get(step)) or bool(enabled)
    return union


# --------------------------------------------------------------------------------------
# The per-turn reported block
# --------------------------------------------------------------------------------------


def reported_turn(turn: int, dispatched, transport: str, steps: dict) -> dict:
    """One per-turn record, with every step's status and call count normalised.

    A step is never omitted and never statusless: an omitted step is indistinguishable
    from a step that ran and lost its span, which is the discrimination check 3 exists to
    make.
    """
    normalised = {}
    for name, outcome in (steps or {}).items():
        if isinstance(outcome, dict):
            status = str(outcome.get(REPORTED_STATUS) or "")
            calls = outcome.get(REPORTED_CALLS, 0)
        else:
            status, calls = str(outcome or ""), 0
        if status not in STATUSES:
            raise ManifestError(
                f"step {name!r} reported status {status!r}; the step contract is "
                f"{list(STATUSES)} and a step is never omitted."
            )
        normalised[str(name)] = {REPORTED_STATUS: status, REPORTED_CALLS: int(calls or 0)}
    return {
        REPORTED_TURN: int(turn),
        REPORTED_DISPATCHED: sorted(str(role) for role in (dispatched or ())),
        REPORTED_TRANSPORT: str(transport or TRANSPORT_RUNTIME),
        REPORTED_STEPS: normalised,
    }


def put_reported(session: dict, turn_record: dict) -> dict:
    """Append one per-turn record to a session, replacing an earlier record for that turn."""
    block = session.setdefault(REPORTED, [])
    turn = turn_record.get(REPORTED_TURN)
    for index, existing in enumerate(block):
        if existing.get(REPORTED_TURN) == turn:
            block[index] = turn_record
            return session
    block.append(turn_record)
    block.sort(key=lambda record: record.get(REPORTED_TURN, 0))
    return session


def reported(session: dict):
    """The session's per-turn block, or ``None`` when it has none. Never ``[]`` for absent.

    The distinction matters: an empty list means "the driver wrote a block and no turn
    reported anything", which is a defect; ``None`` means "no block was written at all",
    which is a weaker statement about an older or interrupted run.
    """
    block = (session or {}).get(REPORTED)
    if block is None:
        return None
    return [record for record in block if isinstance(record, dict)]


def transports(session: dict) -> list:
    """The transports this session's turns actually used, in turn order."""
    return [record.get(REPORTED_TRANSPORT, TRANSPORT_RUNTIME) for record in reported(session) or ()]


def step_outcomes(session: dict) -> dict:
    """``{step: {"ok": calls, "skipped": turns, "error": turns, "turns": turns}}``.

    Summed across the session's turns, which is the granularity check 3 asserts at: a
    primitive is "reported ok" if any turn reported it ok, and "reported skipped for the
    whole session" only if every turn that mentioned it said so.
    """
    outcomes: dict = {}
    for record in reported(session) or ():
        for step, outcome in (record.get(REPORTED_STEPS) or {}).items():
            bucket = outcomes.setdefault(
                step, {STATUS_OK: 0, STATUS_SKIPPED: 0, STATUS_ERROR: 0, "turns": 0}
            )
            status = outcome.get(REPORTED_STATUS)
            bucket["turns"] += 1
            if status == STATUS_OK:
                bucket[STATUS_OK] += int(outcome.get(REPORTED_CALLS) or 0)
                bucket.setdefault("ok_turns", 0)
                bucket["ok_turns"] += 1
            elif status in (STATUS_SKIPPED, STATUS_ERROR):
                bucket[status] += 1
    return outcomes


def mcp_protocol_block(manifest: dict) -> dict:
    """``{"observed": [...], "sources": [...]}`` — the MCP revisions this run's traffic used.

    ``sources`` is as load-bearing as ``observed``: ``negotiated`` means a peer refused the
    preferred revision and the client took one from its supported list, ``pinned`` means an
    operator fixed it, and ``preferred`` means nothing refused anything. Empty lists mean no
    agent reported a revision, which is what a run of entirely failed turns looks like.
    """
    observed: set = set()
    sources: set = set()
    for session in sessions(manifest):
        for invocation in session.get("invocations") or []:
            if isinstance(invocation, dict):
                _collect_mcp_protocol(invocation.get("agent_report"), observed, sources)
    return {"observed": sorted(observed), "sources": sorted(sources)}


def _collect_mcp_protocol(node, observed: set, sources: set) -> None:
    """Walk one agent report for the two fields the agents stamp.

    A walk rather than a path. The report nests one level deeper for every agent in the
    chain — turn, specialists, role, result, steps, gateway, detail — and a written-out path
    would silently collect nothing the next time the chain grows a link, which is the
    failure mode that makes a recorded fact worse than no fact.
    """
    if isinstance(node, dict):
        for field, into in ((MCP_PROTOCOL_VERSION_FIELD, observed),
                            (MCP_PROTOCOL_SOURCE_FIELD, sources)):
            if node.get(field):
                into.add(str(node[field]))
        for value in node.values():
            _collect_mcp_protocol(value, observed, sources)
    elif isinstance(node, list):
        for value in node:
            _collect_mcp_protocol(value, observed, sources)


def dispatched_agents(manifest: dict) -> list:
    """Every specialist any session reported dispatching, plus the orchestrator.

    This is the set check 6's separability assertion reads: an agent the run says was
    exercised must have a non-zero subtotal.
    """
    agents = set()
    for session in sessions(manifest):
        for record in reported(session) or ():
            # The orchestrator is the entry point of every reported turn, so a reported
            # turn is what makes it exercised. With no reported block at all the answer is
            # "unknown", and an empty set is how check 6 is told to WARN rather than assert
            # against a set it inferred.
            agents.add(contract.ROLE_ORCHESTRATOR)
            agents.update(record.get(REPORTED_DISPATCHED) or ())
    return sorted(agents)


def flags(manifest: dict) -> list:
    """What a reader should know about this manifest before trusting an assertion over it."""
    found = []
    all_sessions = sessions(manifest)
    if not all_sessions:
        found.append(FLAG_NO_SESSIONS)
        return found
    without = [str(s.get("session_id")) for s in all_sessions if reported(s) is None]
    if len(without) == len(all_sessions):
        found.append(FLAG_NO_REPORTED)
    elif without:
        found.append(FLAG_PARTIAL_REPORTED)
    return found


def sessions_without_reported(manifest: dict) -> list:
    return [str(s.get("session_id")) for s in sessions(manifest) if reported(s) is None]


# --------------------------------------------------------------------------------------
# Gateways: which identifier belongs to which gateway
# --------------------------------------------------------------------------------------
#
# Two gateways exist because an AgentCore Runtime target cannot be added to an MCP
# protocol-type gateway. The cost consequence is that a priced `gateway` span's owner
# depends on WHICH gateway it names: the tool gateway's spans belong to market_data, the
# agent gateway's to the orchestrator. So the run manifest records both identifiers, and
# cost_attribution decides ownership from them rather than from a guess.

GATEWAY_TOOLS = "tools"
GATEWAY_AGENTS = "agents"


def gateways(manifest: dict) -> dict:
    return {
        key: str(value)
        for key, value in ((manifest or {}).get("gateways") or {}).items()
        if value
    }


def gateway_role(manifest: dict, identifier: str) -> str:
    """Which of the two gateways an identifier names, or ``""`` when it names neither.

    Matching is by containment in either direction, because the span may carry an ARN
    while the manifest recorded a URL (or the reverse), and the gateway id is the one
    substring both forms share.
    """
    if not identifier:
        return ""
    text = str(identifier)
    for key, recorded in gateways(manifest).items():
        if recorded and (recorded in text or text in recorded):
            return key
        identity = recorded.rstrip("/").split("/")[-1].split(".")[0]
        if identity and identity in text:
            return key
    return ""
