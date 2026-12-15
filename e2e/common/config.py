"""Span attribute keys, the primitive vocabulary and the session-id bounds for the harness.

This module carries no endpoint hostname, no account id and no stage name. Endpoint
selection is done by the ``AWS_ENDPOINT_URL_*`` environment variables the stage profile
exports (see ``config/README.md``), never by an ``endpoint_url`` argument, and the two
endpoint fields below default to empty, which means "whatever the SDK resolves for the
region".

Everything in the shared vocabulary is re-exported from ``agents.common.contract``, which
owns the single definition. The import direction is one-way: this module reads the
contract, never the other way round, because the container image builds from ``agents/``
alone.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from agents.common import contract

# --------------------------------------------------------------------------------------
# Region and endpoints
# --------------------------------------------------------------------------------------

DEFAULT_REGION = "us-east-1"

# The log group that holds cost-enriched spans. ``aws/spans`` is the correct default:
# CloudWatch creates it when Transaction Search is enabled, and it is where the enriched
# spans are stored (doc 2 L436; doc 1 L296 and L309 aggregate over it).
#
# This previously defaulted to a custom group and carried a comment saying "NEVER
# aws/spans". That was an over-generalisation of one pre-production observation: an
# Ingestion Hub delivery configured with an EMPTY destination fell back to aws/spans
# without enrichment. That is a statement about a misconfigured custom delivery, not about
# aws/spans as a destination — and it was hardened into a validation error that rejected
# the only group the product actually uses.
DEFAULT_LOG_GROUP = "aws/spans"
DEFAULT_LOG_STREAM = "spans"

# Not a span destination: Application Signals writes its own aggregates here, so reading it
# as a span source yields nothing useful. ``aws/spans`` is deliberately NOT in this tuple.
RESERVED_LOG_GROUPS = ("/aws/application-signals/data",)

# --------------------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------------------

# A cross-region inference profile, not a plain regional model id: an on-demand call to
# the regional id is rejected with "Invocation of model ID ... with on-demand throughput
# isn't supported. Retry your request with the ID or ARN of an inference profile".
#
# A profile call is authorized against BOTH the profile ARN and the underlying
# foundation-model ARN of whichever region in the profile serves the request, so an
# execution policy must grant the foundation model with a wildcard in the region field.
DEFAULT_MODEL_ID = contract.DEFAULT_MODEL_PRIMARY

# --------------------------------------------------------------------------------------
# Cost attribute keys
# --------------------------------------------------------------------------------------
#
# The keys the service emits are NOT ``cost.*``-prefixed and are NOT computed here --
# enrichment happens service-side. They are re-exported from the contract so the agent
# inside the container and the assertions outside it cannot disagree about which
# attribute carries cost.
COST_TOTAL_KEY = contract.COST_TOTAL_KEY
COST_CURRENCY_KEY = contract.COST_CURRENCY_KEY

# Cost-governance correlation ids, also owned by the contract.
SESSION_ID_KEY = contract.SESSION_ID_KEY
TENANT_ID_KEY = contract.TENANT_ID_KEY
USER_ID_KEY = contract.USER_ID_KEY

# Driver-only, so it is not part of the shared contract: ``harness.id`` is not an attribute
# a span the service vends ever carries. It is recognised here rather than in the contract
# for that reason.
HARNESS_ID_KEY = "harness.id"

# What the Runtime data plane accepts as a session id, re-exported from the contract:
# ``InvokeAgentRuntimeRequest.runtimeSessionId`` has shape ``SessionType``
# (min 33, max 256), sent in the header below. A shorter id is rejected with a 400 before
# the agent is reached, so the driver generates within these bounds and fails closed
# outside them. The agent validates against the same two constants.
SESSION_ID_MIN_LENGTH = contract.SESSION_ID_MIN_LENGTH
SESSION_ID_MAX_LENGTH = contract.SESSION_ID_MAX_LENGTH

# Resource-level attributes used by universal check #1.
CLOUD_RESOURCE_ID_KEY = contract.CLOUD_RESOURCE_ID_KEY
SERVICE_NAME_KEY = contract.SERVICE_NAME_KEY

# Per-primitive usage attribute prefixes, used to classify a span's primitive when
# ``aws.resource.type`` is absent.
USAGE_ATTR_PREFIX = contract.USAGE_ATTR_PREFIX

# The vocabulary table itself, re-exported so a caller that needs the whole
# toggle -> step -> primitive -> env-var mapping reads one table rather than reassembling
# it from the per-step dictionaries below.
VOCABULARY = contract.VOCABULARY
UNPRICED_PRIMITIVES = contract.UNPRICED_PRIMITIVES

# --------------------------------------------------------------------------------------
# Primitives / session steps
# --------------------------------------------------------------------------------------
#
# The five priced step names come from the contract. ``eval`` does NOT: the contract's
# vocabulary has no evaluation step, because online evaluation is provisioned by the
# deployer and emitted by the service rather than called by an agent. It survives here,
# and only here, because the harness path still drives an agent that has an eval step.
#
# **``STEP_EVAL`` is DECLARED AND UNACTED, deliberately.** Say it here rather than leave a
# reader to find out: no agent reads ``E2E_STEP_EVAL``, and setting it changes nothing.
# Selecting ``eval`` in the driver's ``--primitives`` records the intent in the run
# manifest and nothing else. It is kept rather than deleted because the manifests of past
# runs carry the key and the driver's vocabulary is what reads them back.
#
# Evaluation is service-side and has no step to switch: ``[primitives].evaluation`` in the
# deploy config decides whether the four online evaluation configs exist, the service
# samples ``aws/spans`` on its own schedule, and the results arrive as **log events** in
# ``/aws/bedrock-agentcore/evaluations/results/<config-id>`` rather than as a span in a
# turn. So an evaluation run is confirmed by reading those four groups for the window —
# with an explicit start time, because ``describe-log-groups`` reports ``storedBytes: 0``
# for groups that hold data — and never by watching a step report ``ok``.
STEP_MODEL = contract.STEP_MODEL
STEP_GATEWAY = contract.STEP_GATEWAY
STEP_MEMORY = contract.STEP_MEMORY
STEP_CODE_INTERPRETER = contract.STEP_CODE_INTERPRETER
STEP_BROWSER = contract.STEP_BROWSER
STEP_EVAL = "eval"

ALL_STEPS = (
    STEP_MODEL,
    STEP_GATEWAY,
    STEP_MEMORY,
    STEP_CODE_INTERPRETER,
    STEP_BROWSER,
    STEP_EVAL,
)

# Env var the agent reads to enable or disable each step, and the default each ships with.
# The toggles are not a workaround: S8(a) explicitly requires changing telemetry settings
# one at a time, which means each step has to be switchable on its own.
STEP_ENV_VARS = {
    STEP_MODEL: "E2E_STEP_MODEL",
    STEP_GATEWAY: "E2E_STEP_GATEWAY",
    STEP_MEMORY: "E2E_STEP_MEMORY",
    STEP_CODE_INTERPRETER: "E2E_STEP_CODE_INTERPRETER",
    STEP_BROWSER: "E2E_STEP_BROWSER",
    # Declared and unacted: nothing reads this one. See the STEP_EVAL note above.
    STEP_EVAL: "E2E_STEP_EVAL",
}

STEP_DEFAULTS = {
    STEP_MODEL: True,
    STEP_GATEWAY: True,
    STEP_MEMORY: True,
    STEP_CODE_INTERPRETER: False,
    STEP_BROWSER: False,
    STEP_EVAL: False,
}

# How many priced SERVER spans one enabled step is expected to produce per turn. Used by
# universal check #3/#4 to tell "missing" from "double-counted".
#
# Gateway is 2 because the standard session's step 3 is explicitly two calls (a tool call
# AND a search); Memory is 2 for the same reason (a short-term write AND a long-term
# retrieval). Override per run with the driver's --expected-spans-per-turn flag if a run
# shows a different ratio.
EXPECTED_PRICED_SPANS_PER_TURN = {
    STEP_MODEL: 1,
    STEP_GATEWAY: 2,
    STEP_MEMORY: 2,
    STEP_CODE_INTERPRETER: 1,
    STEP_BROWSER: 1,
    STEP_EVAL: 1,
}

# Steps whose spans are NOT expected to carry ``aws.cost.*`` at all, so they are excluded
# from the "missing priced span" verdict.
UNPRICED_STEPS = frozenset({STEP_EVAL})

_TRUE_VALUES = {"1", "true", "yes", "on", "enabled"}
_FALSE_VALUES = {"0", "false", "no", "off", "disabled", ""}


def env_flag(name: str, default: bool) -> bool:
    """Read a boolean env var. Anything unrecognised is an error, not a silent False."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(
        f"{name}={raw!r} is not a boolean. Use one of {sorted(_TRUE_VALUES)} / "
        f"{sorted(v for v in _FALSE_VALUES if v)}."
    )


