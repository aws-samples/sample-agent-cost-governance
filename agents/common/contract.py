"""The shared vocabulary: one definition of every name the layers must agree on.

Span attribute keys, session-id bounds, step names, primitive keys and the
toggle -> step -> primitive -> environment-variable table all live here, and every other
layer reads them from here rather than spelling them again. A primitive whose toggle,
step name, span classification and runtime environment variable are spelled in four
places is a primitive whose "honoured end to end" claim is untestable.

**The dependency direction is one-way.**
``e2e/`` imports ``agents.common.contract``; this module imports nothing from it,
and nothing under ``agents/`` imports ``e2e``. That is what lets the
container image build from ``agents/`` alone: the image carries no test harness, so a
contract that imported one could not be deployed.

Two rows of the table are documented exceptions rather than oversights, because both are
real asymmetries in the system:

* ``evaluation`` has a toggle and a primitive key but **no step name and no environment
  variable**. Online evaluation is provisioned once by the deployer and emitted by the
  service; no agent calls an evaluation API, so there is no step to switch on inside a
  container.
* ``dispatch_gateway`` has a step name and a primitive key but **no ``[primitives]``
  toggle**. It is the orchestrator's hop to a specialist through the agent gateway, and it
  is toggled by ``[runtime].agent_gateway`` instead, because that key is what decides
  whether the agent gateway and its targets exist at all. It is in the table so the cost
  accounting can see a priced ``gateway`` span whose owner is the orchestrator rather
  than ``market_data``.
"""

from __future__ import annotations

from dataclasses import dataclass

# --------------------------------------------------------------------------------------
# Session id
# --------------------------------------------------------------------------------------
#
# InvokeAgentRuntimeRequest.runtimeSessionId is shape SessionType = {"type": "string",
# "min": 33, "max": 256} and travels in the header
# X-Amzn-Bedrock-AgentCore-Runtime-Session-Id. An id outside the range is a 400 before the
# agent is reached, so both sides validate: the driver generates within the bounds and the
# agent refuses an id outside them.
SESSION_ID_MIN_LENGTH = 33
SESSION_ID_MAX_LENGTH = 256

# --------------------------------------------------------------------------------------
# Span attribute keys
# --------------------------------------------------------------------------------------
#
# Cost is never computed here. Every figure comes from aws.cost.total on a span, enriched
# service-side, which is why the key is a constant and not a formula.
COST_TOTAL_KEY = "aws.cost.total"
COST_CURRENCY_KEY = "aws.cost.currency"

SESSION_ID_KEY = "session.id"
TENANT_ID_KEY = "aws.tenant.id"
USER_ID_KEY = "user.id"

# Resource-level attributes the attribution chain reads.
CLOUD_RESOURCE_ID_KEY = "cloud.resource_id"
SERVICE_NAME_KEY = "service.name"

# Per-primitive usage attributes share this prefix, which is how a span's primitive is
# classified when `aws.resource.type` is absent.
USAGE_ATTR_PREFIX = "aws.agentcore."

# --------------------------------------------------------------------------------------
# Step names
# --------------------------------------------------------------------------------------
#
# A step is something an agent does inside one turn. There is deliberately no `eval` step:
# evaluation is provisioned, not called.
STEP_MODEL = "model"
STEP_GATEWAY = "gateway"
STEP_MEMORY = "memory"
STEP_CODE_INTERPRETER = "code_interpreter"
STEP_BROWSER = "browser"

# Internal steps. `route` is the orchestrator's own routing decision and has no primitive
# of its own; `dispatch_gateway` is the hop to a specialist through the agent gateway.
STEP_ROUTE = "route"
STEP_DISPATCH_GATEWAY = "dispatch_gateway"

UNTOGGLEABLE_STEPS = (STEP_ROUTE,)

# --------------------------------------------------------------------------------------
# Primitive keys
# --------------------------------------------------------------------------------------
PRIMITIVE_MODEL = "model"
PRIMITIVE_GATEWAY = "gateway"
PRIMITIVE_MEMORY = "memory"
PRIMITIVE_CODE_INTERPRETER = "code_interpreter"
PRIMITIVE_BROWSER = "browser"
PRIMITIVE_EVAL = "evaluation"

