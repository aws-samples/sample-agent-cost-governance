"""Turning a botocore error into something an operator can act on.

Every agent hits the same handful of failures, and each of them has one correct remedy that
is not obvious from the service's own message. The expensive one is first: a cross-region
inference profile call is authorized against **both** the profile ARN and the foundation
model ARN it routes to, so a role holding only the profile ARN fails with a message that
reads like a model-access problem and is not one. That single row is the most common "it
worked in the console and not in my agent" failure in this space.

What this module deliberately does **not** say: that a model needs to be enabled or
requested. Serverless foundation models enable themselves on first invocation in commercial
regions, so a refused model call is an authorization, model-id or region-routing failure —
and telling an operator to go and request access sends them to a page that will not help.
"""

from __future__ import annotations

from agents.common.steps import StepError

MODEL_DOUBLE_ARN_REMEDY = (
    "A call through a cross-region inference profile is authorized against BOTH the "
    "inference-profile ARN and the foundation-model ARN the profile routes to. Check that "
    "the runtime's execution role allows bedrock:InvokeModel on both; stack "
    "40-agent-roles.yaml grants them together for exactly this reason."
)

GATEWAY_FORBIDDEN_REMEDY = (
    "The gateway refused this caller. Only market_data may invoke the tool gateway and only "
    "the orchestrator may invoke the agent gateway, each by an invoke action on that "
    "gateway's ARN in its execution role."
)


def translate(exc, *, context: str = "") -> StepError:
    """A ``StepError`` for any exception a primitive call can raise."""
    from botocore.exceptions import ClientError, EndpointConnectionError

    where = f" during {context}" if context else ""

    if isinstance(exc, EndpointConnectionError):
        return StepError(
            f"the endpoint could not be reached{where}: {exc}",
            remedy=(
                "The SDK's resolved endpoint is wrong for this stage. Set the service's own "
                "AWS_ENDPOINT_URL_<SERVICE> variable on the runtime; no code here takes an "
                "endpoint argument, which is what keeps endpoint selection the SDK's job."
            ),
            code="endpoint_unreachable",
        )

    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        code = error.get("Code", "Unknown")
        message = error.get("Message", str(exc))
        lowered = message.lower()
        request_id = (exc.response.get("ResponseMetadata") or {}).get("RequestId", "")

        if code in ("AccessDeniedException", "AccessDenied"):
            if "model" in lowered or "inference profile" in lowered or "bedrock:" in lowered:
                return StepError(f"Bedrock refused the model call{where}: {message}",
                                 remedy=MODEL_DOUBLE_ARN_REMEDY,
                                 code="model_access_denied")
            if "gateway" in lowered:
                return StepError(f"the gateway refused the call{where}: {message}",
                                 remedy=GATEWAY_FORBIDDEN_REMEDY,
                                 code="gateway_access_denied")
            return StepError(
                f"access denied{where}: {message}",
                remedy=(
                    "The action this step calls is missing from the runtime's execution "
                    "role. `python -m deploy preflight` prints the role's effective "
                    f"permissions per primitive. Request id: {request_id or 'unavailable'}."
                ),
                code="access_denied",
            )

        if code == "ThrottlingException":
            return StepError(
                f"the service throttled this call{where}: {message}",
                remedy=(
                    "botocore's adaptive retry mode has already retried. The attempt count "
                    "is reported per turn, which is what S6 reads."
                ),
                code="throttled",
            )

        if code == "ValidationException":
            if "session" in lowered:
                return StepError(
                    f"the service rejected the session id{where}: {message}",
                    remedy=(
                        "runtimeSessionId must be 33..256 characters. This should be "
                        "unreachable: validated_session_id runs before the request is built."
                    ),
                    code="session_id_rejected",
                )
            if "model" in lowered:
                return StepError(
                    f"the model id was rejected{where}: {message}",
                    remedy=(
                        "Check that the id in [model].primary exists and is invocable in "
                        "this region, then redeploy the runtimes so the variable changes."
                    ),
                    code="model_invalid",
                )
            return StepError(f"the service rejected a parameter{where}: {message}",
                             remedy="The member the service named is the one to fix.",
                             code="validation_error")

        if code == "ResourceNotFoundException":
            return StepError(
                f"the resource does not exist{where}: {message}",
                remedy=(
                    "The id came from the runtime's environment, so it is the deployer's "
                    "record that is stale: re-run `python -m deploy apply` and compare the "
                    "manifest with the account."
                ),
                code="resource_not_found",
            )

        return StepError(f"{code}{where}: {message}", remedy="", code=code)

    return StepError(f"{type(exc).__name__}{where}: {exc}", remedy="",
                     code=type(exc).__name__)