def enabled_steps() -> dict:
    """Map every step to True/False from the environment. Never omits a step."""
    return {step: env_flag(STEP_ENV_VARS[step], STEP_DEFAULTS[step]) for step in ALL_STEPS}


# --------------------------------------------------------------------------------------
# Runtime deployment / inbound auth
# --------------------------------------------------------------------------------------

DEFAULT_AGENT_NAME = "costgov_e2e_strands"
DEFAULT_PY_RUNTIME = "PYTHON_3_13"

# Inbound auth mode for the agent runtime. "jwt" is the only accepted value: a runtime
# with NO authorizerConfiguration relies on caller IAM alone, and that posture is not
# reproduced here.
AUTH_MODE_JWT = "jwt"
ACCEPTED_AUTH_MODES = (AUTH_MODE_JWT,)

DISCOVERY_URL_SUFFIX = "/.well-known/openid-configuration"

_PLACEHOLDER_PATTERN = re.compile(
    r"(example\.com|<[^>]+>|changeme|placeholder|your-|TODO|xxxx)", re.IGNORECASE
)


class ConfigError(RuntimeError):
    """A configuration problem the operator must fix before anything can run."""


def _clean(value):
    return value.strip() if isinstance(value, str) else value


def env_str(name: str, default=None, required: bool = False) -> str:
    value = _clean(os.environ.get(name, default))
    if required and not value:
        raise ConfigError(f"{name} is not set. Export it before running (see config/README.md).")
    return value


