"""The configuration loader: account, region and stage are inputs, not constants.

Three rules shape this module, and all three are testable rather than conventional:

1. **No account id in a file.** The account comes from ``--account``, then
   ``FINRES_ACCOUNT_ID``, then ``sts:GetCallerIdentity`` — and never from the config,
   because a config file in a published repository is the file readers copy, edit and
   commit. The loader rejects any twelve-digit value anywhere in the config.
2. **No endpoint literal in source.** ``stage`` selects an *endpoint profile*: a file of
   ``AWS_ENDPOINT_URL_*`` assignments applied to the environment before any client is
   built. This repository ships exactly one profile, ``prod``, which is empty and
   therefore means "the SDK's standard regional resolution". This is the same mechanism a
   reader uses to point the code at VPC or FIPS endpoints.
3. **Unknown keys are errors.** A typo'd toggle that silently defaulted to ``false`` would
   produce a run that looks exactly like a missing-span failure, so every table and key
   is declared and anything else names the known keys.

Every bound below is the tighter of the two service models this project targets, so a
value that loads here is legal on the floor SDK as well as the current one.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from agents.common import contract


class ConfigError(RuntimeError):
    """A configuration problem the operator must fix before anything can run."""


# --------------------------------------------------------------------------------------
# Patterns and bounds, each with the contract it comes from
# --------------------------------------------------------------------------------------

REGION_PATTERN = r"[a-z]{2}(-[a-z]+)+-\d"

# name_prefix feeds two naming domains at once: AgentRuntimeName is
# [a-zA-Z][a-zA-Z0-9_]{0,47} (underscores, no dashes, 48 characters), while stack, Lambda,
# bucket and ECR names take dashes. Twelve characters keeps the longest runtime name
# (<prefix>_memo_writer) at 24 of 48.
NAME_PREFIX_PATTERN = r"[a-z][a-z0-9]{2,11}"

# A log-group name, which the evaluation data source matches exactly.
LOG_GROUP_PATTERN = r"[.\-_/#A-Za-z0-9]+"

# memory.namespace: a leading slash, no trailing slash. Two namespaces are derived from it.
MEMORY_NAMESPACE_PATTERN = r"/[a-zA-Z0-9\-_/]*[a-zA-Z0-9\-_]"

# runtime.mcp_protocol_version: an MCP revision is a date, e.g. 2025-06-18. The shape is
# checked rather than the value, because a server may accept a revision newer than any this
# client knows and pinning it is the point of the key.
MCP_PROTOCOL_VERSION_PATTERN = r"\d{4}-\d{2}-\d{2}"

# EvaluatorId, narrowed to the arms both models accept: the current model also allows a
# `ThirdParty.<vendor>.<name>` arm that the floor model does not declare, so sending one
# would fail to build on the floor SDK.
EVALUATOR_ID_PATTERN = r"(Builtin\.[a-zA-Z0-9_-]+|[a-zA-Z][a-zA-Z0-9\-_]{0,99}-[a-zA-Z0-9]{10})"
EVALUATOR_ID_MAX_LENGTH = 111

# lifecycleConfiguration.idleRuntimeSessionTimeout and .maxLifetime are both integers in
# 60..1209600 in the current model and 60..28800 in the floor one. The tighter bound is
# used for both, so a config that loads here can be sent by either SDK.
RUNTIME_TIMEOUT_MIN_SECONDS = 60
RUNTIME_TIMEOUT_MAX_SECONDS = 28800

# CreateMemory.eventExpiryDuration: an integer number of days, 3..365. The member's
# documentation says "ISO 8601 duration" and the shape says integer; the shape wins.
MEMORY_EXPIRY_MIN_DAYS = 3
MEMORY_EXPIRY_MAX_DAYS = 365

# `evaluators` takes 0..25 array members per the public CreateOnlineEvaluationConfig
# reference, so 25 is the documented ceiling. The floor is 1 by this project's choice and
# not by the API's: a config with no evaluator scores nothing, so deploy/evaluation.py
# refuses to create one.
MAX_EVALUATORS_MIN = 1
MAX_EVALUATORS_MAX = 25

# CloudFormation rejects any other value for RetentionInDays, with an unhelpful error.
LOG_RETENTION_DAYS = (
    1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192,
    2557, 2922, 3288, 3653,
)

NETWORK_MODES = ("PUBLIC", "VPC")

# networkConfiguration's VPC arm: 1..16 of each.
VPC_LIST_MIN = 1
VPC_LIST_MAX = 16

ACCOUNT_ID_PATTERN = r"\d{12}"
ACCOUNT_ID_ENV_VAR = "FINRES_ACCOUNT_ID"

# What a `--dry-run` renders names with when no account id was supplied. It is deliberately
# not a number: a numeric placeholder would be indistinguishable from a real account id in
# the printed plan, and the publishability rule has no waiver for one.
ACCOUNT_PLACEHOLDER = "<account-id>"

# An endpoint-profile line. Nothing else is accepted, so a profile cannot smuggle in
# arbitrary environment variables. FINRES_XRAY_OTLP_URL is named explicitly because the
# OTLP host is not always derivable from the X-Ray endpoint.
PROFILE_LINE_PATTERN = (
    r"^(export\s+)?(AWS_ENDPOINT_URL_[A-Z0-9_]+|FINRES_XRAY_OTLP_URL)=https://\S+$"
)

_ACCOUNT_ID_RE = re.compile(r"\b" + ACCOUNT_ID_PATTERN + r"\b")
_URL_RE = re.compile(r"https?://")
_PROFILE_LINE_RE = re.compile(PROFILE_LINE_PATTERN)

# [data].non_bedrock_model names a model endpoint, so it is the one key allowed to carry a
# URL. It is commented out in the example config and only S6's "a model outside Bedrock"
# variation sets it.
URL_EXEMPT_KEY_PATHS = frozenset({"data.non_bedrock_model"})

# config/example.toml ships with `edgar_user_agent = ""`, deliberately: SEC requires a
# descriptive User-Agent naming a real contact, so it is the one key a reader must fill in
# and the loader refuses a placeholder. A `--dry-run` makes no SEC call and no AWS call, so
# it substitutes this value and says so, which is what lets `python -m deploy plan
# --dry-run` print the plan from a clean checkout. Every non-dry-run path still refuses.
DRY_RUN_USER_AGENT = "finres-dry-run dry-run@your-domain.test"


# --------------------------------------------------------------------------------------
# The parsed configuration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelConfig:
    primary: str
    secondary: str


@dataclass(frozen=True)
class DataConfig:
    edgar_user_agent: str
    peer_limit: int = 4
    non_bedrock_model: str = ""


@dataclass(frozen=True)
class ToolsConfig:
    """The **fallback** tool identifiers: the AWS-managed built-ins.

    ``apply`` now creates a customer-owned Code Interpreter and Browser and writes their
    ids onto the two runtimes that use them, because a delivery source names a resource by
    ARN and the built-ins' ARNs sit in an account nobody here owns
    (``arn:aws:bedrock-agentcore:<region>:aws:code-interpreter/aws.codeinterpreter.v1``).
    These two keys are what the runtimes get when the manifest records no owned resource —
    a fleet provisioned before the owned resources existed, or one whose create failed.

    They are not ``[primitives]`` keys: ``[primitives]`` is booleans only, so that "is
    this primitive on?" has exactly one kind of answer.
    """

    browser_id: str = "aws.browser.v1"
    code_interpreter_id: str = "aws.codeinterpreter.v1"


@dataclass(frozen=True)
class MemoryConfig:
    namespace: str = "/finres/research"
    short_term_expiry_days: int = 7
    # Whether CreateMemory is given a memoryExecutionRoleArn. True is the documented shape
    # and the default: the two extraction strategies run service-side under a role the
    # operator owns and can scope. False omits the member, for a stage or region where the
    # service supplies its own role and refuses a caller-provided one. The member is
    # omitted, not emptied — CreateMemory rejects an empty string.
    execution_role: bool = True


@dataclass(frozen=True)
class EvaluationConfig:
    sampling_percentage: float = 100.0
    session_timeout_minutes: int = 5
    evaluator_ids: tuple = ()
    max_evaluators: int = 2


@dataclass(frozen=True)
class EfficiencyConfig:
    """The cost-efficiency custom evaluator: its ruler, and when a session is readable.

    Separate from ``[evaluation]`` because the two provision different things and one can
    be off while the other is on: ``[evaluation]`` creates the four online configs that
    produce the per-session outcome score, and this block creates the code-based evaluator
    that scores cost against that outcome, on demand.

    ``baseline_cost_usd`` is a STRING, not a float. It is money, every figure derived from
    it is summed as ``Decimal`` over ``str(value)``, and a TOML float would put a binary
    rounding into the ruler the labels are measured with.
    """

    enabled: bool = True
    # The median cost of comparable sessions that succeeded. Not a constant anybody can
    # pick well in advance: ten measured sessions in one window spanned 0.057294 to
    # 1.204316 USD, a 21.0x range driven by turn count, output tokens and machine lifetime,
    # so an absolute threshold fires on normal variance. `python3 -m efficiency` prints the
    # median of the cohort it just scored, which is the figure to put here.
    baseline_cost_usd: str = "0.10"
    # How far above the baseline still counts as at baseline. 1.5 is "up to half again".
    tolerance: float = 1.5
    # How long after a session's newest span the runner will wait before scoring it.
    # Runtime compute is written after the agent's machine stops and arrives about 15 to
    # 35 minutes after the session ends, and it was 10.7% to 33.4% of the multi-turn
    # sessions measured, so a figure read earlier is wrong rather than merely incomplete.
    settle_seconds: int = 2100


@dataclass(frozen=True)
class RuntimeConfig:
    session_timeout_seconds: int = 900
    max_lifetime_seconds: int = 28800
    log_retention_days: int = 30
    network_mode: str = "PUBLIC"
    subnet_ids: tuple = ()
    security_group_ids: tuple = ()
    agent_gateway: bool = True
    gateway_only_specialists: bool = False
    # Which credential the orchestrator's hop to a specialist carries, and therefore
    # whether the three specialist runtimes are created with a JWT authorizer. ONE key,
    # read by both the create call and the runtime's environment, because provision time
    # and run time have to agree: a SigV4 orchestrator against JWT specialists is a 403
    # with — on some stages — no message at all.
    #
    # It governs the three specialists only; the orchestrator's own edge is the key below.
    # Two keys rather than one because the two edges have different callers — the
    # orchestrator and the external driver — and a single key would force a reader who
    # wants a JWT-gated front door to put a bearer token on every internal hop as well.
    specialist_inbound_auth: str = contract.DEFAULT_SPECIALIST_AUTH_MODE
    # The orchestrator's OWN inbound edge, and therefore whether the orchestrator runtime
    # is created with a JWT authorizer allowlisting the driver's app client. Under the
    # default the driver signs InvokeAgentRuntime through the SDK and the account's IAM is
    # the gate, which is what lets the whole default path run with no identity provider:
    # 30-auth.yaml is deployed only when one of these two keys selects "oauth".
    orchestrator_inbound_auth: str = contract.DEFAULT_ORCHESTRATOR_AUTH_MODE
    # Pins the MCP revision every outbound MCP call sends, and disables negotiation.
    #
    # Empty is the default and means negotiate: the agents send the preferred revision and,
    # on a `-32600 Unsupported protocol version`, take the highest revision the server's
    # own supported list and this client have in common. A value here is for an operator who
    # needs one determined revision on the wire and would rather have a loud refusal than a
    # downgrade. It is NOT the way to make a known-mismatched gateway work: negotiation does
    # that without anybody having to discover the value from a 400 first.
    mcp_protocol_version: str = ""


@dataclass(frozen=True)
class ObservabilityConfig:
    span_log_group: str = "aws/spans"
    ancestry_warn_fraction: float = 0.25
    transaction_search_indexing_percentage: int = 100


@dataclass(frozen=True)
class DriverConfig:
    session_prefix: str = "finres"
    timeout_seconds: int = 300


@dataclass(frozen=True)
class IamConfig:
    # One additional service principal allowed to assume all eight agent roles, beyond
    # bedrock-agentcore.amazonaws.com. Empty is correct wherever the AgentCore control
    # plane presents the standard principal, which is every GA region.
    #
    # It exists because the failure without it is a service-side AssumeRole refusal that
    # names the role and not the principal — `Gateway service is not authorized to perform
    # AssumeRole on Gateway role. Update trust policy and retry` — against a trust policy
    # that matches the documented pattern exactly. The aws:SourceAccount and aws:SourceArn
    # conditions apply to this principal too, so it widens who may assume the role without
    # widening the confused-deputy surface.
    extra_service_principal: str = ""


@dataclass(frozen=True)
class Config:
    region: str
    stage: str
    name_prefix: str
    endpoints: dict
    model: ModelConfig
    data: DataConfig
    tools: ToolsConfig
    primitives: dict
    memory: MemoryConfig
    evaluation: EvaluationConfig
    runtime: RuntimeConfig
    observability: ObservabilityConfig
    driver: DriverConfig
    iam: IamConfig = IamConfig()
    efficiency: EfficiencyConfig = EfficiencyConfig()
    path: str = ""
    # Every relaxation the load applied, so a caller can print it. Only ever non-empty on
    # a dry run, and only for the keys named in `DRY_RUN_RELAXED_KEYS`.
    relaxations: tuple = ()

    def enabled(self, toggle: str) -> bool:
        """Is this primitive switched on? Raises on a key that is not in the vocabulary."""
        contract.entry_for_toggle(toggle)
        return bool(self.primitives[toggle])


# Declared so an unknown key can name the known ones. Keys with a default are optional.
KNOWN_TOP_LEVEL_KEYS = ("region", "stage", "name_prefix")
KNOWN_TABLES = (
    "endpoints", "model", "data", "tools", "primitives", "memory", "evaluation",
    "efficiency", "runtime", "observability", "driver", "iam",
)
TABLE_KEYS = {
    "model": ("primary", "secondary"),
    "data": ("edgar_user_agent", "peer_limit", "non_bedrock_model"),
    "tools": ("browser_id", "code_interpreter_id"),
    "memory": ("namespace", "short_term_expiry_days", "execution_role"),
    "evaluation": ("sampling_percentage", "session_timeout_minutes", "evaluator_ids",
                   "max_evaluators"),
    "efficiency": ("enabled", "baseline_cost_usd", "tolerance", "settle_seconds"),
    "runtime": ("session_timeout_seconds", "max_lifetime_seconds", "log_retention_days",
                "network_mode", "subnet_ids", "security_group_ids", "agent_gateway",
                "gateway_only_specialists", "specialist_inbound_auth",
                "orchestrator_inbound_auth", "mcp_protocol_version"),
    "observability": ("span_log_group", "ancestry_warn_fraction",
                      "transaction_search_indexing_percentage"),
    "driver": ("session_prefix", "timeout_seconds"),
    "iam": ("extra_service_principal",),
}

# A service principal is a DNS-shaped name. The pattern rejects an ARN, a bare word with
# no dot, and anything carrying a character IAM would refuse in a Principal.Service.
SERVICE_PRINCIPAL_PATTERN = r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}"


# --------------------------------------------------------------------------------------
# Value checks. Each names the key path, the bound and why the bound exists.
# --------------------------------------------------------------------------------------


def _fail(key_path: str, message: str):
    raise ConfigError(f"{key_path}: {message}")


def _string(raw: dict, key_path: str, key: str, default=None) -> str:
    value = raw.get(key, default)
    if value is None:
        _fail(key_path, "is required and is missing.")
    if not isinstance(value, str) or not value.strip():
        _fail(key_path, f"must be a non-empty string, not {value!r}.")
    return value


def _integer(raw: dict, key_path: str, key: str, default, low: int, high: int,
             reason: str) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(key_path, f"must be an integer, not {value!r}.")
    if not low <= value <= high:
        _fail(key_path, f"must be in {low}..{high}. {reason}")
    return value


def _number(raw: dict, key_path: str, key: str, default, low: float, high: float,
            reason: str) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(key_path, f"must be a number, not {value!r}.")
    if not low <= value <= high:
        _fail(key_path, f"must be in {low}..{high}. {reason}")
    return float(value)


def _boolean(raw: dict, key_path: str, key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        _fail(key_path, f"must be true or false, not {value!r}.")
    return value


def _matching(value: str, pattern: str, key_path: str, explanation: str) -> str:
    if not re.fullmatch(pattern, value):
        _fail(key_path, f"{value!r} does not match {pattern}. {explanation}")
    return value


def _string_list(raw: dict, key_path: str, key: str, low: int, high: int,
                 reason: str) -> tuple:
    value = raw.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        _fail(key_path, f"must be a list of strings, not {value!r}.")
    if value and not low <= len(value) <= high:
        _fail(key_path, f"must hold {low}..{high} entries. {reason}")
    return tuple(value)


def _reject_unknown_keys(raw: dict) -> None:
    known = set(KNOWN_TOP_LEVEL_KEYS) | set(KNOWN_TABLES)
    for key in raw:
        if key not in known:
            _fail(key, "is not a known key. Known keys: " + ", ".join(sorted(known)))
    for table, keys in TABLE_KEYS.items():
        for key in raw.get(table, {}):
            if key not in keys:
                _fail(f"{table}.{key}",
                      "is not a known key. Known keys: " + ", ".join(sorted(keys)))


def _walk(raw, prefix: str = ""):
    """Every (key path, scalar value) pair in the parsed config, depth first."""
    if isinstance(raw, dict):
        for key, value in raw.items():
            yield from _walk(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(raw, list):
        for index, value in enumerate(raw):
            yield from _walk(value, f"{prefix}[{index}]")
    else:
        yield prefix, raw


def _reject_account_ids_and_urls(raw: dict) -> None:
    for key_path, value in _walk(raw):
        if not isinstance(value, str):
            continue
        if _ACCOUNT_ID_RE.search(value):
            _fail(key_path,
                  "account ids do not belong in config; pass --account or set "
                  f"{ACCOUNT_ID_ENV_VAR}.")
        if not _URL_RE.search(value):
            continue
        if key_path.split("[")[0] in URL_EXEMPT_KEY_PATHS:
            continue
        if key_path.startswith("endpoints."):
            _fail(key_path,
                  "an [endpoints] value is a profile FILE PATH or \"\", never a URL. The "
                  "URLs live in the profile file the path names.")
        _fail(key_path,
              "endpoints come from a profile file selected by `stage`; remove this key.")


# --------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------


DRY_RUN_RELAXED_KEYS = ("data.edgar_user_agent",)


def load(path, dry_run: bool = False) -> Config:
    """Read, validate and return the configuration. Makes no AWS call.

    ``dry_run=True`` relaxes exactly the keys in ``DRY_RUN_RELAXED_KEYS`` — the ones a
    reader must fill in before a real run but which no dry-run path reads — and records
    each relaxation on the returned config so the caller prints it rather than hiding it.
    Every other rule applies unchanged.
    """
    config_path = Path(path)
    try:
        with open(config_path, "rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"{config_path} does not exist.") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path} is not valid TOML: {exc}") from None

    _reject_unknown_keys(raw)
    _reject_account_ids_and_urls(raw)

    region = _matching(_string(raw, "region", "region"), REGION_PATTERN, "region",
                       "The expected shape is like us-east-1 or ap-southeast-2.")
    name_prefix = _matching(
        _string(raw, "name_prefix", "name_prefix"), NAME_PREFIX_PATTERN, "name_prefix",
        "It feeds two naming domains from one input: runtimes and the Memory take "
        "underscores (AgentRuntimeName is [a-zA-Z][a-zA-Z0-9_]{0,47}, so no dashes and a "
        "48-character ceiling), while stacks, Lambdas, buckets and ECR take dashes.",
    )
    stage = _string(raw, "stage", "stage")
    endpoints = _endpoint_profiles(raw.get("endpoints", {}), stage, config_path)

    relaxations = []
    data_raw = raw.get("data", {})
    if dry_run and not str(data_raw.get("edgar_user_agent", "")).strip():
        data_raw = dict(data_raw, edgar_user_agent=DRY_RUN_USER_AGENT)
        relaxations.append(
            f"data.edgar_user_agent is unset, so this dry run uses "
            f"{DRY_RUN_USER_AGENT!r}. No SEC call is made on a dry-run path; a real run "
            "requires a User-Agent naming you and a contact email."
        )

    return Config(
        region=region,
        stage=stage,
        name_prefix=name_prefix,
        endpoints=endpoints,
        model=_model(raw.get("model", {})),
        data=_data(data_raw),
        tools=_tools(raw.get("tools", {})),
        primitives=_primitives(raw.get("primitives", {})),
        memory=_memory(raw.get("memory", {})),
        evaluation=_evaluation(raw.get("evaluation", {})),
        efficiency=_efficiency(raw.get("efficiency", {})),
        runtime=_runtime(raw.get("runtime", {})),
        observability=_observability(raw.get("observability", {})),
        driver=_driver(raw.get("driver", {})),
        iam=_iam(raw.get("iam", {})),
        path=str(config_path),
        relaxations=tuple(relaxations),
    )


def _endpoint_profiles(raw: dict, stage: str, config_path: Path) -> dict:
    if not isinstance(raw, dict) or not raw:
        _fail("endpoints", "must map at least one stage name to a profile path or \"\".")
    profiles = {}
    for name, value in raw.items():
        if not isinstance(value, str):
            _fail(f"endpoints.{name}", f"must be a string path or \"\", not {value!r}.")
        if value:
            profile_path = _resolve_profile_path(value, config_path)
            if not profile_path.is_file():
                _fail(f"endpoints.{name}",
                      f"names {profile_path}, which does not exist or is not a file.")
        profiles[name] = value
    if stage not in profiles:
        _fail("stage",
              f"{stage!r} has no endpoint profile. Known profiles: "
              f"{', '.join(sorted(profiles))}. Add one under [endpoints].")
    return profiles


def _resolve_profile_path(value: str, config_path: Path) -> Path:
    """A relative profile path is read relative to the repository, not the caller's cwd."""
    profile_path = Path(value)
    if profile_path.is_absolute():
        return profile_path
    return (config_path.resolve().parent.parent / profile_path)


