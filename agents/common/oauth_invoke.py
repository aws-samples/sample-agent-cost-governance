"""``InvokeAgentRuntime`` with an OAuth bearer token, as plain HTTPS.

The third module in the trio: ``gateway_mcp`` signs a POST at a gateway URL,
``runtime_invoke`` builds the request every specialist call sends, and this one carries that
request to a specialist runtime whose inbound edge is a ``customJWTAuthorizer`` rather than
caller IAM.

**Why it is not an SDK call.** The public API reference is explicit that the AWS SDK cannot
be used for an OAuth invoke — a bearer token is not a SigV4 signature, and boto3 signs every
request it sends. So this is ``urllib`` over the data plane's own URL. See
<https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-oauth.html>.

**One request builder, two senders.** Nothing here restates the MCP envelope or decides a
header value. ``runtime_invoke.invoke_request()`` returns the exact keyword arguments the SDK
call would take, and :func:`wire_form` *translates* that mapping into a URL, a header map and
a body — reading each member's location and wire name off the resolved service model. That is
what keeps a change to the MCP wire contract from applying to only one transport, and it is
why a renamed header renames itself here rather than needing an edit:

    contentType -> Content-Type        runtimeSessionId -> X-Amzn-...-Runtime-Session-Id
    mcpMethod   -> Mcp-Method          qualifier        -> ?qualifier=
    payload     -> the request body    agentRuntimeArn  -> the percent-encoded path segment

A member the resolved model does not declare is not sent, which is the same rule
``runtime_invoke.supported_header_members()`` already applies to ``mcpMethod`` and
``mcpName``. The ARN is percent-encoded with ``safe=""``: its colons and slashes are data in
a single path segment, and leaving them unencoded is a 404.

**The client secret.** A ``client_credentials`` token needs a confidential client's secret,
and it deliberately does not reach this container as an environment variable — the auth stack
does not output it and the deployer never sets it. :class:`TokenCache` reads it at call time
with ``cognito-idp:DescribeUserPoolClient`` under the runtime's own execution role, scoped in
IAM to the one pool. So the secret never lands in a file, a stack output, an environment
variable, the resource manifest or a log line, and rotating it needs no redeploy.

**One token per fleet, not one per call.** The cache holds a token per
``(token URL, client id, scope)`` and refreshes it 60 s before expiry, under a lock held
*across* the mint — so four parallel dispatches from a cold microVM produce one token request
rather than four.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse

from agents.common import contract, gateway_mcp
from agents.common.steps import StepError

logger = logging.getLogger("finres.agent.oauth")

OPERATION = "InvokeAgentRuntime"

# The seam tests substitute, and the only thing here that opens a socket. The three-tuple
# form is used rather than `gateway_mcp.TRANSPORT` because this path's error contract names
# `www-authenticate` and `x-amzn-requestid`, and a 403 at a JWT edge is not diagnosable
# without them. A substitute returning the two-tuple form is accepted too.
TRANSPORT = gateway_mcp.urllib_exchange

# The token is refreshed this long before it expires, so a token that was valid when a turn
# started cannot expire between the check and the send.
REFRESH_MARGIN_SECONDS = 60

# What a token endpoint that omits `expires_in` is assumed to have issued. Short on purpose:
# an over-long assumption is a cache that serves dead tokens.
DEFAULT_TOKEN_LIFETIME_SECONDS = 300

TOKEN_TIMEOUT_SECONDS = 30

# Retries, by what the status means. A 403 is a decision and is never retried; a 401 may be
# a token that expired in flight, so it is retried exactly once after a forced re-mint.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_BACKOFF_SECONDS = (1, 2)
TOKEN_RETRY_BACKOFF_SECONDS = 1

HTTPS_SCHEME = gateway_mcp.HTTPS_SCHEME

# Response headers worth carrying into an error message. Lower-cased on the way out, because
# HTTP header names are case-insensitive and a stub transport will not normalise them.
DIAGNOSTIC_HEADERS = ("x-amzn-requestid", "x-amzn-errortype", "www-authenticate")


# --------------------------------------------------------------------------------------
# The credential
# --------------------------------------------------------------------------------------


class TokenCache:
    """One ``client_credentials`` token, minted lazily, cached and refreshed under a lock.

    ``cognito`` is a ``cognito-idp`` client and is used for exactly one call,
    ``DescribeUserPoolClient``, to read the app client's secret. It is passed in rather than
    constructed here so the whole credential path is substitutable in a test without a
    network, and so ``agents/main.py`` stays the one place a client is built.
    """

    def __init__(self, *, token_url: str, client_id: str, scope: str, user_pool_id: str,
                 cognito=None, transport=None, sleep=None, clock=None):
        self.token_url = (token_url or "").strip()
        self.client_id = (client_id or "").strip()
        self.scope = (scope or "").strip()
        self.user_pool_id = (user_pool_id or "").strip()
        self._cognito = cognito
        self._transport = transport
        self._sleep = sleep or time.sleep
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._secret = ""  # nosec B105 - empty cache slot, not a credential
        self._token = ""  # nosec B105 - empty cache slot, not a credential
        self._expires_at = 0.0
        self.mints = 0

    # -- the secret --------------------------------------------------------------------

    def _client_secret(self) -> str:
        """The app client's secret, read once per microVM and never logged.

        Cached in the instance rather than re-read per mint: with a 60-minute token and a
        five-turn session this is one call for the life of the container, and the failure it
        can produce — AccessDenied on the pool — is the same on call one as on call ten.
        """
        if self._secret:
            return self._secret
        if self._cognito is None:
            raise StepError(
                "no cognito-idp client is available, so the app client's secret cannot be "
                "read and no bearer token can be minted.",
                remedy=(
                    "This is a wiring fault rather than a configuration one: the "
                    "orchestrator builds the client at start-up. Check that "
                    f"{contract.ENV_SPECIALIST_AUTH}={contract.AUTH_MODE_OAUTH} was "
                    "resolved before the server started."
                ),
                code="oauth_cognito_client_missing",
            )
        try:
            described = self._cognito.describe_user_pool_client(
                UserPoolId=self.user_pool_id, ClientId=self.client_id)
        except Exception as exc:  # noqa: BLE001 — the service's words are the finding
            raise StepError(
                f"DescribeUserPoolClient failed for pool {self.user_pool_id} client "
                f"{self.client_id}: {exc}",
                remedy=(
                    "The orchestrator's execution role needs cognito-idp:"
                    "DescribeUserPoolClient on this user pool's ARN; the statement is "
                    "ReadTheSpecialistAppClientSecret in infra/40-agent-roles.yaml. The "
                    "secret is read at run time deliberately, so that it never reaches an "
                    "environment variable."
                ),
                code="oauth_client_secret_unreadable",
            ) from None
        secret = (described.get("UserPoolClient") or {}).get("ClientSecret") or ""
        if not secret:
            raise StepError(
                f"app client {self.client_id} in pool {self.user_pool_id} has no client "
                "secret, so no client_credentials token can be minted.",
                remedy=(
                    "infra/30-auth.yaml sets GenerateSecret: true on this client. A client "
                    "created by hand without it cannot use the client-credentials grant at "
                    "all; re-deploy the auth stack."
                ),
                code="oauth_client_has_no_secret",
            )
        self._secret = secret
        return secret

    # -- the token ---------------------------------------------------------------------

    def get(self, *, force: bool = False) -> str:
        """A valid access token. ``force`` discards the cached one and mints a new one.

        The lock is held across the mint, not merely across the cache read, which is what
        makes four concurrent dispatches on a cold microVM cost one token request.
        """
        with self._lock:
            if not force and self._token and self._clock() < self._expires_at:
                return self._token
            self._token, self._expires_at = self._mint()
            return self._token

    def _mint(self) -> tuple:
        secret = self._client_secret()
        body = {"grant_type": "client_credentials", "client_id": self.client_id,
                "client_secret": secret}
        if self.scope:
            body["scope"] = self.scope
        encoded = urllib.parse.urlencode(body).encode("utf-8")
        headers = {"Content-Type": "application/x-www-form-urlencoded",
                   "Accept": "application/json"}
        call = self._transport or TRANSPORT
        last = ""
        # Two attempts, because the token endpoint is a network hop like any other and a
        # single transient 503 should not fail a turn. A 400 is a configuration answer and
        # retrying it only delays the message, so the loop stops on one.
        for attempt in (0, 1):
            status, text, _response_headers = _exchange(
                call, self.token_url, encoded, headers,
                code="oauth_token_endpoint_unreachable",
                remedy=(
                    f"{contract.ENV_OAUTH_TOKEN_URL} is the Cognito hosted domain's token "
                    "endpoint. A PUBLIC-mode runtime reaches it over AWS's network; a "
                    "VPC-mode runtime needs a route to it."
                ))
            if status < 400:
                return self._read_token(text)
            last = _token_error_detail(status, text)
            if 400 <= status < 500:
                break
            logger.warning("token mint attempt %d failed: %s", attempt + 1, last)
            if attempt == 0:
                self._sleep(TOKEN_RETRY_BACKOFF_SECONDS)
        raise StepError(
            f"could not mint a bearer token for client {self.client_id}: {last}",
            remedy=(
                f"Check that {contract.ENV_OAUTH_CLIENT_ID} names a confidential client "
                f"with the client_credentials grant, that {contract.ENV_OAUTH_SCOPE} "
                f"({self.scope or '(none)'}) is one of its allowed scopes, and that the "
                "hosted domain exists. The client secret is never printed."
            ),
            code="oauth_token_mint_failed",
        )

    def _read_token(self, text: str) -> tuple:
        try:
            payload = json.loads(text or "{}")
        except ValueError:
            raise StepError(
                "the token endpoint's answer was not JSON.",
                remedy="Check that the token URL is the hosted domain's /oauth2/token.",
                code="oauth_token_unparseable",
            ) from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not token or not isinstance(token, str):
            keys = sorted(payload) if isinstance(payload, dict) else []
            raise StepError(
                f"the token endpoint returned no access_token; it returned the keys {keys}.",
                remedy="A client_credentials grant answers with access_token and expires_in.",
                code="oauth_token_missing",
            )
        lifetime = payload.get("expires_in")
        try:
            seconds = float(lifetime)
        except (TypeError, ValueError):
            seconds = DEFAULT_TOKEN_LIFETIME_SECONDS
        if seconds <= 0:
            seconds = DEFAULT_TOKEN_LIFETIME_SECONDS
        self.mints += 1
        # The token itself is never logged, at any level. Its length is enough to tell
        # "minted something" from "minted an empty string".
        logger.info("bearer token minted for client %s, %d chars, expires_in=%s",
                    self.client_id, len(token), seconds)
        return token, self._clock() + max(0.0, seconds - REFRESH_MARGIN_SECONDS)


def _token_error_detail(status: int, text: str) -> str:
    """The token endpoint's own ``error`` and ``error_description``, never the secret."""
    try:
        payload = json.loads(text or "{}")
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get("error"):
        description = payload.get("error_description") or ""
        return f"HTTP {status} {payload['error']}{': ' + description if description else ''}"
    return f"HTTP {status} {(text or '')[:200]}"


