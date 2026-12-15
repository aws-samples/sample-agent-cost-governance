"""``python -m deploy <command>`` — the one entry point for provisioning.

    preflight         GO/NO-GO gate: 28 read-only or non-mutating probes
    plan              print every stack and every API call, change nothing
    apply             provision: artifacts, the stacks, the AgentCore control plane
    seed              write one house-style record and one prior workup into Memory
    teardown          print the deletion plan; --confirm-delete to act

``--dry-run`` is accepted by every command and means exactly one thing: print what would
happen and **construct no AWS client at all**. ``deploy/aws.py`` raises ``DryRunViolation``
if a client is requested while the flag is set, which is what makes the promise a test
rather than a convention.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agents.common import contract
from deploy import agentcore, artifacts, auth, aws
from deploy import config as config_module
from deploy import efficiency, evaluation, manifest as manifest_module
from deploy import observability, ownership, preflight, seed, stacks, teardown, tracing

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = "config/example.toml"

COMMANDS = ("preflight", "plan", "apply", "seed", "teardown")

# What `plan` shows in place of the orchestrator's OAuth coordinates. Placeholders rather
# than the real values, because every one of them comes from a stack output and `plan`
# constructs no client — and because the plan prints keys, not values, for a map both
# models mark sensitive.
PLANNED_OAUTH_ENV = {
    name: f"<{output} from the auth stack>"
    for output, name in auth.SPECIALIST_OAUTH_ENV.items()
}

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m deploy",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--config", default=DEFAULT_CONFIG,
                        help="the TOML configuration to read (default: %(default)s)")
    parser.add_argument("--account", default="",
                        help="the 12-digit account id; otherwise FINRES_ACCOUNT_ID, "
                             "otherwise sts:GetCallerIdentity on a non-dry-run path")
    parser.add_argument("--manifest", default="",
                        help="where the resource manifest is read and written "
                             "(default: the path the name table derives)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and construct no AWS client at all")
    parser.add_argument("--json", action="store_true",
                        help="preflight only: emit the findings as JSON")
    parser.add_argument("--confirm-delete", action="store_true",
                        help="teardown only: actually delete. Without it, teardown prints "
                             "the plan and deletes nothing")
    parser.add_argument("--delete-unrecorded", action="store_true",
                        help="teardown only: also delete resources that hold one of this "
                             "deployment's names and that the manifest does not record. "
                             "Without it they are reported and left alone")
    parser.add_argument("--restore-account-settings", action="store_true",
                        help="teardown only: revert Transaction Search, and only if the "
                             "manifest records that this deployer enabled it")
    parser.add_argument("--skip-preflight", action="store_true",
                        help="apply only: proceed despite a NO-GO, naming each gate ignored")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "preflight":
        forwarded = ["--config", args.config]
        if args.account:
            forwarded += ["--account", args.account]
        if args.manifest:
            forwarded += ["--manifest", args.manifest]
        if args.json:
            forwarded.append("--json")
        if args.dry_run:
            forwarded.append("--dry-run")
        return preflight.main(forwarded)


    # `teardown` with no flags is a dry run whether or not --dry-run was passed: it deletes
    # nothing and prints the plan. Setting the guard rather than branching is what makes
    # that a property of the code — any delete call on this path raises DryRunViolation.
    plan_only = args.dry_run or (args.command == "teardown" and not args.confirm_delete)

    try:
        cfg = config_module.load(args.config, dry_run=plan_only)
    except config_module.ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    # Diagnostics go to stderr, so a plan piped to a file stays the plan.
    for relaxation in cfg.relaxations:
        print(f"NOTE  {relaxation}", file=sys.stderr)

    if plan_only:
        aws.set_dry_run(True)
        account = args.account or config_module.ACCOUNT_PLACEHOLDER
        print(f"DRY RUN  no AWS client is constructed; names are rendered with "
              f"{account!r} because the account id is only resolved on a real run.")
    else:
        try:
            account = config_module.resolve_account(allow_sts=True,
                                                    explicit=args.account)
        except config_module.ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2
        config_module.apply_endpoint_overrides(config_module.endpoint_overrides(cfg))

    names = config_module.names(cfg, account)
    manifest_path = args.manifest or str(REPO_ROOT / names.manifest)

    if args.command == "plan":
        return print_plan(cfg, names)
    if args.command == "apply":
        if args.dry_run:
            return print_plan(cfg, names)
        return apply(cfg, names, manifest_path, skip_preflight=args.skip_preflight,
                     account=account, config_path=args.config)
    if args.command == "seed":
        return run_seed(cfg, names, manifest_path, dry_run=args.dry_run)
    if args.command == "teardown":
        return run_teardown(cfg, names, manifest_path, args)
    raise AssertionError(f"unreachable command {args.command!r}")


# --------------------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------------------


def print_plan(cfg, names) -> int:
    """Every stack and every API call, in dependency order, with the agent targets last."""
    print(f"\n==== plan: region {cfg.region}, stage {cfg.stage}, prefix {names.prefix} "
          f"====")

    print("\n-- artifacts")
    for api, detail in artifacts.plan(names):
        print(f"  {api:<24} {detail}")

    print("\n-- cloudformation stacks, in dependency order")
    for stack in stacks.plan(cfg, names):
        print(f"  {'cloudformation:CreateChangeSet':<24} {stack.name} "
              f"({stack.template})")
        for key, value in sorted(stack.parameters.items()):
            print(f"{'':>26}{key}={value}")
    skipped = stacks.skipped_auth_stack_reason(cfg)
    if skipped:
        print(f"  {'(skipped)':<24} 30-auth.yaml: {skipped}")
    skipped_evaluator = stacks.skipped_evaluator_stack_reason(cfg)
    if skipped_evaluator:
        print(f"  {'(skipped)':<24} 50-evaluator.yaml: {skipped_evaluator}")

    print("\n-- agentcore control plane")
    for call in agentcore.plan(cfg, names):
        print(f"  {call.api:<24} {call.detail}")

    print("\n-- per-role runtime environment (keys only; the map is sensitive)")
    for role in contract.ROLES:
        environment = agentcore.runtime_environment(
            cfg, names, role,
            tool_gateway_url="<tool gateway url from CreateGateway>",
            agent_gateway_url="<agent gateway url from CreateGateway>",
            memory_id="<memory id from CreateMemory>",
            code_interpreter_id="<id from CreateCodeInterpreter>",
            browser_id="<id from CreateBrowser>",
            oauth=PLANNED_OAUTH_ENV,
            data_plane_endpoint="<the data plane host this profile resolves>",
            control_plane_endpoint="<the control plane host this profile resolves>")
        print("  " + agentcore.printable_environment(role, environment))
    print(f"  orchestrator inbound auth: {cfg.runtime.orchestrator_inbound_auth} "
          f"([runtime].orchestrator_inbound_auth)")
    print(f"  specialist inbound auth: {cfg.runtime.specialist_inbound_auth} "
          f"([runtime].specialist_inbound_auth)")
    print(f"  mcp revision: "
          f"{cfg.runtime.mcp_protocol_version or 'negotiated with the server'} "
          f"([runtime].mcp_protocol_version)")

    print("\n-- online evaluation")
    for api, detail in evaluation.plan(cfg, names) or [("(skipped)",
                                                        "primitives.evaluation = false")]:
        print(f"  {api:<34} {detail}")

    print("\n-- cost-efficiency custom evaluator (driven on demand by python3 -m efficiency)")
    for api, detail in efficiency.plan(cfg, names) or [("(skipped)",
                                                        "efficiency.enabled = false")]:
        print(f"  {api:<34} {detail}")

    print("\n-- observability")
    for api, detail in observability.plan(cfg):
        print(f"  {api:<34} {detail}")

    print("\n-- per-resource tracing (after the resources: a source names a real one)")
    for api, detail in tracing.plan(names):
        print(f"  {api:<34} {detail}")

    if cfg.runtime.gateway_only_specialists:
        print("\n-- gateway-only specialists ([runtime].gateway_only_specialists = true)")
        print("  bedrock-agentcore:PutResourcePolicy  restrict each specialist to the "
              "agent gateway's execution role")

    print("\n-- not provisioned, deliberately")
    print(f"  tool fallback ids  {cfg.tools.browser_id}, "
          f"{cfg.tools.code_interpreter_id}: the AWS-managed built-ins, used only if the "
          "manifest records no owned tool resource. A delivery source cannot name either "
          "of them, because their ARNs carry `aws` in the account field")
    print("  USAGE_LOGS         the tool resource types accept it, with a CWL/S3/Firehose "
          "destination; nothing here reads vCPU-hours or GB-hours, so it is not delivered")
    print("  agent log groups   created by AgentCore Runtime; the deployer sets retention")
    return 0


# --------------------------------------------------------------------------------------
# apply
# --------------------------------------------------------------------------------------


def apply(cfg, names, manifest_path: str, *, skip_preflight: bool, account: str,
          config_path: str) -> int:
    """Provision everything, in the order the plan prints."""
    # The manifest path is forwarded, and it has to be: probe 28 gates on what the manifest
    # records, so a gate run against the default path would NO-GO on this deployment's own
    # resources whenever --manifest names a different file.
    gate = preflight.main(["--config", config_path, "--account", account,
                           "--manifest", manifest_path])
    if gate != 0:
        if not skip_preflight:
            print("\nNO-GO: apply refuses to proceed. Pass --skip-preflight to override, "
                  "which prints each gate being ignored.", file=sys.stderr)
            return gate
        print("\nWARNING  --skip-preflight: proceeding despite a NO-GO. If probe 28 was "
              "among the gates, `apply` may adopt a resource it did not create and "
              "`teardown --confirm-delete` will then delete it.")

    manifest = manifest_module.load(manifest_path)
    print_legacy_ownership_note(manifest)
    region = cfg.region
    cloudformation = aws.client("cloudformation", region)
    s3 = aws.client("s3", region)
    ecr = aws.client("ecr", region)
    control = aws.client("bedrock-agentcore-control", region)
    logs = aws.client("logs", region)
    xray = aws.client("xray", region)

    print("\n-- stack 10: foundation")
    stack_plans = {stack.key: stack for stack in stacks.plan(cfg, names)}
    stacks.deploy(cloudformation, stack_plans["foundation"], execute=True)
    foundation = stacks.outputs(cloudformation, names.stacks["foundation"])
    # Recorded like the other three, so teardown's "only what is recorded" rule covers it.
    manifest_module.put_member(manifest, manifest_module.SLOT_STACKS, "foundation",
                               name=names.stacks["foundation"])
    manifest_module.put_resource(manifest, manifest_module.SLOT_BUCKET,
                                 name=foundation["ArtifactBucketName"])
    manifest_module.put_resource(manifest, manifest_module.SLOT_ECR_REPOSITORY,
                                 name=foundation["AgentImageRepositoryName"],
                                 uri=foundation["AgentImageRepositoryUri"])

    print("\n-- artifacts")
    # The three tool zips and the evaluator's, in one pass: both stacks take their code by
    # object key, and one upload pass is one map of keys to thread through.
    built = artifacts.build_lambda_artifacts()
    tool_keys = artifacts.upload_tool_artifacts(s3, foundation["ArtifactBucketName"], built)
    image = artifacts.ensure_image(
        ecr, foundation["AgentImageRepositoryName"],
        foundation["AgentImageRepositoryUri"],
        recorded_hash=manifest_module.get_resource(
            manifest, manifest_module.SLOT_AGENT_IMAGE).get("content_hash", ""))
    manifest_module.put_resource(manifest, manifest_module.SLOT_AGENT_IMAGE, **image)

    # The same set the plan printed, so what `apply` deploys is what a reader approved. The
    # auth stack is absent from both whenever no inbound edge selects oauth.
    skipped_auth = stacks.skipped_auth_stack_reason(cfg)
    if skipped_auth:
        print(f"\n-- stack auth: SKIPPED. {skipped_auth}")
    for key in [key for key, _ in stacks.templates_for(cfg) if key != "foundation"]:
        print(f"\n-- stack {key}")
        # The tools stack's parameters are re-derived here rather than taken from the plan,
        # because the four object keys are only known once the zips are uploaded.
        with_keys = stacks.StackPlan(
            key, names.stacks[key], stack_plans[key].template,
            stacks.parameters_for(key, cfg, names, tool_keys=tool_keys))
        stacks.deploy(cloudformation, with_keys, execute=True)
        manifest_module.put_member(manifest, manifest_module.SLOT_STACKS, key,
                                   name=names.stacks[key])

    tools_outputs = stacks.outputs(cloudformation, names.stacks["tools"])
    roles_outputs = stacks.outputs(cloudformation, names.stacks["agent-roles"])
    # Read, and recorded, only when an edge asked for them. The manifest slot is left
    # ABSENT rather than written with nulls: the manifest is the ownership record, and a
    # cognito entry full of nulls would claim this deployer created a user pool it never
    # created — which is exactly what teardown reads to decide what it may delete.
    if config_module.needs_cognito(cfg):
        auth_outputs = auth.stack_outputs(cloudformation, names.stacks["auth"])
        manifest_module.put_resource(manifest, manifest_module.SLOT_COGNITO,
                                     **auth.manifest_fields(names.stacks["auth"],
                                                            auth_outputs))
    else:
        auth_outputs = {}

    print("\n-- observability")
    observability.apply(xray, cfg, manifest)

    print("\n-- agentcore control plane")
    provisioner = agentcore.Provisioner(cfg, names, manifest, control, logs=logs)
    # The role is created either way — it costs nothing unused, and conditioning an IAM
    # resource on a config key would make `plan` print a template that depends on it. What
    # the key controls is whether CreateMemory is *given* the role.
    provisioner.ensure_memory(roles_outputs["MemoryExecutionRoleArn"]
                              if cfg.memory.execution_role else "")
    # Before the runtimes, because the market_data and quant runtimes are created with
    # these resources' ids in their environment. One role for both: it carries the trust
    # policy the tool resources need and no data permission at all, because neither step
    # reads S3 and neither runs a terminal command.
    provisioner.ensure_code_interpreter(roles_outputs["ToolResourcesRoleArn"])
    provisioner.ensure_browser(roles_outputs["ToolResourcesRoleArn"])
    provisioner.ensure_gateway(
        manifest_module.SLOT_GATEWAY_TOOLS,
        agentcore.tool_gateway_body(names, roles_outputs["ToolsGatewayRoleArn"]))
    if cfg.runtime.agent_gateway:
        provisioner.ensure_gateway(
            manifest_module.SLOT_GATEWAY_AGENTS,
            agentcore.agent_gateway_body(names, roles_outputs["AgentsGatewayRoleArn"]))

    tool_gateway = manifest_module.get_resource(manifest,
                                               manifest_module.SLOT_GATEWAY_TOOLS)
    for tool in config_module.TOOL_NAMES:
        provisioner.ensure_tool_target(
            tool_gateway["id"], tool,
            tools_outputs[_tool_output_key(tool)])

    # Both app clients are resolved before any runtime is created, and both resolutions
    # fail closed. Resolving the specialists' client lazily inside the loop would mean the
    # orchestrator could be created with an authorizer while a specialist silently fell
    # back to the IAM posture, which is a fleet half as closed as the config asked for.
    # With no edge on oauth there is nothing to resolve: `authorizer_for` returns None for
    # every role, so the empty strings below reach no create call.
    if config_module.needs_cognito(cfg):
        discovery_url, client_id = auth.authorizer_values(auth_outputs)
        _, specialist_client_id = auth.specialist_authorizer_values(auth_outputs)
    else:
        discovery_url, client_id, specialist_client_id = "", "", ""
    # The deployer's own resolved data-plane host, written onto every runtime as the SDK's
    # AWS_ENDPOINT_URL_BEDROCK_AGENTCORE. Read off a client rather than assembled, so no
    # host is written down and a stage profile moves it with no code change.
    data_plane_endpoint = aws.resolved_endpoint(aws.client("bedrock-agentcore", region))
    # And the control-plane host, for the orchestrator's specialist discovery. `control` is
    # already the deployer's own control-plane client, so this reads back the host it is
    # calling rather than building a second client.
    control_plane_endpoint = aws.resolved_endpoint(control)
    # Empty when no auth stack was deployed, which is the only state in which it can be
    # empty: `specialist_inbound_auth = "oauth"` is itself one of the edges that deploys it.
    oauth_env = {name: auth_outputs.get(output, "")
                 for output, name in auth.SPECIALIST_OAUTH_ENV.items()}
    agent_gateway = manifest_module.get_resource(manifest,
                                                manifest_module.SLOT_GATEWAY_AGENTS)
    for role in contract.ROLES:
        environment = agentcore.runtime_environment(
            cfg, names, role,
            tool_gateway_url=tool_gateway.get("url", ""),
            agent_gateway_url=agent_gateway.get("url", ""),
            memory_id=manifest_module.memory_id(manifest) or "",
            code_interpreter_id=manifest_module.code_interpreter_id(manifest) or "",
            browser_id=manifest_module.browser_id(manifest) or "",
            oauth=oauth_env, data_plane_endpoint=data_plane_endpoint,
            control_plane_endpoint=control_plane_endpoint)
        authorizer = agentcore.authorizer_for(cfg, role, discovery_url, client_id,
                                              specialist_client_id)
        outcome = provisioner.ensure_runtime(
            role, image_uri=image["image_uri_digest"],
            role_arn=roles_outputs[_role_output_key(role)],
            environment=environment, authorizer=authorizer)
        provisioner.ensure_endpoint(role, outcome.detail["id"],
                                    outcome.detail.get("version", ""))
        provisioner.set_log_retention(role, outcome.detail["arn"])

    if cfg.enabled("evaluation"):
        print("\n-- online evaluation")
        evaluation.apply(control, cfg, names, manifest,
                         roles_outputs["EvaluationExecutionRoleArn"])

    if cfg.efficiency.enabled:
        print("\n-- cost-efficiency custom evaluator")
        evaluator_outputs = stacks.outputs(cloudformation, names.stacks["evaluator"])
        efficiency.apply(control, cfg, names, manifest,
                         evaluator_outputs["CostEfficiencyFunctionArn"])

    if cfg.runtime.agent_gateway:
        print("\n-- agent gateway targets (last: each needs a specialist runtime ARN)")
        # Each target is confirmed with one signed POST at its own path, because a runtime
        # target does not aggregate into the gateway's tools/list and its status says
        # nothing about whether the path reaches the specialist. A target that reports
        # READY and reaches nothing is recreated once.
        confirm = agentcore.reachability_probe(cfg, credentials=aws.credentials())
        for role in contract.SPECIALIST_ROLES:
            provisioner.ensure_agent_target(
                agent_gateway["id"], agent_gateway.get("url", ""), role,
                manifest_module.runtime_arn(manifest, role), confirm=confirm)
        if cfg.runtime.gateway_only_specialists:
            provisioner.ensure_gateway_only_specialists(
                roles_outputs["AgentsGatewayRoleArn"])

    # Last, and it has to be last: a delivery source names a resource by ARN, so every
    # gateway, the memory and all four runtimes have to exist and be recorded first. This
    # is the per-resource half of observability — Transaction Search above is account-wide
    # and on its own produces no span for any AgentCore resource.
    print("\n-- per-resource tracing (TRACES delivery per resource)")
    tracing.apply(logs, names, manifest)

    saved = manifest_module.save(manifest, manifest_path)
    print(f"\nmanifest written to {saved}")
    print(manifest_module.describe(manifest))
    failures = [outcome for outcome in provisioner.outcomes if not outcome.ok]
    if failures:
        print(f"\n{len(failures)} non-fatal failure(s):")
        for outcome in failures:
            print(f"  {outcome.kind} {outcome.name}: {outcome.error}")
    return 0


def _tool_output_key(tool: str) -> str:
    return "".join(part.capitalize() for part in tool.split("-")) + "FunctionArn"


def _role_output_key(role: str) -> str:
    return "".join(part.capitalize() for part in role.split("_")) + "RoleArn"


# --------------------------------------------------------------------------------------
# seed
# --------------------------------------------------------------------------------------


def run_seed(cfg, names, manifest_path: str, *, dry_run: bool) -> int:
    print("\n==== seed: the two long-term Memory namespaces ====")
    if dry_run:
        for api, detail in seed.plan(cfg):
            print(f"  {api:<34} {detail}")
        return 0
    manifest = manifest_module.load(manifest_path)
    print_legacy_ownership_note(manifest)
    data_plane = aws.client("bedrock-agentcore", cfg.region)
    seed.apply(data_plane, cfg, manifest)
    manifest_module.save(manifest, manifest_path)
    return 0


# --------------------------------------------------------------------------------------
# teardown
# --------------------------------------------------------------------------------------


def run_teardown(cfg, names, manifest_path: str, args) -> int:
    """Delete what the manifest records; report what it does not.

    Exit status: ``0`` everything recorded went and nothing unrecorded was found, ``1`` at
    least one delete failed, ``3`` something unrecorded was found and left alone. ``1``
    takes precedence over ``3``, because a stuck resource is the louder problem.
    """
    manifest = manifest_module.load(manifest_path)
    print_legacy_ownership_note(manifest)
    incomplete = teardown.incomplete_records(manifest, names)
    if not args.confirm_delete:
        teardown.print_plan(
            teardown.steps(manifest, names,
                           restore_account_settings=args.restore_account_settings),
            confirmed=False, incomplete=incomplete)
        # No client can be constructed on this path at all — the dry-run guard is set — so
        # the sweep cannot run here. The same question is answerable read-only through the
        # gate, by the same predicate.
        print("\n" + teardown.UNRECORDED_SWEEP_NOTE)
        if args.delete_unrecorded:
            print("--delete-unrecorded has no effect without --confirm-delete.")
        print("\nNothing was deleted. Pass --confirm-delete to act.")
        return 0

    region = cfg.region
    clients = {
        "control": aws.client("bedrock-agentcore-control", region),
        "cloudformation": aws.client("cloudformation", region),
        "ecr": aws.client("ecr", region),
        "s3": aws.client("s3", region),
        "xray": aws.client("xray", region),
        # For the TRACES deliveries, which go first: a delivery source left behind refuses
        # to be repointed, so the next apply cannot re-enable tracing on a new fleet.
        "logs": aws.client("logs", region),
    }
    try:
        strays, others = ownership.sweep(clients["control"], cfg, names, manifest,
                                         cloudformation=clients["cloudformation"])
    except Exception as exc:  # noqa: BLE001 - a refused list, not an absent resource
        # Degrading to "delete what is recorded" beats refusing to tear down a fleet that
        # is billing, so this warns rather than returning.
        print(f"WARNING  the unrecorded-resource sweep could not complete: {exc}. Only "
              "what the manifest records is deleted.")
        strays, others = [], []
    teardown.print_unrecorded(strays, will_delete=args.delete_unrecorded, others=others)
    plan = teardown.steps(manifest, names, unrecorded=strays,
                          delete_unrecorded=args.delete_unrecorded,
                          restore_account_settings=args.restore_account_settings)
    teardown.print_plan(plan, confirmed=True, incomplete=incomplete)
    failures = teardown.Teardown(manifest, names, clients).run(plan)
    manifest_module.save(manifest, manifest_path)
    if failures:
        return 1
    if strays and not args.delete_unrecorded:
        return teardown.EXIT_UNRECORDED_FOUND
    return 0


def print_legacy_ownership_note(manifest: dict) -> None:
    """Name every entry still carrying a retired ownership field, before anything acts.

    A manifest written before ownership moved to the entry's presence can carry
    ``reused: true`` on a resource an old run genuinely adopted, and teardown now plans its
    delete. That is the one behaviour change an existing user could be surprised by, so it
    is printed loudly and the remedy — remove the entry by hand — is named.
    """
    for path in manifest_module.legacy_ownership_fields(manifest):
        print(f"NOTE  {path} is a retired ownership field; the next save strips it. "
              "Teardown now decides from the entry's presence, so this resource IS "
              "planned for deletion. Remove the entry by hand if it is not yours.")
