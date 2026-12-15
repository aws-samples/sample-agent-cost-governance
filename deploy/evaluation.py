"""Online evaluation: resolve evaluators once, then one config per runtime.

Evaluation here is **service-side**. ``CreateOnlineEvaluationConfig`` continuously samples
live traffic from CloudWatch logs and applies evaluators; the alternative reading — the
agent calling the ``Evaluate`` data-plane API per turn — would make the agent capture and
re-serialize spans that ADOT's exporter already owns, and would make each agent's cost
depend on its own span volume. So no agent calls an evaluation API and no execution role
holds an evaluation action.

``dataSourceConfig.cloudWatchLogs.serviceNames`` is a **fixed number of 1 item** and is
required — see the public ``CloudWatchLogsInputConfig`` reference,
https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CloudWatchLogsInputConfig.html
— so one config watches exactly one service name. With four runtimes emitting four
``service.name`` values that forces four configs, which is the same per-agent separation the
rest of this design exists for, applied to evaluation. The service name comes from
``contract.qualified_service_name(role, prefix)``, built on the one definition the
attribution chain compares against, because four configs each watching a name nothing emits
would sample nothing and report success — which is exactly what the unqualified form did:
four configs watching ``finres_<role>`` against spans that all carry
``finres_<role>.DEFAULT`` produced zero result events for the life of the fleet. The
qualified form was then proven on one config in isolation: with
``serviceNames: ["finres_orchestrator.DEFAULT"]`` that group held one event per session
while the three configs still on the unqualified name stayed empty.
"""

from __future__ import annotations

import re

from agents.common import contract
from deploy import agentcore
from deploy import config as config_module
from deploy import manifest as manifest_module

# Only session-level built-ins are attached. A TRACE or TOOL_CALL evaluator would score a
# fragment of a session, and every assertion in this project is per session.
EVALUATOR_TYPE_BUILTIN = "Builtin"
EVALUATOR_LEVEL_SESSION = "SESSION"

# Batch-only built-ins must not be attached to an ONLINE config, and the API gives exactly
# one signal to tell them apart: the evaluator's own description. ``EvaluatorSummary``
# carries evaluatorId, evaluatorName, evaluatorType, level, status, provider, description,
# kmsKeyArn, lockedForModification and two timestamps — there is no eligibility, mode or
# supported-API member on it or on ``GetEvaluator``'s response. So this filters on prose,
# deliberately and visibly. The evaluator it exists for is ``Builtin.FailureAnalysis``,
# whose description states it is supported in batch evaluation only, and which
# ``resolve_evaluators`` attached to all four ONLINE configs because no such filter existed.
BATCH_TERM = "batch"
EXCLUSIVITY_TERMS = ("only", "exclusively")
SENTENCE_SPLIT = re.compile(r"[.;\n]")

# The second way a session-level built-in can be ineligible, and it is NOT stated in the
# description the way the batch-only one is. ``UpdateOnlineEvaluationConfig`` answered:
#   Built-in evaluator(s) [Builtin.TrajectoryExactOrderMatch] cannot be used in online
#   evaluation because they require reference inputs. Evaluators with reference inputs
#   support on-demand evaluation only.
# The three Trajectory built-ins are that family. Their descriptions say only what they
# compare — "validates that actual tools match expected tools in exact order", "expected
# tools appear in order", "all expected tools are present" — so the one tell is the
# **expected** list, which is the reference input the caller has to supply and which live
# traffic has nowhere to come from. GetEvaluator carries no eligibility member either: for
# GoalSuccessRate, FailureAnalysis and TrajectoryExactOrderMatch its response differs only
# in description and rating labels.
REFERENCE_TERM = "expected tools"

# Prose is a PRE-FILTER, not the authority, and this pattern is what makes the service the
# authority instead.
#
# Why that split exists: of the five SESSION-level ``Builtin`` evaluators us-west-2 lists,
# exactly ONE can be attached to an online config — ``Builtin.GoalSuccessRate``. The other
# four are ineligible in two different ways, and only one of the two is discoverable before
# the call. ``Builtin.FailureAnalysis`` states it ("Only allowed in batch evaluation"); the
# three Trajectory built-ins state nothing, and ``GetEvaluator`` adds nothing for either —
# no eligibility, mode or supported-API member exists on any response. So a deployer that
# decides eligibility on its own can only ever be out of date with the service.
#
# ``send_with_eligibility_retry`` therefore treats a rejection as the answer: the service
# names the offending ids in brackets, those exact ids are dropped, and the call is made
# once more. The cost of an ineligibility family this module has never seen is one extra
# call and one printed line, instead of a failed apply partway through the four configs —
# which is what happened on the apply that added the reference-input rule above. The
# filter above exists only so the common path does not make a call already known to fail.
BRACKETED_IDS = re.compile(r"\[([^\]]*)\]")