def _model(raw: dict) -> ModelConfig:
    return ModelConfig(
        primary=_string(raw, "model.primary", "primary", contract.DEFAULT_MODEL_PRIMARY),
        secondary=_string(raw, "model.secondary", "secondary",
                          contract.DEFAULT_MODEL_SECONDARY),
    )


def _data(raw: dict) -> DataConfig:
    user_agent = _string(raw, "data.edgar_user_agent", "edgar_user_agent")
    if "@" not in user_agent or "example.com" in user_agent or "<" in user_agent:
        _fail("data.edgar_user_agent",
              "SEC requires a descriptive User-Agent naming you and a contact email, like "
              "\"finres-demo you@your-domain.test\". A placeholder gets the whole account "
              "rate limited.")
    return DataConfig(
        edgar_user_agent=user_agent,
        peer_limit=_integer(raw, "data.peer_limit", "peer_limit", 4, 1, 20,
                            "Each peer costs one more EDGAR round trip per turn."),
        non_bedrock_model=raw.get("non_bedrock_model", ""),
    )


def _tools(raw: dict) -> ToolsConfig:
    """Both keys default to the AWS-managed built-ins, which this repo does not provision.

    A value other than the built-in means you created your own Browser or Code Interpreter
    resource, and the runtime role's IAM resource has to be widened to it.
    """
    defaults = ToolsConfig()
    return ToolsConfig(
        browser_id=_string(raw, "tools.browser_id", "browser_id", defaults.browser_id),
        code_interpreter_id=_string(raw, "tools.code_interpreter_id", "code_interpreter_id",
                                    defaults.code_interpreter_id),
    )


