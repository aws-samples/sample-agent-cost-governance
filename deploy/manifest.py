"""The resource manifest: one JSON file recording what exists in the account.

This is the *account-state* half of the manifest. The
driver's *run* manifest — what traffic was sent — is a different file with a different
owner (``e2e/common/manifest.py``), and conflating the two is the trap that module's own
docstring warned about.

Writes are merge-style and per-resource, so provisioning the gateways does not clobber a
runtime entry written by an earlier run, and re-running any step updates only its own
slice.

**An entry's presence is the ownership record, and there is no ownership field.** A slot
exists here if and only if this deployer provisioned what it describes, so
``teardown --confirm-delete`` deletes what is recorded and nothing else. The field this
replaces (``reused``) recorded "this run did not create it" and teardown read it as "the
customer owns it": the two agree on the first apply and diverge on every apply after it,
because writes merge, so the second run's find-then-create overwrote ``reused: false``
with ``reused: true`` and a confirmed teardown then left the whole fleet standing and
billing. Presence cannot fail that way — a merge can add an entry or update its fields,
but it cannot turn "recorded" into "not recorded". What makes presence *mean* ownership is
``deploy/preflight.py``'s collision gate (probe 28), which refuses to provision over a
resource holding one of these names that this file does not record.

The run-level slots the traffic generator needs are deliberately absent: ``e2e/common/manifest.py`` owns those.
"""

from __future__ import annotations

import json
import os
import time

from agents.common import contract

MANIFEST_VERSION = 3

# The two fields that used to answer an ownership question per entry. Writing either one
# is refused rather than ignored, so a later pass reaching for a per-entry ownership flag
# gets a failing test instead of a silently reintroduced defect, and ``save`` strips them
# so one apply migrates a file written by the old code.
RETIRED_FIELDS = ("reused", "created_by")

# Where the manifest lives by default. ``deploy/config.py``'s name table derives the real
# path from the prefix and region (``.finres/<prefix>-<region>.resources.json``); this is
# only the fallback for a caller that has no config in hand.
DEFAULT_MANIFEST_PATH = os.path.join(".finres", "resources.json")
MANIFEST_PATH_ENV_VAR = "FINRES_RESOURCE_MANIFEST"

# --------------------------------------------------------------------------------------
# Slots. One per resource the deployer owns, plus three records that are state rather
# than resources (the image digest, the account-wide Transaction Search setting, and the
# built-in tool identifiers in use).
# --------------------------------------------------------------------------------------

SLOT_STACKS = "stacks"
SLOT_BUCKET = "bucket"
SLOT_ECR_REPOSITORY = "ecr_repository"
SLOT_AGENT_IMAGE = "agent_image"
SLOT_COGNITO = "cognito"
SLOT_MEMORY = "memory"

# The two customer-owned tool resources. Owned rather than the AWS-managed built-ins for
# one reason: a `TRACES` delivery source names a resource by ARN, and the built-ins' ARNs
# carry the literal string `aws` in the account field, so they are not resources this
# account can attach a delivery to. These two are, and they are deleted by teardown.
SLOT_CODE_INTERPRETER = "code_interpreter"
SLOT_BROWSER = "browser"

# Two gateways, and the reason is a service constraint rather than tidiness: an AgentCore
# Runtime target cannot be added to an MCP protocol-type gateway, so the tool gateway sets
# protocolType MCP for its three Lambda targets and the agent gateway omits the member.
SLOT_GATEWAY_TOOLS = "gateway_tools"
SLOT_GATEWAY_AGENTS = "gateway_agents"

# Six targets: three aggregated Lambda tools on the tool gateway, three specialist
# runtimes on the agent gateway. The agent entries carry {status, tools, shape} per role,
# because a runtime target can report READY while reaching nothing.
SLOT_TOOL_TARGETS = "tool_targets"
SLOT_AGENT_TARGETS = "agent_targets"

# One slot per runtime, so a partially provisioned fleet is legible rather than one blob.
RUNTIME_SLOTS = {role: f"runtime_{role}" for role in contract.ROLES}

SLOT_RUNTIME_ENDPOINTS = "runtime_endpoints"
SLOT_EVALUATION_CONFIGS = "evaluation_configs"

# The cost-efficiency custom evaluator. Its own slot rather than a member of the one above,
# because the two are different resources with different delete calls — and because the
# evaluator's id carries a service-generated 10-character suffix, so this entry is the only
# place the id can be read back from.
SLOT_EVALUATOR = "evaluator"

# {runtime, log_group, retention} per runtime. AgentCore Runtime creates the log group
# itself and its name carries the generated runtime id, so retention is applied by the
# deployer after create rather than declared in a stack.
SLOT_LOG_RETENTION = "log_retention"

# Account-wide, hence the record: {previous_state, enabled_by_us, indexing_percentage}.
# Teardown reverts it only when enabled_by_us is true.
SLOT_TRANSACTION_SEARCH = "transaction_search"

