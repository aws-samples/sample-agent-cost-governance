"""The GO/NO-GO gate. ``python -m deploy preflight [--json] [--dry-run]``

Not having this cost days on the predecessor of this project, so it is the first command in
the README, it runs against any account, and it names precisely what is missing.

Two properties matter more than the probe count.

**A probe tells identity from service.** This workspace's own history is the argument:
``iam:SimulatePrincipalPolicy`` reported every AgentCore action as *allowed* while the
service refused them, because the denials were service-side. An identity-side simulation
would have printed GO on an account that could not create a runtime. So the probes that
matter call the real API in a shape that cannot mutate anything, and probe 23 — the
simulation — is advisory and labelled as identity-side only.

**A probe reads every page of anything it decides on.** A list whose result drives a
verdict goes through ``agentcore.pages``; a list kept to one page because it is only
informational prints "at least N", so no operator is shown a count that reads as complete
when it is not. Probe 13 is why the rule is written down: it decided a blocking NO-GO from
one page of ``ListEvaluators`` while the deployer it gates read every page, so it could
refuse ``apply`` on an account where ``apply`` works.

**A probe has a phase as well as a class.** ``pre-provision`` probes block ``apply``.
``pre-assert`` probes — the configured span log group, Transaction Search — only WARN
before ``apply``, because the deployer is what creates them.
 Without the phase, a correct first deploy would be gated on resources that cannot
exist yet.

Exit codes: ``0`` GO (warnings allowed), ``1`` NO-GO, ``2`` configuration error.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import botocore
import botocore.session
from botocore.exceptions import ParamValidationError
from botocore.validate import validate_parameters

from agents.common import contract
from deploy import agentcore, aws
from deploy import config as config_module
from deploy import manifest as manifest_module
from deploy import ownership

REPO_ROOT = Path(__file__).resolve().parent.parent

# Classes.
CLASS_BLOCKING = "blocking"
CLASS_ADVISORY = "advisory"
CLASS_SKIPPED = "skipped"

# Phases. A pre-assert probe cannot block the deploy that creates what it probes.
PHASE_PRE_PROVISION = "pre-provision"
PHASE_PRE_ASSERT = "pre-assert"

# Verdicts.
GO = "GO"
NO_GO = "NO-GO"
WARN = "WARN"
SKIP = "SKIP"
INFO = "INFO"
PLAN = "PLAN"
PROBE_BUG = "PROBE BUG"

# The floor SDK. The `http.agentcoreRuntime` gateway-target arm and an OPTIONAL
# `protocolType` on CreateGateway were both verified present at botocore 1.43.123; no
# earlier version was checked, so the floor is declared at the start of that minor and
# probe 27 prints both numbers so a reader can see what was actually verified.
BOTOCORE_FLOOR_VERSION = "1.43.0"
BOTOCORE_VERIFIED_VERSION = "1.43.123"

CONTROL_PLANE = "bedrock-agentcore-control"
DATA_PLANE = "bedrock-agentcore"

# The four planes whose resolved host probe 3 prints. A mistyped endpoint variable shows up
# in the first screen of output rather than as a mysterious absence of cost attributes.
PLANES = (
    ("agentcore control", CONTROL_PLANE),
    ("agentcore data", DATA_PLANE),
    ("cloudwatch logs", "logs"),
    ("x-ray", "xray"),
)

# How many span-log events probe 16 samples for the distinct service.name values it prints.
# A bound rather than a full read, and the number appears in the printed line.
EVENT_SAMPLE_LIMIT = 200

# A runtime id that cannot exist, so probe 6 reaches the service and mutates nothing.
NONEXISTENT_RUNTIME_SUFFIX = "probeonly00"
BOGUS_BUILTIN_IDENTIFIER = "preflight.probe.does.not.exist"


@dataclass
class Probe:
    """One check: what it is, which API answers it, and what its failure means."""

    number: int
    title: str
    api: str
    declared_class: str
    phase: str = PHASE_PRE_PROVISION
    toggle: str = ""
    # True for a probe whose subject exists only when an inbound edge selects OAuth. It is
    # a second field rather than a `toggle` value because the two read different config: a
    # toggle is a `[primitives]` switch, and this is the pair of `[runtime]` auth keys.
    needs_oauth: bool = False

    def probe_class(self, cfg) -> str:
        """``skipped`` when the config switches off the thing this probe covers."""
        if self.toggle and not cfg.enabled(self.toggle):
            return CLASS_SKIPPED
        if self.needs_oauth and not config_module.needs_cognito(cfg):
            return CLASS_SKIPPED
        return self.declared_class

    def skip_reason(self, cfg) -> str:
        """Why this probe is skipped, in the config's own words.

        A skip with no reason reads as a probe that silently stopped running, which is the
        one thing a GO/NO-GO gate must never look like: the count stays 28 and the line
        stays, so what changed is visible as a decision.
        """
        if self.toggle and not cfg.enabled(self.toggle):
            return f"primitives.{self.toggle} = false"
        return (f"neither [runtime].{config_module.OAUTH_EDGE_KEYS[0]} nor "
                f"[runtime].{config_module.OAUTH_EDGE_KEYS[1]} is "
                f"\"{contract.AUTH_MODE_OAUTH}\", so this deployment creates no user pool")


@dataclass
class Finding:
    probe: Probe
    verdict: str
    detail: str = ""
    remediation: str = ""
    probe_class: str = ""
    extra: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "probe": self.probe.title,
            "number": self.probe.number,
            "title": self.probe.title,
            "api": self.probe.api,
            "verdict": self.verdict,
            "class": self.probe_class or self.probe.declared_class,
            "phase": self.probe.phase,
            "detail": self.detail,
            "remediation": self.remediation,
        }


# The design's 25 probes, plus the two the review requires (26 and 27), plus the collision
# gate the ownership refactor adds (28). The count is 28.
PROBES = (
    Probe(1, "caller identity", "sts:GetCallerIdentity", CLASS_BLOCKING),
    Probe(2, "region agreement", "(local)", CLASS_ADVISORY),
    Probe(3, "resolved endpoints", "(local)", CLASS_ADVISORY),
    Probe(4, "control plane", "ListAgentRuntimes", CLASS_BLOCKING),
    Probe(5, "runtime create authorized", "CreateAgentRuntime", CLASS_BLOCKING),
    Probe(6, "runtime invoke authorized", "InvokeAgentRuntime", CLASS_BLOCKING),
    Probe(7, "existing fleet", "ListAgentRuntimes + ListTagsForResource", CLASS_ADVISORY),
    Probe(8, "gateways and agent targets", "ListGateways + ListGatewayTargets",
          CLASS_BLOCKING, toggle="gateway"),
    Probe(9, "memory", "ListMemories", CLASS_BLOCKING, toggle="memory"),
    Probe(10, "browser", "StartBrowserSession", CLASS_BLOCKING, toggle="browser"),
    Probe(11, "code interpreter", "StartCodeInterpreterSession", CLASS_BLOCKING,
          toggle="code_interpreter"),
    Probe(12, "workload identity", "ListWorkloadIdentities", CLASS_ADVISORY),
    Probe(13, "online evaluation", "ListEvaluators + ListOnlineEvaluationConfigs",
          CLASS_BLOCKING, toggle="evaluation"),
    Probe(14, "bedrock models", "bedrock:GetInferenceProfile", CLASS_BLOCKING,
          toggle="model"),
    Probe(15, "transaction search", "xray:GetTraceSegmentDestination", CLASS_BLOCKING,
          phase=PHASE_PRE_ASSERT),
    Probe(16, "span log group", "logs:DescribeLogGroups", CLASS_BLOCKING,
          phase=PHASE_PRE_ASSERT),
    Probe(17, "x-ray OTLP endpoint", "signed POST", CLASS_ADVISORY,
          phase=PHASE_PRE_ASSERT),
    Probe(18, "cloudformation stacks", "cloudformation:DescribeStacks", CLASS_BLOCKING),
    Probe(19, "agentcore CFN types", "cloudformation:ListTypes", CLASS_ADVISORY),
    Probe(20, "ecr repository", "ecr:DescribeRepositories", CLASS_BLOCKING),
    Probe(21, "local container builder", "(local)", CLASS_BLOCKING),
    Probe(22, "cognito", "cognito-idp:ListUserPools", CLASS_BLOCKING, needs_oauth=True),
    Probe(23, "iam simulation (identity-side only)", "iam:SimulatePrincipalPolicy",
          CLASS_ADVISORY),
    Probe(24, "service quotas", "service-quotas:GetServiceQuota", CLASS_ADVISORY),
    Probe(25, "edgar user agent and SEC", "(local) + HEAD", CLASS_ADVISORY),
    Probe(26, "agent gateway and target bodies buildable", "(local) validate_parameters",
          CLASS_BLOCKING),
    Probe(27, "botocore floor", "(local)", CLASS_BLOCKING),
    Probe(28, "name collision with an unrecorded resource",
          "ListAgentRuntimes + ListGateways + ListGatewayTargets + ListMemories + "
          "ListOnlineEvaluationConfigs + DescribeStacks",
          CLASS_BLOCKING),
)

DESIGNED_PROBE_COUNT = 25
REVIEW_ADDED_PROBE_NUMBERS = (26, 27)
# Probe 28 is what makes a manifest entry mean ownership: before the first apply nothing in
# the account holds one of this deployment's names, so everything the manifest later
# records is this deployer's.
OWNERSHIP_ADDED_PROBE_NUMBERS = (28,)


def probe(number: int) -> Probe:
    for item in PROBES:
        if item.number == number:
            return item
    raise KeyError(f"there is no probe {number}; they are 1..{len(PROBES)}.")


# --------------------------------------------------------------------------------------
# Classification, which is the whole value of probes 5, 6, 10 and 11
# --------------------------------------------------------------------------------------

REACHABLE_AND_AUTHORIZED_CODES = (
    "ValidationException", "ResourceNotFoundException", "ConflictException",
    "ThrottlingException",
)
GATE_CODES = ("AccessDeniedException", "UnauthorizedException", "AccessDenied")


def classify(exc) -> tuple:
    """``(verdict, detail)`` for a deliberately rejected mutating probe.

    * ``ValidationException`` / ``ResourceNotFoundException`` — the request was signed,
      sent, understood and refused on its content, so the caller is **reachable and
      authorized**. GO.
    * ``AccessDeniedException`` — the gate. NO-GO, with the service's message verbatim.
    * ``ParamValidationError`` — the body never left the machine, so this is a **probe
      bug**, reported as such and never as an account finding.
    """
    if isinstance(exc, ParamValidationError):
        return PROBE_BUG, (
            f"the probe body did not pass client-side validation, so it never reached AWS: "
            f"{exc}. This is a defect in the probe, not a finding about the account."
        )
    response = getattr(exc, "response", None) or {}
    error = response.get("Error") or {}
    code = error.get("Code") or type(exc).__name__
    message = error.get("Message") or str(exc)
    request_id = (response.get("ResponseMetadata") or {}).get("RequestId", "")
    detail = f"{code}: {message}" + (f" (request id {request_id})" if request_id else "")
    if code in REACHABLE_AND_AUTHORIZED_CODES:
        return GO, f"{code} (expected) - reachable and authorized"
    if code in GATE_CODES:
        return NO_GO, detail
    return WARN, detail


# --------------------------------------------------------------------------------------
# Probe 5's body: complete, and rejectable only by the service
# --------------------------------------------------------------------------------------


def runtime_create_probe_body(account: str, region: str, partition: str = "aws") -> dict:
    """A ``CreateAgentRuntime`` body with every required member present and a name the
    service must reject.

    "A body missing a required member" never reaches AWS at all: botocore validates
    required members client-side before signing, so the obvious probe raises
    ``ParamValidationError`` on every account, healthy or not, while claiming to be the most
    valuable line in the gate. ``agentRuntimeName`` here deliberately violates
    ``[a-zA-Z][a-zA-Z0-9_]{0,47}`` with a leading digit, so the request is signed and sent
    and the service is the one that says no.
    """
    return {
        "agentRuntimeName": "0-preflight-probe-invalid-name",
        "agentRuntimeArtifact": {"containerConfiguration": {
            "containerUri": (f"{account}.dkr.ecr.{region}.amazonaws.com/preflight-probe"
                             f"@sha256:{'0' * 64}"),
        }},
        "roleArn": f"arn:{partition}:iam::{account}:role/preflight-probe-does-not-exist",
        "networkConfiguration": {"networkMode": "PUBLIC"},
    }


# --------------------------------------------------------------------------------------
# Probe 26: a local probe, because the body may be unbuildable before it is unauthorized
# --------------------------------------------------------------------------------------


def observed_inbound_auth(described: dict) -> str:
    """One runtime's **deployed** inbound posture, and which client it allowlists.

    Read off ``GetAgentRuntime`` rather than from the config, because this probe's job is to
    report what is there. The allowed client id is named because "all four carry a JWT
    authorizer" is true of both a correct fleet and one where every runtime allowlists the
    same client — and that second fleet has no recursion control at the verifier.
    """
    jwt = ((described.get("authorizerConfiguration") or {})
           .get("customJWTAuthorizer") or {})
    if not jwt:
        return "none (IAM/SigV4)"
    clients = jwt.get("allowedClients") or []
    audience = jwt.get("allowedAudience") or []
    if clients:
        return f"customJWTAuthorizer (allowedClients {', '.join(clients)})"
    if audience:
        return f"customJWTAuthorizer (allowedAudience {', '.join(audience)})"
    return "customJWTAuthorizer (NO allowlist - any client this issuer serves)"


def resolving_model_path(service: str) -> str:
    """Which directory in botocore's loader search path supplies this service's model.

    Printed by probe 26 and by the banner, because "the member is required" and "the member
    is required *in the model this machine resolves*" are different statements and only the
    second one is ever true.
    """
    session = botocore.session.get_session()
    loader = session.get_component("data_loader")
    for path in loader.search_paths:
        candidate = Path(path) / service
        if candidate.is_dir():
            return str(candidate)
    return "(not found in any search path)"


def override_directories() -> list:
    """Every search-path directory that is not botocore's own bundled data directory."""
    session = botocore.session.get_session()
    loader = session.get_component("data_loader")
    bundled = str(Path(botocore.__file__).parent / "data")
    return [path for path in loader.search_paths
            if str(Path(path)) != bundled and (Path(path) / CONTROL_PLANE).is_dir()]


