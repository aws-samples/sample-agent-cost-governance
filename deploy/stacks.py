"""The CloudFormation stacks, deployed through change sets.

Five templates, three of them always deployed. Two are conditional and each names its
reason in the plan rather than leaving a reader to notice the gap: ``30-auth.yaml`` is in
the plan only when an inbound edge selects ``oauth``, which is what makes the default path
free of an identity provider rather than merely free of using one, and ``50-evaluator.yaml``
only when ``[efficiency].enabled`` is true, so a fleet that does not want the cost
evaluator is not left with a Lambda and a role to tear down.

A change set is what makes ``plan`` and ``apply`` the same code path: ``plan`` creates the
change set, prints its ``Changes`` and deletes it; ``apply`` creates it, prints it, executes
it and waits. An **empty** change set is reported as a skip rather than a failure — a
re-run on an unchanged template is the normal case, and CloudFormation signalling it as an
error is the single most common reason a deploy script grows a `|| true`.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path

from deploy.config import (EVALUATOR_LAMBDA_NAME, OAUTH_EDGE_KEYS, TOOL_NAMES,
                           needs_cognito)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = REPO_ROOT / "infra"

# File-name order is deploy order, and it is a real dependency order: 20 needs 10's bucket,
# 40 needs 10's repository and 20's three function ARNs, 50 needs 10's bucket.
# The order is the export/import graph's rather than
# trusting this tuple.
#
# 50 is last although it imports only from 10, and that is deliberate: 40's evaluation
# execution role carries the `lambda:InvokeFunction` grant on 50's function, built from the
# name rather than imported, so putting 50 before 40 would invite someone to turn that into
# an Fn::ImportValue and make the two stacks a cycle.
TEMPLATES = (
    ("foundation", "10-foundation.yaml"),
    ("tools", "20-tools.yaml"),
    ("auth", "30-auth.yaml"),
    ("agent-roles", "40-agent-roles.yaml"),
    ("evaluator", "50-evaluator.yaml"),
)

# The stack that is deployed only on request. An identity provider is load-bearing only
# when an inbound edge selects `oauth`, and creating one anyway would leave a user pool, a
# resource server and a globally-unique hosted domain in the account of a reader whose fleet
# never reads them — and a teardown obligation for all three.
CONDITIONAL_TEMPLATE_KEY = "auth"

# And the stack that follows `[efficiency].enabled`. Same reasoning, smaller surface: a
# fleet that does not want cost scored against outcomes should not be left with a Lambda
# function and an IAM role nothing invokes.
EFFICIENCY_TEMPLATE_KEY = "evaluator"

# Named roles are created, so the stack needs the stronger acknowledgement.
CAPABILITIES = ("CAPABILITY_NAMED_IAM",)

CHANGE_SET_PREFIX = "finres-deploy"

# CloudFormation's own wording for "nothing to do", which is a skip and not a failure.
EMPTY_CHANGE_SET_MARKERS = ("didn't contain changes", "No updates are to be performed")

# A cross-region inference profile id carries a routing prefix; the foundation model behind
# it does not. The IAM statement needs both ARNs, so the prefix is stripped here rather than
# in the template.
CROSS_REGION_PREFIX_RE = re.compile(r"^(us|eu|apac|ap|global)\.")


class StackError(RuntimeError):
    """A stack operation failed, with CloudFormation's own words."""


@dataclass(frozen=True)
class StackPlan:
    key: str
    name: str
    template: str
    parameters: dict


def base_model_id(model_id: str) -> str:
    """``us.anthropic.claude-...`` -> ``anthropic.claude-...``."""
    return CROSS_REGION_PREFIX_RE.sub("", model_id)


def _parameter_name(tool: str) -> str:
    """``edgar-facts`` -> ``EdgarFactsKey``, matching 20-tools.yaml."""
    return "".join(part.capitalize() for part in tool.split("-")) + "Key"


