"""The container's entry point: one image, four roles, the role chosen by ``AGENT_ROLE``.

Two things happen before anything serves, and both are deliberate.

**The baggage span processor is registered.** It is registered by importing
``agents.common.telemetry``, which is the first import below, because the processor has to
be in place before the inbound ``kind: SERVER`` span starts — and that span starts before any
request handler runs.

**The whole environment set for this role is resolved.** A missing variable exits non-zero
naming both the variable and the deployer field it comes from. A variable resolved lazily on
a turn's third step is a variable whose absence surfaces as a half-finished session with a
confusing error in the middle of it, hours after the deploy that caused it.

An unknown or missing ``AGENT_ROLE`` is a start-up failure and never a default to
orchestrator: a silent default means a misconfigured runtime quietly produces spans
attributed to the wrong agent, which is the one failure this repository exists to detect.

The role also decides which server starts: the orchestrator serves HTTP
(``POST /invocations``) because its caller is an external driver posting JSON with a bearer
token, and the three specialists serve MCP because their caller is another agent calling one
tool. Both are the service's default port and path for their protocol, which is why the
deployer sends no ``protocolConfiguration.path`` or ``port``.
"""

from __future__ import annotations

# First, and before any server: this import registers the baggage span processor.
from agents.common import telemetry  # noqa: F401  (imported for its registration)

import logging
import os
import sys

import re

from agents.common import contract, mcp_protocol, oauth_invoke, runtime_invoke
from agents.common.steps import StepError
from agents.memo_writer import agent as memo_writer_agent
from agents.market_data import agent as market_data_agent
from agents.orchestrator import agent as orchestrator_agent
from agents.quant import agent as quant_agent
from agents.roles import PROTOCOL_HTTP, ROLES, UnknownRole, role as role_entry

logging.basicConfig(level=os.environ.get("FINRES_LOG_LEVEL", "INFO"))
logger = logging.getLogger("finres.agent")

DEFAULT_REGION = "us-east-1"
REGION_ENV = "AWS_REGION"

# The AgentCore data plane (Memory, Browser, Code Interpreter, InvokeAgentRuntime) and the
# control plane (ListAgentRuntimes, ListTagsForResource) are two clients, because they are
# two services.
DATA_PLANE = "bedrock-agentcore"
CONTROL_PLANE = "bedrock-agentcore-control"

# Connecting is not the slow part, so it never inherits the dispatch budget below: an
# unreachable data plane must fail in seconds rather than hold a turn open for minutes.
CONNECT_TIMEOUT = 10

# How long the orchestrator waits for ONE specialist. A specialist turn was measured at
# 18-180s, and a turn dispatches at most the three of them in sequence, so this is set so
# that three worst-case dispatches still fit inside the driver's own 900s per-turn budget
# (``e2e/drive/activity.py --timeout``). Left at botocore's 60s default, the heaviest
# profile's turns died here: the orchestrator abandoned a thinking specialist and answered
# the driver with a 500.
DISPATCH_READ_TIMEOUT = 300

# Read once, for one call: DescribeUserPoolClient, to fetch the app client's secret so the
# orchestrator can mint a bearer token. The secret deliberately never reaches an environment
# variable, which is why there is a third client here rather than a fifth variable.
COGNITO = "cognito-idp"

# bedrock_agentcore's own rule, mirrored here for the MCP server the SDK does not start:
# inside the container the server must accept the microVM's network, because AgentCore
# Runtime reaches it over that interface and the container publishes no port — the only way
# in is the InvokeAgentRuntime data-plane API. Both inbound edges are gated by caller IAM
# under the published default, and by the platform's JWT authorizer under
# `orchestrator_inbound_auth = "oauth"` and `specialist_inbound_auth = "oauth"` respectively.
# Outside a container it binds loopback, so a local run exposes nothing.
CONTAINER_MARKER_ENV = "DOCKER_CONTAINER"
CONTAINER_BIND_HOST = "0.0.0.0"  # noqa: S104  # nosec B104 - see the comment above; no port is published
LOCAL_BIND_HOST = "127.0.0.1"

CHECK_FLAG = "--check"

# The token endpoint's documented path. Checked at start-up rather than at the first mint,
# because an issuer URL with no path is accepted by every shape check and then 404s on turn
# one of a session that has already cost money.
TOKEN_URL_SUFFIX = "/oauth2/token"  # nosec B105 - URL path, not a secret

