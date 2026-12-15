"""The AgentCore control plane: Memory, two gateways, six targets, four runtimes.

Every request body is built by a **pure function** of the configuration, the derived names
and the ARNs earlier steps produced. That is what makes the whole provisioning surface
testable with no AWS call -- a caller can build each body and run it through
``botocore.validate.validate_parameters`` against the authoritative bundled model.

Order, and why it is not a cycle:

    Memory -> both gateways -> three tool targets -> four runtimes -> DEFAULT endpoints
    -> log retention -> THREE AGENT TARGETS

An agent target needs a specialist's runtime ARN, which exists only after that runtime is
created, so the agent targets are last. The agent gateway's *URL* is an orchestrator
environment variable and comes from ``CreateGateway``, which runs first — so there is an
ordering but no cycle.

**Two gateways, for two independent reasons that happen to agree.** An AgentCore Runtime
target can only be added to a gateway with no protocol type set, never to an MCP
protocol-type gateway — so the tool gateway sends ``protocolType: "MCP"`` for its three
aggregated Lambda targets and the agent gateway **omits the member**. Separately,
``InvokeGateway`` is scopable to a gateway and not to a target within it, so one gateway
carrying both would mean granting the orchestrator the three EDGAR tools in order
to let it reach ``quant``.

**Runtime targets do not aggregate.** A runtime target publishes nothing into the gateway's
``tools/list``; a caller addresses it by path,
``POST {gatewayUrl}/{targetName}/invocations`` with ``{"input": ...}``. So the post-create
confirmation is one ``/invocations`` POST per specialist, not a ``tools/list`` expecting
published tools. The still-applicable trap: a target that reports ``READY`` while reaching
nothing is **recreated once**, not investigated in IAM.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from agents import roles
from agents.common import contract
from deploy import config as config_module
from deploy import manifest as manifest_module

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_SCHEMA_DIR = REPO_ROOT / "infra" / "tool-schemas"

# --------------------------------------------------------------------------------------
# Constants that are service contract rather than configuration
# --------------------------------------------------------------------------------------

# Both gateways: every caller is an agent's execution role, from inside its microVM, over
# SigV4. A CUSTOM_JWT gateway would mean putting a long-lived credential in a container
# image to replace credentials the microVM already has.
GATEWAY_AUTHORIZER_TYPE = "AWS_IAM"

# The tool gateway's protocol type. Its enum is ['MCP'] only, so omitting the member is the
# one way to express "no protocol type", which is what a runtime target requires.
GATEWAY_PROTOCOL_TYPE_MCP = "MCP"

# A Lambda target runs under the gateway's own execution role rather than the caller's.
GATEWAY_CREDENTIAL_PROVIDER = "GATEWAY_IAM_ROLE"

# The three specialists serve MCP; the orchestrator serves HTTP POST /invocations, for
# which protocolConfiguration is omitted entirely. The value is the role table's protocol
# column, so the deployer cannot send a protocol the image does not start.
SERVER_PROTOCOL_MCP = roles.PROTOCOL_MCP

DEFAULT_ENDPOINT_NAME = contract.DEFAULT_ENDPOINT_QUALIFIER

SESSION_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

# Allowlisted on every agent target. Without `traceparent` the Gateway starts a new trace
# for the downstream call, cross-agent traces stay unlinked, and the attribution chain's
# ancestry step silently loses every Gateway-reached specialist — green provisioning,
# wrong data. The session-id header is allowlisted on an inference (I-24); the MCP
# arguments carry the session id regardless, so nothing depends on it.
AGENT_TARGET_ALLOWED_REQUEST_HEADERS = (
    "traceparent",
    "tracestate",
    "baggage",
    SESSION_ID_HEADER,
)

# Two named strategies, one namespace each. "House style" is a stable preference, which is
# what userPreferenceMemoryStrategy extracts; "prior workups" is retrieval over past
# session content, which is what semanticMemoryStrategy indexes.
MEMORY_STRATEGY_HOUSE_STYLE = "userPreferenceMemoryStrategy"
MEMORY_STRATEGY_WORKUPS = "semanticMemoryStrategy"
# The two suffixes are the contract's, because the agent derives the same two namespaces
# from the same base variable and the two sides must not disagree about which strategy owns
# which suffix.
MEMORY_NAMESPACE_STYLE_SUFFIX = contract.MEMORY_NAMESPACE_STYLE_SUFFIX
MEMORY_NAMESPACE_WORKUPS_SUFFIX = contract.MEMORY_NAMESPACE_WORKUPS_SUFFIX

# `namespaces` is declared by both models; the current model also declares
# `namespaceTemplates` and marks `namespaces` deprecated. MIGRATION: once the floor SDK
# carries `namespaceTemplates`, this is a rename of two keys and nothing else.
MEMORY_NAMESPACE_MEMBER = "namespaces"

# --------------------------------------------------------------------------------------
# The role table — capability lines, steps and server protocol
# --------------------------------------------------------------------------------------
#
# ``agents/roles.py`` owns the table, and these are derived views of it rather than a second
# copy. The capability line is written into the runtime's `description`, published as the MCP
# tool description and carried on the agent target's description, so one definition is the
# only way those three can be the same sentence.

ROLE_DESCRIPTIONS = dict(roles.CAPABILITIES)

# Which priced steps each role owns, and therefore which FINRES_STEP_* toggles it is sent.
# A role is never sent a toggle for a step it does not run: a variable for nothing is a
# variable someone will later believe in. ``route`` is in the role's step list and in no
# toggle, so the toggleable view is what the environment is built from.
ROLE_STEPS = dict(roles.TOGGLEABLE_STEPS)

# --------------------------------------------------------------------------------------
# The runtime environment contract
# --------------------------------------------------------------------------------------
#
# The names are the contract's, because the agent reads the same variables this writes.

ENV_AGENT_ROLE = contract.ENV_AGENT_ROLE
ENV_FLEET = contract.ENV_FLEET
ENV_TOOL_GATEWAY_URL = contract.ENV_TOOL_GATEWAY_URL
ENV_AGENT_GATEWAY_URL = contract.ENV_AGENT_GATEWAY_URL
ENV_MEMORY_ID = contract.ENV_MEMORY_ID
ENV_MEMORY_NAMESPACE = contract.ENV_MEMORY_NAMESPACE
ENV_BROWSER_ID = contract.ENV_BROWSER_ID
ENV_CODE_INTERPRETER_ID = contract.ENV_CODE_INTERPRETER_ID
ENV_MODEL_PRIMARY = contract.ENV_MODEL_PRIMARY
ENV_MODEL_SECONDARY = contract.ENV_MODEL_SECONDARY
ENV_BAGGAGE_SPAN_ATTRIBUTES = contract.ENV_BAGGAGE_SPAN_ATTRIBUTES
ENV_SPECIALIST_AUTH = contract.ENV_SPECIALIST_AUTH
ENV_MCP_PROTOCOL_VERSION = contract.ENV_MCP_PROTOCOL_VERSION
ENV_DATA_PLANE_ENDPOINT = contract.ENV_DATA_PLANE_ENDPOINT
ENV_CONTROL_PLANE_ENDPOINT = contract.ENV_CONTROL_PLANE_ENDPOINT

# Without `baggage` in the propagator list the ADOT SDK never extracts the inbound baggage
# header, so the kind: SERVER span carries no tenant or user id and the attribution
# assertions report every session unassigned. `tracecontext` is what links the two agents'
# traces; `baggage` is what carries the ids along the link.
ENV_OTEL_PROPAGATORS = "OTEL_PROPAGATORS"
OTEL_PROPAGATORS_VALUE = "tracecontext,baggage"

# The baggage keys promoted onto every span the container emits. A variable rather than a
# literal because the key set is what a reader changes for their own tenancy model.
DEFAULT_BAGGAGE_SPAN_ATTRIBUTES = ",".join(
    (contract.SESSION_ID_KEY, contract.TENANT_ID_KEY, contract.USER_ID_KEY)
)

# Printed values. `environmentVariables` is marked sensitive in both models, so the deployer
# logs the KEYS it set per role and the values only for these two, which are non-secret by
# construction.
PRINTABLE_ENV_VALUES = (ENV_AGENT_ROLE, ENV_FLEET)

# The two roles that SEND an MCP request, and therefore the only two a pinned MCP revision
# means anything to: the orchestrator hops to a specialist, market_data hops to the tool
# gateway. The specialists' own MCP *servers* answer on the revision they are asked for and
# read no variable, so giving them one would be a value a reader has to explain away.
MCP_CLIENT_ROLES = (contract.ROLE_ORCHESTRATOR, contract.ROLE_MARKET_DATA)


class AgentCoreError(RuntimeError):
    """A provisioning step failed, with the service's own words where there are any."""