# Service-emitted and untoggleable: nothing asks for these, the service bills them.
PRIMITIVE_RUNTIME = "runtime"
PRIMITIVE_RUNTIME_COMPUTE = "runtime_compute"

# The classifier's catch-all. A span that lands here is reported, never dropped.
PRIMITIVE_UNKNOWN = "unknown"

# Primitives whose spans are not expected to carry aws.cost.* at all, so they are excluded
# from the "missing priced span" verdict rather than failing it. Keyed by primitive and not
# by step, because `evaluation` has no step.
UNPRICED_PRIMITIVES = frozenset({PRIMITIVE_EVAL})

# --------------------------------------------------------------------------------------
# The toggle -> step -> primitive -> environment-variable table
# --------------------------------------------------------------------------------------

TOGGLE_SOURCE_PRIMITIVES = "[primitives]"
TOGGLE_SOURCE_AGENT_GATEWAY = "[runtime].agent_gateway"


@dataclass(frozen=True)
class VocabularyEntry:
    """One primitive, named once across every layer that has to agree about it.

    ``toggle`` is the ``[primitives]`` key that switches it on, ``step`` the name an agent
    reports per turn, ``primitive`` the key the span classifier assigns, and ``env_var``
    the variable the deployer sets on the runtime. ``None`` means "this axis does not
    exist for this row", which is only true for the two documented exceptions.
    """

    toggle: str | None
    step: str | None
    primitive: str
    env_var: str | None
    priced: bool
    toggle_source: str


VOCABULARY = (
    VocabularyEntry("model", STEP_MODEL, PRIMITIVE_MODEL,
                    "FINRES_STEP_MODEL", True, TOGGLE_SOURCE_PRIMITIVES),
    VocabularyEntry("gateway", STEP_GATEWAY, PRIMITIVE_GATEWAY,
                    "FINRES_STEP_GATEWAY", True, TOGGLE_SOURCE_PRIMITIVES),
    VocabularyEntry("memory", STEP_MEMORY, PRIMITIVE_MEMORY,
                    "FINRES_STEP_MEMORY", True, TOGGLE_SOURCE_PRIMITIVES),
    VocabularyEntry("code_interpreter", STEP_CODE_INTERPRETER, PRIMITIVE_CODE_INTERPRETER,
                    "FINRES_STEP_CODE_INTERPRETER", True, TOGGLE_SOURCE_PRIMITIVES),
    VocabularyEntry("browser", STEP_BROWSER, PRIMITIVE_BROWSER,
                    "FINRES_STEP_BROWSER", True, TOGGLE_SOURCE_PRIMITIVES),
    # Exception 1: provisioned, not called. No step, no environment variable.
    VocabularyEntry("evaluation", None, PRIMITIVE_EVAL,
                    None, False, TOGGLE_SOURCE_PRIMITIVES),
    # Exception 2: the orchestrator's hop through the agent gateway. No [primitives]
    # toggle; [runtime].agent_gateway decides whether the gateway exists at all.
    VocabularyEntry(None, STEP_DISPATCH_GATEWAY, PRIMITIVE_GATEWAY,
                    None, True, TOGGLE_SOURCE_AGENT_GATEWAY),
)

# Convenience views. Each is derived from VOCABULARY so none of them can drift from it.
TOGGLE_KEYS = tuple(entry.toggle for entry in VOCABULARY if entry.toggle)
STEP_NAMES = tuple(entry.step for entry in VOCABULARY if entry.step)
PRIMITIVE_KEYS = tuple(dict.fromkeys(entry.primitive for entry in VOCABULARY))
STEP_ENV_VARS = {entry.step: entry.env_var for entry in VOCABULARY
                 if entry.step and entry.env_var}

ALL_PRIMITIVE_KEYS = PRIMITIVE_KEYS + (
    PRIMITIVE_RUNTIME, PRIMITIVE_RUNTIME_COMPUTE, PRIMITIVE_UNKNOWN,
)


def entry_for_toggle(toggle: str) -> VocabularyEntry:
    """The vocabulary row a ``[primitives]`` key names, or a KeyError naming the table."""
    for entry in VOCABULARY:
        if entry.toggle == toggle:
            return entry
    raise KeyError(
        f"{toggle!r} is not a primitive toggle. Known toggles: {', '.join(TOGGLE_KEYS)}."
    )