# The documented ceiling: `evaluators` takes 0..25 array members and is NOT required —
# https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateOnlineEvaluationConfig.html
# The public reference is the source here rather than a local service model, because the
# installed override is a stale subset and reading a cap off it is how this project talked
# itself into a wrong Gateway shape for five rounds. Sending zero is legal for the service
# and refused here: see resolve_evaluators().
MAX_EVALUATORS = 25

# DEDICATED_LOG_GROUP is the documented default and the documented alternative to
# SOURCE_LOG_GROUP; it is sent explicitly so the destination is visible in the request
# rather than inherited. No logGroupName accompanies it, so the service creates and names
# the group under its reserved evaluations namespace — which is the namespace the evaluation
# execution role's write grant is scoped to in infra/40-agent-roles.yaml. See
# https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CloudWatchOutputConfig.html
# The dual-model compatibility check is not made here, because a pre-GA
# incompatibility belongs.
OUTPUT_CONFIG = {"cloudWatchConfig": {"resultDestination": "DEDICATED_LOG_GROUP"}}


class EvaluationError(RuntimeError):
    """Evaluation is enabled and cannot be provisioned. Never a warning: see resolve()."""


def is_online_eligible(summary: dict) -> bool:
    """Whether a built-in may be attached to an ONLINE config, read off its description.

    Text matching is a poor instrument and it is the only one the API offers (see
    ``BATCH_TERM``). Two rules keep it from doing damage in either direction:

    * the exclusivity word has to be in the **same sentence** as "batch", so a description
      that reads "scored in batch and online evaluations; only the final turn is read" is
      not mistaken for a batch-only one;
    * a summary with **no description** is kept. A listing that stopped populating the
      member would otherwise empty the whole resolution and make every deploy fatal, which
      is a much worse failure than one batch-only evaluator scoring nothing.

    Being wrong either way needs no code change: ``[evaluation].evaluator_ids`` names the
    ids verbatim and skips this path completely, and the service's own rejection is caught
    and acted on by ``send_with_eligibility_retry``.
    """
    description = (summary.get("description") or "").lower()
    if REFERENCE_TERM in description:
        return False
    for sentence in SENTENCE_SPLIT.split(description):
        if BATCH_TERM in sentence and any(term in sentence for term in EXCLUSIVITY_TERMS):
            return False
    return True


def ineligible_evaluator_ids(message: str, candidates) -> list:
    """The evaluator ids a ``ValidationException`` blames, as a subset of ``candidates``.

    Two guards keep an unrelated ``ValidationException`` from being read as an eligibility
    problem and silently shrinking the evaluator set: the message has to be about online
    evaluation, and a bracketed value only counts if it is an id this deployer actually
    sent. Anything else returns nothing, and the caller re-raises.
    """
    if "online evaluation" not in message.lower():
        return []
    wanted = list(candidates)
    rejected = []
    for group in BRACKETED_IDS.findall(message):
        for value in group.split(","):
            value = value.strip()
            if value in wanted and value not in rejected:
                rejected.append(value)
    return rejected


def send_with_eligibility_retry(send, evaluator_ids, printer=print):
    """``send(ids)`` once, retried without the ids the service rejects as online-ineligible.

    Returns ``(result, ids)`` — the ids being the set that was accepted, so the caller
    records what is live rather than what it hoped for and later roles skip the call that
    is already known to fail.

    An empty remainder is fatal for the same reason ``resolve_evaluators`` treats it as
    fatal: a config with no evaluators samples traffic and scores nothing while every
    probe reports success.
    """
    from botocore.exceptions import ClientError

    try:
        return send(evaluator_ids), list(evaluator_ids)
    except ClientError as exc:
        error = ((getattr(exc, "response", None) or {}).get("Error")) or {}
        if error.get("Code") != "ValidationException":
            raise
        rejected = ineligible_evaluator_ids(error.get("Message") or "", evaluator_ids)
        if not rejected:
            raise
        kept = [value for value in evaluator_ids if value not in rejected]
        if not kept:
            raise EvaluationError(
                "the service rejected every evaluator this deployer resolved as "
                f"ineligible for online evaluation ({', '.join(rejected)}), and a config "
                "with no evaluators would score nothing, so none was written. Name "
                "online-eligible ids in [evaluation].evaluator_ids, or set "
                "[primitives].evaluation = false. The service said: "
                f"{error.get('Message')}") from exc
        printer(f"  evaluators rejected by the service as online-ineligible: "
                f"{', '.join(rejected)} — retrying with {', '.join(kept)}")
        return send(kept), kept