def _primitives(raw: dict) -> dict:
    known = contract.TOGGLE_KEYS
    for key, value in raw.items():
        if key not in known:
            _fail(f"primitives.{key}",
                  "is not a primitive toggle. The vocabulary table in "
                  f"agents/common/contract.py names them: {', '.join(known)}.")
        if not isinstance(value, bool):
            _fail(f"primitives.{key}",
                  f"must be true or false, not {value!r}. [primitives] is booleans only; "
                  "the built-in tool identifiers live under [tools].")
    return {key: bool(raw.get(key, True)) for key in known}


def _memory(raw: dict) -> MemoryConfig:
    defaults = MemoryConfig()
    namespace = _string(raw, "memory.namespace", "namespace", defaults.namespace)
    _matching(namespace, MEMORY_NAMESPACE_PATTERN, "memory.namespace",
              f"Two namespaces are derived from it: {namespace.rstrip('/')}/style and "
              f"{namespace.rstrip('/')}/workups. No trailing slash.")
    return MemoryConfig(
        namespace=namespace,
        short_term_expiry_days=_integer(
            raw, "memory.short_term_expiry_days", "short_term_expiry_days",
            defaults.short_term_expiry_days, MEMORY_EXPIRY_MIN_DAYS, MEMORY_EXPIRY_MAX_DAYS,
            "CreateMemory.eventExpiryDuration is an integer number of DAYS, not an ISO "
            "duration, and it governs short-term memory: the raw event stream.",
        ),
        execution_role=_boolean(raw, "memory.execution_role", "execution_role",
                                defaults.execution_role),
    )