def env_csv(name: str, default=()) -> tuple:
    raw = os.environ.get(name)
    if raw is None:
        return tuple(default)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def looks_like_placeholder(value: str) -> bool:
    return bool(value) and bool(_PLACEHOLDER_PATTERN.search(value))


@dataclass(frozen=True)
class Endpoints:
    """Where this run reads and writes, resolved from the environment.

    ``agentcore_cp``, ``logs_endpoint`` and ``xray_endpoint`` default to empty, meaning
    the SDK's own resolution for ``region``. A stage that needs different hosts exports
    the ``AWS_ENDPOINT_URL_*`` variables its profile defines; nothing here passes an
    ``endpoint_url`` argument.
    """

    region: str = field(default_factory=lambda: env_str("AWS_REGION", DEFAULT_REGION))
    agentcore_cp: str = field(
        default_factory=lambda: env_str("E2E_AGENTCORE_CP_ENDPOINT", "")
    )
    logs_endpoint: str = field(default_factory=lambda: env_str("E2E_LOGS_ENDPOINT", ""))
    xray_endpoint: str = field(default_factory=lambda: env_str("E2E_XRAY_ENDPOINT", ""))
    log_group: str = field(default_factory=lambda: env_str("E2E_LOG_GROUP", DEFAULT_LOG_GROUP))
    log_stream: str = field(default_factory=lambda: env_str("E2E_LOG_STREAM", DEFAULT_LOG_STREAM))

    def __post_init__(self):
        if self.log_group in RESERVED_LOG_GROUPS:
            raise ConfigError(
                f"E2E_LOG_GROUP={self.log_group!r} does not hold spans. Application Signals "
                "writes its own aggregates there, so there is nothing to read. The default "
                "aws/spans is where Transaction Search stores enriched spans."
            )


def resolve_account_id(allow_sts: bool = True) -> str:
    """Resolve the account id. Env var first, then STS. Never hardcoded, never from a file.

    Pass ``allow_sts=False`` on any --dry-run path so no AWS call is made.
    """
    from_env = env_str("E2E_ACCOUNT_ID")
    if from_env:
        if not re.fullmatch(r"\d{12}", from_env):
            raise ConfigError(f"E2E_ACCOUNT_ID={from_env!r} is not a 12-digit account id.")
        return from_env
    if not allow_sts:
        raise ConfigError(
            "E2E_ACCOUNT_ID is not set and this is a --dry-run, which makes no AWS calls. "
            "Export E2E_ACCOUNT_ID=<account-id> to dry-run, or drop --dry-run to let STS "
            "resolve it."
        )
    try:
        import boto3  # imported lazily so --dry-run works without botocore present
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError as exc:  # pragma: no cover - boto3 is a declared dependency
        raise ConfigError(f"boto3 is required to resolve the account id: {exc}") from exc
    try:
        # Default credential chain only. A named profile would not exist in CI.
        return boto3.client("sts", region_name=DEFAULT_REGION).get_caller_identity()["Account"]
    except (ClientError, BotoCoreError) as exc:
        raise ConfigError(
            "STS get_caller_identity failed, so the account id is unknown. This normally means "
            f"the session expired -- refresh it and retry. Underlying error: {exc}"
        ) from exc


def runtime_arn_for(account: str, runtime_id: str, region: str = DEFAULT_REGION) -> str:
    return f"arn:aws:bedrock-agentcore:{region}:{account}:runtime/{runtime_id}"