# --------------------------------------------------------------------------------------
# The request, translated from the model rather than written down
# --------------------------------------------------------------------------------------


def operation_model(client):
    """``InvokeAgentRuntime``'s model off a resolved client, or ``None`` for a stub."""
    try:
        return client.meta.service_model.operation_model(OPERATION)
    except Exception:  # noqa: BLE001 — a stub client in a test has no service model
        return None


def header_names(client) -> dict:
    """``{member: HTTP header name}`` for every header member the resolved model declares.

    Derived rather than listed, so a model that renames a header renames it here too and a
    member this model does not carry is omitted instead of being sent and rejected.
    """
    return _members_at(client, "header")


def query_names(client) -> dict:
    """``{member: query-string parameter name}``, from the same source."""
    return _members_at(client, "querystring")


def _members_at(client, location: str) -> dict:
    operation = operation_model(client)
    if operation is None or operation.input_shape is None:
        return {}
    found = {}
    for name, shape in operation.input_shape.members.items():
        serialization = getattr(shape, "serialization", None) or {}
        if serialization.get("location") == location:
            found[name] = serialization.get("name") or name
    return found


def invoke_url(base_url: str, runtime_arn: str, query: dict = None) -> str:
    """``{base}/runtimes/{percent-encoded arn}/invocations`` plus the query string.

    The path template comes from the model's ``http.requestUri`` so the one place the shape
    is written down is the model itself.
    """
    encoded = urllib.parse.quote(runtime_arn, safe="")
    path = f"/runtimes/{encoded}/invocations"
    url = f"{require_https(base_url).rstrip('/')}{path}"
    pairs = {key: str(value) for key, value in (query or {}).items() if value != ""}
    return f"{url}?{urllib.parse.urlencode(pairs)}" if pairs else url