def resolve_evaluators(control, cfg, printer=print) -> list:
    """The evaluator ids to attach, from the config or from ``ListEvaluators``.

    With ``[evaluation].evaluator_ids`` set, the ids are used verbatim and ``GetEvaluator``
    confirms each one. Empty means "resolve at deploy time": keep ``Builtin`` entries at
    ``SESSION`` level that ``is_online_eligible`` does not rule out as batch-only, in
    returned order, and take at most ``max_evaluators``. No built-in id is hardcoded
    anywhere, because none can be verified offline — the model's own example is an example,
    not a guarantee that the id exists in an account (I-18).

    An empty result is **fatal**, and that is this project's choice rather than the API's
    rule: the service accepts a config with no evaluators (``evaluators`` is not required),
    and such a config samples traffic and scores nothing. A demo whose evaluation probes
    report success while nothing is being evaluated is worse than a deploy that stops and
    says so, so this refuses to proceed.
    """
    if cfg.evaluation.evaluator_ids:
        for evaluator_id in cfg.evaluation.evaluator_ids:
            control.get_evaluator(evaluatorId=evaluator_id)
        chosen = list(cfg.evaluation.evaluator_ids)[:MAX_EVALUATORS]
        printer(f"  evaluators from config: {', '.join(chosen)}")
        return chosen

    found = []
    ineligible = []
    token = None
    while True:
        request = {"nextToken": token} if token else {}
        response = control.list_evaluators(**request)
        for summary in response.get("evaluators") or []:
            if (summary.get("evaluatorType") == EVALUATOR_TYPE_BUILTIN
                    and summary.get("level") == EVALUATOR_LEVEL_SESSION):
                if is_online_eligible(summary):
                    found.append(summary["evaluatorId"])
                else:
                    ineligible.append(summary["evaluatorId"])
        token = response.get("nextToken")
        if not token:
            break

    if ineligible:
        # Not "batch-only": two families land here. Builtin.FailureAnalysis says it is
        # batch-only; the three Trajectory built-ins say nothing and are excluded for the
        # expected-tools reference input. Naming the wrong reason in the one line an
        # operator reads is how a prose filter becomes invisible.
        printer(f"  evaluators skipped as not online-eligible: "
                f"{', '.join(ineligible)}")
    cap = min(cfg.evaluation.max_evaluators, MAX_EVALUATORS)
    chosen = found[:cap]
    if not chosen:
        raise EvaluationError(
            "evaluation is enabled but ListEvaluators returned no Builtin evaluator at "
            f"{EVALUATOR_LEVEL_SESSION} level in this account and region that is eligible "
            "for online evaluation"
            + (f" ({', '.join(ineligible)} matched on type and level but are excluded as "
               "batch-only or as requiring reference inputs)" if ineligible else "")
            + ". A config with no "
            "evaluators would be created and would score nothing, so this deployer refuses "
            "to create one. Two ways "
            "forward: name the ids explicitly in [evaluation].evaluator_ids, or set "
            "[primitives].evaluation = false, which skips the four configs and makes every "
            "evaluation probe report SKIP. Nothing was created."
        )
    printer(f"  evaluators resolved from ListEvaluators: {', '.join(chosen)} "
            f"(of {len(found)} online-eligible session-level built-ins found)")
    return chosen


def log_group_names(cfg, manifest: dict) -> list:
    """Every group the service must read: the span group **and** each agent's own group.

    The service needs two different records per span and reads both out of the groups
    named here. The span itself is in ``aws/spans``. The **log event** carrying that
    span's conversation content — scope ``strands.telemetry.tracer``, ``body.input.messages``
    / ``body.output.messages``, correlated by ``spanId`` + ``traceId`` — is NOT: ADOT sends
    it to the agent's own ``/aws/bedrock-agentcore/runtimes/<id>-DEFAULT`` group, which the
    event states itself in ``resource.attributes["aws.log.group.names"]``. Naming only the
    span group is what produced ``LogEventMissingException`` on every result event for the
    life of the fleet: "Span with ID: 5bf430831c2af2d7 and name: invoke_agent Strands
    Agents is missing a corresponding log event". The span was found, the event was not,
    because the group holding it was not named. ``aws/spans`` held zero
    ``gen_ai.user.message`` records and the orchestrator's own group held the event for
    that exact span id.

    All four agent groups go into every config, not just the role's own, because a session
    here is multi-agent: the orchestrator and the three specialists share one session.id,
    so reconstructing one session needs the events of all four. This is the public
    diagnostic skill's multi-agent check — "ALL agent runtime log groups are included in
    the eval config's logGroupNames" — and five entries stays inside the documented
    ceiling of 10.

    A role with no recorded runtime ARN contributes nothing rather than a guessed name:
    the generated runtime id is in the ARN and cannot be derived from the role.
    """
    groups = [cfg.observability.span_log_group]
    for role in contract.ROLES:
        runtime_arn = manifest_module.runtime_arn(manifest, role)
        if not runtime_arn:
            continue
        group = agentcore.runtime_log_group(runtime_arn)
        if group not in groups:
            groups.append(group)
    return groups