def parameters_for(key: str, cfg, names, *, tool_keys=None) -> dict:
    """The parameter set one stack takes, derived from config and the name table."""
    if key == "foundation":
        return {"NamePrefix": names.prefix}
    if key == "tools":
        tool_keys = tool_keys or {}
        parameters = {"NamePrefix": names.prefix,
                      "EdgarUserAgent": cfg.data.edgar_user_agent}
        for tool in TOOL_NAMES:
            parameters[_parameter_name(tool)] = tool_keys.get(tool, "")
        return parameters
    if key == "auth":
        return {"NamePrefix": names.prefix}
    if key == "agent-roles":
        return {
            "NamePrefix": names.prefix,
            "ModelPrimaryId": cfg.model.primary,
            "ModelSecondaryId": cfg.model.secondary,
            "ModelPrimaryBaseId": base_model_id(cfg.model.primary),
            "ModelSecondaryBaseId": base_model_id(cfg.model.secondary),
            "SpanLogGroup": cfg.observability.span_log_group,
            "AgentGateway": "true" if cfg.runtime.agent_gateway else "false",
            # Whether the orchestrator's role carries the one statement scoped to the user
            # pool's ARN. It has to follow the same key, because that statement is an
            # Fn::ImportValue of an export only 30-auth.yaml publishes: left unconditional,
            # the agent-roles stack would fail to create on a fleet that deploys no auth
            # stack, and it would fail on the default path.
            "CognitoAuth": "true" if needs_cognito(cfg) else "false",
            "ExtraServicePrincipal": cfg.iam.extra_service_principal,
        }
    if key == "evaluator":
        # The evaluator's zip key rides in the same map as the tools', because `apply`
        # learns every object key from the one upload pass and a second map would be a
        # second thing to forget to thread through.
        tool_keys = tool_keys or {}
        return {
            "NamePrefix": names.prefix,
            "CostEfficiencyKey": tool_keys.get(EVALUATOR_LAMBDA_NAME, ""),
            "BaselineCostUsd": cfg.efficiency.baseline_cost_usd,
            "Tolerance": str(cfg.efficiency.tolerance),
        }
    raise StackError(f"{key!r} is not one of the {len(TEMPLATES)} stacks: "
                     + ", ".join(name for name, _ in TEMPLATES))


def template_path(filename: str) -> Path:
    path = TEMPLATE_DIR / filename
    if not path.is_file():
        raise StackError(f"{path} does not exist.")
    return path


def templates_for(cfg) -> tuple:
    """The stacks this configuration deploys, in dependency order.

    All five, minus the auth stack when neither inbound edge selects ``oauth`` and minus
    the evaluator stack when ``[efficiency].enabled`` is false. The full table stays a
    constant because it is the catalogue — ``parameters_for`` validates a key against it
    and ``teardown`` names stacks from the manifest — and only what gets deployed is a
    function of the config.
    """
    skipped = set()
    if not needs_cognito(cfg):
        skipped.add(CONDITIONAL_TEMPLATE_KEY)
    if not cfg.efficiency.enabled:
        skipped.add(EFFICIENCY_TEMPLATE_KEY)
    return tuple((key, filename) for key, filename in TEMPLATES if key not in skipped)


def skipped_auth_stack_reason(cfg) -> str:
    """Why the auth stack is not in the plan, or ``""`` when it is.

    Printed rather than merely implied: a reader comparing this plan against the four-stack
    one in `infra/README.md` needs the omission to be a stated decision, not a gap.
    """
    if needs_cognito(cfg):
        return ""
    return (f"neither [runtime].{OAUTH_EDGE_KEYS[0]} nor [runtime].{OAUTH_EDGE_KEYS[1]} is "
            f"\"oauth\", so no identity provider is created and no runtime carries a JWT "
            f"authorizer")


def skipped_evaluator_stack_reason(cfg) -> str:
    """Why the evaluator stack is not in the plan, or ``""`` when it is.

    Printed for the same reason as the auth stack's: a stack a reader has to notice is
    missing is indistinguishable from a bug.
    """
    if cfg.efficiency.enabled:
        return ""
    return ("[efficiency].enabled is false, so no cost-efficiency evaluator Lambda is "
            "created and `python3 -m efficiency` has nothing to call")


def plan(cfg, names, *, tool_keys=None) -> list:
    """The stacks this config deploys, in dependency order, with their parameters."""
    return [
        StackPlan(key, names.stacks[key], filename,
                  parameters_for(key, cfg, names, tool_keys=tool_keys))
        for key, filename in templates_for(cfg)
    ]