def _iam(raw: dict) -> IamConfig:
    defaults = IamConfig()
    # Not through _string: empty is the DEFAULT and the right value almost everywhere, and
    # _string treats an empty string as a missing one.
    extra = raw.get("extra_service_principal", defaults.extra_service_principal)
    if not isinstance(extra, str):
        _fail("iam.extra_service_principal",
              f"must be a string, not {extra!r}. Leave it out or set it to \"\" for the "
              "standard AgentCore service principal alone.")
    extra = extra.strip()
    if extra:
        _matching(extra, SERVICE_PRINCIPAL_PATTERN, "iam.extra_service_principal",
                  "A service principal is a DNS-shaped name such as "
                  "example.amazonaws.com, not an ARN and not a bare word. Leave it empty "
                  "unless AssumeRole is refused service-side against a trust policy that "
                  "already matches the documented pattern.")
    return IamConfig(extra_service_principal=extra)


def _evaluation(raw: dict) -> EvaluationConfig:
    defaults = EvaluationConfig()
    evaluator_ids = _string_list(raw, "evaluation.evaluator_ids", "evaluator_ids", 0,
                                 MAX_EVALUATORS_MAX,
                                 "An empty list means the built-in SESSION evaluators are "
                                 "resolved at deploy time.")
    for index, value in enumerate(evaluator_ids):
        if len(value) > EVALUATOR_ID_MAX_LENGTH:
            _fail(f"evaluation.evaluator_ids[{index}]",
                  f"is longer than EvaluatorId's {EVALUATOR_ID_MAX_LENGTH} characters.")
        _matching(value, EVALUATOR_ID_PATTERN, f"evaluation.evaluator_ids[{index}]",
                  "EvaluatorId is a Builtin.<name> id or a <name>-<10 chars> custom id.")
    return EvaluationConfig(
        sampling_percentage=_number(
            raw, "evaluation.sampling_percentage", "sampling_percentage",
            defaults.sampling_percentage, 0.01, 100,
            "A low rate means fewer evaluation results, and the assertions can only see "
            "what was sampled.",
        ),
        session_timeout_minutes=_integer(
            raw, "evaluation.session_timeout_minutes", "session_timeout_minutes",
            defaults.session_timeout_minutes, 1, 1440,
            "It is the inactivity after which a session is evaluated.",
        ),
        evaluator_ids=evaluator_ids,
        max_evaluators=_integer(
            raw, "evaluation.max_evaluators", "max_evaluators", defaults.max_evaluators,
            MAX_EVALUATORS_MIN, MAX_EVALUATORS_MAX,
            "`evaluators` takes at most 25 array members, and at least one evaluator must "
            "be attached for a config to score anything.",
        ),
    )


