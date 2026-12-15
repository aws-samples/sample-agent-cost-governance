"""Cognito client credentials for whichever inbound edge selects a bearer token.

``infra/30-auth.yaml`` creates the user pool, resource server, machine-to-machine clients and
hosted domain behind a runtime's ``customJWTAuthorizer``. This module turns that stack's
outputs into the values the deployer and the driver need, so no identifier is ever copied by
hand. Both inbound-auth keys default to ``"sigv4"``, so on the default path the stack is not
deployed and nothing here is read: ``deploy/cli.py`` calls these functions only when
``deploy.config.needs_cognito`` reports that an edge selects ``"oauth"``.

**The client secret is deliberately not a stack output.** It is read at run time with
``cognito-idp:DescribeUserPoolClient`` and placed only in this process's environment, so it
never reaches a file, a stack output, the resource manifest or a log line. That behaviour is
carried over verbatim from the proven implementation, including the rule that an environment
variable already set always wins — so a one-off override still works, and these functions
stay safe to call on any non-dry-run path that needs them.

**Two app clients, not one, and the reason is access control rather than tidiness.** The
pool carries the driver's client on scope ``<identifier>/invoke`` and the orchestrator's on
``<identifier>/invoke-specialist``. The orchestrator runtime's ``allowedClients`` holds only
the first; each specialist runtime's holds only the second. That reproduces, at the JWT
layer, the two properties the SigV4 layer gets from IAM and that one shared client would
silently delete:

* the orchestrator cannot invoke **itself** — a token it is able to mint is not in its own
  ``allowedClients``, so the loop is refused at the platform's verifier rather than only by
  the code that reads the attacker-influenced prompt;
* only the orchestrator may invoke a **specialist** — a driver token is not in any
  specialist's allowlist, so routing and the per-agent cost story cannot be bypassed.

The scope strings exist so the two tokens are distinguishable in an access log. They are
**not** the gate: ``allowedClients`` is, because that is what a live 200 proved, while
``allowedScopes``'s any-vs-all semantics are unverified here.
"""

from __future__ import annotations

import os

from agents.common import contract

# Stack output key -> the environment variable it populates.
AUTHORIZER_ENV = {
    "DiscoveryUrl": "FINRES_JWT_DISCOVERY_URL",
    "ClientId": "FINRES_JWT_ALLOWED_CLIENTS",
}

# The **driver's** coordinates: the client it mints its token as to reach the orchestrator.
OAUTH_ENV = {
    "TokenUrl": contract.ENV_OAUTH_TOKEN_URL,
    "ClientId": contract.ENV_OAUTH_CLIENT_ID,
    "AllowedScope": contract.ENV_OAUTH_SCOPE,
}

# The **orchestrator's** coordinates, written onto its runtime by `deploy apply`. Same
# variable names, different outputs: the driver and the orchestrator are two clients of one
# naming convention, so this module stays the single owner of the names while the values
# differ. The user pool id is here and not in OAUTH_ENV because only the orchestrator reads
# a client secret at run time; the driver's secret is wired into the operator's environment.
SPECIALIST_OAUTH_ENV = {
    "TokenUrl": contract.ENV_OAUTH_TOKEN_URL,
    "SpecialistClientId": contract.ENV_OAUTH_CLIENT_ID,
    "SpecialistAllowedScope": contract.ENV_OAUTH_SCOPE,
    "UserPoolId": contract.ENV_OAUTH_USER_POOL_ID,
}

SECRET_ENV = "FINRES_OAUTH_CLIENT_SECRET"  # nosec B105 - env var name, not a secret

# What a caller may print after wiring: the name of the variable, never the value.
SECRET_PLACEHOLDER = "<read at run time with DescribeUserPoolClient; not stored>"  # nosec B105

REQUIRED_OUTPUTS = tuple(sorted(
    set(AUTHORIZER_ENV) | set(OAUTH_ENV) | set(SPECIALIST_OAUTH_ENV) | {"UserPoolId"}))

STACK_MISSING = """
The auth stack {stack!r} does not exist, so the orchestrator runtime has no inbound
authorizer to point at and the driver has no client to mint a token as.

Deploy it (plain CloudFormation, no bootstrap needed):

  python -m deploy apply --config <your config>

or, for that stack alone:

  aws cloudformation deploy --template-file infra/30-auth.yaml \\
    --stack-name {stack} --parameter-overrides NamePrefix=<prefix> \\
    --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset

Underlying error: {error}
""".strip()


class AuthError(RuntimeError):
    """The auth stack could not be read, or it is missing an output."""