# --------------------------------------------------------------------------------------
# Agent identity
# --------------------------------------------------------------------------------------

ROLE_ORCHESTRATOR = "orchestrator"
ROLE_MARKET_DATA = "market_data"
ROLE_QUANT = "quant"
ROLE_MEMO_WRITER = "memo_writer"

ROLES = (ROLE_ORCHESTRATOR, ROLE_MARKET_DATA, ROLE_QUANT, ROLE_MEMO_WRITER)

SPECIALIST_ROLES = (ROLE_MARKET_DATA, ROLE_QUANT, ROLE_MEMO_WRITER)

# The two tags that make a runtime discoverable, and the one thing the deployer and the
# orchestrator must agree on character for character. The deployer puts these tags on every
# runtime it creates; the orchestrator keeps a listed runtime only when both are present and
# match. A disagreement is invisible: ListAgentRuntimes still succeeds, every runtime is
# filtered out, and every turn reports "no specialist for role X" as though nothing were
# deployed. There is no API that would catch it, so there is one definition.
FLEET_TAG_KEY = "finres:fleet"
ROLE_TAG_KEY = "finres:role"

# --------------------------------------------------------------------------------------
# Step results
# --------------------------------------------------------------------------------------

# A step result is always one of these three and is never omitted, which is what lets an
# assertion tell "the operator switched this primitive off" from "the span went missing".
# The agent writes them and the run manifest and the span checks read them, so they are
# owned here rather than restated on each side of that exchange.
STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"
STATUSES = (STATUS_OK, STATUS_SKIPPED, STATUS_ERROR)

# How the orchestrator reached a specialist on a given turn. `runtime` is a direct
# InvokeAgentRuntime; `gateway` is the signed POST through the agent gateway's path-based
# target. The orchestrator reports the value and the gateway-attribution check reads it, so
# the two cannot be allowed to spell it differently.
TRANSPORT_RUNTIME = "runtime"
TRANSPORT_GATEWAY = "gateway"
TRANSPORTS = (TRANSPORT_RUNTIME, TRANSPORT_GATEWAY)

# --------------------------------------------------------------------------------------
# Inbound auth on the specialists' edge
# --------------------------------------------------------------------------------------
#
# **Credential is not transport.** `TRANSPORTS` above is topology — which hop the bytes
# took — and the manifest and the gateway-attribution check read it back. The auth mode is
# *which credential the direct hop carries*, and it is deliberately a separate axis: adding
# a third transport value would make every manifest fixture and every gateway-attribution
# assertion wrong without describing a different topology at all.
#
# Two modes, and the choice is one config key (`[runtime].specialist_inbound_auth`) read by
# both the create call and the runtime's environment, so provision time and run time cannot
# disagree. They have to agree: a SigV4 orchestrator against JWT-authorized specialists is
# a 403 raised at the platform's verifier, before any code in this repository runs.
#
# * `sigv4` — no `authorizerConfiguration`, so the specialists are authorized by the
#   caller's IAM alone and the orchestrator invokes them through the SDK with its own
#   execution-role credentials.
# * `oauth` — each specialist runtime carries `authorizerConfiguration.customJWTAuthorizer`
#   and the orchestrator reaches it as plain HTTPS with a `client_credentials` bearer token.
#   This is documented public AgentCore functionality:
#   <https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-oauth.html>
AUTH_MODE_OAUTH = "oauth"
AUTH_MODE_SIGV4 = "sigv4"
SPECIALIST_AUTH_MODES = (AUTH_MODE_OAUTH, AUTH_MODE_SIGV4)

# The published default on both inbound edges: the specialists' and the orchestrator's own.
# SigV4 is primary because it is the posture the platform authorizes with the caller's IAM
# alone, so the default path needs no identity provider, no app client and no secret —
# `apply` does not create a user pool at all unless an edge asks for one. `oauth` stays
# fully expressible on either edge, is documented in `config/example.toml` and keeps its own
# tests; it is a selection rather than the path a reader lands on.
DEFAULT_SPECIALIST_AUTH_MODE = AUTH_MODE_SIGV4