# `<identifier>/<scope>`: what a Cognito resource-server scope looks like on the wire, and
# the only shape a client_credentials grant can request.
OAUTH_SCOPE_RE = re.compile(r"[a-z0-9-]{1,64}/[a-z0-9-]{1,64}")

# `<region>_<alphanumeric>`: the shape of a user pool id. A pool ARN pasted here instead
# would be accepted by a non-empty check and then fail inside DescribeUserPoolClient.
USER_POOL_ID_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-\d+_[A-Za-z0-9]+")

HTTPS_SCHEME = "https://"


class StartupError(RuntimeError):
    """A variable this role needs is missing, so the process must not start."""


def resolve_role(environ=None) -> str:
    """``AGENT_ROLE``, validated against the role table."""
    environment = environ if environ is not None else os.environ
    name = environment.get(contract.ENV_AGENT_ROLE, "").strip()
    if not name:
        raise StartupError(
            f"{contract.ENV_AGENT_ROLE} is not set. The deployer sets it per runtime; "
            f"known roles are {', '.join(sorted(ROLES))}. It is deliberately not defaulted: "
            "a default would attribute this runtime's spans to the wrong agent."
        )
    try:
        role_entry(name)
    except UnknownRole as exc:
        raise StartupError(str(exc)) from None
    return name


def resolve_environment(role: str, environ=None) -> dict:
    """Every variable this role needs, or a ``StartupError`` naming the first missing one."""
    environment = environ if environ is not None else os.environ
    entry = role_entry(role)
    resolved = {contract.ENV_AGENT_ROLE: role}
    missing = []
    for variable in entry.required_env:
        value = environment.get(variable.name, "").strip()
        if not value:
            missing.append(variable)
            continue
        resolved[variable.name] = value
    if missing:
        first = missing[0]
        raise StartupError(
            f"{first.name} is not set, and {role} cannot run without it: "
            f"{first.description} It comes from {first.source}. "
            f"Missing in total: {', '.join(variable.name for variable in missing)}."
        )
    for variable in entry.optional_env:
        value = environment.get(variable.name, "").strip()
        if value:
            resolved[variable.name] = value
    _validate_data_plane_endpoint(environment)
    _validate_mcp_protocol_pin(environment)
    if role == contract.ROLE_ORCHESTRATOR:
        resolved[contract.ENV_SPECIALIST_AUTH] = resolve_specialist_auth(environment)
        if resolved[contract.ENV_SPECIALIST_AUTH] == contract.AUTH_MODE_OAUTH:
            _require_oauth_coordinates(resolved)
    return resolved


def resolve_specialist_auth(environ=None) -> str:
    """Which credential this orchestrator's dispatches carry, validated at start-up.

    An absent variable is the posture that predates the key — SigV4 — so a runtime created
    by an older deployer keeps working. An **unknown** value is a failure rather than either
    default: a typo defaulting to ``oauth`` would send bearer tokens at an edge that
    validates none, and a typo defaulting to ``sigv4`` would send SigV4 at an edge that
    expects a token. Both are a 403, and on some stages a 403 with an empty body.
    """
    environment = environ if environ is not None else os.environ
    value = environment.get(contract.ENV_SPECIALIST_AUTH, "").strip().lower()
    if not value:
        return contract.LEGACY_SPECIALIST_AUTH_MODE
    if value not in contract.SPECIALIST_AUTH_MODES:
        raise StartupError(
            f"{contract.ENV_SPECIALIST_AUTH}={value!r} is not a specialist auth mode. The "
            f"two are {', '.join(contract.SPECIALIST_AUTH_MODES)}. It comes from "
            "[runtime].specialist_inbound_auth, and it is deliberately not defaulted on a "
            "typo: either default would be a messageless 403 on the first dispatch."
        )
    return value