def _resolved_input_shape(service: str, operation: str):
    session = botocore.session.get_session()
    return session.get_service_model(service).operation_model(operation).input_shape


def agent_gateway_bodies_probe(cfg, names, printer=print) -> Finding:
    """Can the agent gateway and the agent target bodies even be BUILT on this SDK?

    Both are validated against the **resolved** model rather than the bundled one, because
    the resolved model is the one the deployer's own calls will be validated against. Under
    a stale override ``protocolType`` is *required* on ``CreateGateway``, so there the agent
    **gateway** is unbuildable, not merely its target — and the target arm
    (``http.agentcoreRuntime``) may not exist at all.
    """
    this = probe(26)
    if not cfg.runtime.agent_gateway:
        return Finding(this, SKIP, "[runtime].agent_gateway = false, so no agent gateway "
                                   "and no agent target is built.", probe_class=CLASS_SKIPPED)
    model_path = resolving_model_path(CONTROL_PLANE)
    account = "0" * 12
    runtime_arn = (f"arn:aws:bedrock-agentcore:{cfg.region}:{account}:runtime/"
                   f"{names.runtimes[contract.ROLE_MARKET_DATA]}-abcdefghij")
    bodies = (
        ("CreateGateway", agentcore.agent_gateway_body(
            names, f"arn:aws:iam::{account}:role/{names.roles['agents-gateway']}")),
        ("CreateGatewayTarget", agentcore.agent_target_body(
            "probe-gateway-abcdefghij", names, contract.ROLE_MARKET_DATA, runtime_arn)),
    )
    failures = []
    for operation, body in bodies:
        try:
            validate_parameters(body, _resolved_input_shape(CONTROL_PLANE, operation))
        except ParamValidationError as exc:
            failures.append(f"{operation}: {exc}")
    if not failures:
        return Finding(this, GO,
                       f"both bodies build against the model in {model_path}",
                       probe_class=CLASS_BLOCKING)
    return Finding(
        this, NO_GO,
        f"the model resolving from {model_path} cannot build the agent-gateway bodies: "
        + " | ".join(failures),
        remediation=(
            "Two ways forward, and both are one change. Either set "
            "[runtime].agent_gateway = false, which removes the agent gateway, its role "
            "and its three targets and makes the multi-agent-through-Gateway case report "
            f"SKIP; or install a botocore at or above {BOTOCORE_FLOOR_VERSION} (the arm "
            f"and the optional protocolType were verified at {BOTOCORE_VERIFIED_VERSION}) "
            "and remove any stale AgentCore override from the loader search path."
        ),
        probe_class=CLASS_BLOCKING,
    )