# The orchestrator's own inbound edge, which `[runtime].orchestrator_inbound_auth` moves.
# Separate from the specialists' because the callers are different: a specialist's caller is
# the orchestrator, and the orchestrator's caller is the external driver
# (`e2e/drive/activity.py`), which signs with SigV4 by default and mints a bearer token only
# when asked to.
DEFAULT_ORCHESTRATOR_AUTH_MODE = AUTH_MODE_SIGV4

# What an **already running** container assumes when the variable is absent: a runtime
# created before this key existed has no authorizer on its specialists, so `oauth` there
# would be a bearer token sent at an edge that validates none. Absent therefore means "the
# posture that predates the key", and an unknown value is a start-up failure rather than
# either default. It now coincides with `DEFAULT_SPECIALIST_AUTH_MODE`, which is correct and
# not a reason to merge them: they answer different questions, and the published default may
# move again without the legacy reading being free to follow it.
LEGACY_SPECIALIST_AUTH_MODE = AUTH_MODE_SIGV4

# --------------------------------------------------------------------------------------
# The MCP wire revision
# --------------------------------------------------------------------------------------
#
# One value reaches the wire in three positions — the `MCP-Protocol-Version` header on a
# gateway call, `mcpProtocolVersion` on InvokeAgentRuntime, and `protocolVersion` in the MCP
# `initialize` body — and `agents/common/mcp_protocol.py` resolves it. The *policy* (which
# revision is preferred, which ones this client can speak, how a refusal is negotiated)
# lives there; only the two names below are here, because they are names two layers have to
# agree on: an agent stamps them into its gateway step result and the run manifest reads
# them back out, so a run record can say which protocol actually carried the traffic.
MCP_PROTOCOL_VERSION_FIELD = "mcp_protocol_version"
MCP_PROTOCOL_SOURCE_FIELD = "mcp_protocol_source"

# --------------------------------------------------------------------------------------
# The provisioning reachability probe
# --------------------------------------------------------------------------------------
#
# `deploy apply` confirms that each agent-gateway target actually reaches its specialist,
# because a runtime target can report READY while reaching nothing and no status says so.
# The only thing that can confirm it is a POST at the target's own path, so the probe
# arrives at a specialist as an ordinary turn.
#
# A specialist's pipeline is deterministic rather than model-gated: asking it politely to
# do nothing would still run every priced step and, for memo_writer, write a create_event
# into the same Memory namespace `deploy seed` populates. So the probe carries this exact
# task and the three specialists answer it without running a step. What the probe proves is
# that the path reaches the container, which is the only question provisioning is asking.
#
# The sentinel lives here because the deployer sends it and the specialists recognise it: a
# value spelled on both sides of an exchange is a value that drifts.
REACHABILITY_PROBE_TASK = (
    "finres:reachability-probe. Provisioning is confirming that this path reaches this "
    "specialist. Run no step and call nothing."
)


def is_reachability_probe(arguments: dict) -> bool:
    """Whether this turn is the deployer's reachability probe rather than real work."""
    return str((arguments or {}).get("task") or "").strip() == REACHABILITY_PROBE_TASK


# A runtime endpoint's qualifier is appended to the span's service.name, so the value on
# the span is "<runtime name>.DEFAULT" and the value the evaluation config has to match is
# that same qualified form. Measured: aggregating service.name over 685 span events in a
# traffic window returned finres_orchestrator.DEFAULT, finres_market_data.DEFAULT,
# finres_quant.DEFAULT and finres_memo_writer.DEFAULT, and no unqualified runtime name.
DEFAULT_ENDPOINT_QUALIFIER = "DEFAULT"
SERVICE_NAME_QUALIFIER_SUFFIX = "." + DEFAULT_ENDPOINT_QUALIFIER


def service_name(role: str, name_prefix: str) -> str:
    """The one definition of an agent's service name: ``<name_prefix>_<role>``.

    Two readers go through here and they must not disagree, because if they do the
    evaluation configs sample nothing or the attribution chain mis-resolves every span:

    * the attribution chain compares this against the span's ``service.name`` after
      ``strip_endpoint_qualifier`` removes the endpoint suffix;
    * the evaluation config's ``dataSourceConfig.cloudWatchLogs.serviceNames`` sends the
      **qualified** form (``qualified_service_name``) because the service matches the raw
      value the span carries and performs no strip of its own.

    Which form the span carries was an inference here and is now measured — see
    ``DEFAULT_ENDPOINT_QUALIFIER`` — which is why the two forms are two named functions
    rather than one value and a slice buried in each caller.
    """
    if role not in ROLES:
        raise ValueError(f"{role!r} is not an agent role. Known roles: {', '.join(ROLES)}.")
    return f"{name_prefix}_{role}"