# --------------------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------------------


def memory_namespaces(cfg) -> dict:
    """``{"style": "<namespace>/style", "workups": "<namespace>/workups"}``.

    Derived here and in the agent from one base namespace, rather than passed as two
    variables, so the deployer and the agent cannot disagree about which strategy owns
    which suffix.
    """
    return contract.memory_namespaces(cfg.memory.namespace)


def memory_body(cfg, names, memory_role_arn: str) -> dict:
    """``CreateMemory``. ``eventExpiryDuration`` is an integer number of DAYS, 3..365.

    The member's documentation says "ISO 8601 duration" and the shape says integer; the
    shape wins. Short-term memory is the raw event stream that duration governs — there is
    no "short-term strategy" type.

    ``memoryExecutionRoleArn`` is **omitted** rather than emptied when no role is given,
    the same rule ``gateway_body`` applies to ``protocolType``: an empty string is a value
    the service validates and rejects, while an absent optional member means "you supply
    it". ``[memory].execution_role = false`` is what produces the absent case, for a stage
    or region where Memory provides its own role and refuses a caller-provided one.
    """
    namespaces = memory_namespaces(cfg)
    body = {
        "name": names.memory,
        "description": "Financial research house style and prior workups.",
        "eventExpiryDuration": cfg.memory.short_term_expiry_days,
        "memoryStrategies": [
            {MEMORY_STRATEGY_HOUSE_STYLE: {
                "name": names.memory_strategies["house_style"],
                "description": "The firm's house style for an investment memo.",
                MEMORY_NAMESPACE_MEMBER: [namespaces["style"]],
            }},
            {MEMORY_STRATEGY_WORKUPS: {
                "name": names.memory_strategies["workups"],
                "description": "Prior workups, retrieved as precedent for a new memo.",
                MEMORY_NAMESPACE_MEMBER: [namespaces["workups"]],
            }},
        ],
        "tags": {config_module.FLEET_TAG_KEY: names.prefix},
    }
    if memory_role_arn:
        body["memoryExecutionRoleArn"] = memory_role_arn
    return body


# --------------------------------------------------------------------------------------
# The two owned tool resources: Code Interpreter and Browser
# --------------------------------------------------------------------------------------
#
# **Owned, not the AWS-managed built-ins, and the reason is tracing.** A ``TRACES`` delivery
# source names one resource by ARN, and the built-ins' ARNs carry the literal string ``aws``
# in the account field — ``arn:aws:bedrock-agentcore:<region>:aws:browser/aws.browser.v1`` —
# so nothing in this account can attach a delivery, a resource policy or a tag to either of
# them. ``aws logs describe-configuration-templates --service bedrock-agentcore`` offers
# ``TRACES`` -> ``XRAY`` for ``code-interpreter``, ``code-interpreter-custom``, ``browser``
# and ``browser-custom``, and the CloudWatch Logs ``PutDeliverySource`` API reference lists
# ``TRACES`` as a valid ``logType`` for AgentCore Tools. An owned resource is what makes
# that delivery expressible, which is why ``apply`` creates one of each.
#
# Neither ``Create*`` call has a tracing or observability member and there is no ``Update``
# operation on either resource, so the delivery source is the whole of the mechanism —
# exactly as it is for Memory, whose ``CreateMemory`` has no such member either and whose
# tracing demonstrably works through ``deploy/tracing.py``.
#
# There is deliberately no config toggle for creating them. The two ``[tools]`` keys stay
# as the fallback identifier a runtime gets when the manifest records no owned resource.

# ``SANDBOX`` for Code Interpreter and ``PUBLIC`` for Browser, and the asymmetry is the
# workload's rather than a default:
#
# * ``quant`` sends the figures in with the code and reads the printed JSON back, so the
#   sandbox needs no egress. ``SANDBOX`` is the most restrictive of the three modes the
#   model accepts (``PUBLIC``, ``SANDBOX``, ``VPC``), and `agents/common/sandbox.py` installs
#   nothing at run time, runs no terminal command and reads no S3 object — it imports
#   ``pandas``/``numpy``/``matplotlib`` if they are already there and reports which were.
#   A step that later needs a package install or S3 would need ``PUBLIC`` instead.
# * ``market_data`` opens an SEC filing URL over CDP, so the browser must reach the public
#   internet. ``SANDBOX`` would defeat the step, and the model does not offer it for Browser
#   at all: ``BrowserNetworkConfiguration.networkMode`` enumerates ``PUBLIC`` and ``VPC``
#   only.
CODE_INTERPRETER_NETWORK_MODE = "SANDBOX"
BROWSER_NETWORK_MODE = "PUBLIC"

# ``ResourceType`` on ``ListCodeInterpreters`` and ``ListBrowsers``: ``SYSTEM`` or
# ``CUSTOM``. The find path reads ``CUSTOM`` only, so it can never adopt an AWS-managed
# built-in and record an entry claiming this deployer created it.
TOOL_RESOURCE_TYPE_CUSTOM = "CUSTOM"

CODE_INTERPRETER_DESCRIPTION = (
    "Sandbox the quant agent computes ratios, growth rates and a chart in."
)
BROWSER_DESCRIPTION = (
    "Managed browser the market_data agent reads one SEC filing document in."
)


def code_interpreter_body(names, execution_role_arn: str = "") -> dict:
    """``CreateCodeInterpreter``: ``name`` and ``networkConfiguration`` are the two required.

    ``executionRoleArn`` is **omitted** rather than emptied when no role is given, the same
    rule ``memory_body`` applies to ``memoryExecutionRoleArn``: the member's pattern is an
    IAM role ARN, so an empty string is a value the service validates and rejects.
    """
    body = {
        "name": names.code_interpreter,
        "description": CODE_INTERPRETER_DESCRIPTION,
        "networkConfiguration": {"networkMode": CODE_INTERPRETER_NETWORK_MODE},
        "tags": {config_module.FLEET_TAG_KEY: names.prefix},
    }
    if execution_role_arn:
        body["executionRoleArn"] = execution_role_arn
    return body


def browser_body(names, execution_role_arn: str = "") -> dict:
    """``CreateBrowser``. ``recording`` is omitted: nothing here reads a session recording.

    ``browserSigning`` is omitted too. Both are optional members whose default the service
    chooses, and sending a member to restate a default is how a reader comes to believe the
    value was a decision.
    """
    body = {
        "name": names.browser,
        "description": BROWSER_DESCRIPTION,
        "networkConfiguration": {"networkMode": BROWSER_NETWORK_MODE},
        "tags": {config_module.FLEET_TAG_KEY: names.prefix},
    }
    if execution_role_arn:
        body["executionRoleArn"] = execution_role_arn
    return body


# --------------------------------------------------------------------------------------
# The two gateways
# --------------------------------------------------------------------------------------


def gateway_body(name: str, role_arn: str, description: str,
                 protocol_type: str = "") -> dict:
    """``CreateGateway``. ``protocolType`` is sent only when ``protocol_type`` is given.

    The two bodies this deployer builds differ in exactly one member, and that difference
    is a documented service constraint rather than a preference: an AgentCore Runtime
    target cannot be added to an MCP protocol-type gateway.
    """
    body = {
        "name": name,
        "description": description,
        "roleArn": role_arn,
        "authorizerType": GATEWAY_AUTHORIZER_TYPE,
    }
    if protocol_type:
        body["protocolType"] = protocol_type
    return body


def tool_gateway_body(names, role_arn: str) -> dict:
    """The gateway that aggregates the three Lambda tools. ``protocolType`` is MCP."""
    return gateway_body(
        names.tool_gateway,
        role_arn,
        "Aggregates the three financial data tools as MCP tools for market_data.",
        protocol_type=GATEWAY_PROTOCOL_TYPE_MCP,
    )


def agent_gateway_body(names, role_arn: str) -> dict:
    """The gateway that fronts the three specialist runtimes. ``protocolType`` is ABSENT."""
    return gateway_body(
        names.agent_gateway,
        role_arn,
        "Fronts each specialist agent runtime so one agent can call another by path.",
    )


# --------------------------------------------------------------------------------------
# The three tool targets
# --------------------------------------------------------------------------------------