def botocore_floor_probe(cfg) -> Finding:
    """The installed botocore against the declared floor.

    Blocking when ``[runtime].agent_gateway`` is true, because there the floor is a hard
    prerequisite rather than a nicety: below it the agent gateway's create body cannot be
    built at all. Advisory otherwise.
    """
    this = probe(27)
    installed = botocore.__version__
    declared_class = CLASS_BLOCKING if cfg.runtime.agent_gateway else CLASS_ADVISORY
    detail = (f"botocore {installed} installed; floor {BOTOCORE_FLOOR_VERSION}, verified at "
              f"{BOTOCORE_VERIFIED_VERSION}")
    if _version_tuple(installed) >= _version_tuple(BOTOCORE_FLOOR_VERSION):
        return Finding(this, GO, detail, probe_class=declared_class)
    verdict = NO_GO if declared_class == CLASS_BLOCKING else WARN
    return Finding(this, verdict, detail,
                   remediation=f"upgrade botocore to {BOTOCORE_FLOOR_VERSION} or later.",
                   probe_class=declared_class)


def _version_tuple(value: str) -> tuple:
    parts = []
    for piece in value.split("."):
        digits = "".join(character for character in piece if character.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


# --------------------------------------------------------------------------------------
# The dry-run plan
# --------------------------------------------------------------------------------------


def probe_plan(cfg) -> list:
    """One PLAN finding per probe, naming the API each would call. Builds no client."""
    findings = []
    for item in PROBES:
        probe_class = item.probe_class(cfg)
        if probe_class == CLASS_SKIPPED:
            findings.append(Finding(item, SKIP, item.skip_reason(cfg),
                                    probe_class=CLASS_SKIPPED))
        else:
            findings.append(Finding(item, PLAN, f"would call {item.api}",
                                    probe_class=probe_class))
    return findings


# --------------------------------------------------------------------------------------
# The live probes
# --------------------------------------------------------------------------------------


class Preflight:
    """Runs the probes against one account. Every client comes from ``deploy/aws.py``."""

    def __init__(self, cfg, names, account: str, printer=print, manifest: dict = None):
        self.cfg = cfg
        self.names = names
        self.account = account
        self.printer = printer
        self.partition = "aws"
        # An absent manifest means "nothing is recorded", which is the intended reading:
        # an existing fleet with no manifest in hand is exactly the collision probe 28
        # exists to report.
        self.manifest = manifest if manifest is not None else manifest_module.new_manifest()

    def client(self, service: str):
        return aws.client(service, self.cfg.region)

    def run(self) -> list:
        findings = []
        for item in PROBES:
            if item.probe_class(self.cfg) == CLASS_SKIPPED:
                findings.append(Finding(item, SKIP, item.skip_reason(self.cfg),
                                        probe_class=CLASS_SKIPPED))
                continue
            handler = getattr(self, f"probe_{item.number:02d}")
            try:
                findings.append(handler())
            except Exception as exc:  # noqa: BLE001 - a probe never aborts the gate
                verdict, detail = classify(exc)
                findings.append(Finding(item, verdict, detail,
                                        probe_class=item.probe_class(self.cfg)))
        return findings

    def _finding(self, number: int, verdict: str, detail: str, remediation: str = "",
                 extra=None) -> Finding:
        item = probe(number)
        return Finding(item, verdict, detail, remediation,
                       probe_class=item.probe_class(self.cfg), extra=list(extra or ()))

    # -- 1..3 -------------------------------------------------------------------------

    def probe_01(self) -> Finding:
        identity = self.client("sts").get_caller_identity()
        arn = identity["Arn"]
        self.partition = arn.split(":")[1]
        return self._finding(1, GO,
                             f"{arn.rsplit('/', 1)[0].split(':')[-1]} in account "
                             f"{identity['Account']}, partition {self.partition}")

    def probe_02(self) -> Finding:
        import os

        ambient = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
        if ambient and ambient != self.cfg.region:
            return self._finding(2, WARN,
                                 f"config says {self.cfg.region}, the environment says "
                                 f"{ambient}. Every client is built with the config's "
                                 "region, so the environment's value is ignored.")
        return self._finding(2, INFO, f"region {self.cfg.region}")

    def probe_03(self) -> Finding:
        lines = []
        for label, service in PLANES:
            resolved = aws.resolved_endpoint(self.client(service))
            lines.append(f"{label}: {resolved}")
        profile = self.cfg.endpoints.get(self.cfg.stage) or "(SDK default resolution)"
        return self._finding(3, INFO,
                             f"stage {self.cfg.stage}, profile {profile}", extra=lines)

    # -- 4..7 -------------------------------------------------------------------------

    def probe_04(self) -> Finding:
        # One page on purpose: the verdict is "the call was authorized and answered", and
        # the count is informational, so it is reported as "at least" rather than paged.
        response = self.client(CONTROL_PLANE).list_agent_runtimes()
        count = len(response.get("agentRuntimes") or [])
        return self._finding(4, GO, f"200, at least {count} runtime(s) visible")

    def probe_05(self) -> Finding:
        body = runtime_create_probe_body(self.account, self.cfg.region, self.partition)
        try:
            self.client(CONTROL_PLANE).create_agent_runtime(**body)
        except Exception as exc:  # noqa: BLE001 - classification is the point
            verdict, detail = classify(exc)
            return self._finding(
                5, verdict, detail,
                remediation=(
                    "the caller's identity policy must allow "
                    "bedrock-agentcore:CreateAgentRuntime, and the account must be enabled "
                    "for the AgentCore control plane. Who can grant it: your account "
                    "administrator, or AWS Support for service enablement."
                ) if verdict == NO_GO else "")
        return self._finding(5, WARN,
                             "the probe body was ACCEPTED, which should be impossible: the "
                             "name violates AgentRuntimeName. Check for a stray runtime "
                             "named 0-preflight-probe-invalid-name.")

    def probe_06(self) -> Finding:
        arn = (f"arn:{self.partition}:bedrock-agentcore:{self.cfg.region}:{self.account}:"
               f"runtime/preflight_probe-{NONEXISTENT_RUNTIME_SUFFIX}")
        try:
            self.client(DATA_PLANE).invoke_agent_runtime(
                agentRuntimeArn=arn, payload=json.dumps({"probe": True}).encode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            verdict, detail = classify(exc)
            return self._finding(
                6, verdict, detail,
                remediation=(
                    "the caller's identity policy must allow "
                    "bedrock-agentcore:InvokeAgentRuntime on "
                    f"arn:{self.partition}:bedrock-agentcore:{self.cfg.region}:"
                    f"<account-id>:runtime/{self.names.prefix}_*, and the account must be "
                    "enabled for the runtime data plane."
                ) if verdict == NO_GO else "")
        return self._finding(6, WARN, "a runtime id that cannot exist was accepted")

    def probe_07(self) -> Finding:
        control = self.client(CONTROL_PLANE)
        lines = []
        # Every page: FR-6.2 asks for the inbound auth mode of *each* runtime in the
        # fleet, and an account with unrelated runtimes pushes fleet members off page one,
        # so a one-page read would print a short inventory that looks complete.
        for summary in agentcore.pages(control, "list_agent_runtimes", "agentRuntimes"):
            name = summary.get("agentRuntimeName", "")
            if not name.startswith(self.names.prefix + "_"):
                continue
            tags = (control.list_tags_for_resource(
                resourceArn=summary["agentRuntimeArn"]).get("tags") or {})
            described = control.get_agent_runtime(
                agentRuntimeId=summary["agentRuntimeId"])
            role = tags.get(config_module.ROLE_TAG_KEY, "(none)")
            digest = ((described.get("agentRuntimeArtifact") or {})
                      .get("containerConfiguration") or {}).get("containerUri", "")
            lines.append(f"{name}: {summary.get('status')}, inbound auth "
                         f"{observed_inbound_auth(described)}, "
                         f"role tag {role}, "
                         f"image {digest.rsplit('@', 1)[-1][:19]}")
        extra = list(lines)
        if lines:
            # What the config would apply, beside what is deployed. The two disagreeing is
            # the failure this line exists for: a SigV4 orchestrator against JWT-authorized
            # specialists is a 403 from the platform's verifier — so "both look fine
            # individually" is exactly the reading to prevent. A runtime with no authorizer
            # reports "none (IAM/SigV4)" on both sides, which is a match, not a gap.
            extra.append("config would apply: " + ", ".join(
                f"{fleet_role}={agentcore.printable_inbound_auth(self.cfg, fleet_role)}"
                for fleet_role in contract.ROLES))
        return self._finding(7, INFO, f"{len(lines)} fleet runtime(s)", extra=extra)

    # -- 8..14 ------------------------------------------------------------------------

    def probe_08(self) -> Finding:
        control = self.client(CONTROL_PLANE)
        lines = []
        agent_gateway_id = ""
        # Every page, for the same reason as probe 7, and one more: this is the single
        # place a pre-existing gateway's wrong authorizerType becomes visible, and a
        # one-page read can print nothing at all on the account that has it.
        for gateway in agentcore.pages(control, "list_gateways", "items"):
            name = gateway.get("name", "")
            if not name.startswith(self.names.prefix):
                continue
            described = control.get_gateway(gatewayIdentifier=gateway["gatewayId"])
            lines.append(f"{name}: authorizerType "
                         f"{described.get('authorizerType', '(unknown)')}, protocolType "
                         f"{described.get('protocolType', '(absent)')}")
            if name == self.names.agent_gateway:
                agent_gateway_id = gateway["gatewayId"]
        if agent_gateway_id and self.cfg.runtime.agent_gateway:
            url = control.get_gateway(
                gatewayIdentifier=agent_gateway_id).get("gatewayUrl", "")
            for target in agentcore.pages(control, "list_gateway_targets", "items",
                                          gatewayIdentifier=agent_gateway_id):
                described = control.get_gateway_target(
                    gatewayIdentifier=agent_gateway_id, targetId=target["targetId"])
                # Runtime targets do NOT aggregate into tools/list, so there is no tool
                # list to expect here. What a reader needs is the status, when it last
                # synchronised and the path a caller must POST to.
                lines.append(
                    f"agent target {target.get('name')}: {described.get('status')}, "
                    f"lastSynchronizedAt {described.get('lastSynchronizedAt', '(never)')}, "
                    f"path {agentcore.agent_target_path(url, target.get('name', ''))}")
        return self._finding(8, GO, f"{len(lines)} gateway/target line(s)", extra=lines)

    def probe_09(self) -> Finding:
        # One page: the verdict is reachability, the count is informational.
        memories = self.client(CONTROL_PLANE).list_memories().get("memories") or []
        return self._finding(9, GO,
                             f"at least {len(memories)} memory resource(s) visible")

    def probe_10(self) -> Finding:
        try:
            self.client(DATA_PLANE).start_browser_session(
                browserIdentifier=BOGUS_BUILTIN_IDENTIFIER)
        except Exception as exc:  # noqa: BLE001
            verdict, detail = classify(exc)
            return self._finding(10, verdict, detail)
        return self._finding(10, WARN, "a bogus browser identifier was accepted")

    def probe_11(self) -> Finding:
        try:
            self.client(DATA_PLANE).start_code_interpreter_session(
                codeInterpreterIdentifier=BOGUS_BUILTIN_IDENTIFIER)
        except Exception as exc:  # noqa: BLE001
            verdict, detail = classify(exc)
            return self._finding(11, verdict, detail)
        return self._finding(11, WARN, "a bogus code interpreter identifier was accepted")

    def probe_12(self) -> Finding:
        # One page: INFO, and no verdict is taken from the count.
        identities = self.client(CONTROL_PLANE).list_workload_identities()
        count = len(identities.get("workloadIdentities") or [])
        return self._finding(12, INFO, f"at least {count} workload identity/identities")

    def probe_13(self) -> Finding:
        control = self.client(CONTROL_PLANE)
        # Every page of ListEvaluators, because this probe's NO-GO is blocking and
        # deploy/evaluation.py decides the same thing from every page. A one-page read
        # here refused `apply` on an account where `apply` succeeds, and told the operator
        # to switch off a primitive that works: an account with its own custom evaluators
        # is all it takes to push the built-ins off page one, and the order of that list
        # is not something this repository controls.
        builtins = [summary["evaluatorId"]
                    for summary in agentcore.pages(control, "list_evaluators",
                                                   "evaluators")
                    if summary.get("evaluatorType") == "Builtin"
                    and summary.get("level") == "SESSION"]
        # One page, and informational only: no verdict is taken from this count, so it is
        # reported as "at least".
        existing = len((control.list_online_evaluation_configs()
                        .get("onlineEvaluationConfigs") or []))
        if not builtins:
            return self._finding(
                13, NO_GO,
                "ListEvaluators is authorized but returned no Builtin evaluator at SESSION "
                f"level on any page; at least {existing} existing config(s)",
                remediation="name ids in [evaluation].evaluator_ids, or set "
                            "[primitives].evaluation = false.")
        return self._finding(13, GO,
                             f"{len(builtins)} session-level built-in(s): "
                             f"{', '.join(builtins[:5])}; at least {existing} existing "
                             "config(s)")

    def probe_14(self) -> Finding:
        from deploy import stacks
        bedrock = self.client("bedrock")
        lines, legacy = [], []
        for label, model_id in (("primary", self.cfg.model.primary),
                                ("secondary", self.cfg.model.secondary)):
            profile = bedrock.get_inference_profile(inferenceProfileIdentifier=model_id)
            base_id = stacks.base_model_id(model_id)
            try:
                lifecycle = ((bedrock.get_foundation_model(modelIdentifier=base_id)
                              .get("modelDetails") or {}).get("modelLifecycle") or {}
                             ).get("status", "unknown")
            except Exception as exc:  # noqa: BLE001 - informational; the profile resolved
                lifecycle = f"unread ({type(exc).__name__})"
            if lifecycle == "LEGACY":
                legacy.append(f"[model].{label} {model_id}")
            lines.append(f"{label} {model_id}: {profile.get('status', 'present')}, "
                         f"foundation model {base_id} {lifecycle}")
        if legacy:
            # WARN, not NO-GO: Bedrock still serves a LEGACY model to an account that used
            # it in the last 30 days, and this probe cannot see usage. An account that has
            # not gets "This Model is marked by provider as Legacy" on every model call,
            # and every turn of a traffic run then completes without doing any work.
            return self._finding(
                14, WARN, "LEGACY model(s): " + ", ".join(legacy),
                remediation="set a newer ACTIVE inference profile in [model] (`aws bedrock "
                            "list-inference-profiles`) and re-run `deploy apply`.",
                extra=lines)
        return self._finding(14, GO, "both model ids resolve", extra=lines)

    # -- 15..17, the pre-assert phase -------------------------------------------------

    def probe_15(self) -> Finding:
        from deploy import observability

        state = observability.read_state(self.client("xray"))
        detail = (f"destination {state['destination']}, indexing "
                  f"{state['indexing_percentage']}%")
        if not observability.enabled(state):
            return self._finding(
                15, WARN, detail + " - the deployer enables it, so this is a pre-assert "
                                   "check and does not block apply",
                remediation="run `python -m deploy apply`, which enables Transaction "
                            "Search and records that it did.")
        if (state["indexing_percentage"] or 0) < 100:
            return self._finding(
                15, WARN, detail,
                remediation="below 100% the span stream is sampled, so every per-session "
                            "count the assertions make is an under-count.")
        return self._finding(15, GO, detail)

    def probe_16(self) -> Finding:
        logs = self.client("logs")
        group = self.cfg.observability.span_log_group
        # Every page. This is a prefix listing, not a lookup: an account whose groups all
        # begin with this one's name can push the exact match off page one, and the WARN
        # below is what a reader acts on, so the decision is a gating one.
        matching = [item for item in
                    agentcore.pages(logs, "describe_log_groups", "logGroups",
                                    logGroupNamePrefix=group)
                    if item.get("logGroupName") == group]
        if not matching:
            return self._finding(
                16, WARN, f"{group} does not exist yet - pre-assert, so it does not block "
                          "apply",
                remediation="the enriched spans land here; without it every case fails at "
                            "the span-source check.")
        service_names = sorted(self._service_names_in(logs, group))
        return self._finding(
            16, GO,
            f"{group} exists, retention "
            f"{matching[0].get('retentionInDays', 'never')}",
            extra=[f"service.name values in the first {EVENT_SAMPLE_LIMIT} events: "
                   f"{', '.join(service_names) if service_names else '(none yet)'}"])

    def _service_names_in(self, logs, group: str, limit: int = EVENT_SAMPLE_LIMIT) -> set:
        """The distinct ``service.name`` values in a sample of the configured group.

        This is how an evaluation ``serviceNames`` mismatch becomes visible: four configs
        each watching a name nothing emits would sample nothing and report success.

        A bounded sample on purpose, and not a pagination defect: nothing branches on the
        set, and walking every page of a span log group is unbounded work for a line of
        output. The bound is in the printed text, so an absent name reads as "not in the
        sample" rather than as "not emitted".
        """
        found = set()
        try:
            events = logs.filter_log_events(logGroupName=group, limit=limit)
        except Exception:  # noqa: BLE001 - an unreadable group is probe 16's own verdict
            return found
        for event in events.get("events") or []:
            try:
                document = json.loads(event.get("message") or "{}")
            except ValueError:
                continue
            value = ((document.get("resource") or {}).get("attributes") or {}).get(
                contract.SERVICE_NAME_KEY)
            if value:
                found.add(value)
        return found

    def probe_17(self) -> Finding:
        # The OTLP trace endpoint is only used by the raw-OTLP variation, and probing it
        # needs a signed empty POST, which is more machinery than an advisory line is worth
        # before there is anything to send. The derived URL is reported instead.
        return self._finding(17, INFO,
                             "the OTLP trace endpoint is derived from the X-Ray plane and "
                             "exercised by the raw-OTLP case, not by this gate")

    # -- 18..25 -----------------------------------------------------------------------

    def probe_18(self) -> Finding:
        cloudformation = self.client("cloudformation")
        lines = []
        for key, name in sorted(self.names.stacks.items()):
            try:
                stacks = cloudformation.describe_stacks(StackName=name)["Stacks"]
                lines.append(f"{name}: {stacks[0]['StackStatus']}")
            except Exception:  # noqa: BLE001 - absent is the normal first-run case
                lines.append(f"{name}: does not exist yet")
        return self._finding(18, GO, "cloudformation is usable", extra=lines)

    def probe_19(self) -> Finding:
        # One page, informational: nothing in this repository branches on the answer, and
        # ListTypes pages on `NextToken` rather than the `nextToken` the AgentCore lists
        # use, so it is reported as "at least" instead of being run through
        # agentcore.pages. The absence line says "on the first page" for the same reason.
        types = self.client("cloudformation").list_types(
            Type="RESOURCE", Visibility="PUBLIC")
        matching = [item["TypeName"] for item in types.get("TypeSummaries") or []
                    if item.get("TypeName", "").startswith("AWS::BedrockAgentCore::")]
        if matching:
            return self._finding(19, INFO,
                                 f"at least {len(matching)} AgentCore CloudFormation "
                                 "type(s) registered; the control plane could move into a "
                                 "fifth stack", extra=matching[:10])
        return self._finding(19, INFO,
                             "no AWS::BedrockAgentCore:: resource type on the first page "
                             "of registered types, so the control plane stays API-driven")

    def probe_20(self) -> Finding:
        try:
            self.client("ecr").describe_repositories(
                repositoryNames=[self.names.ecr_repository])
            return self._finding(20, GO, f"{self.names.ecr_repository} exists")
        except Exception as exc:  # noqa: BLE001
            verdict, _detail = classify(exc)
            if verdict == NO_GO:
                raise
            self.client("ecr").describe_repositories()
            return self._finding(20, GO,
                                 f"ecr is usable; {self.names.ecr_repository} does not "
                                 "exist yet and the foundation stack creates it")

    def probe_21(self) -> Finding:
        from deploy import artifacts

        # Only names from the fixed artifacts.BUILDERS tuple are resolved; no external input.
        builder = next((candidate for candidate in artifacts.BUILDERS
                        if shutil.which(candidate)), "")
        if not builder:
            return self._finding(
                21, NO_GO, "no container builder found",
                remediation="the agent image is built for " + artifacts.IMAGE_PLATFORM
                            + ", so install " + " or ".join(artifacts.BUILDERS) + ".")
        # Literal argument lists, one per supported builder, so no value reaches the process
        # call from outside this source file. Keep in step with artifacts.BUILDERS.
        if builder == "finch":
            result = subprocess.run(["finch", "version"], capture_output=True, text=True)
        else:
            result = subprocess.run(["docker", "version"], capture_output=True, text=True)
        return self._finding(21, GO,
                             f"{builder}: "
                             f"{(result.stdout or '').strip().splitlines()[0] if result.stdout else 'present'}")

    def probe_22(self) -> Finding:
        # Reached only when an inbound edge selects oauth; otherwise `run` reports it as a
        # SKIP with the reason, because a deployment that creates no user pool does not
        # need cognito-idp authorized and must not NO-GO for lacking it.
        #
        # MaxResults=1 deliberately, and NOT a pagination defect: this probe tests whether
        # ListUserPools is authorized, not what the account holds. Paging it would turn an
        # authorization check into an inventory walk of pools that are none of its
        # business, so the count is reported as "in the first page" and nothing branches
        # on it.
        pools = self.client("cognito-idp").list_user_pools(MaxResults=1)
        return self._finding(22, GO,
                             f"cognito is reachable ({len(pools.get('UserPools') or [])} "
                             "pool(s) in the first page)")

    def probe_23(self) -> Finding:
        return self._finding(
            23, INFO,
            "identity-side only - it does not prove the service will accept the call. On "
            "the predecessor of this project every AgentCore action simulated as `allowed` "
            "while the service refused them, because the denials were service-side. Probes "
            "5, 6, 10 and 11 are the ones that answer this question.")

    def probe_24(self) -> Finding:
        # One page, informational, and ListServiceQuotas pages on `NextToken`: reported as
        # "at least" rather than paged, like probe 19.
        quotas = self.client("service-quotas")
        listed = quotas.list_service_quotas(ServiceCode="bedrock-agentcore")
        lines = [f"{item['QuotaName']}: {item.get('Value')}"
                 for item in listed.get("Quotas") or []
                 if "runtime" in item.get("QuotaName", "").lower()]
        return self._finding(24, INFO, f"at least {len(lines)} runtime-related quota(s)",
                             extra=lines)

    def probe_25(self) -> Finding:
        user_agent = self.cfg.data.edgar_user_agent
        if "@" not in user_agent:
            return self._finding(
                25, WARN, "[data].edgar_user_agent names no contact email",
                remediation="SEC requires a descriptive User-Agent; a placeholder gets the "
                            "whole account rate limited.")
        return self._finding(25, INFO, f"edgar_user_agent is set ({len(user_agent)} chars)")

    def probe_26(self) -> Finding:
        return agent_gateway_bodies_probe(self.cfg, self.names, printer=self.printer)

    def probe_27(self) -> Finding:
        return botocore_floor_probe(self.cfg)

    def probe_28(self) -> Finding:
        """The collision gate: does anything hold one of our names without a record?

        This is the probe the ownership model rests on. ``apply`` is find-then-create, so a
        resource already occupying one of this deployment's names would be adopted silently
        and then deleted by ``teardown --confirm-delete``. Deciding that at runtime from a
        per-resource flag was wrong three times; deciding it here is read-only, happens
        before anything is created, and the remedy is a different ``name_prefix``.

        Every list behind the verdict is read to the last page through
        ``agentcore.pages``: an account whose other workloads fill page one would otherwise
        report "no collision" and then collide.
        """
        found, others = ownership.sweep(
            self.client(CONTROL_PLANE), self.cfg, self.names, self.manifest,
            cloudformation=self.client("cloudformation"))
        checked = len(ownership.expected(self.cfg, self.names))
        extra = [f"also matching the prefix, and not a name this deployment creates: "
                 f"{line}" for line in others]
        if not found:
            return self._finding(
                28, GO,
                f"no unrecorded resource holds any of this deployment's {checked} name(s)",
                extra=extra)
        return self._finding(
            28, NO_GO,
            f"{len(found)} resource(s) hold one of this deployment's {checked} name(s) and "
            "the manifest does not record them",
            remediation=(
                f"`apply` would adopt {len(found)} resource(s) it has no record of "
                "creating, and `teardown --confirm-delete` would then delete them. "
                + ownership.REMEDIATION),
            extra=[line.strip() for line in ownership.describe(found)] + extra)


# --------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------

VERDICT_WIDTH = 9


def banner(cfg, names, account: str) -> str:
    overrides = override_directories()
    override_line = (f"model override in the loader search path: {overrides[0]}"
                     if overrides else
                     "no model override in the loader search path (botocore's own data)")
    return (
        f"AgentCore cost-governance preflight - region {cfg.region}, stage {cfg.stage}, "
        f"account {account}, prefix {names.prefix}\n"
        f"  {override_line}\n"
        f"  botocore {botocore.__version__}; control-plane model from "
        f"{resolving_model_path(CONTROL_PLANE)}"
    )


def render(findings: list) -> str:
    lines = []
    for finding in findings:
        lines.append(
            f"  [{finding.verdict:^{VERDICT_WIDTH}}] "
            f"{finding.probe.number:02d} {finding.probe.title:<38} "
            f"{finding.probe.api:<34} {finding.probe.phase:<13} {finding.detail}"
        )
        for extra in finding.extra:
            lines.append(f"{'':>14}{extra}")
    return "\n".join(lines)


def gates(findings: list) -> list:
    """The blocking failures, which are what decide the exit code."""
    return [finding for finding in findings
            if finding.verdict == NO_GO
            and (finding.probe_class or finding.probe.declared_class) == CLASS_BLOCKING]


def warnings(findings: list) -> list:
    return [finding for finding in findings if finding.verdict in (WARN, PROBE_BUG)]


def summary(findings: list) -> str:
    blocking = gates(findings)
    warned = warnings(findings)
    if not blocking:
        head = f"==== GO - 0 blocking gates, {len(warned)} warning(s) ===="
    else:
        head = (f"==== NO-GO - {len(blocking)} blocking gate(s), "
                f"{len(warned)} warning(s) ====")
    lines = ["", head, ""]
    for index, finding in enumerate(blocking, start=1):
        lines.append(f" {index}. {finding.probe.title} ({finding.probe.api})")
        lines.append(f"    Observed: {finding.detail}")
        if finding.remediation:
            lines.append(f"    Needed:   {finding.remediation}")
        lines.append("")
    for finding in warned:
        lines.append(f" WARN {finding.probe.number:02d} {finding.probe.title}: "
                     f"{finding.detail}")
        if finding.remediation:
            lines.append(f"      {finding.remediation}")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m deploy preflight",
        description="GO/NO-GO gate for an AgentCore cost-governance deployment.",
    )
    parser.add_argument("--config", default="config/example.toml",
                        help="the TOML configuration to read (default: %(default)s)")
    parser.add_argument("--account", default="",
                        help="the 12-digit account id; otherwise FINRES_ACCOUNT_ID, "
                             "otherwise sts:GetCallerIdentity")
    parser.add_argument("--manifest", default="",
                        help="where the resource manifest is read "
                             "(default: the path the name table derives). Probe 28 reads "
                             "it: a resource holding one of this deployment's names that "
                             "this file does not record is a blocking collision")
    parser.add_argument("--json", action="store_true",
                        help="emit the findings as JSON so CI can consume the gate")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the probe plan and construct no client at all")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config_module.load(args.config, dry_run=args.dry_run)
    except config_module.ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    # Diagnostics go to stderr, so `--json` on stdout stays parseable.
    for relaxation in cfg.relaxations:
        print(f"NOTE  {relaxation}", file=sys.stderr)

    if args.dry_run:
        aws.set_dry_run(True)
        account = config_module.ACCOUNT_PLACEHOLDER
        names = config_module.names(cfg, account)
        findings = probe_plan(cfg)
    else:
        try:
            account = config_module.resolve_account(allow_sts=True, explicit=args.account)
        except config_module.ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2
        names = config_module.names(cfg, account)
        config_module.apply_endpoint_overrides(config_module.endpoint_overrides(cfg))
        manifest_path = args.manifest or str(REPO_ROOT / names.manifest)
        findings = Preflight(cfg, names, account,
                             manifest=manifest_module.load(manifest_path)).run()

    if args.json:
        print(json.dumps([finding.as_dict() for finding in findings], indent=2))
    else:
        print(banner(cfg, names, account))
        print()
        print(render(findings))
        print(summary(findings))

    if args.dry_run:
        return 0
    return 1 if gates(findings) else 0


if __name__ == "__main__":  # pragma: no cover - exercised as `python -m deploy preflight`
    raise SystemExit(main())