def qualified_service_name(role: str, name_prefix: str) -> str:
    """``<name_prefix>_<role>.DEFAULT`` — the service name a span actually carries.

    The form the evaluation config has to send. It is built from ``service_name`` and
    ``DEFAULT_ENDPOINT_QUALIFIER`` rather than being configurable, because the qualifier is
    the endpoint the deployer itself creates (``DEFAULT``) and not a choice a reader of a
    config file gets to make: a config key here could only ever be set to one correct
    value, and would otherwise make all four configs sample nothing.
    """
    return service_name(role, name_prefix) + SERVICE_NAME_QUALIFIER_SUFFIX


def strip_endpoint_qualifier(value: str) -> str:
    """``"finres_quant.DEFAULT"`` -> ``"finres_quant"``. Anything else is returned as is."""
    if value.endswith(SERVICE_NAME_QUALIFIER_SUFFIX):
        return value[: -len(SERVICE_NAME_QUALIFIER_SUFFIX)]
    return value


def agent_target_url(gateway_url: str, target_name: str) -> str:
    """``{gatewayUrl}/{targetName}/invocations`` — the one address a specialist is reached at.

    Path-based routing is the documented way to reach an AgentCore Runtime target, because a
    runtime target does not aggregate into the gateway's ``tools/list``: there is nothing to
    discover and nothing to resolve, so a caller must know the path.
    """
    return f"{gateway_url.rstrip('/')}/{target_name}/invocations"


def agent_target_name(role: str, name_prefix: str) -> str:
    """The agent gateway target name for a specialist: ``<name_prefix>-<role-with-dashes>``.

    Two sides derive this and they must not disagree, because there is no discovery call
    that would tell either of them it was wrong: the deployer names the gateway target with
    it, and the orchestrator POSTs to ``{gatewayUrl}/{targetName}/invocations`` with it. A
    runtime target does not aggregate into a gateway's ``tools/list``, so the path **is**
    the address.

    The dashes are not cosmetic: a gateway target ``name`` matches
    ``([0-9a-zA-Z][-]?){1,100}`` with no underscores, while every role key and runtime name
    here uses them.
    """
    if role not in SPECIALIST_ROLES:
        raise ValueError(
            f"{role!r} has no agent target. Only the specialists are fronted by the agent "
            f"gateway: {', '.join(SPECIALIST_ROLES)}."
        )
    return f"{name_prefix}-{role.replace('_', '-')}"


# --------------------------------------------------------------------------------------
# The runtime environment contract
# --------------------------------------------------------------------------------------
#
# The deployer writes these; ``agents/main.py`` resolves them before serving. They are here
# rather than in either of those files because a variable spelled in the writer and again
# in the reader is a variable that drifts, and the drift surfaces as a runtime that starts
# and then fails on a turn's third step.

ENV_AGENT_ROLE = "AGENT_ROLE"
ENV_FLEET = "FINRES_FLEET"
ENV_TOOL_GATEWAY_URL = "FINRES_TOOL_GATEWAY_URL"
ENV_AGENT_GATEWAY_URL = "FINRES_AGENT_GATEWAY_URL"
ENV_MEMORY_ID = "FINRES_MEMORY_ID"
ENV_MEMORY_NAMESPACE = "FINRES_MEMORY_NAMESPACE"
ENV_BROWSER_ID = "FINRES_BROWSER_ID"
ENV_CODE_INTERPRETER_ID = "FINRES_CODE_INTERPRETER_ID"
ENV_MODEL_PRIMARY = "FINRES_MODEL_PRIMARY"
# The models a deployment uses when its config omits [model].primary / [model].secondary.
# The one place the repository names a default model: deploy/config.py and
# e2e/common/config.py both read these. To move the repository to a newer model, change it
# here and in config/example.toml; to move one deployment, set [model] in its own config.
# Both must be cross-region inference profile ids that are ACTIVE, and preflight probe 14
# warns when the foundation model behind either one is marked LEGACY.
DEFAULT_MODEL_PRIMARY = "us.anthropic.claude-sonnet-5-5"
DEFAULT_MODEL_SECONDARY = "us.anthropic.claude-haiku-5-5"
ENV_MODEL_SECONDARY = "FINRES_MODEL_SECONDARY"
ENV_BAGGAGE_SPAN_ATTRIBUTES = "FINRES_BAGGAGE_SPAN_ATTRIBUTES"