# The per-resource TRACES deliveries deploy/tracing.py creates: the one shared delivery
# destination on the entry, and one member per resource slot carrying {source_name,
# resource_arn, delivery_id, delivery_arn}. Without these no AgentCore resource vends a
# span at all, so this entry is the record of what makes resource cost visible.
SLOT_TRACE_DELIVERIES = "trace_deliveries"

# Data, not an owned resource: the AWS-managed built-in identifiers, recorded when a
# runtime falls back to one because no owned tool resource is recorded above. Nothing is
# created for it and teardown deletes nothing from it.
SLOT_BUILTIN_TOOLS = "builtin_tools"

ALL_SLOTS = (
    SLOT_STACKS,
    SLOT_BUCKET,
    SLOT_ECR_REPOSITORY,
    SLOT_AGENT_IMAGE,
    SLOT_COGNITO,
    SLOT_MEMORY,
    SLOT_CODE_INTERPRETER,
    SLOT_BROWSER,
    SLOT_GATEWAY_TOOLS,
    SLOT_GATEWAY_AGENTS,
    SLOT_TOOL_TARGETS,
    SLOT_AGENT_TARGETS,
    *RUNTIME_SLOTS.values(),
    SLOT_RUNTIME_ENDPOINTS,
    SLOT_EVALUATION_CONFIGS,
    SLOT_EVALUATOR,
    SLOT_LOG_RETENTION,
    SLOT_TRANSACTION_SEARCH,
    SLOT_TRACE_DELIVERIES,
    SLOT_BUILTIN_TOOLS,
)


def runtime_slot(role: str) -> str:
    """The slot one role's runtime is recorded in, or a ValueError naming the roles."""
    try:
        return RUNTIME_SLOTS[role]
    except KeyError:
        raise ValueError(
            f"{role!r} is not an agent role. Known roles: {', '.join(contract.ROLES)}."
        ) from None


# --------------------------------------------------------------------------------------
# Load, save, read, write
# --------------------------------------------------------------------------------------


def default_path() -> str:
    return os.environ.get(MANIFEST_PATH_ENV_VAR) or DEFAULT_MANIFEST_PATH


def new_manifest() -> dict:
    return {
        "manifest_version": MANIFEST_VERSION,
        "kind": "resource-manifest",
        "note": "What exists in the account. Not the driver's RUN manifest, which records "
                "what traffic was sent.",
        "resources": {},
    }


def load(path=None) -> dict:
    """Load the manifest, or an empty skeleton when nothing has been provisioned yet."""
    path = path or default_path()
    if not os.path.isfile(path):
        return new_manifest()
    with open(path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    manifest.setdefault("resources", {})
    return manifest


def save(manifest: dict, path=None) -> str:
    path = path or default_path()
    manifest["updated_at"] = time.time()
    manifest["manifest_version"] = MANIFEST_VERSION
    _strip_retired_fields(manifest)
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True, default=str)
    return path


def _strip_retired_fields(manifest: dict) -> None:
    """Drop every retired field from every entry and member, in place."""
    for entry in (manifest.get("resources") or {}).values():
        if not isinstance(entry, dict):
            continue
        for field in RETIRED_FIELDS:
            entry.pop(field, None)
        for member in (entry.get("members") or {}).values():
            if isinstance(member, dict):
                for field in RETIRED_FIELDS:
                    member.pop(field, None)


def legacy_ownership_fields(manifest: dict) -> list:
    """The slot (and member) paths of entries still carrying a retired field.

    Pure, and printed by ``deploy/cli.py`` before anything acts. A manifest written by the
    old code is loaded rather than refused — it may be an operator's only record of a live
    fleet — so the warning is what tells them that teardown now plans a delete for an entry
    an older run marked ``reused: true``.
    """
    paths = []
    for slot, entry in sorted((manifest.get("resources") or {}).items()):
        if not isinstance(entry, dict):
            continue
        for field in RETIRED_FIELDS:
            if field in entry:
                paths.append(f"{slot}.{field}")
        for name, member in sorted((entry.get("members") or {}).items()):
            if not isinstance(member, dict):
                continue
            for field in RETIRED_FIELDS:
                if field in member:
                    paths.append(f"{slot}.members.{name}.{field}")
    return paths


def forget_resource(manifest: dict, slot: str) -> bool:
    """Forget one slot once its resource is gone. Absence is not an error.

    Teardown calls this after a successful delete, because an entry is a standing claim of
    ownership over a name: a kept record for a deleted resource would make a stranger's
    later resource under the same name read as this deployer's, and the next teardown would
    delete it.
    """
    return (manifest.get("resources") or {}).pop(slot, None) is not None


def forget_member(manifest: dict, slot: str, member: str) -> bool:
    """Forget one member of a keyed slot. Absence is not an error."""
    members_map = (manifest.get("resources") or {}).get(slot, {}).get("members") or {}
    return members_map.pop(member, None) is not None


def _refuse_retired_fields(fields: dict) -> None:
    present = [name for name in RETIRED_FIELDS if name in fields]
    if present:
        raise ValueError(
            f"{', '.join(present)} may not be written to the manifest: ownership is "
            "decided by an entry's presence, not by a field. A per-entry flag cannot "
            "carry that verdict, because writes merge and a later run rewrites it - which "
            "is how a confirmed teardown came to leave an entire fleet billing."
        )