def _require_oauth_coordinates(resolved: dict) -> None:
    """Fail closed at start-up when ``oauth`` is asked for and a coordinate is missing.

    Every check here is a shape check as well as a presence check, and that is the point: a
    present-but-wrong value is indistinguishable from a correct one until the first dispatch
    of a session that has already paid for a routing model call.
    """
    from agents.roles import OAUTH_COORDINATES

    absent = [variable for variable in OAUTH_COORDINATES if not resolved.get(variable.name)]
    if absent:
        first = absent[0]
        raise StartupError(
            f"{contract.ENV_SPECIALIST_AUTH}={contract.AUTH_MODE_OAUTH}, so the "
            f"orchestrator mints a bearer token for every specialist call, but "
            f"{first.name} is not set: {first.description} It comes from {first.source}. "
            f"Missing in total: {', '.join(variable.name for variable in absent)}. There "
            "is no fallback to SigV4: the specialists' JWT authorizer would refuse it."
        )
    token_url = resolved[contract.ENV_OAUTH_TOKEN_URL]
    if not token_url.startswith(HTTPS_SCHEME):
        raise StartupError(
            f"{contract.ENV_OAUTH_TOKEN_URL} must be an https URL, not {token_url!r}. The "
            "client secret is posted to it, so a plaintext endpoint would put a long-lived "
            "credential on the wire in clear."
        )
    if not token_url.endswith(TOKEN_URL_SUFFIX):
        raise StartupError(
            f"{contract.ENV_OAUTH_TOKEN_URL} must be the hosted domain's token endpoint, "
            f"ending {TOKEN_URL_SUFFIX}, not {token_url!r}. An issuer URL alone passes "
            "every shape check and then 404s on the first dispatch."
        )
    client_id = resolved[contract.ENV_OAUTH_CLIENT_ID]
    if client_id.split() != [client_id]:
        raise StartupError(
            f"{contract.ENV_OAUTH_CLIENT_ID}={client_id!r} carries whitespace. A client id "
            "is one token; a list of them is not something this edge accepts."
        )
    scope = resolved[contract.ENV_OAUTH_SCOPE]
    if not OAUTH_SCOPE_RE.fullmatch(scope):
        raise StartupError(
            f"{contract.ENV_OAUTH_SCOPE}={scope!r} is not an <identifier>/<scope> pair. "
            "Cognito issues a client_credentials token only against a resource-server "
            "scope, and a bare scope name is rejected with invalid_scope."
        )
    pool_id = resolved[contract.ENV_OAUTH_USER_POOL_ID]
    if not USER_POOL_ID_RE.fullmatch(pool_id):
        raise StartupError(
            f"{contract.ENV_OAUTH_USER_POOL_ID}={pool_id!r} is not a user pool id, which "
            "has the shape <region>_<alphanumeric>. A pool ARN here would pass a non-empty "
            "check and then fail inside DescribeUserPoolClient."
        )


def _validate_mcp_protocol_pin(environment) -> None:
    """A pinned MCP revision is checked at start-up, not on the turn that would send it.

    Absent is the normal case and means "negotiate". A present but malformed value is a
    start-up failure for the same reason every other variable here is: the alternative is a
    turn that pays for a routing model call and then fails on its gateway step with a
    message about a header.
    """
    try:
        mcp_protocol.pinned_version(environment)
    except StepError as exc:
        raise StartupError(f"{exc.message} {exc.remedy}") from None


def _validate_data_plane_endpoint(environment) -> None:
    """The SDK's own AgentCore endpoint variables, when a stage sets them, must be https.

    Checked for every role, not only the orchestrator: every primitive call in the container
    goes to the data-plane host, and the OAuth invoke puts a bearer token in a header on it.
    The control-plane variable is checked by the same rule — it carries SigV4-signed
    discovery calls — and the two are checked together so neither can be plaintext.
    """
    for name in (contract.ENV_DATA_PLANE_ENDPOINT, contract.ENV_CONTROL_PLANE_ENDPOINT):
        value = (environment.get(name) or "").strip()
        if value and not value.startswith(HTTPS_SCHEME):
            raise StartupError(
                f"{name}={value!r} is not an https URL. It is an AgentCore host this "
                "container calls — the data plane carries the bearer-token invoke and the "
                "control plane carries specialist discovery — so a plaintext value is "
                "refused rather than used."
            )


def region(environ=None) -> str:
    environment = environ if environ is not None else os.environ
    return environment.get(REGION_ENV, "").strip() or DEFAULT_REGION


def bind_host(environ=None) -> str:
    """All interfaces inside the container, loopback anywhere else."""
    environment = environ if environ is not None else os.environ
    return (CONTAINER_BIND_HOST if environment.get(CONTAINER_MARKER_ENV, "").strip()
            else LOCAL_BIND_HOST)