# Pins the MCP revision every outbound MCP call sends and disables negotiation. Absent is
# the published default and means "negotiate": send the preferred revision and take the
# server's supported list if it refuses. It is set on the two roles that are MCP *clients* —
# the orchestrator's hop to a specialist and market_data's hop to the tool gateway — and on
# neither of the others, because nothing there reads it.
ENV_MCP_PROTOCOL_VERSION = "FINRES_MCP_PROTOCOL_VERSION"

# The orchestrator's outbound credential, and the four coordinates the `oauth` mode needs.
# `deploy/auth.py` reads the same four names off the auth stack for the *driver*, with the
# driver's own client id and scope: the driver and the orchestrator are two clients of one
# naming convention and two different app clients, which is what keeps a token the
# orchestrator can mint out of the orchestrator's own allowedClients.
ENV_SPECIALIST_AUTH = "FINRES_SPECIALIST_AUTH"
ENV_OAUTH_TOKEN_URL = "FINRES_OAUTH_TOKEN_URL"  # nosec B105 - env var name
ENV_OAUTH_CLIENT_ID = "FINRES_OAUTH_CLIENT_ID"
ENV_OAUTH_SCOPE = "FINRES_OAUTH_SCOPE"
ENV_OAUTH_USER_POOL_ID = "FINRES_OAUTH_USER_POOL_ID"

# The four OAuth coordinates, in the order a start-up check reports them. The client
# *secret* is deliberately absent: it is read at run time with DescribeUserPoolClient under
# the runtime's own execution role, so it never reaches an environment variable.
OAUTH_ENV_VARS = (ENV_OAUTH_TOKEN_URL, ENV_OAUTH_CLIENT_ID, ENV_OAUTH_SCOPE,
                  ENV_OAUTH_USER_POOL_ID)

# The SDK's own data-plane endpoint variable. It is named here because the OAuth invoke is
# plain HTTPS rather than an SDK call and therefore needs the base URL as a value, while
# every SDK call in the container gets the same host from the same variable. A stage whose
# hosts differ sets it on the runtime; in the default case it is absent and the SDK
# resolves, which is why nothing in this repository writes a host down.
ENV_DATA_PLANE_ENDPOINT = "AWS_ENDPOINT_URL_BEDROCK_AGENTCORE"

# The SDK's CONTROL-plane endpoint variable, and the orchestrator needs it as much as the
# data-plane one. Specialist discovery is `ListAgentRuntimes` + `ListTagsForResource`, which
# are control-plane operations on a different host from the invoke. Setting only the
# data-plane variable gives a container that invokes against the right host and DISCOVERS
# against the SDK's default one — and because an unknown fleet tag there is an empty list
# rather than an error, the orchestrator reports `specialists_available: []` and composes an
# answer saying no specialist data was returned. No exception, no denial, no clue. Measured
# exactly that way on a live pre-production session before this variable existed.
ENV_CONTROL_PLANE_ENDPOINT = "AWS_ENDPOINT_URL_BEDROCK_AGENTCORE_CONTROL"

# The runtime session id the service puts in the container's environment, which is the
# second of the three places an agent looks for a session id.
ENV_RUNTIME_SESSION_ID = "BEDROCK_AGENTCORE_SESSION_ID"

# The two long-term memory namespaces are derived from one base variable on both sides, so
# the deployer and the agent cannot disagree about which strategy owns which suffix.
MEMORY_NAMESPACE_STYLE_SUFFIX = "/style"
MEMORY_NAMESPACE_WORKUPS_SUFFIX = "/workups"


def memory_namespaces(base: str) -> dict:
    """``{"style": "<base>/style", "workups": "<base>/workups"}``."""
    trimmed = base.rstrip("/")
    return {
        "style": trimmed + MEMORY_NAMESPACE_STYLE_SUFFIX,
        "workups": trimmed + MEMORY_NAMESPACE_WORKUPS_SUFFIX,
    }