def config_body(cfg, names, role: str, evaluator_ids, execution_role_arn: str,
                groups) -> dict:
    """``CreateOnlineEvaluationConfig`` for one runtime."""
    if not evaluator_ids:
        raise EvaluationError(
            "no evaluator id was supplied, and a config that scores nothing is refused by "
            "this deployer; resolve_evaluators() is the only path that may decide which "
            "ids to send."
        )
    return {
        "onlineEvaluationConfigName": names.evaluation_configs[role],
        "description": f"Session-level quality evaluation for {names.runtimes[role]}.",
        "rule": {
            "samplingConfig": {
                "samplingPercentage": cfg.evaluation.sampling_percentage,
            },
            "sessionConfig": {
                "sessionTimeoutMinutes": cfg.evaluation.session_timeout_minutes,
            },
        },
        "dataSourceConfig": {"cloudWatchLogs": {
            # logGroupNames (max 10) and logGroupNamePrefixes (max 5) are alternatives and
            # one of the two is required, per the public CloudWatchLogsInputConfig
            # reference. The named groups are known here, so the prefix arm is not sent.
            # See log_group_names(): the span group alone is not enough.
            "logGroupNames": list(groups),
            # The ENDPOINT-QUALIFIED form. The service matches this value against the
            # span's service.name as it stands, with no strip of its own, and every span
            # the fleet emits carries "<runtime>.DEFAULT" — see the module docstring for
            # the measurement and for the one-config proof.
            "serviceNames": [contract.qualified_service_name(role, names.prefix)],
        }},
        "evaluators": [{"evaluatorId": value} for value in evaluator_ids],
        "outputConfig": OUTPUT_CONFIG,
        "evaluationExecutionRoleArn": execution_role_arn,
        "enableOnCreate": True,
        "tags": {config_module.FLEET_TAG_KEY: names.prefix,
                 config_module.ROLE_TAG_KEY: role},
    }


def plan(cfg, names) -> list:
    """Every evaluation call ``apply`` would make. Builds no client."""
    if not cfg.enabled("evaluation"):
        return []
    lines = [("ListEvaluators",
              f"filter to {EVALUATOR_TYPE_BUILTIN} at {EVALUATOR_LEVEL_SESSION} and "
              f"online-eligible, keep at "
              f"most {min(cfg.evaluation.max_evaluators, MAX_EVALUATORS)}")]
    for role in contract.ROLES:
        lines.append(("CreateOnlineEvaluationConfig",
                      f"{names.evaluation_configs[role]} watching service name "
                      f"{contract.qualified_service_name(role, names.prefix)} in "
                      f"{cfg.observability.span_log_group} plus the four "
                      f"/aws/bedrock-agentcore/runtimes/<id>-DEFAULT groups that hold the "
                      f"spans' log events (the ids are known only after create)"))
    lines.append(("UpdateOnlineEvaluationConfig",
                  "instead of the create above, for any of the four that already exists "
                  "with a different data source or evaluator set"))
    return lines


def drift(body: dict, live: dict) -> list:
    """Which members of a live config disagree with the body ``apply`` would send.

    Only the members this deployer actually sends are compared, and ``evaluators`` is
    compared as a set of ids. Comparing whole sub-documents instead would report drift for
    every member the service fills in, defaults or reorders on its own, and each apply
    would then issue an ``UpdateOnlineEvaluationConfig`` against a config that is already
    right: FR-5.6 asks the second apply to be a no-op, not a converging loop.
    """
    reasons = []
    wanted_source = body["dataSourceConfig"]["cloudWatchLogs"]
    live_source = (live.get("dataSourceConfig") or {}).get("cloudWatchLogs") or {}
    for member, value in wanted_source.items():
        if list(live_source.get(member) or []) != list(value):
            reasons.append(f"dataSourceConfig.cloudWatchLogs.{member}")
    wanted_ids = {item["evaluatorId"] for item in body["evaluators"]}
    live_ids = {item.get("evaluatorId") for item in live.get("evaluators") or []}
    if wanted_ids != live_ids:
        reasons.append("evaluators")
    return reasons