def load_tool_schema(tool: str, schema_dir=None) -> dict:
    """One ``ToolDefinition`` from ``infra/tool-schemas/``, read verbatim.

    The ``name`` inside the file — not the target name — is what the gateway's
    ``tools/list`` returns and what ``market_data`` calls.
    """
    path = Path(schema_dir or TOOL_SCHEMA_DIR) / f"{tool.replace('-', '_')}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AgentCoreError(
            f"{path} does not exist. Each tool gateway target requires a toolSchema, so "
            "the three schema files are provisioning input, not documentation."
        ) from None


def tool_target_body(gateway_id: str, names, tool: str, lambda_arn: str,
                     schema: dict) -> dict:
    """``CreateGatewayTarget`` for one Lambda tool.

    ``name`` is optional in the current model and required under the floor one, so it is
    always sent. The Lambda arm nests two levels — ``mcp`` then ``lambda`` — and requires
    **both** ``lambdaArn`` and ``toolSchema``, which is the easiest thing to get wrong in
    this call and the reason the body is written out rather than described.
    """
    return {
        "gatewayIdentifier": gateway_id,
        "name": names.tool_targets[tool],
        "description": schema["description"][:200],
        "targetConfiguration": {"mcp": {"lambda": {
            "lambdaArn": lambda_arn,
            "toolSchema": {"inlinePayload": [schema]},
        }}},
        "credentialProviderConfigurations": [
            {"credentialProviderType": GATEWAY_CREDENTIAL_PROVIDER},
        ],
    }


# --------------------------------------------------------------------------------------
# The three agent targets
# --------------------------------------------------------------------------------------


def agent_target_body(gateway_id: str, names, role: str, runtime_arn: str) -> dict:
    """``CreateGatewayTarget`` for one specialist runtime, in the documented shape.

    ``arn`` is the only required member of ``http.agentcoreRuntime``. ``qualifier`` is left
    to default to ``DEFAULT``, and there is **no** ``schema``: for an MCP or A2A runtime a
    default schema is applied automatically, and a schema is needed only for an
    HTTP-protocol runtime that wants policy-engine guardrails.

    The target name cannot be the role key. ``name`` matches ``([0-9a-zA-Z][-]?){1,100}``,
    with **no underscores**, while every role key and runtime name here uses them — so the
    names come from the one derivation in ``deploy/config.py`` and are never spelled inline.
    The same string is the path segment a caller POSTs to.
    """
    if role not in contract.SPECIALIST_ROLES:
        raise ValueError(
            f"{role!r} is not a specialist role, so it gets no agent target. The "
            f"orchestrator is deliberately not fronted: {', '.join(contract.SPECIALIST_ROLES)}."
        )
    return {
        "gatewayIdentifier": gateway_id,
        "name": names.agent_targets[role],
        "description": ROLE_DESCRIPTIONS[role][:200],
        "targetConfiguration": {"http": {"agentcoreRuntime": {
            "arn": runtime_arn,
        }}},
        "credentialProviderConfigurations": [
            {"credentialProviderType": GATEWAY_CREDENTIAL_PROVIDER},
        ],
        "metadataConfiguration": {
            "allowedRequestHeaders": list(AGENT_TARGET_ALLOWED_REQUEST_HEADERS),
        },
    }