def _efficiency(raw: dict) -> EfficiencyConfig:
    defaults = EfficiencyConfig()
    baseline = _string(raw, "efficiency.baseline_cost_usd", "baseline_cost_usd",
                       defaults.baseline_cost_usd)
    try:
        amount = Decimal(baseline)
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0:
        _fail("efficiency.baseline_cost_usd",
              f"must be a positive decimal amount written as a STRING, like \"0.081722\", "
              f"not {baseline!r}. It is money: every figure derived from it is summed as "
              f"Decimal over str(value), so a TOML float would put a binary rounding into "
              f"the ruler the labels are measured with.")
    return EfficiencyConfig(
        enabled=_boolean(raw, "efficiency.enabled", "enabled", defaults.enabled),
        baseline_cost_usd=baseline,
        tolerance=_number(
            raw, "efficiency.tolerance", "tolerance", defaults.tolerance, 1.0, 10.0,
            "It multiplies the baseline, so below 1 would label a session that cost "
            "exactly the baseline as costly.",
        ),
        settle_seconds=_integer(
            raw, "efficiency.settle_seconds", "settle_seconds", defaults.settle_seconds,
            0, 7200,
            "Runtime compute arrives about 15 to 35 minutes after a session ends, so a "
            "session scored earlier reports a cost that is wrong rather than incomplete.",
        ),
    )