def stack_outputs(cloudformation, stack_name: str) -> dict:
    """The auth stack's outputs as ``{OutputKey: OutputValue}``, or an AuthError."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        stacks = cloudformation.describe_stacks(StackName=stack_name)["Stacks"]
    except (ClientError, BotoCoreError) as exc:
        raise AuthError(STACK_MISSING.format(stack=stack_name, error=exc)) from exc
    if not stacks:
        raise AuthError(STACK_MISSING.format(stack=stack_name,
                                             error="describe_stacks returned none"))
    outputs = {output["OutputKey"]: output["OutputValue"]
               for output in stacks[0].get("Outputs", [])}
    missing = sorted(set(REQUIRED_OUTPUTS) - set(outputs))
    if missing:
        raise AuthError(
            f"stack {stack_name!r} is missing the output(s) {missing}. It was probably "
            "deployed from an older template; re-deploy infra/30-auth.yaml."
        )
    return outputs


def client_secret(cognito, user_pool_id: str, client_id: str) -> str:
    """Fetch the app client's secret at run time. Never stored anywhere."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        described = cognito.describe_user_pool_client(UserPoolId=user_pool_id,
                                                      ClientId=client_id)
    except (ClientError, BotoCoreError) as exc:
        raise AuthError(
            f"DescribeUserPoolClient failed for pool {user_pool_id} client {client_id}: "
            f"{exc}"
        ) from exc
    secret = (described.get("UserPoolClient") or {}).get("ClientSecret")
    if not secret:
        raise AuthError(
            f"app client {client_id} in pool {user_pool_id} has no client secret. The "
            "template sets GenerateSecret: true; if this client was created by hand, "
            "re-deploy the stack."
        )
    return secret


def _apply(mapping: dict, outputs: dict, environ=None) -> dict:
    """Set each variable from its output unless it is already set. Returns what changed."""
    env = os.environ if environ is None else environ
    applied = {}
    for output_key, name in mapping.items():
        if env.get(name):
            continue
        value = outputs.get(output_key)
        if value:
            env[name] = value
            applied[name] = value
    return applied


def wire_authorizer(outputs: dict, environ=None) -> dict:
    """Populate the orchestrator authorizer's two values. Returns what it set."""
    return _apply(AUTHORIZER_ENV, outputs, environ)


def wire_oauth(cognito, outputs: dict, environ=None) -> dict:
    """Populate the driver's OAuth values, including the secret, from the stack.

    The returned dict never contains the secret — only the name of the variable it was
    written to — so a caller can print what it wired without leaking anything.
    """
    env = os.environ if environ is None else environ
    applied = _apply(OAUTH_ENV, outputs, environ)
    if not env.get(SECRET_ENV):
        env[SECRET_ENV] = client_secret(cognito, outputs["UserPoolId"],
                                        outputs["ClientId"])
        applied[SECRET_ENV] = SECRET_PLACEHOLDER
    return applied


OIDC_DOCUMENT_SUFFIX = "/.well-known/openid-configuration"


def authorizer_values(outputs: dict) -> tuple:
    """``(discoveryUrl, clientId)`` for the **orchestrator's** ``customJWTAuthorizer``.

    It **fails closed**, and the reason is worth stating: a runtime created with no
    authorizer is authorized by caller IAM alone, so a half-resolved authorizer would
    quietly widen the one edge in this system that crosses in from outside. Better to
    refuse to provision than to provision something more open than intended.
    """
    return _authorizer_values(outputs, "ClientId", "the driver's")


def specialist_authorizer_values(outputs: dict) -> tuple:
    """``(discoveryUrl, clientId)`` for a **specialist's** ``customJWTAuthorizer``.

    The same fail-closed rules on the same discovery document, against the second app
    client. It is a separate function rather than a parameter so that neither caller can
    accidentally pass the other's client id: putting the driver's client on a specialist
    would let any token holder bypass routing, and putting the specialists' client on the
    orchestrator would re-open the self-invocation loop the two clients exist to close.
    """
    return _authorizer_values(outputs, "SpecialistClientId", "the orchestrator's")


def _authorizer_values(outputs: dict, client_key: str, whose: str) -> tuple:
    discovery_url = outputs.get("DiscoveryUrl") or ""
    client_id = outputs.get(client_key) or ""
    if not discovery_url.startswith("https://"):
        raise AuthError(
            f"DiscoveryUrl must be an https URL, not {discovery_url!r}. The runtime's JWT "
            "verifier fetches this document, so a plaintext or empty value is refused "
            "rather than sent."
        )
    if not discovery_url.endswith(OIDC_DOCUMENT_SUFFIX):
        raise AuthError(
            f"DiscoveryUrl must be the full OIDC document, ending {OIDC_DOCUMENT_SUFFIX}, "
            f"not {discovery_url!r}. An issuer URL alone is accepted by the shape and then "
            "fails at verification time, which is the worst place to find out."
        )
    if not client_id:
        raise AuthError(
            f"{client_key} is empty, so {whose} authorizer would allow any client the pool "
            "issues a token to. The allowlist is the point of the authorizer."
        )
    return discovery_url, client_id


def manifest_fields(stack_name: str, outputs: dict) -> dict:
    """The subset of the auth stack's outputs that is safe to record in the manifest."""
    return {
        "stack_name": stack_name,
        "user_pool_id": outputs.get("UserPoolId"),
        "arn": outputs.get("UserPoolArn"),
        "discovery_url": outputs.get("DiscoveryUrl"),
        "token_url": outputs.get("TokenUrl"),
        "client_id": outputs.get("ClientId"),
        "allowed_scope": outputs.get("AllowedScope"),
        # The orchestrator's client, recorded so that "which client is on which runtime's
        # allowlist" is answerable from the manifest rather than from two describe calls.
        "specialist_client_id": outputs.get("SpecialistClientId"),
        "specialist_allowed_scope": outputs.get("SpecialistAllowedScope"),
        "domain": outputs.get("Domain"),
        # Named so that its absence is visible rather than merely true. Neither client's
        # secret is recorded, and neither is read on this path.
        "client_secret": None,
    }
