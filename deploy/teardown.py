"""``python -m deploy teardown`` — prints the plan, deletes nothing. ``--confirm-delete`` acts.

Reverse dependency order, and every position in it is forced by something:

0. **the per-resource ``TRACES`` deliveries**, then their delivery sources, then the one
   shared delivery destination — first, because each source names a resource below by ARN
   and ``PutDeliverySource`` will not repoint an existing source at a new resource, so a
   source left standing is what makes the next ``apply`` refuse to re-enable tracing;
1. **three agent gateway targets** — they hold the specialist runtime ARNs;
2. **three tool gateway targets**, each deleted explicitly with ``DeleteGatewayTarget``: a
   target created outside an AgentCore project is not managed for us and can block gateway
   deletion;
3. **both gateways**;
4. **four runtime endpoints**, then **four runtimes** — a runtime takes its versions with
   it, because there is no operation that deletes a version individually;
5. **Memory**, then the **owned Code Interpreter and Browser** — after the runtimes,
   because the two runtimes that use them carry their ids in an environment variable;
6. **four online evaluation configs**, then **the cost-efficiency custom evaluator** — the
   configs first because a config may reference an evaluator, and the evaluator before the
   stacks because it points at a Lambda the evaluator stack owns;
7. **stacks 50, 40, 30, 20**, then the ECR images, then **stack 10** last, because it owns
   the bucket and the repository everything else was built from.

Three refusals, all deliberate:

* **The service-owned runtime log groups are left**, with a printed note. They are not
  stack resources and they carry only the retention the deployer set.
* **An account-wide setting is reverted only when the manifest records that this tool
  enabled it.** Transaction Search is shared with every other workload in the account.
* **The manifest decides, and an unrecorded resource is reported rather than deleted.**
  Teardown deletes what this deployer recorded provisioning; a resource holding one of this
  deployment's names that the manifest does not record is listed with its identifier and
  left alone, and removing it needs ``--delete-unrecorded`` — which still reaches only
  exact expected names, never everything matching the prefix.
  ``python -m deploy preflight`` answers the same question read-only, before anything is
  created.
  The one thing ``--delete-unrecorded`` empties without a record is the artifact bucket and
  the image repository of a stray ``foundation`` stack it is already deleting: that stack
  owns both, and CloudFormation cannot delete a versioned bucket that still holds objects.

Every delete tolerates "already gone" as success, and every failure is collected and
reported at the end rather than aborting the sweep — one stuck resource must not leave the
other eleven running and billing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agents.common import contract
from deploy import manifest as manifest_module
from deploy import observability, ownership
from deploy.config import TOOL_NAMES
from deploy.stacks import TEMPLATES

# The order this module guarantees.
KIND_TRACE_DELIVERY = "trace_delivery"
KIND_TRACE_SOURCE = "trace_source"
KIND_TRACE_DESTINATION = "trace_destination"
KIND_AGENT_TARGET = "agent_target"
KIND_TOOL_TARGET = "tool_target"
KIND_GATEWAY = "gateway"
KIND_RUNTIME_ENDPOINT = "runtime_endpoint"
KIND_RUNTIME = "runtime"
KIND_MEMORY = "memory"
KIND_CODE_INTERPRETER = "code_interpreter"
KIND_BROWSER = "browser"
KIND_EVALUATION_CONFIG = "evaluation_config"
KIND_EVALUATOR = "evaluator"
KIND_STACK = "stack"
KIND_ECR_IMAGES = "ecr_images"
KIND_BUCKET_CONTENTS = "bucket_contents"
KIND_ACCOUNT_SETTING = "account_setting"

# The documented order, as a sequence of kinds. ``KIND_STACK`` appears twice on purpose:
# stacks 40, 30 and 20 go before the build inputs are emptied, and stack 10 goes last,
# because it owns the bucket and the repository everything else was built from. Any plan
# this module produces is a SUBSEQUENCE of this tuple, which is what
# this module guarantees.
PLAN_ORDER = (
    KIND_TRACE_DELIVERY,
    KIND_TRACE_SOURCE,
    KIND_TRACE_DESTINATION,
    KIND_AGENT_TARGET,
    KIND_TOOL_TARGET,
    KIND_GATEWAY,
    KIND_RUNTIME_ENDPOINT,
    KIND_RUNTIME,
    KIND_MEMORY,
    # After the runtimes, because the two runtimes that use them hold their ids in an
    # environment variable and a session in flight would fail on a deleted resource. Their
    # TRACES deliveries have already gone, at the top of the plan.
    KIND_CODE_INTERPRETER,
    KIND_BROWSER,
    KIND_EVALUATION_CONFIG,
    # After the configs, because a config may reference an evaluator and the reference is
    # what a delete would have to be refused for. Before the stacks, because the evaluator
    # points at a Lambda the evaluator stack owns.
    KIND_EVALUATOR,
    KIND_STACK,
    KIND_ECR_IMAGES,
    KIND_BUCKET_CONTENTS,
    KIND_STACK,
    KIND_ACCOUNT_SETTING,
)

# The distinct kinds, for a caller that wants to group rather than order.
KIND_ORDER = tuple(dict.fromkeys(PLAN_ORDER))

# Stacks are torn down in reverse creation order: 40, 30, 20, then 10 last.
STACK_TEARDOWN_ORDER = tuple(key for key, _filename in reversed(TEMPLATES))

LOG_GROUP_NOTE = (
    "The four runtime log groups are NOT deleted. AgentCore Runtime created them, they are "
    "not stack resources, and they carry only the retention this deployer set. Delete them "
    "yourself if you want the span history gone."
)


UNRECORDED_SWEEP_NOTE = (
    "The unrecorded-resource sweep needs a client, and this path constructs none. Run "
    "`python3 -m deploy preflight` to see, read-only, any resource holding one of this "
    "deployment's names that the manifest does not record (probe 28)."
)

INCOMPLETE_NOTE = (
    "recorded but incomplete: no identifier was recorded for these, so an earlier run "
    "failed before it could write one. Nothing is deleted for them - issuing a delete with "
    "no identifier would report a failure an operator cannot act on - and the sweep finds "
    "them by name if they exist."
)

# Exit status 3 on a confirmed run: everything recorded was deleted, and something
# unrecorded was found and left alone. 1 wins over it, because a stuck resource is the
# louder problem.
EXIT_UNRECORDED_FOUND = 3


@dataclass
class Step:
    """One deletion, with everything needed to print it and nothing needed to run it."""

    kind: str
    name: str
    api: str
    detail: dict = field(default_factory=dict)
    unrecorded: bool = False
    # The (slot, member) pairs to forget once this delete succeeds. A kept entry for a
    # deleted resource is a standing claim on a name a stranger could later create.
    forgets: tuple = ()
    note: str = ""

    def line(self) -> str:
        flags = []
        if self.unrecorded:
            flags.append("unrecorded")
        if self.note:
            flags.append(self.note)
        suffix = f"  [{'; '.join(flags)}]" if flags else ""
        return f"  {self.api:<32} {self.name}{suffix}"


def steps(manifest: dict, names, *, unrecorded=(), delete_unrecorded: bool = False,
          restore_account_settings: bool = False) -> list:
    """The deletion plan, in the order above, from what the manifest records.

    Nothing here touches a client: the plan is a pure function of the manifest, which is
    what lets the no-flags path be a test rather than a promise.

    Two refusals live in this function rather than in ``deploy/cli.py``, so each is a test
    rather than a branch somewhere else. **An entry is planned only when it carries the
    identifier its delete call needs** — an entry without one records a provisioning step
    that failed, and ``DeleteGatewayTarget`` with ``targetId=None`` would report a failure
    an operator cannot act on. And **an unrecorded resource is planned only when
    ``delete_unrecorded`` is passed**, even though the caller already had to read the
    printed list to decide to pass it.
    """
    strays = _strays_by_kind(unrecorded) if delete_unrecorded else {}
    plan = []
    gateway_ids = {
        manifest_module.SLOT_GATEWAY_AGENTS: manifest_module.get_resource(
            manifest, manifest_module.SLOT_GATEWAY_AGENTS).get("id") or "",
        manifest_module.SLOT_GATEWAY_TOOLS: manifest_module.get_resource(
            manifest, manifest_module.SLOT_GATEWAY_TOOLS).get("id") or "",
    }

    # The TRACES deliveries this deploy created, in the order the service needs: each
    # delivery, then the source it was created from, then the one shared destination. Only
    # what is recorded, like everything else here — a delivery source over a resource this
    # manifest never recorded belongs to another deployment.
    plan += _trace_delivery_steps(manifest)

    agent_targets = manifest_module.members(manifest, manifest_module.SLOT_AGENT_TARGETS)
    for role in contract.SPECIALIST_ROLES:
        entry = agent_targets.get(role)
        if entry and entry.get("id"):
            plan.append(Step(KIND_AGENT_TARGET, entry.get("name") or role,
                             "DeleteGatewayTarget",
                             {"target_id": entry.get("id"), "role": role,
                              "gateway_id": gateway_ids[
                                  manifest_module.SLOT_GATEWAY_AGENTS]},
                             forgets=((manifest_module.SLOT_AGENT_TARGETS, role),)))
    plan += strays.get(KIND_AGENT_TARGET, [])

    tool_targets = manifest_module.members(manifest, manifest_module.SLOT_TOOL_TARGETS)
    for tool in TOOL_NAMES:
        entry = tool_targets.get(tool)
        if entry and entry.get("id"):
            plan.append(Step(KIND_TOOL_TARGET, entry.get("name") or tool,
                             "DeleteGatewayTarget",
                             {"target_id": entry.get("id"), "tool": tool,
                              "gateway_id": gateway_ids[
                                  manifest_module.SLOT_GATEWAY_TOOLS]},
                             forgets=((manifest_module.SLOT_TOOL_TARGETS, tool),),
                             note="deleted explicitly; an unmanaged target can block "
                                  "gateway deletion"))
    plan += strays.get(KIND_TOOL_TARGET, [])

    for slot in (manifest_module.SLOT_GATEWAY_AGENTS, manifest_module.SLOT_GATEWAY_TOOLS):
        entry = manifest_module.get_resource(manifest, slot)
        if entry and entry.get("id"):
            plan.append(Step(KIND_GATEWAY, entry.get("name") or slot, "DeleteGateway",
                             {"gateway_id": entry.get("id")},
                             forgets=((slot, ""),)))
    plan += strays.get(KIND_GATEWAY, [])

    endpoints = manifest_module.members(manifest, manifest_module.SLOT_RUNTIME_ENDPOINTS)
    for role in contract.ROLES:
        entry = endpoints.get(role)
        if entry and entry.get("runtime_id"):
            plan.append(Step(KIND_RUNTIME_ENDPOINT,
                             f"{names.runtimes[role]}/{entry.get('name')}",
                             "DeleteAgentRuntimeEndpoint",
                             {"runtime_id": entry.get("runtime_id"),
                              "endpoint_name": entry.get("name")},
                             forgets=((manifest_module.SLOT_RUNTIME_ENDPOINTS, role),)))
    plan += strays.get(KIND_RUNTIME_ENDPOINT, [])

    for role in contract.ROLES:
        entry = manifest_module.runtime(manifest, role)
        if entry and entry.get("id"):
            plan.append(Step(KIND_RUNTIME, entry.get("name") or names.runtimes[role],
                             "DeleteAgentRuntime", {"runtime_id": entry.get("id")},
                             forgets=((manifest_module.runtime_slot(role), ""),
                                      (manifest_module.SLOT_LOG_RETENTION, role)),
                             note="takes its versions with it"))
    plan += strays.get(KIND_RUNTIME, [])

    memory = manifest_module.get_resource(manifest, manifest_module.SLOT_MEMORY)
    if memory and memory.get("id"):
        plan.append(Step(KIND_MEMORY, memory.get("name") or names.memory, "DeleteMemory",
                         {"memory_id": memory.get("id")},
                         forgets=((manifest_module.SLOT_MEMORY, ""),)))
    plan += strays.get(KIND_MEMORY, [])

    # The two owned tool resources. Same rule as everything else: only what is recorded,
    # and only when the entry carries the id the delete call needs.
    for kind, slot, api, id_field in (
            (KIND_CODE_INTERPRETER, manifest_module.SLOT_CODE_INTERPRETER,
             "DeleteCodeInterpreter", "code_interpreter_id"),
            (KIND_BROWSER, manifest_module.SLOT_BROWSER, "DeleteBrowser", "browser_id")):
        entry = manifest_module.get_resource(manifest, slot)
        if entry and entry.get("id"):
            plan.append(Step(kind, entry.get("name") or slot, api,
                             {id_field: entry["id"]},
                             forgets=((slot, ""),),
                             note="customer-owned; its TRACES delivery went first"))

    configs = manifest_module.members(manifest, manifest_module.SLOT_EVALUATION_CONFIGS)
    for role in contract.ROLES:
        entry = configs.get(role)
        # The API takes either the id or the name as the identifier, so either is enough.
        if entry and (entry.get("id") or entry.get("name")):
            plan.append(Step(KIND_EVALUATION_CONFIG,
                             entry.get("name") or names.evaluation_configs[role],
                             "DeleteOnlineEvaluationConfig",
                             {"config_id": entry.get("id"),
                              "config_name": entry.get("name")},
                             forgets=((manifest_module.SLOT_EVALUATION_CONFIGS, role),)))
    plan += strays.get(KIND_EVALUATION_CONFIG, [])

    # The custom evaluator, after the configs and before the stack that owns its Lambda.
    # ``DeleteEvaluator`` takes the id only, so an entry without one is reported as
    # incomplete rather than deleted by name.
    evaluator = manifest_module.get_resource(manifest, manifest_module.SLOT_EVALUATOR)
    if evaluator and evaluator.get("id"):
        plan.append(Step(KIND_EVALUATOR, evaluator.get("name") or names.evaluator,
                         "DeleteEvaluator", {"evaluator_id": evaluator["id"]},
                         forgets=((manifest_module.SLOT_EVALUATOR, ""),)))
    plan += strays.get(KIND_EVALUATOR, [])

    # Stacks follow the same rule as everything else: only what is recorded. The previous
    # `or not recorded_stacks` fallback planned every stack by name whenever the manifest
    # was empty, which is the delete-without-a-record this module no longer does.
    recorded_stacks = manifest_module.members(manifest, manifest_module.SLOT_STACKS)
    stray_stacks = {step.detail.get("stack_key"): step
                    for step in strays.get(KIND_STACK, [])}
    for key in STACK_TEARDOWN_ORDER:
        if key == "foundation":
            continue
        if key in recorded_stacks:
            plan.append(Step(KIND_STACK, names.stacks[key], "DeleteStack",
                             {"stack_key": key},
                             forgets=_stack_forgets(key)))
        elif key in stray_stacks:
            plan.append(stray_stacks[key])

    # Emptying the repository and the bucket is planned when the manifest records them,
    # for the same reason as everything else: without a record there is nothing here this
    # deployer put. The one exception is a stray `foundation` stack, below.
    recorded_repository = manifest_module.get_resource(
        manifest, manifest_module.SLOT_ECR_REPOSITORY).get("name") or ""
    recorded_bucket = manifest_module.get_resource(
        manifest, manifest_module.SLOT_BUCKET).get("name") or ""
    # A `foundation` stack deleted as a stray is named from the derived name table, so the
    # build inputs it owns have to be emptied from the derived name table too.
    # `infra/10-foundation.yaml` enables versioning on the artifact bucket with no
    # DeletionPolicy and no empty-on-delete, CloudFormation cannot delete a bucket that
    # still holds objects, and `_execute` does not wait on a stack delete — so without
    # this the step prints `[deleted]`, teardown exits 0, and the stack reaches
    # DELETE_FAILED afterwards with the bucket still standing. That is the silent-meter
    # failure this module exists to prevent, on the lost-manifest path
    # `--delete-unrecorded` is for. No deletion authority is added: the stack name is
    # already an exact expected name, and deleting the stack destroys both of these.
    stray_foundation = "foundation" not in recorded_stacks and "foundation" in stray_stacks
    repository_name = recorded_repository or (names.ecr_repository if stray_foundation
                                              else "")
    bucket_name = recorded_bucket or (names.bucket if stray_foundation else "")
    if repository_name:
        plan.append(Step(KIND_ECR_IMAGES, repository_name, "ecr:BatchDeleteImage", {},
                         unrecorded=not recorded_repository,
                         note="or left to EmptyOnDelete when the stack is deleted"))
    if bucket_name:
        plan.append(Step(KIND_BUCKET_CONTENTS, bucket_name, "s3:DeleteObjects", {},
                         unrecorded=not recorded_bucket,
                         note="emptied before the stack that owns it is deleted"))

    if "foundation" in recorded_stacks:
        plan.append(Step(KIND_STACK, names.stacks["foundation"], "DeleteStack",
                         {"stack_key": "foundation"},
                         forgets=_stack_forgets("foundation"),
                         note="last: it owns the bucket and the repository"))
    elif "foundation" in stray_stacks:
        plan.append(stray_stacks["foundation"])

    if restore_account_settings:
        plan.append(Step(KIND_ACCOUNT_SETTING, "transaction search",
                         "xray:UpdateTraceSegmentDestination", {},
                         forgets=((manifest_module.SLOT_TRANSACTION_SEARCH, ""),),
                         note="only if the manifest records enabled_by_us"))
    return plan


def _trace_delivery_steps(manifest: dict) -> list:
    """Each recorded ``TRACES`` delivery, then its source, then the shared destination.

    Three kinds rather than one step doing three calls, because "already gone" is tolerated
    per step: a delivery that is absent must not stop the source it came from being deleted.

    The destination step forgets the whole slot, and it is last of the three for that
    reason. A source whose delete FAILED therefore loses its manifest entry when the
    destination goes — the failure is still printed and counted, and the alternative is
    worse: a kept entry is a standing claim on a name, and a stranger's later delivery
    source holding it would read as this deployer's.
    """
    entry = manifest_module.get_resource(manifest, manifest_module.SLOT_TRACE_DELIVERIES)
    if not entry:
        return []
    recorded = entry.get("members") or {}
    plan = []
    for slot in sorted(recorded):
        member = recorded[slot]
        if member.get("delivery_id"):
            plan.append(Step(KIND_TRACE_DELIVERY,
                             member.get("source_name") or slot, "DeleteDelivery",
                             {"delivery_id": member["delivery_id"]},
                             note="the resource stops vending spans"))
    for slot in sorted(recorded):
        member = recorded[slot]
        if member.get("source_name"):
            plan.append(Step(KIND_TRACE_SOURCE, member["source_name"],
                             "DeleteDeliverySource",
                             {"source_name": member["source_name"]},
                             forgets=((manifest_module.SLOT_TRACE_DELIVERIES, slot),),
                             note="PutDeliverySource cannot repoint one, so a source left "
                                  "behind blocks the next apply"))
    if entry.get("destination_name"):
        plan.append(Step(KIND_TRACE_DESTINATION, entry["destination_name"],
                         "DeleteDeliveryDestination",
                         {"destination_name": entry["destination_name"]},
                         forgets=((manifest_module.SLOT_TRACE_DELIVERIES, ""),),
                         note="shared by every source above, so it goes after all of them"))
    return plan


def _stack_forgets(key: str) -> tuple:
    """What a deleted stack takes out of the manifest with it."""
    if key == "auth":
        return ((manifest_module.SLOT_STACKS, key),
                (manifest_module.SLOT_COGNITO, ""))
    if key == "foundation":
        return ((manifest_module.SLOT_STACKS, key),
                (manifest_module.SLOT_BUCKET, ""),
                (manifest_module.SLOT_ECR_REPOSITORY, ""),
                (manifest_module.SLOT_AGENT_IMAGE, ""))
    return ((manifest_module.SLOT_STACKS, key),)


def _strays_by_kind(items) -> dict:
    """Stray resources as plan steps, grouped by the kind each is emitted at.

    Grouping by kind is what puts a stray at its own position in ``PLAN_ORDER`` rather than
    in a block of its own, so a stray runtime's endpoint is still deleted before the
    runtime. ``forgets`` is empty for all of them: the manifest never recorded them, so
    there is nothing to forget.
    """
    grouped = {}
    for item in items:
        label = item.expected.label
        if label == ownership.LABEL_GATEWAY_TARGET:
            kind = (KIND_AGENT_TARGET
                    if item.expected.slot == manifest_module.SLOT_AGENT_TARGETS
                    else KIND_TOOL_TARGET)
            step = Step(kind, item.expected.name, "DeleteGatewayTarget",
                        {"target_id": item.identifier,
                         "gateway_id": item.parent_identifier},
                        unrecorded=True)
        elif label == ownership.LABEL_RUNTIME_ENDPOINT:
            runtime_name = item.detail.get("runtime") or item.expected.member
            step = Step(KIND_RUNTIME_ENDPOINT,
                        f"{runtime_name}/{item.expected.name}",
                        "DeleteAgentRuntimeEndpoint",
                        {"runtime_id": item.parent_identifier,
                         "endpoint_name": item.expected.name},
                        unrecorded=True)
        elif label == ownership.LABEL_RUNTIME:
            step = Step(KIND_RUNTIME, item.expected.name, "DeleteAgentRuntime",
                        {"runtime_id": item.identifier}, unrecorded=True,
                        note="takes its versions with it")
        elif label == ownership.LABEL_GATEWAY:
            step = Step(KIND_GATEWAY, item.expected.name, "DeleteGateway",
                        {"gateway_id": item.identifier}, unrecorded=True)
        elif label == ownership.LABEL_MEMORY:
            step = Step(KIND_MEMORY, item.expected.name, "DeleteMemory",
                        {"memory_id": item.identifier}, unrecorded=True)
        elif label == ownership.LABEL_EVALUATION_CONFIG:
            step = Step(KIND_EVALUATION_CONFIG, item.expected.name,
                        "DeleteOnlineEvaluationConfig",
                        {"config_id": item.identifier,
                         "config_name": item.expected.name}, unrecorded=True)
        elif label == ownership.LABEL_EVALUATOR:
            step = Step(KIND_EVALUATOR, item.expected.name, "DeleteEvaluator",
                        {"evaluator_id": item.identifier}, unrecorded=True)
        elif label == ownership.LABEL_STACK:
            step = Step(KIND_STACK, item.expected.name, "DeleteStack",
                        {"stack_key": item.expected.member}, unrecorded=True)
        else:  # pragma: no cover - every label above is in _STRAY_KINDS
            raise RuntimeError(f"no delete is implemented for stray class {label!r}")
        grouped.setdefault(step.kind, []).append(step)
    return grouped


def incomplete_records(manifest: dict, names) -> list:
    """Recorded entries carrying no identifier, so no delete can be planned for them."""
    lines = []
    for slot, members in ((manifest_module.SLOT_AGENT_TARGETS,
                           contract.SPECIALIST_ROLES),
                          (manifest_module.SLOT_TOOL_TARGETS, TOOL_NAMES)):
        recorded = manifest_module.members(manifest, slot)
        for member in members:
            entry = recorded.get(member)
            if entry and not entry.get("id"):
                lines.append(f"  {slot:<20} {entry.get('name') or member}")
    for slot in (manifest_module.SLOT_GATEWAY_AGENTS, manifest_module.SLOT_GATEWAY_TOOLS,
                 manifest_module.SLOT_MEMORY):
        entry = manifest_module.get_resource(manifest, slot)
        if entry and not entry.get("id"):
            lines.append(f"  {slot:<20} {entry.get('name') or slot}")
    for role in contract.ROLES:
        entry = manifest_module.runtime(manifest, role)
        if entry and not entry.get("id"):
            lines.append(f"  {manifest_module.runtime_slot(role):<20} "
                         f"{entry.get('name') or names.runtimes[role]}")
        endpoint = manifest_module.get_member(
            manifest, manifest_module.SLOT_RUNTIME_ENDPOINTS, role)
        if endpoint and not endpoint.get("runtime_id"):
            lines.append(f"  {manifest_module.SLOT_RUNTIME_ENDPOINTS:<20} "
                         f"{names.runtimes[role]}/{endpoint.get('name') or 'DEFAULT'}")
    return lines


def print_plan(plan: list, *, confirmed: bool, printer=print, incomplete=()) -> None:
    header = ("DELETING" if confirmed
              else "PLAN ONLY -- nothing is deleted without --confirm-delete")
    printer(f"\n==== teardown: {header} ====")
    if not plan:
        printer("  (the manifest records nothing to delete)")
    for step in plan:
        printer(step.line())
    if incomplete:
        printer("\n" + INCOMPLETE_NOTE)
        for line in incomplete:
            printer(line)
    printer("\n" + LOG_GROUP_NOTE)


def print_unrecorded(items: list, *, will_delete: bool, others=(), printer=print) -> None:
    """The read-only sweep's report, printed before any delete is issued.

    Printing first is the consent step: an operator who sees something they did not expect
    can interrupt before the first ``Delete*`` call goes out.
    """
    if not items and not others:
        printer("\nNo resource outside the manifest holds any of this deployment's names.")
        return
    if items:
        printer(f"\n==== {len(items)} resource(s) hold one of this deployment's names "
                "and are NOT in the manifest ====")
        for line in ownership.describe(items):
            printer(line)
        if will_delete:
            printer(f"\nDeleting {len(items)} unrecorded resource(s) because "
                    "--delete-unrecorded was passed.")
        else:
            printer("\nThese are NOT deleted: this deployer has no record of creating "
                    "them. " + ownership.REMEDIATION)
            printer("Pass --delete-unrecorded to delete them too, after reading the list "
                    f"above. Exit status {EXIT_UNRECORDED_FOUND} says this happened.")
    if others:
        printer("\nAlso matching the name prefix, and never deleted by this command "
                "because no code path here can create or adopt them:")
        for line in others:
            printer(f"  {line}")


class Teardown:
    """Executes a plan, tolerating "already gone" and collecting every failure."""

    def __init__(self, manifest: dict, names, clients: dict, printer=print):
        self.manifest = manifest
        self.names = names
        self.clients = clients
        self.printer = printer
        self.deleted = []
        self.failures = []

    def run(self, plan: list) -> list:
        for step in plan:
            try:
                self._execute(step)
                self.deleted.append(step)
                self._forget(step)
                self.printer(f"  [deleted] {step.api:<32} {step.name}")
            except Exception as exc:  # noqa: BLE001 - the sweep must continue
                if _already_gone(exc):
                    self.printer(f"  [gone   ] {step.api:<32} {step.name}")
                    self.deleted.append(step)
                    # The resource is absent, so the record of it is stale too.
                    self._forget(step)
                    continue
                # A FAILED step keeps its entry, so a re-run retries exactly it.
                self.failures.append((step, str(exc)))
                self.printer(f"  [FAILED ] {step.api:<32} {step.name}: {exc}")
        if self.failures:
            self.printer(f"\n{len(self.failures)} deletion(s) failed:")
            for step, message in self.failures:
                self.printer(f"  {step.api} {step.name}: {message}")
        self.printer("\n" + LOG_GROUP_NOTE)
        return self.failures

    def _forget(self, step: Step) -> None:
        """Drop the manifest entries a completed step claimed.

        A deleted name must stop being recorded, or the entry becomes a standing claim:
        under a shared prefix a stranger's later resource with that name would read as this
        deployer's, the collision gate would say GO and the next teardown would delete it.
        """
        for slot, member in step.forgets:
            if member:
                manifest_module.forget_member(self.manifest, slot, member)
            else:
                manifest_module.forget_resource(self.manifest, slot)

    def _execute(self, step: Step) -> None:
        control = self.clients.get("control")
        if step.kind == KIND_TRACE_DELIVERY:
            self.clients["logs"].delete_delivery(id=step.detail.get("delivery_id"))
        elif step.kind == KIND_TRACE_SOURCE:
            self.clients["logs"].delete_delivery_source(
                name=step.detail.get("source_name"))
        elif step.kind == KIND_TRACE_DESTINATION:
            self.clients["logs"].delete_delivery_destination(
                name=step.detail.get("destination_name"))
        elif step.kind in (KIND_AGENT_TARGET, KIND_TOOL_TARGET):
            # The gateway id is resolved at plan time, for recorded and stray targets
            # alike, so this method needs no manifest lookup of its own.
            control.delete_gateway_target(
                gatewayIdentifier=step.detail.get("gateway_id") or "",
                targetId=step.detail.get("target_id"))
        elif step.kind == KIND_GATEWAY:
            control.delete_gateway(gatewayIdentifier=step.detail.get("gateway_id"))
        elif step.kind == KIND_RUNTIME_ENDPOINT:
            control.delete_agent_runtime_endpoint(
                agentRuntimeId=step.detail.get("runtime_id"),
                endpointName=step.detail.get("endpoint_name"))
        elif step.kind == KIND_RUNTIME:
            control.delete_agent_runtime(agentRuntimeId=step.detail.get("runtime_id"))
        elif step.kind == KIND_MEMORY:
            control.delete_memory(memoryId=step.detail.get("memory_id"))
        elif step.kind == KIND_CODE_INTERPRETER:
            control.delete_code_interpreter(
                codeInterpreterId=step.detail.get("code_interpreter_id"))
        elif step.kind == KIND_BROWSER:
            control.delete_browser(browserId=step.detail.get("browser_id"))
        elif step.kind == KIND_EVALUATION_CONFIG:
            control.delete_online_evaluation_config(
                onlineEvaluationConfigIdentifier=step.detail.get("config_id")
                or step.detail.get("config_name"))
        elif step.kind == KIND_EVALUATOR:
            control.delete_evaluator(evaluatorId=step.detail.get("evaluator_id"))
        elif step.kind == KIND_STACK:
            self.clients["cloudformation"].delete_stack(StackName=step.name)
        elif step.kind == KIND_ECR_IMAGES:
            self._empty_repository(step.name)
        elif step.kind == KIND_BUCKET_CONTENTS:
            self._empty_bucket(step.name)
        elif step.kind == KIND_ACCOUNT_SETTING:
            observability.revert(self.clients["xray"], self.manifest,
                                 printer=self.printer)
        else:
            raise RuntimeError(f"no delete is implemented for step kind {step.kind!r}")

    def _empty_repository(self, repository: str) -> None:
        """Every page of images, not the first one. Deleted page by page as it lists."""
        ecr = self.clients["ecr"]
        token = None
        while True:
            request = {"repositoryName": repository}
            if token:
                request["nextToken"] = token
            response = ecr.list_images(**request)
            listed = response.get("imageIds") or []
            if listed:
                ecr.batch_delete_image(repositoryName=repository, imageIds=listed)
            token = response.get("nextToken")
            if not token:
                return

    def _empty_bucket(self, bucket: str) -> None:
        """Every page of versions and delete markers.

        One page is not enough: the bucket is versioned, and a partial empty makes the
        ``foundation`` DeleteStack that runs last fail on a bucket that is not empty.
        """
        s3 = self.clients["s3"]
        markers: dict = {}
        while True:
            response = s3.list_object_versions(Bucket=bucket, **markers)
            objects = [{"Key": item["Key"], "VersionId": item["VersionId"]}
                       for item in (response.get("Versions") or [])]
            objects += [{"Key": item["Key"], "VersionId": item["VersionId"]}
                        for item in (response.get("DeleteMarkers") or [])]
            if objects:
                s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})
            if not response.get("IsTruncated"):
                return
            # Both markers only when the listing supplies them: the version marker is
            # absent on a page that ends on a key boundary.
            markers = {name: value for name, value in
                       (("KeyMarker", response.get("NextKeyMarker")),
                        ("VersionIdMarker", response.get("NextVersionIdMarker")))
                       if value}


def _already_gone(exc) -> bool:
    """"Already gone" is success: a teardown must be re-runnable after a partial sweep.

    Only genuine absence counts. ``ValidationError`` is deliberately NOT in the code list:
    it is CloudFormation's catch-all client error, and the absent-stack case arrives as that
    code carrying "Stack with id ... does not exist", which the message check below catches.
    Reading the bare code as absence would print ``[gone]`` for a stack that is still
    standing and still billing, in the one command whose promise is that the bill stops.
    """
    response = getattr(exc, "response", None) or {}
    code = (response.get("Error") or {}).get("Code") or ""
    if code in ("ResourceNotFoundException", "ResourceNotFound", "NoSuchBucket",
                "RepositoryNotFoundException"):
        return True
    return "does not exist" in str(exc).lower()