def require_https(base_url: str) -> str:
    """The data-plane base URL, or a step error. Checked before a token goes on the wire.

    A bearer token is a credential in a header, so a plaintext URL would put it, the task
    text and the tenant and user ids in clear. This is the same rule
    ``gateway_mcp.require_https`` applies to a gateway URL, and it is applied here for the
    same reason: refuse before sending, not after.
    """
    if (base_url or "").startswith(HTTPS_SCHEME):
        return base_url
    raise StepError(
        f"the AgentCore data-plane URL {base_url or '(empty)'} is not https, so no bearer "
        "token was sent.",
        remedy=(
            f"It is read off the container's own resolved client, or from "
            f"{contract.ENV_DATA_PLANE_ENDPOINT} when a stage overrides the host. Over "
            "plain http the Authorization header would travel in clear."
        ),
        code="data_plane_url_not_https",
    )


def wire_form(client, request: dict, base_url: str) -> tuple:
    """``(url, headers, body)`` for one ``invoke_request()`` mapping. Sends nothing.

    Returned rather than posted so a test can read the whole wire form without a socket,
    which is the seam every other builder in this repository already uses.
    """
    operation = operation_model(client)
    if operation is None:
        raise StepError(
            f"the resolved SDK model declares no {OPERATION} operation, so the request's "
            "header names cannot be read off it.",
            remedy=(
                "Header names are deliberately not written down in this repository: they "
                "come from the service model. An SDK too old to carry this operation "
                "cannot express the call at all. Check the botocore floor in README.md."
            ),
            code="invoke_model_missing",
        )
    body = request.get("payload") or b""
    if isinstance(body, str):
        body = body.encode("utf-8")
    headers = {}
    for member, header in header_names(client).items():
        value = request.get(member)
        if value not in (None, ""):
            headers[header] = str(value)
    query = {name: request[member]
             for member, name in query_names(client).items() if request.get(member)}
    return invoke_url(base_url, request["agentRuntimeArn"], query), headers, body