def put_resource(manifest: dict, slot: str, **fields) -> dict:
    """Merge one resource's details into the manifest.

    Fields are **merged**, so any one of them can be rewritten by a later run. No decision
    may therefore be taken from a per-entry value: that is exactly what ``reused`` got
    wrong. Writing the resource at all is the record; ``deploy/teardown.py`` reads presence.
    """
    _refuse_retired_fields(fields)
    if slot not in ALL_SLOTS:
        raise ValueError(
            f"unknown resource slot {slot!r}; expected one of {list(ALL_SLOTS)}"
        )
    entry = manifest.setdefault("resources", {}).setdefault(slot, {})
    entry.update({key: value for key, value in fields.items() if value is not None})
    entry.setdefault("first_recorded_at", time.time())
    entry["last_recorded_at"] = time.time()
    return entry


def put_member(manifest: dict, slot: str, member: str, **fields) -> dict:
    """Merge one member of a keyed slot — a tool target, an agent target, a config.

    The three tool targets, three agent targets, four endpoints, four evaluation configs and
    four log-retention records are each a map keyed by tool name or role, so one failed
    member does not erase the others that worked.

    Members merge exactly as entries do, so the rule above holds here too: the member's
    presence is the record, and no field on it carries an ownership verdict.
    """
    _refuse_retired_fields(fields)
    entry = put_resource(manifest, slot)
    members = entry.setdefault("members", {})
    member_entry = members.setdefault(member, {})
    member_entry.update({key: value for key, value in fields.items() if value is not None})
    member_entry["last_recorded_at"] = time.time()
    return member_entry


def get_resource(manifest: dict, slot: str) -> dict:
    return (manifest.get("resources") or {}).get(slot) or {}


def get_member(manifest: dict, slot: str, member: str) -> dict:
    return (get_resource(manifest, slot).get("members") or {}).get(member) or {}


def members(manifest: dict, slot: str) -> dict:
    return get_resource(manifest, slot).get("members") or {}


# --------------------------------------------------------------------------------------
# Named readers, so no caller spells a slot and a field together
# --------------------------------------------------------------------------------------


def runtime(manifest: dict, role: str) -> dict:
    return get_resource(manifest, runtime_slot(role))


def runtime_arn(manifest: dict, role: str):
    return runtime(manifest, role).get("arn")


def tool_gateway_url(manifest: dict):
    return get_resource(manifest, SLOT_GATEWAY_TOOLS).get("url")


def agent_gateway_url(manifest: dict):
    return get_resource(manifest, SLOT_GATEWAY_AGENTS).get("url")


def memory_id(manifest: dict):
    return get_resource(manifest, SLOT_MEMORY).get("id")


def evaluator_id(manifest: dict):
    """The cost-efficiency evaluator's id, or ``None``.

    ``python3 -m efficiency`` reads it from here rather than deriving it: the id is the
    requested name plus a service-generated 10-character suffix, so it cannot be rebuilt
    from the name table.
    """
    return get_resource(manifest, SLOT_EVALUATOR).get("id")


def code_interpreter_id(manifest: dict):
    """The owned Code Interpreter's id, or ``None`` — in which case the config fallback wins."""
    return get_resource(manifest, SLOT_CODE_INTERPRETER).get("id")


def browser_id(manifest: dict):
    """The owned Browser's id, or ``None`` — in which case the config fallback wins."""
    return get_resource(manifest, SLOT_BROWSER).get("id")


def agent_image_digest(manifest: dict):
    """The digest-pinned image URI. A tag can move; a digest cannot, so runtimes pin this."""
    return get_resource(manifest, SLOT_AGENT_IMAGE).get("image_uri_digest")


def transaction_search_enabled_by_us(manifest: dict) -> bool:
    return bool(get_resource(manifest, SLOT_TRANSACTION_SEARCH).get("enabled_by_us"))


def describe(manifest: dict) -> str:
    """One line per slot, for printing. Keyed slots list their members underneath."""
    resources = manifest.get("resources") or {}
    if not resources:
        return "  (nothing recorded yet)"
    lines = []
    for slot in ALL_SLOTS:
        entry = resources.get(slot)
        if not entry:
            lines.append(f"  {slot:<20} -")
            continue
        identity = entry.get("arn") or entry.get("id") or entry.get("name") or ""
        flags = []
        if entry.get("status"):
            flags.append(str(entry["status"]))
        suffix = f"  [{', '.join(flags)}]" if flags else ""
        lines.append(f"  {slot:<20} {identity or '(recorded)'}{suffix}")
        for name, member in sorted((entry.get("members") or {}).items()):
            member_identity = (member.get("arn") or member.get("id")
                               or member.get("name") or "")
            member_status = member.get("status") or ""
            lines.append(f"    {name:<18} {member_identity} {member_status}".rstrip())
    return "\n".join(lines)