def gateway_only_resource_policy(runtime_arn: str, gateway_role_arn: str) -> dict:
    """The resource-based policy that makes the agent gateway a specialist's only caller.

    Attached only when ``[runtime].gateway_only_specialists`` is true. For a SigV4 runtime
    this is the documented way to enforce gateway-only access; an OAuth runtime would use
    ``allowedWorkloadConfiguration`` on its ``customJWTAuthorizer`` instead.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "OnlyTheAgentGatewayMayInvokeThisSpecialist",
            "Effect": "Allow",
            "Principal": {"AWS": gateway_role_arn},
            "Action": "bedrock-agentcore:InvokeAgentRuntime",
            "Resource": runtime_arn,
        }],
    }


def agent_target_path(gateway_url: str, target_name: str) -> str:
    """``{gatewayUrl}/{targetName}/invocations`` — the one address a specialist is reached at.

    Runtime targets do not aggregate into ``tools/list``, so a caller must know the path.
    The orchestrator derives it with this function and the deployer confirms it with one
    POST per specialist, so the two cannot drift.
    """
    return contract.agent_target_url(gateway_url, target_name)


# The confirmation is a signed POST at the target's own path, so it has no API name to
# print in the plan. The path shape is the name, which is also what a reader needs.
CONFIRM_TARGET_API = "POST {gatewayUrl}/{targetName}/invocations"

# The confirmation POST's own session id and task. A provisioning-shaped prefix so the
# probe's spans are recognisable in the log group, and the sentinel task the three
# specialists recognise: they answer it without running a step, so the probe costs no model
# call, no primitive call and no Memory write. Asking politely would not have worked — a
# specialist's pipeline is deterministic, not model-gated.
PROBE_SESSION_PREFIX = "finres-provisioning-reachability-probe"
PROBE_TASK = contract.REACHABILITY_PROBE_TASK


def reachability_probe(cfg, *, credentials, printer=print, transport=None):
    """The ``confirm`` callable :meth:`Provisioner.ensure_agent_target` takes.

    One signed ``POST {gatewayUrl}/{targetName}/invocations`` per specialist, carrying the
    documented ``{"input": ...}`` body. There is no SDK operation to call instead: a
    runtime target does not aggregate into the gateway's ``tools/list``, so the path is the
    address and a POST to it is the only thing that can confirm it reaches anything.

    The body is built with the orchestrator's own argument builder and signed with the
    orchestrator's own signer, so a success here is evidence about the call the
    orchestrator will make rather than about a probe-only shape.

    **What one probe costs.** The task is ``contract.REACHABILITY_PROBE_TASK``, which each
    specialist answers by returning ``steps.probe_result`` before its first step, so there
    is no model call, no tool-gateway call, no sandbox or browser session and no Memory
    ``create_event`` anywhere in an ``apply``. What remains is the microVM the invocation
    wakes, billed for its session lifetime like any other invocation — three short-lived
    microVMs per apply, stated in the README's cost warning.

    **Reachable means a non-error HTTP status.** A 4xx or 5xx is reported as unreachable,
    which is what makes the documented trap — a target reporting ``READY`` while reaching
    nothing — recoverable by recreating the target once. The status and any error are
    printed, so an operator reading the apply output sees why a target was recreated.

    The two imports are function-local on purpose: they reach into the agent package, whose
    telemetry dependencies are installed in the container image and are not a dependency of
    the deployer.
    """
    from agents.common import gateway_mcp, runtime_invoke

    def confirm(path: str) -> bool:
        arguments = runtime_invoke.build_arguments(
            PROBE_TASK,
            session_id=f"{PROBE_SESSION_PREFIX}-{uuid.uuid4().hex}",
            turn_index=0,
        )
        try:
            status, body = gateway_mcp.signed_post(
                path, {"input": arguments}, credentials=credentials,
                region=cfg.region, transport=transport,
            )
        except Exception as exc:  # noqa: BLE001 - an unreachable path is an answer, not a crash
            printer(f"    {path} could not be reached: {_service_message(exc)}")
            return False
        if status >= 400:
            printer(f"    {path} answered HTTP {status}: {str(body)[:200]}")
            return False
        printer(f"    {path} answered HTTP {status}")
        return True

    return confirm


# --------------------------------------------------------------------------------------
# The four runtimes
# --------------------------------------------------------------------------------------


def runtime_environment(cfg, names, role: str, *, tool_gateway_url: str = "",
                        agent_gateway_url: str = "", memory_id: str = "",
                        code_interpreter_id: str = "", browser_id: str = "",
                        oauth: dict = None, data_plane_endpoint: str = "",
                        control_plane_endpoint: str = "") -> dict:
    """The per-role ``environmentVariables`` map: every key the role needs, no key it does not.

    No specialist runtime ARN appears anywhere in it. Putting one here would replace
    tag-based discovery with configuration and cost the "add a fifth specialist without
    touching the orchestrator" property.

    ``oauth`` is the orchestrator's outbound credential, as ``{variable: value}`` from
    ``auth.SPECIALIST_OAUTH_ENV``. It carries two URLs and two non-secret identifiers and
    **never a client secret**: the container reads the secret at call time with
    ``DescribeUserPoolClient`` under its own execution role, so a long-lived credential
    never lands in a resource whose value anyone with ``GetAgentRuntime`` can read.

    ``data_plane_endpoint`` is the host the **deployer's own** client resolved, written onto
    every runtime as the SDK's own ``AWS_ENDPOINT_URL_BEDROCK_AGENTCORE``. In the default
    case that equals the SDK's regional default and the variable is a no-op; where a stage's
    hosts differ it is the stage's host, computed from the operator's own profile rather
    than written down anywhere. The container then gets a correctly-pointed boto3 **and**
    the base URL the plain-HTTPS OAuth invoke needs, from one source.

    ``code_interpreter_id`` and ``browser_id`` are the **owned** resources' ids, read out of
    the manifest by ``deploy/cli.py`` after ``ensure_code_interpreter`` and
    ``ensure_browser`` recorded them. Each wins over the matching ``[tools]`` key, which is
    the fallback for a fleet whose owned resource is not recorded — a deploy that predates
    them, or one whose create failed. Neither id is ever written down here: the service
    generates it, and the only path from create to runtime is the manifest.

    ``control_plane_endpoint`` is the same thing for the control plane, and it goes on the
    ORCHESTRATOR only — it is the only role that makes a control-plane call, and specialist
    discovery is that call. Without it a container invokes against the stage's data plane
    and discovers against the SDK's default control plane, where the fleet tag matches
    nothing; that returns an empty list rather than an error, so the orchestrator reports
    no specialists available and answers the turn without them.
    """
    if role not in contract.ROLES:
        raise ValueError(f"{role!r} is not an agent role: {', '.join(contract.ROLES)}.")
    environment = {
        ENV_AGENT_ROLE: role,
        ENV_MODEL_PRIMARY: cfg.model.primary,
        ENV_MODEL_SECONDARY: cfg.model.secondary,
        ENV_BAGGAGE_SPAN_ATTRIBUTES: DEFAULT_BAGGAGE_SPAN_ATTRIBUTES,
        ENV_OTEL_PROPAGATORS: OTEL_PROPAGATORS_VALUE,
    }
    for step in ROLE_STEPS[role]:
        environment[contract.STEP_ENV_VARS[step]] = _flag(_step_enabled(cfg, step))
    if data_plane_endpoint:
        environment[ENV_DATA_PLANE_ENDPOINT] = data_plane_endpoint
    # Omitted unless the operator pinned a revision, because absent is the default and the
    # default is negotiation. An empty value would be a pin to "", which is neither.
    if cfg.runtime.mcp_protocol_version and role in MCP_CLIENT_ROLES:
        environment[ENV_MCP_PROTOCOL_VERSION] = cfg.runtime.mcp_protocol_version

    if role == contract.ROLE_ORCHESTRATOR:
        environment[ENV_FLEET] = names.prefix
        if control_plane_endpoint:
            environment[ENV_CONTROL_PLANE_ENDPOINT] = control_plane_endpoint
        # Omitted when the agent gateway does not exist, in which case a turn asking for
        # the gateway transport is a turn-level error naming the config key.
        if cfg.runtime.agent_gateway and agent_gateway_url:
            environment[ENV_AGENT_GATEWAY_URL] = agent_gateway_url
        environment[ENV_SPECIALIST_AUTH] = cfg.runtime.specialist_inbound_auth
        if cfg.runtime.specialist_inbound_auth == contract.AUTH_MODE_OAUTH:
            environment.update({name: value for name, value in (oauth or {}).items()
                                if value})
    elif role == contract.ROLE_MARKET_DATA:
        environment[ENV_TOOL_GATEWAY_URL] = tool_gateway_url
        environment[ENV_BROWSER_ID] = browser_id or cfg.tools.browser_id
    elif role == contract.ROLE_QUANT:
        environment[ENV_CODE_INTERPRETER_ID] = (code_interpreter_id
                                                or cfg.tools.code_interpreter_id)
    elif role == contract.ROLE_MEMO_WRITER:
        environment[ENV_MEMORY_ID] = memory_id
        environment[ENV_MEMORY_NAMESPACE] = cfg.memory.namespace
    return environment


def _step_enabled(cfg, step: str) -> bool:
    for entry in contract.VOCABULARY:
        if entry.step == step and entry.toggle:
            return cfg.enabled(entry.toggle)
    return True


def _flag(value: bool) -> str:
    return "true" if value else "false"


def network_configuration(cfg) -> dict:
    """``networkConfiguration``, required on both create and update under the floor model.

    ``PUBLIC`` describes the microVM's **outbound** path, not inbound reachability: it lets
    the sandbox reach Bedrock, the AgentCore data plane, the gateways and the OTLP endpoint
    over AWS's network without the operator standing up private subnets first. It does not
    put the agent on the internet and it does not change who may invoke it — that is
    ``authorizerConfiguration`` plus IAM, decided per runtime.
    """
    if cfg.runtime.network_mode == "VPC":
        return {"networkMode": "VPC", "networkModeConfig": {
            "subnets": list(cfg.runtime.subnet_ids),
            "securityGroups": list(cfg.runtime.security_group_ids),
        }}
    return {"networkMode": "PUBLIC"}


def jwt_authorizer(discovery_url: str, client_id: str) -> dict:
    """One ``customJWTAuthorizer``: this discovery document, this single allowed client.

    ``allowedClients`` and not ``allowedScopes`` is the gate. Both members exist in the
    model, but a client-id allowlist is what a live 200 proved on this path, while the
    any-vs-all semantics of a scope list are unverified here — and an authorizer whose gate
    is a guess is an authorizer that may be wider than intended.
    """
    return {"customJWTAuthorizer": {
        "discoveryUrl": discovery_url,
        "allowedClients": [client_id],
    }}


def inbound_auth_mode(cfg, role: str) -> str:
    """Which inbound posture one role gets: ``oauth`` for a JWT edge, ``sigv4`` for IAM.

    Two edges, two keys, because the two have different callers: the orchestrator's caller
    is the external driver (``[runtime].orchestrator_inbound_auth``) and a specialist's is
    the orchestrator (``[runtime].specialist_inbound_auth``). One function, read by the
    create call, the plan and the preflight banner, so those three cannot describe the fleet
    differently.
    """
    if role == contract.ROLE_ORCHESTRATOR:
        return cfg.runtime.orchestrator_inbound_auth
    return cfg.runtime.specialist_inbound_auth


def authorizer_for(cfg, role: str, discovery_url: str, driver_client_id: str,
                   specialist_client_id: str) -> dict:
    """``authorizerConfiguration`` for one role, or ``None`` for the IAM posture.

    Which client id goes on which runtime is the whole access-control content of this
    function, and the two are **not** interchangeable:

    * the orchestrator allowlists the **driver's** client, so an external caller with a
      driver token can start a session;
    * each specialist allowlists the **orchestrator's** client, so only the orchestrator
      can dispatch to it — and, because the orchestrator's own allowlist does not contain
      the client it mints tokens as, a self-invocation loop is refused by the platform's
      verifier rather than only by the code that reads an attacker-influenced prompt.

    Returning ``None`` is the ``sigv4`` posture and is never an accident: a specialist with
    no ``authorizerConfiguration`` is authorized by caller IAM, which
    ``40-agent-roles.yaml`` scopes to the orchestrator's role and denies on the
    orchestrator's own ARN.
    """
    if role not in contract.ROLES:
        raise ValueError(f"{role!r} is not an agent role: {', '.join(contract.ROLES)}.")
    if inbound_auth_mode(cfg, role) != contract.AUTH_MODE_OAUTH:
        return None
    client_id = (driver_client_id if role == contract.ROLE_ORCHESTRATOR
                 else specialist_client_id)
    return jwt_authorizer(discovery_url, client_id)


def runtime_body(cfg, names, role: str, *, image_uri: str, role_arn: str,
                 environment: dict, authorizer: dict = None) -> dict:
    """``CreateAgentRuntime`` for one role.

    Tags ride in the create call, so a runtime is never visible to discovery untagged and
    there is no window in which a half-provisioned fleet looks complete.
    ``protocolConfiguration`` is sent for the three specialists and omitted for the HTTP
    orchestrator — the one mismatch that would route the data plane to the wrong server.
    """
    if role not in contract.ROLES:
        raise ValueError(f"{role!r} is not an agent role: {', '.join(contract.ROLES)}.")
    body = {
        "agentRuntimeName": names.runtimes[role],
        "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": image_uri}},
        "roleArn": role_arn,
        "networkConfiguration": network_configuration(cfg),
        "description": ROLE_DESCRIPTIONS[role],
        "environmentVariables": dict(environment),
        "lifecycleConfiguration": {
            "idleRuntimeSessionTimeout": cfg.runtime.session_timeout_seconds,
            "maxLifetime": cfg.runtime.max_lifetime_seconds,
        },
        "tags": {
            config_module.FLEET_TAG_KEY: names.prefix,
            config_module.ROLE_TAG_KEY: role,
        },
    }
    if role in contract.SPECIALIST_ROLES:
        body["protocolConfiguration"] = {"serverProtocol": SERVER_PROTOCOL_MCP}
    if authorizer:
        body["authorizerConfiguration"] = authorizer
    return body


def update_runtime_body(body: dict, runtime_id: str) -> dict:
    """``UpdateAgentRuntime`` derived from the ``runtime_body`` the create path builds.

    The two input shapes agree on every member except two: ``UpdateAgentRuntime`` names the
    runtime by ``agentRuntimeId`` and accepts no ``agentRuntimeName``, and it takes no
    ``tags`` — tagging an existing runtime is ``TagResource``, which
    ``_repair_existing_runtime`` already owns. Sending either is a validation error, not a
    member the service ignores, so one body is derived from the other rather than written
    out twice and left to drift.
    """
    update = {key: value for key, value in body.items()
              if key not in ("agentRuntimeName", "tags")}
    update["agentRuntimeId"] = runtime_id
    return update


def endpoint_body(runtime_id: str) -> dict:
    """``CreateAgentRuntimeEndpoint`` with **no** ``agentRuntimeVersion``, deliberately.

    An unpinned endpoint follows the latest version, which is what makes an environment
    variable change take effect without a second call. Whether ``CreateAgentRuntime``
    already materialises a DEFAULT endpoint is not something the models state, so
    list-then-create is the one shape that is correct under both readings.
    """
    return {
        "agentRuntimeId": runtime_id,
        "name": DEFAULT_ENDPOINT_NAME,
        "description": "Follows the latest version; no version is pinned.",
    }


def printable_environment(role: str, environment: dict) -> str:
    """The keys set for a role, and the values only for the two that are non-secret.

    ``environmentVariables`` is marked ``sensitive`` in both models. None of these values is
    a secret today — the Cognito client secret deliberately never reaches a runtime — and
    the rule exists so that stays true if someone adds a key later.
    """
    parts = []
    for key in sorted(environment):
        if key in PRINTABLE_ENV_VALUES:
            parts.append(f"{key}={environment[key]}")
        else:
            parts.append(key)
    return f"{role}: " + ", ".join(parts)


# --------------------------------------------------------------------------------------
# The plan: every call, in order, with the agent targets last
# --------------------------------------------------------------------------------------


def printable_inbound_auth(cfg, role: str) -> str:
    """How the plan and the preflight banner name one runtime's inbound posture.

    One function so the plan a reader checks before `apply` and the inventory they read
    afterwards use the same two words for the same thing. Which client id each
    ``customJWTAuthorizer`` allowlists is named too, because "both are JWT" is exactly the
    reading that hides a self-invocation loop.
    """
    if inbound_auth_mode(cfg, role) != contract.AUTH_MODE_OAUTH:
        return "none (IAM/SigV4)"
    whose = "driver client" if role == contract.ROLE_ORCHESTRATOR else "orchestrator client"
    return f"customJWTAuthorizer ({whose})"


@dataclass(frozen=True)
class PlannedCall:
    api: str
    detail: str


def plan(cfg, names) -> list:
    """Every AgentCore call ``apply`` would make, in dependency order. Builds no client."""
    calls = [
        PlannedCall("CreateMemory",
                    f"{names.memory} (expiry {cfg.memory.short_term_expiry_days}d, "
                    f"strategies {names.memory_strategies['house_style']}, "
                    f"{names.memory_strategies['workups']}, "
                    + ("memoryExecutionRoleArn from the agent-roles stack"
                       if cfg.memory.execution_role
                       else "NO memoryExecutionRoleArn "
                            "([memory].execution_role = false)") + ")"),
        PlannedCall("CreateCodeInterpreter",
                    f"{names.code_interpreter} (networkMode "
                    f"{CODE_INTERPRETER_NETWORK_MODE}: the quant step needs no egress, "
                    "executionRoleArn from the agent-roles stack). Owned rather than "
                    "aws.codeinterpreter.v1 so a TRACES delivery source can name it"),
        PlannedCall("CreateBrowser",
                    f"{names.browser} (networkMode {BROWSER_NETWORK_MODE}: the "
                    "market_data step fetches a filing over the internet, "
                    "executionRoleArn from the agent-roles stack). Owned rather than "
                    "aws.browser.v1 for the same reason"),
        PlannedCall("CreateGateway",
                    f"{names.tool_gateway} (authorizerType {GATEWAY_AUTHORIZER_TYPE}, "
                    f"protocolType {GATEWAY_PROTOCOL_TYPE_MCP})"),
    ]
    if cfg.runtime.agent_gateway:
        calls.append(PlannedCall(
            "CreateGateway",
            f"{names.agent_gateway} (authorizerType {GATEWAY_AUTHORIZER_TYPE}, "
            "protocolType OMITTED - a runtime target cannot be added to an MCP gateway)"))
    for tool in config_module.TOOL_NAMES:
        calls.append(PlannedCall("CreateGatewayTarget",
                                 f"{names.tool_targets[tool]} -> lambda {names.lambdas[tool]}"))
    for role in contract.ROLES:
        protocol = "MCP" if role in contract.SPECIALIST_ROLES else "HTTP (omitted)"
        calls.append(PlannedCall(
            "CreateAgentRuntime",
            f"{names.runtimes[role]} (protocol {protocol}, inbound auth "
            f"{printable_inbound_auth(cfg, role)})"))
    for role in contract.ROLES:
        calls.append(PlannedCall("CreateAgentRuntimeEndpoint",
                                 f"{names.runtimes[role]} / {DEFAULT_ENDPOINT_NAME} "
                                 "(no version pinned)"))
    for role in contract.ROLES:
        calls.append(PlannedCall(
            "logs:PutRetentionPolicy",
            f"/aws/bedrock-agentcore/runtimes/{names.runtimes[role]}-<id>-DEFAULT = "
            f"{cfg.runtime.log_retention_days}d (the id is known only after create)"))
    if cfg.runtime.agent_gateway:
        for role in contract.SPECIALIST_ROLES:
            calls.append(PlannedCall(
                "CreateGatewayTarget",
                f"{names.agent_targets[role]} -> http.agentcoreRuntime "
                f"{names.runtimes[role]} (LAST: needs the runtime ARN)"))
        for role in contract.SPECIALIST_ROLES:
            calls.append(PlannedCall(
                CONFIRM_TARGET_API,
                f"confirm {names.agent_targets[role]} reaches {names.runtimes[role]}; a "
                "target reporting READY while reaching nothing is recreated once"))
    return calls


# --------------------------------------------------------------------------------------
# Find-then-create, so a second run is a no-op
# --------------------------------------------------------------------------------------


def pages(client, operation: str, result_key: str, **kwargs):
    """Yield every item of a paginated list operation, without needing a paginator model.

    The one pagination idiom in this codebase, public because ``deploy/preflight.py`` and
    ``deploy/evaluation.py`` need the same loop and a second hand-rolled ``nextToken``
    while is how a one-page read gets reintroduced. The rule it exists to enforce: a list
    whose result drives a GO/NO-GO or a blocking verdict is read to the last page, and a
    list that is purely informational may stay on one page only if what it prints says
    "at least N" rather than "N".
    """
    token = None
    while True:
        request = dict(kwargs)
        if token:
            request["nextToken"] = token
        response = getattr(client, operation)(**request)
        for item in response.get(result_key) or []:
            yield item
        token = response.get("nextToken")
        if not token:
            return


def find_by_name(client, operation: str, result_key: str, name_key: str, name: str,
                 **kwargs):
    """The first listed item whose ``name_key`` equals ``name``, or ``None``."""
    for item in pages(client, operation, result_key, **kwargs):
        if item.get(name_key) == name:
            return item
    return None


def find_memory(client, name: str):
    """The memory this deployment owns, matched on the id's name prefix.

    ``ListMemories`` returns no ``name`` member at all — only ``arn``, ``id``, ``status``
    and the two timestamps — and the id is the requested name plus a service-generated
    suffix (``finres_memory`` becomes ``finres_memory-e6zl3VFIY0``). Matching on equality
    with either key therefore never adopts a memory this deployment created, and the
    second ``apply`` fails with ``Memory with name finres_memory already exists`` while
    the resource sits there in the listing.

    The ``-`` is required in the prefix so a differently named memory that merely starts
    with these characters is not adopted.
    """
    prefix = f"{name}-"
    for item in pages(client, "list_memories", "memories"):
        identifier = str(item.get("id") or "")
        if identifier == name or identifier.startswith(prefix):
            return item
        if item.get("name") == name:          # a listing that does carry the name
            return item
    return None


@dataclass
class Outcome:
    """What one find-then-create did, and what it produced."""

    kind: str
    name: str
    # Per-call and print-only: it drives the [create]/[found ] verdict and never reaches
    # the manifest. Ownership is the manifest entry's presence, not a value on it.
    found_existing: bool
    detail: dict = field(default_factory=dict)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def _service_message(exc) -> str:
    """The service's own words, which is the actionable half of an AgentCore failure."""
    response = getattr(exc, "response", None) or {}
    error = response.get("Error") or {}
    code = error.get("Code") or type(exc).__name__
    message = error.get("Message") or str(exc)
    return f"{code}: {message}"