def _runtime(raw: dict) -> RuntimeConfig:
    defaults = RuntimeConfig()
    network_mode = _string(raw, "runtime.network_mode", "network_mode",
                           defaults.network_mode)
    if network_mode not in NETWORK_MODES:
        _fail("runtime.network_mode",
              f"must be one of {', '.join(NETWORK_MODES)}, not {network_mode!r}.")
    subnet_ids = _string_list(raw, "runtime.subnet_ids", "subnet_ids", VPC_LIST_MIN,
                              VPC_LIST_MAX, "networkConfiguration takes 1..16.")
    security_group_ids = _string_list(raw, "runtime.security_group_ids",
                                      "security_group_ids", VPC_LIST_MIN, VPC_LIST_MAX,
                                      "networkConfiguration takes 1..16.")
    if network_mode == "VPC":
        for key, value in (("subnet_ids", subnet_ids),
                           ("security_group_ids", security_group_ids)):
            if not value:
                _fail(f"runtime.{key}",
                      "is required when network_mode = \"VPC\". networkConfiguration is a "
                      "required member and a half-specified VPC arm fails at create time.")
    retention = _integer(raw, "runtime.log_retention_days", "log_retention_days",
                         defaults.log_retention_days, 1, 3653,
                         "CloudWatch accepts only the documented retention values.")
    if retention not in LOG_RETENTION_DAYS:
        _fail("runtime.log_retention_days",
              "must be one of " + ", ".join(str(value) for value in LOG_RETENTION_DAYS) +
              ". CloudFormation rejects any other value and the error is unhelpful.")
    timeout_reason = (
        "lifecycleConfiguration's two members are 60..28800 on the floor model and "
        "60..1209600 on the current one; the tighter bound is used so a config that loads "
        "here can be sent by either SDK. S2(b) sleeps past session_timeout_seconds, so "
        "lowering it shortens that sub-case."
    )
    return RuntimeConfig(
        session_timeout_seconds=_integer(
            raw, "runtime.session_timeout_seconds", "session_timeout_seconds",
            defaults.session_timeout_seconds, RUNTIME_TIMEOUT_MIN_SECONDS,
            RUNTIME_TIMEOUT_MAX_SECONDS, timeout_reason,
        ),
        max_lifetime_seconds=_integer(
            raw, "runtime.max_lifetime_seconds", "max_lifetime_seconds",
            defaults.max_lifetime_seconds, RUNTIME_TIMEOUT_MIN_SECONDS,
            RUNTIME_TIMEOUT_MAX_SECONDS, timeout_reason,
        ),
        log_retention_days=retention,
        network_mode=network_mode,
        subnet_ids=subnet_ids,
        security_group_ids=security_group_ids,
        agent_gateway=_boolean(raw, "runtime.agent_gateway", "agent_gateway",
                               defaults.agent_gateway),
        gateway_only_specialists=_boolean(
            raw, "runtime.gateway_only_specialists", "gateway_only_specialists",
            defaults.gateway_only_specialists,
        ),
        specialist_inbound_auth=specialist_auth_mode(raw),
        orchestrator_inbound_auth=orchestrator_auth_mode(raw),
        mcp_protocol_version=mcp_protocol_pin(raw),
    )


def mcp_protocol_pin(raw: dict) -> str:
    """``[runtime].mcp_protocol_version``, or ``""`` for the default: negotiate.

    The shape is checked and the value is not. A stage may accept a revision newer than any
    this client knows, and pinning it is exactly what the key is for; what the check catches
    is the typo and the pasted URL, before they become a header on every call of a run.
    """
    value = raw.get("mcp_protocol_version", "")
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        _fail("runtime.mcp_protocol_version",
              f"must be a string, not {value!r}.")
    return _matching(
        value.strip(), MCP_PROTOCOL_VERSION_PATTERN, "runtime.mcp_protocol_version",
        "An MCP revision is a date. Leave the key out to negotiate the revision with the "
        "server, which is the default and the behaviour a fork should keep: a pin makes a "
        "refusal loud rather than negotiable.")


def specialist_auth_mode(raw: dict) -> str:
    """``[runtime].specialist_inbound_auth``, validated at load, before any client.

    Rejected at load rather than at the create call for the usual reason: a config error
    that surfaces after three stacks are deployed costs a teardown, and this one would
    surface later still — as a 403 on the first dispatch of the first session.
    """
    defaults = RuntimeConfig()
    mode = _string(raw, "runtime.specialist_inbound_auth", "specialist_inbound_auth",
                   defaults.specialist_inbound_auth).strip().lower()
    if mode not in contract.SPECIALIST_AUTH_MODES:
        _fail("runtime.specialist_inbound_auth",
              f"must be one of {', '.join(contract.SPECIALIST_AUTH_MODES)}, not {mode!r}. "
              f"{contract.AUTH_MODE_OAUTH} creates each specialist runtime with a "
              f"customJWTAuthorizer and the orchestrator reaches it with a bearer token; "
              f"{contract.AUTH_MODE_SIGV4} creates no authorizer, so caller IAM is the "
              "gate. Both are supported; the default is the one that needs no identity "
              "provider.")
    return mode


def orchestrator_auth_mode(raw: dict) -> str:
    """``[runtime].orchestrator_inbound_auth``, validated at load like its sibling.

    Same two values and the same reason for refusing a third here rather than at the create
    call. The edge this one describes is the fleet's front door, so an illegal value would
    otherwise surface as either an unauthenticated orchestrator or a 403 at the driver —
    and the first of those is the failure nobody reports.
    """
    defaults = RuntimeConfig()
    mode = _string(raw, "runtime.orchestrator_inbound_auth", "orchestrator_inbound_auth",
                   defaults.orchestrator_inbound_auth).strip().lower()
    if mode not in contract.SPECIALIST_AUTH_MODES:
        _fail("runtime.orchestrator_inbound_auth",
              f"must be one of {', '.join(contract.SPECIALIST_AUTH_MODES)}, not {mode!r}. "
              f"{contract.AUTH_MODE_OAUTH} creates the orchestrator with a "
              "customJWTAuthorizer allowlisting the driver's app client, and the driver "
              f"must then be run with --auth {contract.AUTH_MODE_OAUTH}; "
              f"{contract.AUTH_MODE_SIGV4} creates no authorizer, so the driver signs "
              "InvokeAgentRuntime and caller IAM is the gate.")
    return mode


# --------------------------------------------------------------------------------------
# Which edges select OAuth, which is what decides whether Cognito is deployed at all
# --------------------------------------------------------------------------------------

# Read by `deploy/stacks.py` (whether 30-auth.yaml is in the plan), `deploy/cli.py` (whether
# the auth stack's outputs are read and recorded) and `deploy/preflight.py` (whether probe
# 22 is a blocking gate). One function, for the same reason `inbound_auth_mode` is one
# function: three places deciding "does this deployment need an identity provider" from the
# same two keys must not be able to answer differently.
OAUTH_EDGE_KEYS = ("orchestrator_inbound_auth", "specialist_inbound_auth")


def oauth_edges(cfg) -> tuple:
    """The ``[runtime]`` keys whose value selects ``oauth``, in declaration order."""
    return tuple(key for key in OAUTH_EDGE_KEYS
                 if getattr(cfg.runtime, key) == contract.AUTH_MODE_OAUTH)