def client(service: str, environ=None, timeout=None):
    """A boto3 client on the execution role's credentials, with no endpoint argument.

    No profile is ever named — there is no profile inside a microVM — and no endpoint is
    ever passed: a stage whose hosts differ sets the SDK's own ``AWS_ENDPOINT_URL_<SERVICE>``
    variable on the runtime instead, which keeps endpoint selection the SDK's job.

    ``timeout`` is for the one call that legitimately runs for minutes: invoking a
    specialist. botocore's defaults are a 60s ``read_timeout`` and the legacy retry mode's
    five attempts, so without it a specialist that thinks for over a minute is abandoned
    and the dispatch is retried — and a specialist turn is not idempotent, because it
    writes Memory events and runs sandbox code. Every other client here keeps the
    defaults, which are right for short calls.
    """
    import boto3

    config = None
    if timeout:
        from botocore.config import Config

        config = Config(connect_timeout=CONNECT_TIMEOUT, read_timeout=timeout,
                        retries={"total_max_attempts": 1})
    return boto3.client(service, region_name=region(environ), config=config)


def build_model(environment: dict, *, secondary: bool = False):
    """A callable ``(prompt) -> text``, over the model id the deployer set.

    Strands' ``BedrockModel`` uses the Converse API, and the ADOT instrumentation plus
    Strands' own tracer produce the ``gen_ai.*`` span that is priced service-side. Nothing
    here computes a cost.
    """
    from strands import Agent
    from strands.models import BedrockModel

    key = contract.ENV_MODEL_SECONDARY if secondary else contract.ENV_MODEL_PRIMARY
    agent = Agent(model=BedrockModel(model_id=environment[key]))

    def call(prompt: str) -> str:
        return _text_of(agent(prompt))

    return call


def _text_of(result) -> str:
    try:
        return result.message["content"][0]["text"]
    except (AttributeError, KeyError, IndexError, TypeError):
        return str(result)


def orchestrator_context(environment: dict, environ=None, *,
                         credential=None) -> orchestrator_agent.Context:
    """The orchestrator's seams, bound to real clients and a real model.

    Called **per invocation**, not once at start-up, because ``model`` closes over a Strands
    ``Agent`` and a Strands ``Agent`` is single-use at a time: a second concurrent turn on
    the same microVM raises ``ConcurrencyException: Agent is already processing a request``,
    and a turn abandoned mid-flight leaves the busy flag set so every later turn on that
    microVM is refused until it recycles. The driver passes one session id for all the turns
    of a session, which is exactly the case that shares a microVM.

    ``credential`` is passed in by ``build_http_app``, which builds it **once** at start-up
    so its token cache is shared across turns. That is the one piece of this context that
    must not be rebuilt per invocation; it is built here only for a caller that has none,
    which is how the local and test paths reach it.
    """
    runtime_client = client(DATA_PLANE, environ, timeout=DISPATCH_READ_TIMEOUT)
    return orchestrator_agent.Context(
        fleet=environment[contract.ENV_FLEET],
        region=region(environ),
        control_client=client(CONTROL_PLANE, environ),
        runtime_client=runtime_client,
        credentials=_credentials(),
        agent_gateway_url=environment.get(contract.ENV_AGENT_GATEWAY_URL, ""),
        model=build_model(environment),
        credential=(credential if credential is not None
                    else specialist_credential(environment, runtime_client, environ)),
        environ=dict(environ if environ is not None else os.environ),
    )


def specialist_credential(environment: dict, runtime_client,
                          environ=None) -> runtime_invoke.SpecialistCredential:
    """The credential every dispatch this microVM makes will carry.

    Built **once**, at start-up, so the token cache is shared across turns and across the
    four concurrent dispatches a fan-out turn makes. One per call would mint a token per
    call, which is the thing the cache exists to prevent.

    The base URL is read off the data-plane client this container already built rather than
    from the variable directly. That is deliberate: in the default case no variable is set
    and the SDK resolves the regional host, so reading the client means the OAuth path and
    every SDK call in the container address the same plane from one source — and no host is
    written down anywhere in this repository.
    """
    mode = environment.get(contract.ENV_SPECIALIST_AUTH,
                           contract.LEGACY_SPECIALIST_AUTH_MODE)
    if mode != contract.AUTH_MODE_OAUTH:
        return runtime_invoke.SpecialistCredential(mode=mode)
    cache = oauth_invoke.TokenCache(
        token_url=environment[contract.ENV_OAUTH_TOKEN_URL],
        client_id=environment[contract.ENV_OAUTH_CLIENT_ID],
        scope=environment[contract.ENV_OAUTH_SCOPE],
        user_pool_id=environment[contract.ENV_OAUTH_USER_POOL_ID],
        cognito=client(COGNITO, environ),
    )
    return runtime_invoke.SpecialistCredential(
        mode=mode, base_url=data_plane_url(runtime_client), token_cache=cache)