# --------------------------------------------------------------------------------------
# Endpoint readiness, which is what makes an environment-variable change honest
# --------------------------------------------------------------------------------------

ENDPOINT_READY_STATUSES = ("READY",)
ENDPOINT_FAILED_STATUSES = ("CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED")

GATEWAY_READY_STATUSES = ("READY", "AVAILABLE")
GATEWAY_FAILED_STATUSES = ("CREATE_FAILED", "UPDATE_FAILED", "FAILED")


def wait_for_gateway(control, gateway_id: str, *, timeout_seconds: int = 600,
                     interval_seconds: float = 5.0, sleep=time.sleep,
                     now=time.monotonic, printer=print) -> dict:
    """Poll ``GetGateway`` until the gateway leaves ``CREATING``.

    ``CreateGateway`` returns before the gateway is usable, and ``CreateGatewayTarget``
    then refuses outright: ``Cannot perform operation CreateGatewayTarget when gateway is
    in CREATING status``. Without this wait the deployer's own call order is a race it
    loses on a cold account, and the failure arrives four stacks and one image push into
    a provisioning run.

    A gateway that reports a failed status is raised rather than waited out, because the
    three tool targets about to be added to it would each fail with the same unhelpful
    message.
    """
    deadline = now() + timeout_seconds
    announced = False
    while True:
        gateway = control.get_gateway(gatewayIdentifier=gateway_id)
        status = str(gateway.get("status") or "")
        if status in GATEWAY_FAILED_STATUSES:
            raise AgentCoreError(
                f"gateway {gateway_id} is {status}: "
                f"{gateway.get('statusReasons') or 'no statusReasons reported'}"
            )
        if status not in ("CREATING", "UPDATING"):
            return gateway
        if not announced:
            printer(f"    gateway {gateway_id} is {status}; waiting before its targets "
                    f"(CreateGatewayTarget is refused until it is not)")
            announced = True
        if now() >= deadline:
            raise AgentCoreError(
                f"gateway {gateway_id} was still {status} after {timeout_seconds}s. Its "
                "targets cannot be created until it leaves that status."
            )
        sleep(interval_seconds)


