"""Which names this deployment will create, and which of them it does not own.

One question, asked twice from opposite ends. ``deploy/preflight.py`` asks it before
anything is created and refuses to provision over a name it has no record of; teardown asks
it again before any delete and refuses to remove a name it has no record of. Both read the
same predicate from this module, because a gate whose match rule differed from the create
path's would pass while ``apply`` adopted the resource anyway.

The predicate is **exact-name equality with a name this deployment creates**, not a prefix
match. Each ``agentcore.ensure_*`` looks up its own derived name, so exact equality is
precisely the set where a find-then-create would adopt; a resource called
``<prefix>-scratch-runtime`` cannot be adopted by any code path, and blocking a deployment
on it would refuse work that cannot collide. Prefix-matching names that are not expected
names are reported as context for an operator choosing a new prefix
(``prefix_matching_others``) and no verdict is taken from them.

Every list a verdict is taken from is read to the last page through ``agentcore.pages``,
which is the one pagination idiom in this codebase: a one-page read of an account whose
other workloads push this fleet off page one would report "no collision" and then adopt.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agents.common import contract
from deploy import agentcore
from deploy import manifest as manifest_module
from deploy.config import TOOL_NAMES

LABEL_RUNTIME = "runtime"
LABEL_RUNTIME_ENDPOINT = "runtime endpoint"
LABEL_GATEWAY = "gateway"
LABEL_GATEWAY_TARGET = "gateway target"
LABEL_MEMORY = "memory"
LABEL_EVALUATION_CONFIG = "evaluation config"
LABEL_EVALUATOR = "evaluator"
LABEL_STACK = "stack"

# The three ways forward out of a collision, in the order they cost the operator. (a) is
# the common cause — a run with a non-default --manifest, or a lost file — and it is the
# only remedy that costs nothing. Shared verbatim by probe 28 and by teardown's sweep, so
# the two cannot drift.
REMEDIATION = (
    "Either (a) point --manifest at the manifest for this deployment if you have it, "
    "(b) choose a different name_prefix in the config, which renames everything this "
    "deployment creates, or (c) delete the listed resources yourself if they are yours "
    "and you want them gone."
)


@dataclass(frozen=True)
class Expected:
    """One name this deployment will create, and where the manifest records it."""

    label: str
    name: str
    slot: str
    member: str = ""
    parent_slot: str = ""
    parent_member: str = ""


@dataclass(frozen=True)
class Unrecorded:
    """One expected name that exists in the account and that the manifest does not record."""

    expected: Expected
    identifier: str = ""
    parent_identifier: str = ""
    detail: dict = field(default_factory=dict)


def expected(cfg, names) -> list:
    """Every name ``apply`` would create under this config. Pure: builds no client.

    The primitive toggles are respected, so the gate checks exactly what ``apply`` would
    create and not one name more.
    """
    items = []
    for role in contract.ROLES:
        runtime_slot = manifest_module.runtime_slot(role)
        items.append(Expected(LABEL_RUNTIME, names.runtimes[role], runtime_slot))
        items.append(Expected(LABEL_RUNTIME_ENDPOINT, agentcore.DEFAULT_ENDPOINT_NAME,
                              manifest_module.SLOT_RUNTIME_ENDPOINTS, member=role,
                              parent_slot=runtime_slot))
    if cfg.enabled("gateway"):
        items.append(Expected(LABEL_GATEWAY, names.tool_gateway,
                              manifest_module.SLOT_GATEWAY_TOOLS))
        for tool in TOOL_NAMES:
            items.append(Expected(LABEL_GATEWAY_TARGET, names.tool_targets[tool],
                                  manifest_module.SLOT_TOOL_TARGETS, member=tool,
                                  parent_slot=manifest_module.SLOT_GATEWAY_TOOLS))
        if cfg.runtime.agent_gateway:
            items.append(Expected(LABEL_GATEWAY, names.agent_gateway,
                                  manifest_module.SLOT_GATEWAY_AGENTS))
            for role in contract.SPECIALIST_ROLES:
                items.append(Expected(LABEL_GATEWAY_TARGET, names.agent_targets[role],
                                      manifest_module.SLOT_AGENT_TARGETS, member=role,
                                      parent_slot=manifest_module.SLOT_GATEWAY_AGENTS))
    if cfg.enabled("memory"):
        items.append(Expected(LABEL_MEMORY, names.memory, manifest_module.SLOT_MEMORY))
    if cfg.enabled("evaluation"):
        for role in contract.ROLES:
            items.append(Expected(LABEL_EVALUATION_CONFIG, names.evaluation_configs[role],
                                  manifest_module.SLOT_EVALUATION_CONFIGS, member=role))
    # The cost-efficiency custom evaluator. In scope for the same reason as everything else
    # here: ``deploy/efficiency.py::apply`` finds it BY NAME and adopts what it finds, so a
    # stranger's evaluator under this name would be reconciled by apply and then deleted by
    # a confirmed teardown. The Lambda behind it is a stack resource, so the evaluator
    # stack's own entry already decides it.
    if cfg.efficiency.enabled:
        items.append(Expected(LABEL_EVALUATOR, names.evaluator,
                              manifest_module.SLOT_EVALUATOR))
    # The stacks are in scope because ``stacks.deploy`` drives a change set against a stack
    # BY NAME: a pre-existing <prefix>-foundation would be mutated by apply and then
    # deleted by teardown, which is the same collision with a larger blast radius than a
    # gateway. The artifact bucket and the ECR repository are deliberately not separate
    # entries: the foundation stack creates both, so its entry already decides them.
    for key, name in sorted(names.stacks.items()):
        items.append(Expected(LABEL_STACK, name, manifest_module.SLOT_STACKS, member=key))
    return items


def recorded(manifest: dict, item: Expected) -> bool:
    """Does the manifest record this name? Presence only; no field is consulted."""
    if item.member:
        return bool(manifest_module.get_member(manifest, item.slot, item.member))
    return bool(manifest_module.get_resource(manifest, item.slot))


def _parent_identifier(manifest: dict, item: Expected, live: dict) -> str:
    """The gateway or runtime id this child hangs off, recorded or live."""
    if item.parent_slot:
        from_manifest = manifest_module.get_resource(manifest, item.parent_slot).get("id")
        if from_manifest:
            return from_manifest
    return live.get(item.name, "")


def sweep(control, cfg, names, manifest: dict, *, cloudformation=None) -> tuple:
    """``(unrecorded, prefix_matching_others)`` from one paginated pass over the account.

    Both answers come from the same lists, so the probe pays for one walk rather than two.
    """
    cache = {}
    found = unrecorded(control, cfg, names, manifest, cloudformation=cloudformation,
                       _cache=cache)
    return found, prefix_matching_others(control, cfg, names, _cache=cache)


def unrecorded(control, cfg, names, manifest: dict, *, cloudformation=None,
               _cache=None) -> list:
    """The expected names that exist in the account and that the manifest does not record.

    An absent resource is simply not returned — that is the normal first-run case. A list
    call that is *refused* propagates, and the caller decides what that means: the gate
    classifies it into a verdict, and teardown reports it and treats the sweep as
    inconclusive rather than refusing to tear down a fleet that is billing.

    ``cloudformation=None`` skips the stack class, which is how a caller with only a
    control-plane client can run the rest of the sweep.
    """
    cache = _cache if _cache is not None else {}
    items = expected(cfg, names)
    by_label = {}
    for item in items:
        by_label.setdefault(item.label, []).append(item)

    live_runtimes = _runtimes(control, cache)
    live_gateways = _gateways(control, cache)
    live_memories = _live_memory(control, names.memory) if cfg.enabled("memory") else ""
    # ``onlineEvaluationConfigs``, the key the response actually carries. The same wrong
    # key here made every existing config invisible to the unrecorded sweep.
    live_configs = _live_names(control, "list_online_evaluation_configs",
                               "onlineEvaluationConfigs",
                               "onlineEvaluationConfigName",
                               "onlineEvaluationConfigId") if cfg.enabled("evaluation") \
        else {}
    # Every page. ``ListEvaluators`` returns this account's custom evaluators alongside the
    # built-in and third-party catalogue, which in one measured account was 32 entries, so a
    # one-page read would report "no collision" against a name on page two.
    live_evaluators = _live_names(control, "list_evaluators", "evaluators",
                                  "evaluatorName", "evaluatorId") \
        if cfg.efficiency.enabled else {}

    found = []
    for item in by_label.get(LABEL_RUNTIME, ()):
        if item.name in live_runtimes and not recorded(manifest, item):
            found.append(Unrecorded(item, identifier=live_runtimes[item.name]))
    for item in by_label.get(LABEL_GATEWAY, ()):
        if item.name in live_gateways and not recorded(manifest, item):
            found.append(Unrecorded(item, identifier=live_gateways[item.name]))
    if cfg.enabled("memory"):
        for item in by_label.get(LABEL_MEMORY, ()):
            if live_memories and not recorded(manifest, item):
                found.append(Unrecorded(item, identifier=live_memories))
    for item in by_label.get(LABEL_EVALUATION_CONFIG, ()):
        if item.name in live_configs and not recorded(manifest, item):
            found.append(Unrecorded(item, identifier=live_configs[item.name]))
    for item in by_label.get(LABEL_EVALUATOR, ()):
        if item.name in live_evaluators and not recorded(manifest, item):
            found.append(Unrecorded(item, identifier=live_evaluators[item.name]))

    # Children are listed per parent that EXISTS, recorded or not: a target hanging off an
    # unrecorded gateway still needs its own line, and --delete-unrecorded needs the live
    # parent id to delete the target before the gateway.
    for item in by_label.get(LABEL_GATEWAY_TARGET, ()):
        parent_name = _slot_name(names, item.parent_slot)
        parent_id = _parent_identifier(manifest, item, live_gateways) or \
            live_gateways.get(parent_name, "")
        if not parent_id:
            continue
        # Cached per gateway: six expected targets hang off two gateways, and a walk per
        # target would page the same two lists six times.
        targets = _children(control, cache, "list_gateway_targets", "items", "name",
                            "targetId", "gatewayIdentifier", parent_id)
        if item.name in targets and not recorded(manifest, item):
            found.append(Unrecorded(item, identifier=targets[item.name],
                                    parent_identifier=parent_id))
    for item in by_label.get(LABEL_RUNTIME_ENDPOINT, ()):
        runtime_name = names.runtimes[item.member]
        runtime_id = (manifest_module.get_resource(manifest, item.parent_slot).get("id")
                      or live_runtimes.get(runtime_name, ""))
        if not runtime_id:
            continue
        endpoints = _children(control, cache, "list_agent_runtime_endpoints",
                              "runtimeEndpoints", "name", "id", "agentRuntimeId",
                              runtime_id)
        if item.name in endpoints and not recorded(manifest, item):
            found.append(Unrecorded(item, identifier=endpoints[item.name],
                                    parent_identifier=runtime_id,
                                    detail={"runtime": runtime_name}))

    if cloudformation is not None:
        for item in by_label.get(LABEL_STACK, ()):
            if recorded(manifest, item):
                continue
            if _stack_exists(cloudformation, item.name):
                found.append(Unrecorded(item))
    return found


def prefix_matching_others(control, cfg, names, *, _cache=None) -> list:
    """Names starting with the configured prefix that are NOT expected names.

    Context for an operator choosing a new prefix, and nothing more: no verdict is taken
    from these, because no code path can adopt them. Read from the lists the sweep already
    walked when it passes its cache in, so this costs no extra call there.
    """
    cache = _cache if _cache is not None else {}
    expected_names = {item.name for item in expected(cfg, names)}
    listed = [(LABEL_RUNTIME, name) for name in _runtimes(control, cache)]
    listed += [(LABEL_GATEWAY, name) for name in _gateways(control, cache)]
    prefix = cfg.name_prefix
    return sorted(f"{label}  {name}" for label, name in listed
                  if name.startswith(prefix) and name not in expected_names)


def describe(items: list) -> list:
    """One printable line per unrecorded resource: class, name, identifier."""
    return [f"  {item.expected.label:<18} {item.expected.name}"
            + (f"  ({item.identifier})" if item.identifier else "")
            for item in items]


# --------------------------------------------------------------------------------------
# The reads, every one of them paginated through the single helper
# --------------------------------------------------------------------------------------


def _live_names(control, operation: str, result_key: str, name_key: str, id_key: str,
                **kwargs) -> dict:
    """``{name: identifier}`` over every page. An item with no name key is skipped."""
    found = {}
    for item in agentcore.pages(control, operation, result_key, **kwargs):
        name = item.get(name_key)
        if name:
            found.setdefault(name, item.get(id_key) or "")
    return found


def _runtimes(control, cache: dict) -> dict:
    if "runtimes" not in cache:
        cache["runtimes"] = _live_names(control, "list_agent_runtimes", "agentRuntimes",
                                        "agentRuntimeName", "agentRuntimeId")
    return cache["runtimes"]


def _gateways(control, cache: dict) -> dict:
    if "gateways" not in cache:
        cache["gateways"] = _live_names(control, "list_gateways", "items", "name",
                                        "gatewayId")
    return cache["gateways"]


def _children(control, cache: dict, operation: str, result_key: str, name_key: str,
              id_key: str, parent_key: str, parent_id: str) -> dict:
    """One paginated walk per parent, cached: several children share each parent."""
    key = (operation, parent_id)
    if key not in cache:
        cache[key] = _live_names(control, operation, result_key, name_key, id_key,
                                 **{parent_key: parent_id})
    return cache[key]


def _live_memory(control, name: str) -> str:
    """Memory's identifier if it exists, through the create path's own predicate.

    ``agentcore.find_memory`` rather than a second copy of the rule, because the gate's
    predicate has to be the create path's: ``ListMemories`` carries no ``name`` and the id
    is the name plus a service-generated suffix, so an equality match reports "no
    collision" for a memory that is standing and then ``CreateMemory`` refuses it.
    """
    existing = agentcore.find_memory(control, name)
    if existing is None:
        return ""
    return existing.get("id") or name


def _stack_exists(cloudformation, name: str) -> bool:
    """An exact lookup. Genuine absence is false; anything else propagates.

    Only "does not exist" counts as absence, and deliberately: CloudFormation reports an
    absent stack as ``ValidationError`` carrying that message, and that code is also its
    catch-all. Reading the bare code as absence would let an ``AccessDenied`` on
    ``DescribeStacks`` print "no collision" for a stack that is standing — a gate that
    passes because it could not tell. The caller sees the refusal instead and decides.
    """
    try:
        return bool(cloudformation.describe_stacks(StackName=name).get("Stacks"))
    except Exception as exc:  # noqa: BLE001 - absence is a verdict, refusal is not
        if "does not exist" in str(exc).lower():
            return False
        raise


def _slot_name(names, slot: str) -> str:
    if slot == manifest_module.SLOT_GATEWAY_TOOLS:
        return names.tool_gateway
    if slot == manifest_module.SLOT_GATEWAY_AGENTS:
        return names.agent_gateway
    return ""