def apply(control, cfg, names, manifest: dict, execution_role_arn: str,
          printer=print) -> list:
    """Resolve evaluators once, then create one config per runtime, or reconcile the one
    that is already there."""
    evaluator_ids = resolve_evaluators(control, cfg, printer=printer)
    groups = log_group_names(cfg, manifest)
    printer(f"  log groups read: {', '.join(groups)}")
    created = []
    for role in contract.ROLES:
        name = names.evaluation_configs[role]
        # Every page, through the deployer's one pagination helper. A single
        # ListOnlineEvaluationConfigs page is not the account: another workload's configs
        # push this fleet's four past the first page, and a one-page check would then
        # decide "not there", call CreateOnlineEvaluationConfig on a name that exists and
        # fail the second apply — which FR-5.6 requires to be a no-op.
        # The result key is ``onlineEvaluationConfigs``. It is NOT
        # ``onlineEvaluationConfigSummaries``, which is what this read asked for until a
        # second apply in us-west-2 failed with ConflictException "Online evaluation
        # configuration with same name already exists" against four configs that
        # ListOnlineEvaluationConfigs was returning the whole time: a result key the
        # response does not carry reads as an empty list rather than as an error, so the
        # find path concluded "not there" and the create path then collided.
        existing = agentcore.find_by_name(control, "list_online_evaluation_configs",
                                          "onlineEvaluationConfigs",
                                          "onlineEvaluationConfigName", name)
        if existing is not None:
            # A found config is not a correct config, which is why this reconciles rather
            # than records and moves on. The four live configs were created watching the
            # unqualified service name and with a batch-only evaluator attached; under the
            # old skip-if-found path no re-apply could ever correct them and the only
            # remedy was delete-and-recreate.
            # The read is GetOnlineEvaluationConfig because the listing does not carry the
            # members to compare: OnlineEvaluationConfigSummary has the name, id, arn,
            # status, executionStatus, description, failureReason, insights,
            # clusteringConfig and two timestamps — neither dataSourceConfig nor
            # evaluators. Only the drifted members are sent, and Update takes the config
            # id, so a listing without one is reported rather than guessed at.
            identifier = existing.get("onlineEvaluationConfigId")
            body = config_body(cfg, names, role, evaluator_ids, execution_role_arn,
                               groups)
            reasons = []
            if identifier:
                live = control.get_online_evaluation_config(
                    onlineEvaluationConfigId=identifier) or {}
                reasons = drift(body, live)
            if reasons:
                def send(ids, identifier=identifier, body=body):
                    return control.update_online_evaluation_config(
                        onlineEvaluationConfigId=identifier,
                        dataSourceConfig=body["dataSourceConfig"],
                        evaluators=[{"evaluatorId": value} for value in ids])
                _, evaluator_ids = send_with_eligibility_retry(
                    send, evaluator_ids, printer=printer)
                printer(f"  [update] OnlineEvaluationConfig {name} "
                        f"({', '.join(reasons)})")
            elif identifier:
                printer(f"  [found ] OnlineEvaluationConfig {name}")
            else:
                printer(f"  [found ] OnlineEvaluationConfig {name} - the listing carried "
                        f"no identifier, so nothing was read back or reconciled")
            # The identifier from the summary when it carries one: put_member skips None,
            # so a shape without these records nothing extra, and a shape with them gives
            # teardown a real identifier instead of falling back to the name.
            manifest_module.put_member(
                manifest, manifest_module.SLOT_EVALUATION_CONFIGS, role,
                name=name, evaluators=list(evaluator_ids),
                id=identifier,
                arn=existing.get("onlineEvaluationConfigArn"),
                service_name=contract.qualified_service_name(role, names.prefix),
            )
            continue
        body = config_body(cfg, names, role, evaluator_ids, execution_role_arn, groups)

        def send(ids, body=body):
            return control.create_online_evaluation_config(
                **dict(body, evaluators=[{"evaluatorId": value} for value in ids]))
        response, evaluator_ids = send_with_eligibility_retry(
            send, evaluator_ids, printer=printer)
        printer(f"  [create] OnlineEvaluationConfig {name}")
        manifest_module.put_member(
            manifest, manifest_module.SLOT_EVALUATION_CONFIGS, role,
            name=name, evaluators=list(evaluator_ids),
            id=response.get("onlineEvaluationConfigId"),
            arn=response.get("onlineEvaluationConfigArn"),
            service_name=contract.qualified_service_name(role, names.prefix),
        )
        created.append(name)
    return created