def wait_for_endpoint(control, runtime_id: str, expected_version: str = "",
                      *, timeout_seconds: int = 300, interval_seconds: float = 5.0,
                      sleep=time.sleep, now=time.monotonic, printer=print) -> dict:
    """Poll ``GetAgentRuntimeEndpoint`` until it is ready and serving the right version.

    Without this wait, a case would drive traffic at a runtime still serving the previous
    configuration and the resulting failure would look like a product defect. If
    ``liveVersion`` stays behind the version the update produced — i.e. the endpoint does
    pin — the endpoint is retargeted and the deployer says that it did, so a pinning service
    cannot silently serve stale environment variables.
    """
    deadline = now() + timeout_seconds
    retargeted = False
    while True:
        endpoint = control.get_agent_runtime_endpoint(
            agentRuntimeId=runtime_id, endpointName=DEFAULT_ENDPOINT_NAME
        )
        status = endpoint.get("status")
        live = str(endpoint.get("liveVersion") or "")
        if status in ENDPOINT_FAILED_STATUSES:
            raise AgentCoreError(
                f"{DEFAULT_ENDPOINT_NAME} endpoint of runtime {runtime_id} is {status}: "
                f"{endpoint.get('failureReason') or 'no failureReason reported'}"
            )
        if status in ENDPOINT_READY_STATUSES:
            if not expected_version or live == str(expected_version):
                return endpoint
            if not retargeted:
                printer(
                    f"    endpoint {DEFAULT_ENDPOINT_NAME} is live on version {live} but "
                    f"the update produced {expected_version}; it pins, so retargeting it."
                )
                control.update_agent_runtime_endpoint(
                    agentRuntimeId=runtime_id,
                    endpointName=DEFAULT_ENDPOINT_NAME,
                    agentRuntimeVersion=str(expected_version),
                )
                retargeted = True
        if now() >= deadline:
            raise AgentCoreError(
                f"{DEFAULT_ENDPOINT_NAME} endpoint of runtime {runtime_id} did not reach "
                f"version {expected_version or '(any)'} within {timeout_seconds}s; last "
                f"status {status}, liveVersion {live or '(none)'}. Driving traffic now "
                "would assert against the previous configuration."
            )
        sleep(interval_seconds)


# --------------------------------------------------------------------------------------
# Log retention, which the deployer owns because the group name is generated
# --------------------------------------------------------------------------------------


def runtime_log_group(runtime_arn_or_id: str) -> str:
    """``/aws/bedrock-agentcore/runtimes/<runtime-id>-DEFAULT`` from an ARN or an id.

    The id carries the service's generated ten-character suffix, so this name cannot be
    written into a CloudFormation template — which is why retention is applied here.
    """
    identifier = runtime_arn_or_id.rsplit("/", 1)[-1]
    return f"/aws/bedrock-agentcore/runtimes/{identifier}-{DEFAULT_ENDPOINT_NAME}"


def apply_log_retention(logs_client, runtime_arn_or_id: str, days: int) -> dict:
    """Make sure one runtime's log group exists, set its retention, and report both.
    AgentCore Runtime creates this group when the microVM first writes, so on a freshly
    created runtime it does not exist yet. Waiting for it is not an option: the online
    evaluation configs created later in the same ``apply`` name every runtime's group, and
    ``CreateOnlineEvaluationConfig`` refuses a group that does not exist ("One or more
    specified log groups do not exist"). So an absent group is created here, under the exact
    name the service would use; the service then writes into it rather than creating its
    own, and retention is in force from the first event.
    ``ResourceAlreadyExistsException`` on the create is the service winning the race and is
    not an error. Any other failure propagates — a denial on ``CreateLogGroup`` or
    ``PutRetentionPolicy`` is a real permissions problem.
    """
    from botocore.exceptions import ClientError
    def error_code(exc):
        return ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code")
    log_group = runtime_log_group(runtime_arn_or_id)
    created = False
    try:
        logs_client.put_retention_policy(logGroupName=log_group, retentionInDays=days)
    except ClientError as exc:
        if error_code(exc) != "ResourceNotFoundException":
            raise
        try:
            logs_client.create_log_group(logGroupName=log_group)
            created = True
        except ClientError as create_exc:
            if error_code(create_exc) != "ResourceAlreadyExistsException":
                raise
        logs_client.put_retention_policy(logGroupName=log_group, retentionInDays=days)
    return {"log_group": log_group, "retention": days, "created": created}
# --------------------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------------------