def data_plane_url(runtime_client) -> str:
    """The AgentCore data plane's base URL, as the SDK resolved it for this container."""
    resolved = getattr(getattr(runtime_client, "meta", None), "endpoint_url", "") or ""
    return oauth_invoke.require_https(resolved)


def _credentials():
    import boto3

    session = boto3.Session()
    frozen = session.get_credentials()
    return frozen.get_frozen_credentials() if frozen else None


def specialist_runner(role: str, environment: dict, environ=None):
    """The single tool a specialist publishes, as a callable over the MCP arguments.

    Called **per MCP call**, not once at start-up, for the reason in
    ``orchestrator_context``: ``build_model`` closes over a Strands ``Agent``, and one shared
    across the calls a microVM serves is refused with ``ConcurrencyException`` the moment
    two overlap, or permanently once one is abandoned mid-flight.
    """
    environment_map = dict(environ if environ is not None else os.environ)
    tools_client = client(DATA_PLANE, environ)
    model = build_model(environment)
    if role == contract.ROLE_MARKET_DATA:
        return lambda arguments: market_data_agent.run(
            arguments, environ=environment_map, credentials=_credentials(),
            region=region(environ), tools_client=tools_client, model=model)
    if role == contract.ROLE_QUANT:
        return lambda arguments: quant_agent.run(
            arguments, environ=environment_map, tools_client=tools_client, model=model)
    return lambda arguments: memo_writer_agent.run(
        arguments, environ=environment_map, tools_client=tools_client, model=model)


def build_http_app(environment: dict, environ=None):
    """The orchestrator's server: ``POST /invocations`` and ``GET /ping``, port 8080.

    The context is built **inside** the entrypoint, so every ``POST /invocations`` gets its
    own Strands ``Agent``. Built once at start-up it was shared by every turn the microVM
    served: a fan-out turn and a sequential turn on the same session id both hit
    ``ConcurrencyException``, and one abandoned turn left the agent busy for the rest of the
    microVM's life. The paved-path quick-start builds the agent inside the entrypoint for
    the same reason.

    The specialist credential is still built once, here, so its token cache survives across
    turns — one per call would mint a token per call, which is what the cache prevents.
    """
    from bedrock_agentcore.runtime import BedrockAgentCoreApp

    app = BedrockAgentCoreApp()
    credential = specialist_credential(environment, client(DATA_PLANE, environ), environ)

    @app.entrypoint
    def invoke(payload):
        context = orchestrator_context(environment, environ, credential=credential)
        return orchestrator_agent.handle(context, payload)

    return app


def build_mcp_server(role: str, environment: dict, environ=None):
    """A specialist's server: one MCP tool named for the role, on port 8000 at ``/mcp``."""
    from mcp.server.fastmcp import FastMCP

    entry = role_entry(role)
    server = FastMCP(
        name=role,
        host=bind_host(environ),
        port=runtime_invoke.MCP_SERVER_PORT,
        # Stateless: every call carries its own context, so no server-side session has to
        # survive between calls and a cold microVM answers the first request correctly.
        stateless_http=True,
    )
    @server.tool(name=role, description=entry.capability)
    def handle(task: str, session_id: str, turn_index: int = 0, tenant_id: str = "",
               user_id: str = "") -> dict:
        # Per call, not once at start-up: `specialist_runner` binds a Strands `Agent`, and
        # one shared across the calls a microVM serves raises ConcurrencyException on the
        # second concurrent call and stays busy forever after an abandoned one.
        run_turn = specialist_runner(role, environment, environ)
        return run_turn({"task": task, "session_id": session_id,
                         "turn_index": turn_index, "tenant_id": tenant_id,
                         "user_id": user_id})

    return server


def main(argv=None) -> int:
    """Resolve the role and its whole environment, then serve. ``--check`` stops before serving."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        role = resolve_role()
        environment = resolve_environment(role)
    except StartupError as exc:
        print(f"finres agent start-up failed: {exc}", file=sys.stderr)
        return 2
    entry = role_entry(role)
    logger.info("role=%s protocol=%s steps=%s variables=%s", role, entry.protocol,
                ",".join(entry.steps), ",".join(sorted(environment)))
    if CHECK_FLAG in arguments:
        print(f"{role}: {entry.protocol}, {len(environment)} variables resolved")
        return 0
    if entry.protocol == PROTOCOL_HTTP:
        build_http_app(environment).run()
    else:
        build_mcp_server(role, environment).run(transport="streamable-http")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
