"""Both ways the orchestrator reaches a specialist, over one request builder.

The two transports are first-class and the turn chooses between them:

* ``runtime`` (the default) — ``InvokeAgentRuntime`` on the specialist's own ARN, with the
  MCP request as the payload and the MCP wire contract in the request's **header** members.
* ``gateway`` — a signed ``POST {gatewayUrl}/{targetName}/invocations`` carrying
  ``{"input": {...}}``. This is **path-based**, as the public documentation specifies: a
  runtime target does not aggregate into the gateway's ``tools/list``, so there is no tool
  list on this path and no tool name to resolve. The target name comes from the same
  derivation the deployer used (``contract.agent_target_name``), so the two sides cannot
  disagree about an address that no discovery call would correct.

The default is the Runtime data plane for one reason, stated plainly: the gateway hop
inserts a priced primitive between the two agents whose cost separation is the thing under
test, so making it the default would put a third party's cost in the middle of every
measurement in the suite.

**The ``runtime`` transport carries one of two credentials, and that is a separate axis.**
``[runtime].specialist_inbound_auth`` decides which:

* ``sigv4`` (the default) — the specialists carry no authorizer, so caller IAM is the gate
  and the request goes through ``client.invoke_agent_runtime`` on the microVM's own
  credentials;
* ``oauth`` — the specialists are created with a ``customJWTAuthorizer``, and the request is
  carried by ``oauth_invoke`` as plain HTTPS with a bearer token, because the AWS SDK cannot
  sign an OAuth invoke.

Both senders are fed by **one** builder. ``invoke_request()`` returns the exact keyword
arguments either path needs, and the OAuth path translates that mapping into a URL, a header
map and a body rather than restating the MCP envelope. That is what stops the two from
diverging the next time the wire contract changes. Note what is *not* here: a third
``TRANSPORTS`` value. The credential is not the topology, and the run manifest and the
gateway-attribution check read the transport back.

**The MCP wire contract is spelled out rather than implied.** ``InvokeAgentRuntimeRequest``
models ``contentType``, ``accept``, ``mcpSessionId``, ``mcpProtocolVersion`` and — in the
authoritative model only — ``mcpMethod`` and ``mcpName`` as header members. The last two are
sent only when the resolved SDK model declares them, because sending a member the model
does not carry is a ``ParamValidationError`` before the request leaves the container.

**The server contract, named here so both sides can see it.** The specialists' MCP servers
serve the service's own defaults for an MCP runtime — port 8000, path ``/mcp`` — which is
why the deployer sends no ``protocolConfiguration.path`` or ``port``: for ``serverProtocol:
MCP`` the service defaults are exactly these, and sending a value equal to the default is a
member that can drift from the Dockerfile for no benefit. An HTTP runtime defaults to port
8080 and ``/invocations``, which is what the orchestrator serves.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from agents.common import contract, mcp_protocol, oauth_invoke
from agents.common.gateway_mcp import (
    MCP_ACCEPT,
    MCP_CONTENT_TYPE,
    mcp_request,
    signed_post,
)
from agents.common.identity import mcp_session_id, validated_session_id
from agents.common.steps import StepError

# How a specialist was reached. Owned by the contract, because the orchestrator reports
# this value into the run manifest and the gateway-attribution check reads it back.
TRANSPORT_RUNTIME = contract.TRANSPORT_RUNTIME
TRANSPORT_GATEWAY = contract.TRANSPORT_GATEWAY
TRANSPORTS = contract.TRANSPORTS

# Which credential the direct hop carries. Not a transport: see the note in
# ``agents/common/contract.py``. `TRANSPORTS` stays at two values deliberately.
AUTH_MODE_OAUTH = contract.AUTH_MODE_OAUTH
AUTH_MODE_SIGV4 = contract.AUTH_MODE_SIGV4
SPECIALIST_AUTH_MODES = contract.SPECIALIST_AUTH_MODES

# The service's defaults for each server protocol, which is what the containers serve.
MCP_SERVER_PORT = 8000
MCP_SERVER_PATH = "/mcp"
HTTP_SERVER_PORT = 8080
HTTP_SERVER_PATH = "/invocations"

# The two header members that exist in the authoritative model only.
OPTIONAL_HEADER_MEMBERS = ("mcpMethod", "mcpName")

TOOLS_CALL = "tools/call"
INITIALIZE = "initialize"

CLIENT_INFO = {"name": "finres-orchestrator", "version": "1.0"}

# One `initialize` per (runtime ARN, runtimeSessionId), remembered for the life of the
# microVM. The alternative is a stateless server — FastMCP's `stateless_http=True`, which is
# what these specialists run — where no handshake is required at all and this set stays
# empty of anything but the first entry per session. Keeping the handshake costs one call
# per session and makes the client correct against either server mode.
_INITIALIZED: set = set()


def reset_initialized() -> None:
    """Forget the handshake record. Called by tests; never by an agent."""
    _INITIALIZED.clear()


def supported_header_members(client) -> frozenset:
    """Which ``InvokeAgentRuntime`` header members the resolved SDK model declares.

    Read from the client's own service model rather than from a version comparison, because
    the question is not "which botocore is this" but "can this body be built".
    """
    try:
        operation = client.meta.service_model.operation_model("InvokeAgentRuntime")
        return frozenset(operation.input_shape.members)
    except Exception:  # noqa: BLE001 — a stub client in a test has no service model
        return frozenset()


def build_arguments(task: str, *, session_id: str, turn_index: int, tenant_id: str = "",
                    user_id: str = "") -> dict:
    """The five arguments every specialist takes. An absent id is omitted, never empty.

    Omitted rather than ``null`` because S9 (tenant, user and tag attribution) sends one
    request with no tenant at all, and an empty string would make that request
    indistinguishable from a tenant named "".
    """
    arguments = {"task": task, "session_id": session_id, "turn_index": turn_index}
    if tenant_id:
        arguments["tenant_id"] = tenant_id
    if user_id:
        arguments["user_id"] = user_id
    return arguments


def tool_call_payload(role: str, arguments: dict, request_id: int = 1) -> dict:
    """The MCP ``tools/call`` a specialist serves: one tool, named for its role."""
    return mcp_request(TOOLS_CALL, {"name": role, "arguments": arguments}, request_id)


def invoke_request(*, runtime_arn: str, role: str, arguments: dict, session_id: str,
                   carrier: dict = None, user_id: str = "", request_id: int = 1,
                   qualifier: str = contract.DEFAULT_ENDPOINT_QUALIFIER,
                   method: str = TOOLS_CALL,
                   payload: dict = None,
                   supported_members=frozenset()) -> dict:
    """The exact ``invoke_agent_runtime`` keyword arguments, built and not sent.

    Returned rather than called so a dry run and a test can read the request without a
    client, which is the same seam the deployer uses everywhere else.
    """
    headers = carrier or {}
    validated = validated_session_id(session_id, "outbound")
    body = payload if payload is not None else tool_call_payload(role, arguments, request_id)
    request = {
        "agentRuntimeArn": runtime_arn,
        "qualifier": qualifier,
        "runtimeSessionId": validated,
        "mcpSessionId": mcp_session_id(validated),
        # Resolved, not constant, and resolved at build time rather than captured at import
        # time: if this process has already negotiated a revision with a peer, the header
        # member and the `initialize` body below carry that one. The three wire positions
        # agreeing is the whole reason the resolver exists.
        "mcpProtocolVersion": mcp_protocol.version(),
        "contentType": MCP_CONTENT_TYPE,
        "accept": MCP_ACCEPT,
        "payload": json.dumps(body).encode("utf-8"),
    }
    if user_id:
        request["runtimeUserId"] = user_id
    for name, value in (("traceParent", headers.get("traceparent")),
                        ("traceState", headers.get("tracestate")),
                        ("baggage", headers.get("baggage"))):
        if value:
            request[name] = value
    if "mcpMethod" in supported_members:
        request["mcpMethod"] = method
    if "mcpName" in supported_members and method == TOOLS_CALL:
        request["mcpName"] = role
    return request


@dataclass(frozen=True)
class SpecialistCredential:
    """Which credential the direct hop carries, and what the OAuth arm needs to send one.

    A carrier rather than four keyword arguments threaded through three functions, because
    the four values are only meaningful together: a ``mode`` of ``oauth`` with no
    ``token_cache`` is not a configuration anyone can act on, and :meth:`validated` says so
    once instead of each call site re-checking it.

    ``sigv4`` is the default so that a caller that passes nothing gets the posture that
    predates this key — the one an already-deployed fleet is running.
    """

    mode: str = AUTH_MODE_SIGV4
    base_url: str = ""
    token_cache: object = None
    transport: object = None      # the OAuth send seam, substituted by tests

    @property
    def oauth(self) -> bool:
        return self.mode == AUTH_MODE_OAUTH

    def validated(self) -> "SpecialistCredential":
        """This credential, or a step error naming what is missing. Never a silent SigV4.

        Falling back to SigV4 when the OAuth coordinates are incomplete is the one thing
        this must not do: against JWT-authorized specialists that is a 403 whose body, on
        some stages, is empty — the single most expensive failure mode in this project.
        """
        if self.mode not in SPECIALIST_AUTH_MODES:
            raise StepError(
                f"{self.mode!r} is not a specialist auth mode; the two are "
                f"{', '.join(SPECIALIST_AUTH_MODES)}.",
                remedy=f"It comes from [runtime].specialist_inbound_auth, as "
                       f"{contract.ENV_SPECIALIST_AUTH} on this runtime.",
                code="specialist_auth_mode_invalid",
            )
        if self.oauth and self.token_cache is None:
            raise StepError(
                "the specialists expect a bearer token, but this orchestrator has no token "
                "source, so nothing was sent.",
                remedy=(
                    f"{contract.ENV_SPECIALIST_AUTH}={AUTH_MODE_OAUTH} requires "
                    f"{', '.join(contract.OAUTH_ENV_VARS)} on the runtime. This is "
                    f"deliberately not retried as {AUTH_MODE_SIGV4}: the specialists' "
                    "authorizer would refuse it, and on some stages that refusal carries "
                    "no message at all."
                ),
                code="specialist_auth_unconfigured",
            )
        return self


SIGV4_CREDENTIAL = SpecialistCredential()


def _send(client, request: dict, credential: SpecialistCredential, *, calls=None,
          label: str = "bedrock-agentcore:InvokeAgentRuntime") -> dict:
    """Carry one built request over whichever credential this fleet uses."""
    checked = credential.validated()
    if calls is not None:
        calls.record(label)
    if checked.oauth:
        answer = oauth_invoke.send(client, request, base_url=checked.base_url,
                                   token_cache=checked.token_cache,
                                   transport=checked.transport)
        return _read_text(answer["text"])
    return _read_response(client.invoke_agent_runtime(**request))


def ensure_initialized(client, *, runtime_arn: str, session_id: str, calls=None,
                       credential: SpecialistCredential = None) -> bool:
    """One MCP ``initialize`` per session per specialist. Returns whether one was sent.

    It goes over the same credential as the work that follows it, deliberately: a handshake
    that succeeded on a different credential would prove nothing about the call it precedes.
    """
    key = (runtime_arn, session_id)
    if key in _INITIALIZED:
        return False
    request = invoke_request(
        runtime_arn=runtime_arn, role="", arguments={}, session_id=session_id,
        method=INITIALIZE,
        payload=mcp_request(INITIALIZE, {
            "protocolVersion": mcp_protocol.version(),
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        }),
        supported_members=supported_header_members(client))
    _send(client, request, credential or SIGV4_CREDENTIAL, calls=calls,
          label="bedrock-agentcore:InvokeAgentRuntime(initialize)")
    _INITIALIZED.add(key)
    return True


def invoke_runtime(client, *, runtime_arn: str, role: str, arguments: dict,
                   session_id: str, carrier: dict = None, user_id: str = "",
                   request_id: int = 1, calls=None,
                   initialize: bool = True,
                   credential: SpecialistCredential = None) -> dict:
    """Transport ``runtime``: the data-plane call, with the specialist's answer parsed.

    ``credential`` decides *how* it is sent and nothing else; the request is identical
    either way, which is asserted rather than asserted-to-be-obvious.
    """
    chosen = (credential or SIGV4_CREDENTIAL).validated()
    if initialize:
        ensure_initialized(client, runtime_arn=runtime_arn, session_id=session_id,
                           calls=calls, credential=chosen)
    request = invoke_request(runtime_arn=runtime_arn, role=role, arguments=arguments,
                             session_id=session_id, carrier=carrier, user_id=user_id,
                             request_id=request_id,
                             supported_members=supported_header_members(client))
    result = _send(client, request, chosen, calls=calls)
    # The revision is reported alongside the transport and the credential for the same
    # reason those two are: the run manifest records what carried the traffic, and the
    # revision is as much a property of the hop as the hop's address.
    return {"transport": TRANSPORT_RUNTIME, "runtime_arn": runtime_arn,
            "auth_mode": chosen.mode, "result": result,
            **mcp_protocol.describe()}


def invoke_through_gateway(*, gateway_url: str, role: str, fleet: str, arguments: dict,
                           credentials, region: str, carrier: dict = None, calls=None,
                           transport=None) -> dict:
    """Transport ``gateway``: a signed POST to the specialist's path on the agent gateway.

    There is no ``tools/list`` call here and no tool name: the address is the path, and the
    body is ``{"input": {...}}`` as the documentation specifies.
    """
    if not gateway_url:
        raise StepError(
            f"{contract.ENV_AGENT_GATEWAY_URL} is not set, so the gateway transport has no "
            f"address for {role}.",
            remedy=(
                f"Set [runtime].agent_gateway = true and re-run apply, or ask for the "
                f"{TRANSPORT_RUNTIME} transport. This turn is deliberately not retried over "
                "the direct transport: silently changing topology is what the case exists "
                "to measure."
            ),
            code="agent_gateway_url_missing",
        )
    target = contract.agent_target_name(role, fleet)
    url = contract.agent_target_url(gateway_url, target)
    headers = {key: value for key, value in (carrier or {}).items() if value}
    if calls is not None:
        calls.record(f"POST {target}/invocations")
    status, text = signed_post(url, {"input": arguments}, credentials=credentials,
                               region=region, headers=headers, transport=transport)
    if status >= 400:
        raise StepError(
            f"HTTP {status} from the agent gateway for target {target}: {text[:400]}",
            remedy=(
                "Check that the target exists and is READY, that the orchestrator's role "
                "allows the invoke action on the agent gateway's ARN, and that the target "
                "allowlists traceparent in metadataConfiguration.allowedRequestHeaders — "
                "without it the hop works and the traces stay unlinked."
            ),
            code="agent_gateway_http_error",
        )
    return {"transport": TRANSPORT_GATEWAY, "target": target, "url": url,
            "result": _read_text(text)}


def validated_transport(value) -> str:
    """``"runtime"`` or ``"gateway"``, from a payload key that arrived over the network."""
    requested = str(value or TRANSPORT_RUNTIME).strip() or TRANSPORT_RUNTIME
    if requested not in TRANSPORTS:
        raise StepError(
            f"transport {requested!r} is not one this fleet has; the two are "
            f"{', '.join(TRANSPORTS)}.",
            remedy="The applied transport is echoed in every turn result.",
            code="transport_invalid",
        )
    return requested


def _read_response(answer) -> dict:
    """The specialist's structured answer out of an ``InvokeAgentRuntime`` response."""
    body = answer.get("response") if isinstance(answer, dict) else None
    if body is None:
        return {}
    raw = body.read() if hasattr(body, "read") else body
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return _read_text(raw)


def _read_text(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"text": text[:4000]}
    return parsed if isinstance(parsed, dict) else {"result": parsed}