def needs_cognito(cfg) -> bool:
    """Is an identity provider load-bearing for this configuration?

    False means `apply` creates no user pool, no resource server, no hosted domain and no
    app client, and the agent-roles stack carries no statement scoped to a pool that does
    not exist. That is the whole content of "nothing on the default path requires Cognito".
    """
    return bool(oauth_edges(cfg))


def _observability(raw: dict) -> ObservabilityConfig:
    defaults = ObservabilityConfig()
    log_group = _string(raw, "observability.span_log_group", "span_log_group",
                        defaults.span_log_group)
    _matching(log_group, LOG_GROUP_PATTERN, "observability.span_log_group",
              f"The default is {defaults.span_log_group!r}, and the evaluation data source "
              "matches a log-group name exactly.")
    return ObservabilityConfig(
        span_log_group=log_group,
        ancestry_warn_fraction=_number(
            raw, "observability.ancestry_warn_fraction", "ancestry_warn_fraction",
            defaults.ancestry_warn_fraction, 0, 1,
            "It is the fraction of priced spans attributed by trace ancestry above which "
            "the report WARNs, because heavy reliance means the primitives are not "
            "stamping agent identity.",
        ),
        transaction_search_indexing_percentage=_integer(
            raw, "observability.transaction_search_indexing_percentage",
            "transaction_search_indexing_percentage",
            defaults.transaction_search_indexing_percentage, 1, 100,
            "Below 100 the span stream is sampled, so every per-session count the "
            "assertions make is an under-count.",
        ),
    )


def _driver(raw: dict) -> DriverConfig:
    defaults = DriverConfig()
    return DriverConfig(
        session_prefix=_string(raw, "driver.session_prefix", "session_prefix",
                               defaults.session_prefix),
        timeout_seconds=_integer(raw, "driver.timeout_seconds", "timeout_seconds",
                                 defaults.timeout_seconds, 1, 3600,
                                 "It bounds one invocation, not the whole run."),
    )


# --------------------------------------------------------------------------------------
# Endpoint profiles
# --------------------------------------------------------------------------------------


def endpoint_overrides(cfg: Config) -> dict:
    """The ``AWS_ENDPOINT_URL_*`` assignments ``cfg.stage`` selects. Empty for a default."""
    try:
        profile = cfg.endpoints[cfg.stage]
    except KeyError:
        raise ConfigError(
            f"stage {cfg.stage!r} has no endpoint profile. Known profiles: "
            f"{', '.join(sorted(cfg.endpoints))}. Add one under [endpoints]."
        ) from None
    if not profile:
        return {}
    return parse_profile(_resolve_profile_path(profile, Path(cfg.path or "config/x.toml")))


def parse_profile(path) -> dict:
    """Read an endpoint profile. Blank lines and ``#`` comments are allowed; nothing else."""
    profile_path = Path(path)
    try:
        text = profile_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"endpoint profile {profile_path} cannot be read: {exc}") from None
    overrides = {}
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not _PROFILE_LINE_RE.match(stripped):
            raise ConfigError(
                f"{profile_path}:{number}: {line!r} is not an endpoint assignment. A "
                f"profile line must match {PROFILE_LINE_PATTERN}, so that a profile "
                "cannot set arbitrary environment variables."
            )
        name, _, value = stripped.removeprefix("export").strip().partition("=")
        overrides[name] = value
    return overrides


def apply_endpoint_overrides(overrides: dict, environ=None) -> list:
    """Apply a profile to the environment, returning one warning per value it replaced.

    The profile wins over an existing export, because a run half-pointed at the wrong
    plane is worse than a stale shell variable, and silence there is how that happens.
    """
    env = os.environ if environ is None else environ
    warnings = []
    for name, value in overrides.items():
        current = env.get(name)
        if current and current != value:
            warnings.append(
                f"{name} was {current!r} in the environment and is now {value!r} from the "
                "endpoint profile."
            )
        env[name] = value
    return warnings


# --------------------------------------------------------------------------------------
# The account id, which is an input and never a file
# --------------------------------------------------------------------------------------


def resolve_account(allow_sts: bool, explicit: str = "") -> str:
    """``--account``, then ``FINRES_ACCOUNT_ID``, then STS. Never a config value.

    ``allow_sts=False`` on every ``--dry-run`` path, so a dry run makes no AWS call.
    """
    for value, source in ((explicit, "--account"),
                          (os.environ.get(ACCOUNT_ID_ENV_VAR, ""), ACCOUNT_ID_ENV_VAR)):
        if value:
            if not re.fullmatch(ACCOUNT_ID_PATTERN, value):
                raise ConfigError(f"{source}={value!r} is not a 12-digit account id.")
            return value
    if not allow_sts:
        raise ConfigError(
            "the account id is unknown and this path makes no AWS call. Pass --account "
            f"<12 digits> or set {ACCOUNT_ID_ENV_VAR}."
        )
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return boto3.client("sts").get_caller_identity()["Account"]
    except (BotoCoreError, ClientError) as exc:
        raise ConfigError(
            f"sts:GetCallerIdentity failed, so the account id is unknown: {exc}. Pass "
            f"--account or set {ACCOUNT_ID_ENV_VAR}."
        ) from exc


# --------------------------------------------------------------------------------------
# Derived names: one table, so no name is spelled twice
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Names:
    """Every resource name, derived from ``name_prefix``.

    Stage appears in none of them. Stage selects endpoints and nothing else, so a name
    carrying a stage token would be redundant. Where two deployments must coexist in one
    account, ``name_prefix`` is the namespace.
    """

    prefix: str
    region: str
    account: str
    stacks: dict = field(default_factory=dict)
    lambdas: dict = field(default_factory=dict)
    runtimes: dict = field(default_factory=dict)
    roles: dict = field(default_factory=dict)
    tool_targets: dict = field(default_factory=dict)
    agent_targets: dict = field(default_factory=dict)
    bucket: str = ""
    ecr_repository: str = ""
    tool_gateway: str = ""
    agent_gateway: str = ""
    memory: str = ""
    memory_strategies: dict = field(default_factory=dict)
    code_interpreter: str = ""
    browser: str = ""
    evaluation_configs: dict = field(default_factory=dict)
    # The cost-efficiency custom evaluator: the Lambda behind it, and the evaluator itself.
    evaluator_lambda: str = ""
    evaluator: str = ""
    manifest: str = ""