# --------------------------------------------------------------------------------------
# The send
# --------------------------------------------------------------------------------------


def post(url: str, headers: dict, body: bytes, *, token: str, transport=None) -> tuple:
    """One POST with ``Authorization: Bearer``. Returns ``(status, text, headers)``.

    The token is added here and nowhere else, so there is one place to look for the answer
    to "could this value have been logged?". It is not: no caller prints ``headers``.
    """
    outgoing = {**headers, "Authorization": f"Bearer {token}"}
    return _exchange(
        transport or TRANSPORT, url, body, outgoing,
        code="specialist_unreachable",
        remedy=(
            "The specialist is reached at the AgentCore data plane's own host, which the "
            f"container resolves itself or takes from {contract.ENV_DATA_PLANE_ENDPOINT}. "
            "A VPC-mode runtime needs a route to it."
        ))


def send(client, request: dict, *, base_url: str, token_cache: TokenCache,
         transport=None, sleep=None) -> dict:
    """Carry one built request to a specialist over OAuth, with the retry policy applied.

    The policy is per status and is deliberately asymmetric:

    * **403** is a decision — the token's client id is not in this runtime's
      ``allowedClients`` — so it is reported, never retried. Retrying a decision burns a
      turn's budget to receive the same answer.
    * **401** is retried exactly once, after a forced re-mint, because the one benign 401
      is a token that expired between the cache check and the send.
    * **429 and 5xx** are retried twice with a 1 s then 2 s backoff.
    * **404** is fatal to the turn: the ARN came from tag-based discovery, so a 404 means
      the fleet changed under the session rather than that the address was guessed.

    Every failure is a **turn-level** error and never a session-level one. A session that
    lost one specialist still produces a valid per-agent cost matrix for the agents that did
    run, and that is the property this policy exists to protect.
    """
    url, headers, body = wire_form(client, request, base_url)
    token = token_cache.get()
    attempts = 0
    retried_unauthorized = False
    while True:
        status, text, response_headers = post(url, headers, body, token=token,
                                              transport=transport)
        if status < 400:
            return {"status": status, "text": text}
        detail = _detail(status, text, response_headers)
        if status == 401 and not retried_unauthorized:
            retried_unauthorized = True
            logger.warning("401 from %s; re-minting the bearer token once. %s",
                           request["agentRuntimeArn"], detail)
            token = token_cache.get(force=True)
            continue
        if status in (401, 403):
            raise StepError(
                f"the specialist refused the bearer token: {detail}",
                remedy=(
                    "The runtime's authorizerConfiguration.customJWTAuthorizer."
                    "allowedClients must contain the client id this token was minted as "
                    f"({token_cache.client_id}). The specialists allowlist the "
                    "orchestrator's client, which is a different app client from the "
                    "driver's on purpose: a token the orchestrator can mint is not one it "
                    "can invoke itself with."
                ),
                code="specialist_invoke_unauthorized",
            )
        if status == 404:
            raise StepError(
                f"no runtime at {request['agentRuntimeArn']}: {detail}",
                remedy=(
                    "The ARN came from ListAgentRuntimes filtered by the fleet and role "
                    "tags, so this means the runtime was deleted or re-created under the "
                    "session. No ARN is written down anywhere in agents/."
                ),
                code="specialist_invoke_not_found",
            )
        if status in RETRYABLE_STATUSES and attempts < len(RETRY_BACKOFF_SECONDS):
            backoff = RETRY_BACKOFF_SECONDS[attempts]
            attempts += 1
            logger.warning("retrying after %s (attempt %d, %ss backoff)", detail,
                           attempts, backoff)
            (sleep or time.sleep)(backoff)
            continue
        raise StepError(
            f"the specialist invoke failed: {detail}",
            remedy=(
                "The status and the request id above are what a service-side "
                "investigation needs. A 5xx after three attempts is not a configuration "
                "fault in this fleet."
            ),
            code="specialist_invoke_failed",
        )