class Provisioner:
    """Sequences the control-plane calls and records every result in the manifest.

    The clients are passed in rather than built here: ``deploy/aws.py`` is the only factory,
    and a provisioner that cannot build a client is a provisioner a test can drive with a
    recording stub.
    """

    def __init__(self, cfg, names, manifest: dict, control, logs=None, printer=print):
        self.cfg = cfg
        self.names = names
        self.manifest = manifest
        self.control = control
        self.logs = logs
        self.printer = printer
        self.outcomes = []

    # -- helpers ----------------------------------------------------------------------

    def _record(self, outcome: Outcome) -> Outcome:
        self.outcomes.append(outcome)
        verdict = "ERROR " if outcome.error else ("found " if outcome.found_existing
                                                  else "create")
        suffix = f"  {outcome.error}" if outcome.error else ""
        self.printer(f"  [{verdict}] {outcome.kind:<22} {outcome.name}{suffix}")
        return outcome

    # -- Memory -----------------------------------------------------------------------

    def ensure_memory(self, memory_role_arn: str) -> Outcome:
        existing = find_memory(self.control, self.names.memory)
        if existing:
            entry = {"id": existing.get("id"), "arn": existing.get("arn")}
            outcome = Outcome("Memory", self.names.memory, True, entry)
        else:
            body = memory_body(self.cfg, self.names, memory_role_arn)
            created = (self.control.create_memory(**body).get("memory") or {})
            outcome = Outcome("Memory", self.names.memory, False,
                              {"id": created.get("id"), "arn": created.get("arn")})
        manifest_module.put_resource(
            self.manifest, manifest_module.SLOT_MEMORY,
            name=self.names.memory, namespaces=memory_namespaces(self.cfg),
            **outcome.detail,
        )
        return self._record(outcome)

    # -- the two owned tool resources -------------------------------------------------

    def ensure_code_interpreter(self, execution_role_arn: str = "") -> Outcome:
        """The owned Code Interpreter ``quant`` starts its sessions on.

        Find-then-create over ``ListCodeInterpreters`` with ``type="CUSTOM"``: the SYSTEM
        list holds the AWS-managed built-ins, which this deployer neither creates nor owns,
        and reading them here would let the find path adopt one and then record an entry
        claiming ownership of a resource in an account whose id is the string ``aws``.
        """
        return self._ensure_tool_resource(
            kind="CodeInterpreter", slot=manifest_module.SLOT_CODE_INTERPRETER,
            name=self.names.code_interpreter,
            list_operation="list_code_interpreters",
            result_key="codeInterpreterSummaries",
            id_key="codeInterpreterId", arn_key="codeInterpreterArn",
            create_operation="create_code_interpreter",
            body=code_interpreter_body(self.names, execution_role_arn),
            network_mode=CODE_INTERPRETER_NETWORK_MODE,
        )

    def ensure_browser(self, execution_role_arn: str = "") -> Outcome:
        """The owned Browser ``market_data`` reads the filing in. ``CUSTOM`` only, as above."""
        return self._ensure_tool_resource(
            kind="Browser", slot=manifest_module.SLOT_BROWSER, name=self.names.browser,
            list_operation="list_browsers", result_key="browserSummaries",
            id_key="browserId", arn_key="browserArn",
            create_operation="create_browser",
            body=browser_body(self.names, execution_role_arn),
            network_mode=BROWSER_NETWORK_MODE,
        )

    def _ensure_tool_resource(self, *, kind: str, slot: str, name: str,
                              list_operation: str, result_key: str, id_key: str,
                              arn_key: str, create_operation: str, body: dict,
                              network_mode: str) -> Outcome:
        """One find-then-create for a Code Interpreter or a Browser. One shape, twice.

        The ARN comes off the response and is never assembled: ``deploy/tracing.py`` names
        it as a delivery source's ``resourceArn``, and an ARN this module guessed would
        produce a source over a resource that does not exist.
        """
        existing = find_by_name(self.control, list_operation, result_key, "name", name,
                                type=TOOL_RESOURCE_TYPE_CUSTOM)
        if existing:
            detail = {"id": existing.get(id_key), "arn": existing.get(arn_key),
                      "status": existing.get("status")}
            outcome = Outcome(kind, name, True, detail)
        else:
            created = getattr(self.control, create_operation)(**body)
            outcome = Outcome(kind, name, False,
                              {"id": created.get(id_key), "arn": created.get(arn_key),
                               "status": created.get("status")})
        manifest_module.put_resource(self.manifest, slot, name=name,
                                     network_mode=network_mode,
                                     execution_role_arn=body.get("executionRoleArn", ""),
                                     **outcome.detail)
        return self._record(outcome)

    # -- gateways ---------------------------------------------------------------------

    def ensure_gateway(self, slot: str, body: dict) -> Outcome:
        name = body["name"]
        existing = find_by_name(self.control, "list_gateways", "items", "name", name)
        if existing:
            detail = {"id": existing.get("gatewayId"), "arn": existing.get("gatewayArn"),
                      "url": existing.get("gatewayUrl"),
                      "status": existing.get("status")}
            # An adopted gateway can be mid-create too — a previous run that failed after
            # CreateGateway leaves exactly that. The targets refuse it just the same.
            #
            # The read also completes the record. `ListGateways` returns neither
            # `gatewayArn` nor `gatewayUrl` — its items are
            # {authorizerType, createdAt, description, gatewayId, name, protocolType,
            # status, updatedAt} — so a gateway reached by the find path was recorded with
            # no ARN at all. Nothing in `apply` needs the ARN, which is why it went
            # unnoticed; the span-delivery step does, and an absent ARN there is skipped
            # silently, so the gateway's spans are never delivered and the assertion layer
            # reports no gateway spans for a gateway that is working.
            ready = wait_for_gateway(self.control, detail["id"])
            detail["status"] = ready.get("status") or detail["status"]
            detail["url"] = detail["url"] or ready.get("gatewayUrl")
            detail["arn"] = detail["arn"] or ready.get("gatewayArn")
            outcome = Outcome("Gateway", name, True, detail)
        else:
            created = self.control.create_gateway(**body)
            detail = {
                "id": created.get("gatewayId"), "arn": created.get("gatewayArn"),
                "url": created.get("gatewayUrl"), "status": created.get("status"),
            }
            # Before any target is added to it, and before the manifest records a status
            # that is already stale. CreateGatewayTarget refuses a CREATING gateway.
            ready = wait_for_gateway(self.control, detail["id"])
            detail["status"] = ready.get("status") or detail["status"]
            outcome = Outcome("Gateway", name, False, detail)
        manifest_module.put_resource(
            self.manifest, slot, name=name,
            protocol_type=body.get("protocolType", ""), **outcome.detail,
        )
        return self._record(outcome)

    # -- tool targets -----------------------------------------------------------------

    def ensure_tool_target(self, gateway_id: str, tool: str, lambda_arn: str) -> Outcome:
        name = self.names.tool_targets[tool]
        existing = find_by_name(self.control, "list_gateway_targets", "items", "name",
                                name, gatewayIdentifier=gateway_id)
        if existing:
            outcome = Outcome("GatewayTarget", name, True,
                              {"id": existing.get("targetId"),
                               "status": existing.get("status")})
        else:
            body = tool_target_body(gateway_id, self.names, tool, lambda_arn,
                                    load_tool_schema(tool))
            created = self.control.create_gateway_target(**body)
            outcome = Outcome("GatewayTarget", name, False,
                              {"id": created.get("targetId"),
                               "status": created.get("status")})
        manifest_module.put_member(
            self.manifest, manifest_module.SLOT_TOOL_TARGETS, tool,
            name=name, lambda_arn=lambda_arn, **outcome.detail,
        )
        return self._record(outcome)

    # -- runtimes ---------------------------------------------------------------------

    def ensure_runtime(self, role: str, *, image_uri: str, role_arn: str,
                       environment: dict, authorizer: dict = None) -> Outcome:
        name = self.names.runtimes[role]
        self.printer("    env " + printable_environment(role, environment))
        existing = find_by_name(self.control, "list_agent_runtimes", "agentRuntimes",
                                "agentRuntimeName", name)
        body = runtime_body(self.cfg, self.names, role, image_uri=image_uri,
                            role_arn=role_arn, environment=environment,
                            authorizer=authorizer)
        if existing:
            runtime_id = existing.get("agentRuntimeId")
            arn = existing.get("agentRuntimeArn")
            self._repair_existing_runtime(role, existing)
            detail = self._update_existing_runtime(role, runtime_id, arn, body)
            outcome = Outcome("AgentRuntime", name, True, detail)
        else:
            created = self.control.create_agent_runtime(**body)
            outcome = Outcome("AgentRuntime", name, False, {
                "id": created.get("agentRuntimeId"),
                "arn": created.get("agentRuntimeArn"),
                "version": created.get("agentRuntimeVersion"),
                "status": created.get("status"),
            })
        manifest_module.put_resource(
            self.manifest, manifest_module.runtime_slot(role),
            name=name, role=role,
            image_uri=image_uri, environment_keys=sorted(environment),
            **outcome.detail,
        )
        return self._record(outcome)

    def _update_existing_runtime(self, role: str, runtime_id: str, arn: str,
                                 body: dict) -> dict:
        """``UpdateAgentRuntime`` when the live image or environment differs; else nothing.

        Without this the find path recorded the image URI and the environment keys it
        *wanted* into the manifest while leaving the runtime on whatever it was created
        with, so a redeploy that changed agent code or a resource id produced a manifest
        that disagreed with the fleet and traffic that ran the previous image.

        The comparison reads ``GetAgentRuntime`` rather than the ``ListAgentRuntimes``
        summary the find path matched on, because that summary carries neither
        ``agentRuntimeArtifact`` nor ``environmentVariables`` — the two members that decide
        whether anything moved. Updating unconditionally would mint a runtime version on
        every apply, which is the thing the content-addressed image tag exists to prevent:
        a fleet whose version numbers no longer tell you whether the code changed.

        Only key NAMES are printed for the environment, never values, for the same reason
        ``printable_environment`` exists.
        """
        live = self.control.get_agent_runtime(agentRuntimeId=runtime_id)
        wanted_image = (body["agentRuntimeArtifact"]["containerConfiguration"]
                        ["containerUri"])
        live_image = ((live.get("agentRuntimeArtifact") or {})
                      .get("containerConfiguration") or {}).get("containerUri", "")
        wanted_environment = body["environmentVariables"]
        live_environment = live.get("environmentVariables") or {}
        changed = sorted(key for key in set(wanted_environment) | set(live_environment)
                         if live_environment.get(key) != wanted_environment.get(key))
        if live_image == wanted_image and not changed:
            return {"id": runtime_id, "arn": arn,
                    "version": live.get("agentRuntimeVersion"),
                    "status": live.get("status")}
        if live_image != wanted_image:
            self.printer(f"    image moved to {wanted_image}; updating the runtime")
        if changed:
            self.printer(f"    environment changed: {', '.join(changed)}")
        updated = self.control.update_agent_runtime(
            **update_runtime_body(body, runtime_id))
        return {"id": runtime_id, "arn": updated.get("agentRuntimeArn") or arn,
                "version": updated.get("agentRuntimeVersion"),
                "status": updated.get("status")}

    def _repair_existing_runtime(self, role: str, existing: dict) -> None:
        """Tag and description repair, on the find path only.

        A failure here is fatal: an untagged runtime is invisible to discovery, so a
        "successful" deploy would produce an orchestrator that cannot find its specialists.
        """
        arn = existing.get("agentRuntimeArn")
        tags = (self.control.list_tags_for_resource(resourceArn=arn).get("tags") or {})
        wanted = {config_module.FLEET_TAG_KEY: self.names.prefix,
                  config_module.ROLE_TAG_KEY: role}
        missing = {key: value for key, value in wanted.items() if tags.get(key) != value}
        if missing:
            self.printer(f"    repairing tags on the existing runtime: {sorted(missing)}")
            self.control.tag_resource(resourceArn=arn, tags=missing)
        if not (existing.get("description") or "").strip():
            self.printer("    the existing runtime has no capability line; writing it")
            self.control.update_agent_runtime(
                agentRuntimeId=existing.get("agentRuntimeId"),
                description=ROLE_DESCRIPTIONS[role],
            )

    def ensure_endpoint(self, role: str, runtime_id: str, version: str = "") -> Outcome:
        existing = find_by_name(self.control, "list_agent_runtime_endpoints",
                                "runtimeEndpoints", "name", DEFAULT_ENDPOINT_NAME,
                                agentRuntimeId=runtime_id)
        if existing is None:
            self.control.create_agent_runtime_endpoint(**endpoint_body(runtime_id))
        endpoint = wait_for_endpoint(self.control, runtime_id, version,
                                    printer=self.printer)
        outcome = Outcome("RuntimeEndpoint", f"{self.names.runtimes[role]}/{DEFAULT_ENDPOINT_NAME}",
                          existing is not None,
                          {"status": endpoint.get("status"),
                           "live_version": endpoint.get("liveVersion")})
        manifest_module.put_member(
            self.manifest, manifest_module.SLOT_RUNTIME_ENDPOINTS, role,
            name=DEFAULT_ENDPOINT_NAME, runtime_id=runtime_id,
            **outcome.detail,
        )
        return self._record(outcome)

    def set_log_retention(self, role: str, runtime_arn: str) -> Outcome:
        record = apply_log_retention(self.logs, runtime_arn,
                                     self.cfg.runtime.log_retention_days)
        manifest_module.put_member(
            self.manifest, manifest_module.SLOT_LOG_RETENTION, role,
            runtime=self.names.runtimes[role], **record,
        )
        if record.get("created"):
            print(f"    {record['log_group']} did not exist yet, so it was created ahead of "
                  "the runtime's first write: the online evaluation configs name it.")
        return self._record(Outcome("LogRetention", record["log_group"], False, record))

    # -- the opt-in stricter posture --------------------------------------------------

    def ensure_gateway_only_specialists(self, agent_gateway_role_arn: str) -> list:
        """Attach the documented gateway-only policy to each specialist. Off by default.

        AWS recommends fronting a runtime with a gateway and making the gateway the only
        entry point. This repository's default transport is the direct Runtime data plane,
        because the Gateway hop inserts a priced primitive between the two agents whose
        cost separation is the thing under measurement — so enforcing gateway-only access
        by default would make every default-path dispatch fail. The switch is
        ``[runtime].gateway_only_specialists``.
        """
        outcomes = []
        for role in contract.SPECIALIST_ROLES:
            arn = manifest_module.runtime_arn(self.manifest, role)
            if not arn:
                outcomes.append(self._record(Outcome(
                    "GatewayOnlyPolicy", self.names.runtimes[role], False, {},
                    error="no runtime ARN recorded, so there is nothing to restrict")))
                continue
            policy = gateway_only_resource_policy(arn, agent_gateway_role_arn)
            self.control.put_resource_policy(resourceArn=arn,
                                             policy=json.dumps(policy))
            outcomes.append(self._record(Outcome(
                "GatewayOnlyPolicy", self.names.runtimes[role], False,
                {"principal": agent_gateway_role_arn})))
            manifest_module.put_member(
                self.manifest, manifest_module.SLOT_AGENT_TARGETS, role,
                gateway_only=True,
            )
        return outcomes

    # -- agent targets, last and non-fatal -------------------------------------------

    def ensure_agent_target(self, gateway_id: str, gateway_url: str, role: str,
                            runtime_arn: str, *, confirm=None) -> Outcome:
        """One specialist's target. Fatal for the target, NON-fatal for ``apply``.

        An unreachable optional transport must not strand a provisioned fleet, so a failure
        here is recorded against the target and the deploy continues.
        """
        name = self.names.agent_targets[role]
        try:
            existing = find_by_name(self.control, "list_gateway_targets", "items", "name",
                                    name, gatewayIdentifier=gateway_id)
            if existing is None:
                body = agent_target_body(gateway_id, self.names, role, runtime_arn)
                created = self.control.create_gateway_target(**body)
                target_id = created.get("targetId")
                status = created.get("status")
                found_existing = False
            else:
                target_id = existing.get("targetId")
                status = existing.get("status")
                found_existing = True
            path = agent_target_path(gateway_url, name)
            reachable = None
            if confirm is not None:
                reachable = bool(confirm(path))
                if not reachable:
                    # The named trap: READY while reaching nothing. Recreate ONCE and
                    # re-check; do not go debugging IAM, because the credentials are not
                    # what is wrong.
                    #
                    # The repair fires on the find path too, and deliberately: a target
                    # that was already there is where the trap lives, because a target
                    # this deployer just created and a target it found both report READY
                    # and only the found one has had time to go stale. Confirming on both
                    # paths and repairing on only one would pay the cost where the
                    # benefit was withheld.
                    self.printer(
                        f"    {name} reports {status} but {path} reached nothing; "
                        "deleting and recreating it once"
                    )
                    self.control.delete_gateway_target(gatewayIdentifier=gateway_id,
                                                       targetId=target_id)
                    body = agent_target_body(gateway_id, self.names, role, runtime_arn)
                    created = self.control.create_gateway_target(**body)
                    target_id = created.get("targetId")
                    status = created.get("status")
                    reachable = bool(confirm(path))
            outcome = Outcome("AgentTarget", name, found_existing, {
                "id": target_id, "status": status, "path": path,
                "reachable": reachable,
                # Runtime targets do not aggregate, so there is no published tool list to
                # record. The shape is recorded instead, which is what a reader needs.
                "tools": [], "shape": "http.agentcoreRuntime",
            })
        except Exception as exc:  # noqa: BLE001 - every failure is reported, never raised
            # ``found_existing`` is False here only because the error arm prints ERROR
            # rather than a create/found verdict. It reaches no manifest field, so an
            # error on a target an earlier run recorded can no longer rewrite an
            # ownership value — which is how a failed probe once made a found target
            # read as created.
            outcome = Outcome("AgentTarget", name, False,
                              {"shape": "http.agentcoreRuntime", "tools": []},
                              error=_service_message(exc))
        manifest_module.put_member(
            self.manifest, manifest_module.SLOT_AGENT_TARGETS, role,
            name=name, runtime_arn=runtime_arn,
            # The empty string, not None: put_member skips None values on merge, so an
            # error recorded by a failed run would survive a later run that succeeded and
            # the manifest would keep reporting a failure that has been fixed. "" is
            # written, so a success clears it.
            error=outcome.error or "", **outcome.detail,
        )
        return self._record(outcome)