TOOL_NAMES = ("edgar-facts", "edgar-filings", "peers")

# The evaluator's Lambda, named like a tool and deliberately NOT in TOOL_NAMES: that tuple
# drives gateway target creation, and this function is not an MCP tool any agent calls. It
# is invoked by the evaluation service, which is why it lives in its own stack with its own
# role.
EVALUATOR_LAMBDA_NAME = "cost-efficiency"

# CustomEvaluatorName matches [a-zA-Z][a-zA-Z0-9_]{0,47}: underscores, NO hyphens. So the
# evaluator's own name cannot be the Lambda's.
EVALUATOR_NAME_SUFFIX = "cost_efficiency"

# The fleet tag every runtime carries, which is how the orchestrator discovers specialists
# and how two deployments in one account stay apart. Owned by the contract, because the
# agent that reads these tags ships in the image and cannot import this module.
FLEET_TAG_KEY = contract.FLEET_TAG_KEY
ROLE_TAG_KEY = contract.ROLE_TAG_KEY


def resource_manifest_path(cfg: Config) -> str:
    """Where `deploy apply` records what it created, relative to the repo root.

    Needs no account id, so a reader of the manifest (the traffic driver) can find it from
    the config alone and agree with the deployer about the path by construction.
    """
    return f".finres/{cfg.name_prefix}-{cfg.region}.resources.json"


def names(cfg: Config, account: str) -> Names:
    prefix = cfg.name_prefix
    return Names(
        prefix=prefix,
        region=cfg.region,
        account=account,
        stacks={
            "foundation": f"{prefix}-foundation",
            "tools": f"{prefix}-tools",
            "auth": f"{prefix}-auth",
            "agent-roles": f"{prefix}-agent-roles",
            "evaluator": f"{prefix}-evaluator",
        },
        lambdas={tool: f"{prefix}-{tool}" for tool in TOOL_NAMES},
        runtimes={role: f"{prefix}_{role}" for role in contract.ROLES},
        # Every IAM role name carries the region, matching the `RoleName: !Sub
        # '${NamePrefix}-${AWS::Region}-...'` in 20-tools.yaml and 40-agent-roles.yaml.
        # IAM is a GLOBAL namespace, so a name built from the prefix alone can be created
        # only once per ACCOUNT and this sample would be deployable in exactly one region.
        # These strings must stay byte-identical to the templates': they are what a
        # collision check reads and what teardown would name.
        #
        # Length: the longest name is `<prefix 12>-<region 14>-runtime-orchestrator` = 48
        # characters against IAM's 64-character limit, so the qualification cannot overflow
        # it for any prefix `[a-z][a-z0-9]{2,11}` permits.
        #
        # NOT region-qualified, deliberately: the AgentCore gateway, memory and runtime
        # names below, the CloudFormation stack names and the ECR repository, because every
        # one of those namespaces is already per-region. The S3 bucket carries the region
        # because S3, like IAM, is global.
        roles={
            **{f"runtime-{role}": f"{prefix}-{cfg.region}-runtime-{role}"
               for role in contract.ROLES},
            **{f"tool-{tool}": f"{prefix}-{cfg.region}-tool-{tool}"
               for tool in TOOL_NAMES},
            "tools-gateway": f"{prefix}-{cfg.region}-tools-gateway",
            "agents-gateway": f"{prefix}-{cfg.region}-agents-gateway",
            "memory": f"{prefix}-{cfg.region}-memory",
            # executionRoleArn on CreateCodeInterpreter and CreateBrowser. One role for
            # both, because both carry the same trust policy and neither is given any
            # data permission — see 40-agent-roles.yaml's ToolResourcesRole.
            "tool-resources": f"{prefix}-{cfg.region}-tool-resources",
            "evaluation": f"{prefix}-{cfg.region}-evaluation",
            # The evaluator Lambda's own execution role, whose only policy is its own log
            # group: the function reads the spans it was handed and calls nothing.
            "evaluator": f"{prefix}-{cfg.region}-evaluator",
        },
        tool_targets={tool: f"{prefix}-{tool}" for tool in TOOL_NAMES},
        # Target names take dashes: `name` matches ([0-9a-zA-Z][-]?){1,100}, with no
        # underscores, so the role key cannot be used as a target name directly. The
        # derivation is the contract's, because the orchestrator builds the same name to
        # POST to {gatewayUrl}/{targetName}/invocations and no discovery call would tell
        # either side it had guessed wrong.
        agent_targets={role: contract.agent_target_name(role, prefix)
                       for role in contract.SPECIALIST_ROLES},
        # S3 is globally namespaced, so the bucket name carries the account id. It is
        # computed at run time and never committed.
        bucket=f"{prefix}-artifacts-{account}-{cfg.region}",
        ecr_repository=f"{prefix}-agent",
        tool_gateway=f"{prefix}-tools-gateway",
        agent_gateway=f"{prefix}-agents-gateway",
        memory=f"{prefix}_memory",
        memory_strategies={"house_style": f"{prefix}_house_style",
                           "workups": f"{prefix}_workups"},
        # Underscores, not dashes: `name` on CreateCodeInterpreter and CreateBrowser
        # matches `[a-zA-Z][a-zA-Z0-9_]{0,47}`, which admits no `-` at all. Not
        # region-qualified, because both namespaces are already per-region.
        code_interpreter=f"{prefix}_code_interpreter",
        browser=f"{prefix}_browser",
        evaluation_configs={role: f"{prefix}_{role}_eval" for role in contract.ROLES},
        evaluator_lambda=f"{prefix}-{EVALUATOR_LAMBDA_NAME}",
        # Underscores, no hyphens: CustomEvaluatorName is [a-zA-Z][a-zA-Z0-9_]{0,47}.
        evaluator=f"{prefix}_{EVALUATOR_NAME_SUFFIX}",
        manifest=resource_manifest_path(cfg),
    )