# --------------------------------------------------------------------------------------
# Change sets
# --------------------------------------------------------------------------------------


def stack_exists(cloudformation, stack_name: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        cloudformation.describe_stacks(StackName=stack_name)
        return True
    except ClientError:
        return False


def _is_empty(reason: str) -> bool:
    return any(marker in (reason or "") for marker in EMPTY_CHANGE_SET_MARKERS)


def render_changes(changes: list) -> str:
    """CloudFormation's change list as one line per resource, for printing."""
    if not changes:
        return "    (no changes)"
    lines = []
    for change in changes:
        detail = change.get("ResourceChange") or {}
        lines.append(f"    {detail.get('Action', '?'):<8} "
                     f"{detail.get('ResourceType', '?'):<34} "
                     f"{detail.get('LogicalResourceId', '?')}"
                     + (f"  (replacement: {detail['Replacement']})"
                        if detail.get("Replacement") else ""))
    return "\n".join(lines)


def deploy(cloudformation, stack: StackPlan, *, execute: bool, printer=print,
           sleep=time.sleep, timeout_seconds: int = 1800) -> dict:
    """Create a change set for one stack, print it, and execute it when asked to.

    Returns ``{"status": "created"|"updated"|"skipped", "changes": [...]}``.
    """
    exists = stack_exists(cloudformation, stack.name)
    change_set_name = f"{CHANGE_SET_PREFIX}-{int(time.time())}"
    cloudformation.create_change_set(
        StackName=stack.name,
        ChangeSetName=change_set_name,
        ChangeSetType="UPDATE" if exists else "CREATE",
        TemplateBody=template_path(stack.template).read_text(encoding="utf-8"),
        Parameters=[{"ParameterKey": key, "ParameterValue": str(value)}
                    for key, value in sorted(stack.parameters.items())],
        Capabilities=list(CAPABILITIES),
    )
    described = _wait_for_change_set(cloudformation, stack.name, change_set_name,
                                    sleep=sleep, timeout_seconds=timeout_seconds)
    if described["status"] == "empty":
        printer(f"  [skip  ] {stack.name}: the change set contained no changes")
        cloudformation.delete_change_set(StackName=stack.name,
                                         ChangeSetName=change_set_name)
        return {"status": "skipped", "changes": []}

    changes = described["changes"]
    printer(f"  [{'apply ' if execute else 'plan  '}] {stack.name} "
            f"({'update' if exists else 'create'}, {len(changes)} change(s))")
    printer(render_changes(changes))
    if not execute:
        cloudformation.delete_change_set(StackName=stack.name,
                                         ChangeSetName=change_set_name)
        return {"status": "planned", "changes": changes}

    cloudformation.execute_change_set(StackName=stack.name,
                                      ChangeSetName=change_set_name)
    waiter = cloudformation.get_waiter(
        "stack_update_complete" if exists else "stack_create_complete")
    waiter.wait(StackName=stack.name)
    return {"status": "updated" if exists else "created", "changes": changes}


def _wait_for_change_set(cloudformation, stack_name: str, change_set_name: str, *,
                         sleep, timeout_seconds: int) -> dict:
    deadline = time.monotonic() + timeout_seconds
    while True:
        described = cloudformation.describe_change_set(StackName=stack_name,
                                                       ChangeSetName=change_set_name)
        status = described.get("Status")
        if status == "FAILED":
            if _is_empty(described.get("StatusReason")):
                return {"status": "empty", "changes": []}
            raise StackError(
                f"the change set for {stack_name} failed: {described.get('StatusReason')}"
            )
        if status in ("CREATE_COMPLETE",):
            return {"status": "ready", "changes": described.get("Changes") or []}
        if time.monotonic() >= deadline:
            raise StackError(
                f"the change set for {stack_name} was still {status} after "
                f"{timeout_seconds}s."
            )
        sleep(2)


def outputs(cloudformation, stack_name: str) -> dict:
    """One stack's outputs as ``{OutputKey: OutputValue}``."""
    stacks = cloudformation.describe_stacks(StackName=stack_name)["Stacks"]
    if not stacks:
        raise StackError(f"stack {stack_name} does not exist.")
    return {output["OutputKey"]: output["OutputValue"]
            for output in stacks[0].get("Outputs", [])}