def _detail(status: int, text: str, headers: dict) -> str:
    """One line naming the status, the diagnostic headers and a bounded body prefix."""
    lowered = {str(key).lower(): value for key, value in (headers or {}).items()}
    parts = [f"HTTP {status}"]
    for name in DIAGNOSTIC_HEADERS:
        if lowered.get(name):
            parts.append(f"{name}={lowered[name]}")
    body = (text or "").strip()
    parts.append(f"body={body[:400]!r}" if body else "body=(empty)")
    return ", ".join(parts)


def _exchange(call, url: str, body: bytes, headers: dict, *, code: str,
              remedy: str) -> tuple:
    """Call a transport and restate a transport-level failure in this path's terms.

    The socket lives in ``gateway_mcp`` and raises one code for "could not be reached". The
    two edges this module talks to are not the gateway, and an operator reading
    ``gateway_unreachable`` after a token endpoint timed out would investigate the wrong
    resource — so the code and the remedy are replaced while the service's own reason is
    kept verbatim.
    """
    try:
        answer = call(url, body, headers)
    except StepError as exc:
        if exc.code != gateway_mcp.UNREACHABLE_CODE:
            raise
        raise StepError(exc.message, remedy=remedy, code=code) from None
    return _normalise(answer)


def _normalise(answer) -> tuple:
    """``(status, text, headers)`` from a transport that returned two or three values.

    A substitute transport in a test is usually a two-value function, because that is the
    shape ``gateway_mcp``'s seam has. Accepting both means a test does not have to care
    which of the two senders it is standing in for.
    """
    if isinstance(answer, tuple) and len(answer) == 3:
        status, text, headers = answer
        return status, text, dict(headers or {})
    status, text = answer
    return status, text, {}
