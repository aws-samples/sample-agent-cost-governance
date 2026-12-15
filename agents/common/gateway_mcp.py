"""The SigV4 MCP client for a **gateway URL**: ``tools/list`` and ``tools/call``.

This is one of the two transports in this image, and it is deliberately its own module. A
gateway is reached by signing an HTTPS POST with the container's own credentials; a
specialist runtime is reached with ``invoke_agent_runtime`` through boto3. Those are
different wire protocols with different failure modes, and a single module called "gateway"
that did both is what made the previous shape hard to read. ``runtime_invoke`` is the other
one, and it reuses the JSON-RPC envelope and the signer from here rather than restating
them.

Both gateways are created with ``authorizerType = "AWS_IAM"``, so there is no token
plumbing at all: the microVM already holds credentials, and SigV4 is the mechanism AWS
service-to-service calls use. ``market_data`` is the only role that may call the tool
gateway and the orchestrator the only one that may call the agent gateway, enforced in IAM
rather than here.

**The tool name is resolved, never assumed.** A gateway namespaces the tool names it
publishes per target, and the target names are dash forms with no underscores, so calling
``tools/call`` with ``"edgar_filings"`` because that is what the schema file is called would
be a tool-not-found on every turn. ``resolve_tool_name`` matches what ``tools/list``
actually returned.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from agents.common import contract, mcp_protocol
from agents.common.steps import StepError

# The MCP revision this client speaks is **resolved**, not spelled here: see
# ``agents/common/mcp_protocol.py``, which sends the preferred revision, negotiates down on
# a `-32600` refusal and remembers the answer for the process. A constant in this position
# is what made every tool call in a pre-production fleet fail — the gateway accepted only an
# older revision — while the test asserting the header carried the constant stayed green.

MCP_CONTENT_TYPE = "application/json"
# Streamable-HTTP MCP answers either with JSON or with an SSE stream, and the server picks
# based on what the client said it accepts, so both are offered.
MCP_ACCEPT = "application/json, text/event-stream"

PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
SESSION_ID_HEADER = "Mcp-Session-Id"

# The service the gateway's SigV4 signature is scoped to.
SIGNING_SERVICE = "bedrock-agentcore"

# A gateway publishes `<target-name>___<tool-name>`. The separator is the gateway's, not
# ours, which is why resolution falls back to a suffix match rather than assuming it.
GATEWAY_TOOL_SEPARATOR = "___"

REQUEST_TIMEOUT_SECONDS = 60

# Every URL this module signs must be https. A gateway's own `gatewayUrl` always is, so the
# check is about the configuration seam: the URL reaches the container as an environment
# variable, and a plain-http value would put the SigV4 Authorization header, the task text
# and the tenant and user ids on the wire in clear.
HTTPS_SCHEME = "https://"


def mcp_request(method: str, params: dict = None, request_id: int = 1) -> dict:
    """One JSON-RPC 2.0 request, which is what an MCP call is on the wire."""
    request = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        request["params"] = params
    return request


# The code a transport-level failure carries. ``oauth_invoke`` recognises it and restates
# the failure in its own terms, so both senders raise one kind of error from one socket.
UNREACHABLE_CODE = "gateway_unreachable"


def urllib_exchange(url: str, body: bytes, headers: dict) -> tuple:
    """POST and return ``(status, text, response headers)``. The one socket in this image.

    The third element exists for the OAuth invoke path in ``oauth_invoke``, whose error
    contract names ``www-authenticate`` and ``x-amzn-requestid``: a refusal at a JWT edge is
    diagnosable only from the headers, and a 403 with no request id has cost this project
    days. ``urllib_transport`` below drops it, because the gateway's JSON-RPC errors carry
    their cause in the body and its two callers unpack two values.

    One implementation rather than two, so a timeout, a redirect or a TLS failure behaves
    the same way whichever credential the caller used. The signature is deliberately the
    same three positional arguments as ``urllib_transport``, so one substitute function in a
    test can stand in for either seam.
    """
    if urllib.parse.urlsplit(url).scheme != "https":
        raise StepError(f"Refusing to call a non-https URL: {url}", code=UNREACHABLE_CODE)
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        # Scheme is pinned to https above, so file: and custom schemes cannot reach urlopen.
        with urllib.request.urlopen(  # nosec B310
                request, timeout=REQUEST_TIMEOUT_SECONDS) as answer:
            return (answer.status, answer.read().decode("utf-8", "replace"),
                    dict(answer.headers))
    except urllib.error.HTTPError as exc:
        return (exc.code, exc.read()[:4000].decode("utf-8", "replace"),
                dict(exc.headers or {}))
    except urllib.error.URLError as exc:
        raise StepError(
            f"{url} could not be reached: {exc.reason}",
            remedy=(
                "Check the gateway URL the deployer set on this runtime and that the "
                "gateway is READY. A VPC-mode runtime also needs a route to it."
            ),
            code=UNREACHABLE_CODE,
        ) from None


def urllib_transport(url: str, body: bytes, headers: dict) -> tuple:
    """POST and return ``(status, text)``, which is what the gateway callers unpack."""
    status, text, _headers = urllib_exchange(url, body, headers)
    return status, text


TRANSPORT = urllib_transport


def require_https(url: str) -> str:
    """The URL, or a step error. Checked **before** anything is signed or sent.

    Signing first and checking later would be the wrong order: the signature, the task text
    and the ids are already in the request by then, and the remedy an operator needs names
    the variable the bad URL came from rather than the socket that carried it.
    """
    if (url or "").startswith(HTTPS_SCHEME):
        return url
    raise StepError(
        f"{url or '(empty)'} is not an https URL, so nothing was signed or sent.",
        remedy=(
            "A gateway's own gatewayUrl is https, and the deployer writes it onto the "
            f"runtime unchanged, so this means {contract.ENV_TOOL_GATEWAY_URL} or "
            f"{contract.ENV_AGENT_GATEWAY_URL} was overridden by hand. Over plain http the "
            "SigV4 Authorization header, the task text and the tenant and user ids would "
            "travel in clear."
        ),
        code="gateway_url_not_https",
    )


def signed_post(url: str, payload: dict, *, credentials, region: str,
                headers: dict = None, transport=None) -> tuple:
    """SigV4-sign a JSON POST with the container's own credentials and send it.

    Shared with ``runtime_invoke``'s gateway arm, because the signature and the error
    translation are identical for an MCP call and for a path-based runtime invocation —
    only the URL and the body differ.
    """
    url = require_https(url)
    body = json.dumps(payload).encode("utf-8")
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    if credentials is None:
        raise StepError(
            "no credentials are available inside the runtime, so the call cannot be signed.",
            remedy=(
                "The execution role supplies them. Check the runtime's role trust policy; "
                "no profile is ever named, because there is no profile inside a microVM."
            ),
            code="no_credentials",
        )
    outgoing = {"Content-Type": MCP_CONTENT_TYPE, "Accept": MCP_ACCEPT, **(headers or {})}
    request = AWSRequest(method="POST", url=url, data=body, headers=outgoing)
    SigV4Auth(credentials, SIGNING_SERVICE, region).add_auth(request)
    call = transport or TRANSPORT
    return call(url, body, dict(request.headers))


def _version_refusal(text: str) -> dict:
    """The gateway's error object when it refused our MCP revision, else ``{}``.

    Read **before** :func:`_parse`, because the refusal arrives as HTTP 400 and `_parse`
    turns any 4xx into a step error naming the status rather than the negotiation that would
    fix it. A body that is not a JSON-RPC error at all is not a refusal and falls straight
    through to that path, which is where a 403 and a malformed answer still belong.
    """
    try:
        body = _first_json_object(text)
    except StepError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    return error if mcp_protocol.refuses_version(error) else {}


def _exchange(url: str, payload: dict, *, credentials, region: str, headers=None,
              transport=None) -> tuple:
    """One MCP exchange, with the revision negotiated once if the gateway refuses ours.

    Every gateway call goes through here, so the revision negotiated by the first
    ``tools/list`` of a microVM is the revision every later ``tools/call`` sends directly:
    the extra round trip is paid once per process, not once per call.
    """
    base = dict(headers or {})

    def send(revision: str) -> tuple:
        return signed_post(url, payload, credentials=credentials, region=region,
                           headers={**base, PROTOCOL_VERSION_HEADER: revision},
                           transport=transport)

    requested = mcp_protocol.version()
    status, text = send(requested)
    refusal = _version_refusal(text)
    if not refusal:
        return status, text
    chosen = mcp_protocol.negotiate(refusal, requested=requested, peer=url)
    status, text = send(chosen)
    if _version_refusal(text):
        raise StepError(
            f"{url} refused MCP revision {chosen!r}, which it had just advertised as one it "
            f"accepts.",
            remedy=(
                "The revision is deliberately not negotiated a second time: two refusals in "
                "one exchange mean the gateway's supported list and its behaviour disagree, "
                "which is a gateway-side defect to report rather than something a client "
                "can retry around."
            ),
            code="mcp_protocol_not_negotiable",
        )
    return status, text


def _parse(url: str, status: int, text: str) -> dict:
    """The JSON-RPC result, or a step error carrying what the gateway actually said."""
    if status >= 400:
        raise StepError(
            f"HTTP {status} from {url}: {text[:400]}",
            remedy=(
                "A 403 here is an authorization failure on the invoke action for this "
                "gateway's ARN, held by market_data for the tool gateway and by the "
                "orchestrator for the agent gateway."
            ),
            code="gateway_http_error",
        )
    body = _first_json_object(text)
    if "error" in body:
        detail = body["error"]
        raise StepError(
            f"the gateway returned a JSON-RPC error: {detail}",
            remedy="The method and the tool name are the two things to check first.",
            code="mcp_error",
        )
    return body.get("result", {})


def _first_json_object(text: str) -> dict:
    """Parse a JSON body, or the first ``data:`` event of an SSE stream.

    Both are legal answers to a streamable-HTTP MCP request, and which one arrives is the
    server's choice, so the client reads either rather than demanding one.
    """
    stripped = (text or "").strip()
    if stripped.startswith("{"):
        try:
            return json.loads(stripped)
        except ValueError as exc:
            raise StepError(f"the gateway's answer was not JSON: {exc}",
                            code="mcp_unparseable") from None
    for line in stripped.splitlines():
        if line.startswith("data:"):
            try:
                return json.loads(line[len("data:"):].strip())
            except ValueError:
                continue
    raise StepError(
        f"the gateway's answer carried no JSON-RPC object: {stripped[:200]}",
        code="mcp_unparseable",
    )


def list_tools(gateway_url: str, *, credentials, region: str, request_id: int = 1,
               transport=None) -> list:
    """The tools this gateway publishes, as ``tools/list`` returns them."""
    status, text = _exchange(gateway_url, mcp_request("tools/list", {}, request_id),
                             credentials=credentials, region=region, transport=transport)
    return _parse(gateway_url, status, text).get("tools", [])


def call_tool(gateway_url: str, name: str, arguments: dict, *, credentials, region: str,
              session_id: str = "", request_id: int = 1, transport=None) -> dict:
    """One ``tools/call``. ``name`` must be a name ``tools/list`` returned."""
    headers = {SESSION_ID_HEADER: session_id} if session_id else {}
    status, text = _exchange(
        gateway_url,
        mcp_request("tools/call", {"name": name, "arguments": arguments}, request_id),
        credentials=credentials, region=region, headers=headers, transport=transport)
    return _parse(gateway_url, status, text)


def published_names(tools) -> list:
    return [tool.get("name", "") for tool in tools if tool.get("name")]


def resolve_tool_name(wanted: str, tools) -> str:
    """The published name for a tool, by exact match and then by suffix match.

    A gateway namespaces published names per target — ``finres-edgar-filings___edgar_filings``
    — so binding to the schema's own name works only by luck. Exact first, then the suffix
    after the gateway's separator, then an error naming both the tool and everything the
    gateway did publish, because "tool not found" with no list is the least useful message
    in this system.
    """
    names = published_names(tools)
    if wanted in names:
        return wanted
    for name in names:
        if name.split(GATEWAY_TOOL_SEPARATOR)[-1] == wanted:
            return name
    raise StepError(
        f"the gateway publishes no tool for {wanted!r}. It published: "
        f"{', '.join(names) or '(nothing)'}.",
        remedy=(
            "A target can report READY and publish nothing, in which case delete and "
            "recreate it rather than investigating IAM. Otherwise the target's tool schema "
            "names a different tool than this agent asked for."
        ),
        code="tool_not_published",
    )
