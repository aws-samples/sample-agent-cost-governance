"""The cost-efficiency custom evaluator, created on the AgentCore control plane.

One ``CreateEvaluator`` call, ``codeBased`` arm, ``SESSION`` level, pointing at the Lambda
``infra/50-evaluator.yaml`` deploys. That is the whole of what this module provisions.

**Why code-based rather than LLM-as-a-judge.** The metric is a sum over ``aws.cost.total``
and a ratio. An LLM judge adding 158 decimal numbers is unreliable and a bad example to
publish; ``codeBased`` makes the evaluator a pure function of its input, which is why
``tools/cost_efficiency/handler.py`` is unit-tested offline against real span shapes.
See https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/code-based-evaluators.html

**Why the evaluator is created here and not in the stack.** ``EvaluatorId`` for a custom
evaluator carries a service-generated 10-character suffix — the pattern is
``[a-zA-Z][a-zA-Z0-9-_]{0,99}-[a-zA-Z0-9]{10}`` — so the id cannot be derived from the name
and has to be read back and recorded, exactly as ``onlineEvaluationConfigId`` already is.

**Why it is driven on demand rather than attached to an online config.** The same evaluator
id can go in ``CreateOnlineEvaluationConfig``'s ``evaluators`` list and the API supports it
("You can use custom evaluators with both online and on-demand evaluations" —
https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/custom-evaluators.html). This
fleet does not, for three measured reasons: Runtime compute is written after the agent's machine stops and arrives 15 to
35 minutes after a session ends, so a score fired at the 5-minute session timeout would be
an inference-only figure wearing a session's name; only online evaluations count toward
agent cost, and the built-in judge scoring one measured cohort cost 0.010114 to 0.052445
USD per session — 0.308773 USD to score ten sessions that cost 5.480723 USD to run, and
17.7% of the cheapest session it scored; and the outcome score has to be final before
efficiency can be judged, which only on-demand can order.

Nothing here decides eligibility on its own. ``GetEvaluator`` exposes no eligibility
member for any evaluator, so the service's own rejection stays the only authority, and
``deploy/evaluation.py::send_with_eligibility_retry`` already implements that posture.
"""

from __future__ import annotations

from deploy import agentcore
from deploy import config as config_module
from deploy import manifest as manifest_module

# Session level, because every assertion in this project is per session and cost rolls up
# by session.id. A TRACE-level evaluator would score a fragment: one session in the
# measured window held 69 distinct trace ids for a single declared turn.
EVALUATOR_LEVEL_SESSION = "SESSION"

# codeBased.lambdaConfig.lambdaTimeoutInSeconds is 1..300 in the service model, and the
# code-based evaluator page gives 5 minutes as the ceiling. 60 is the model's own default
# and ample: the work is a sum over at most 20000 spans.
LAMBDA_TIMEOUT_SECONDS = 60

DESCRIPTION = ("Session cost from aws.cost.total, scored against the session's outcome. "
               "Returns Efficient, Costly success, Cheap failure or Wasted spend.")


class EfficiencyError(RuntimeError):
    """The evaluator is enabled and cannot be provisioned."""


def evaluator_body(cfg, names, lambda_arn: str) -> dict:
    """``CreateEvaluator`` for the cost-efficiency evaluator."""
    if not lambda_arn:
        raise EfficiencyError(
            "no Lambda ARN was supplied, so there is nothing for the evaluator to call. "
            "The ARN is the evaluator stack's CostEfficiencyFunctionArn output; a "
            "codeBased evaluator with no lambdaArn is refused by the API and would be "
            "useless if it were not."
        )
    return {
        "evaluatorName": names.evaluator,
        "description": DESCRIPTION,
        "level": EVALUATOR_LEVEL_SESSION,
        "evaluatorConfig": {
            "codeBased": {
                "lambdaConfig": {
                    "lambdaArn": lambda_arn,
                    "lambdaTimeoutInSeconds": LAMBDA_TIMEOUT_SECONDS,
                },
            },
        },
        "tags": {config_module.FLEET_TAG_KEY: names.prefix},
    }


def drift(body: dict, live: dict) -> list:
    """Which members of the live evaluator disagree with the body ``apply`` would send.

    Only the members this deployer sends are compared, and only the two that can actually
    move: the Lambda ARN, which changes when a fleet is re-provisioned under a new prefix
    or region, and the level, which cannot be changed in place but must be reported rather
    than silently tolerated. Comparing whole sub-documents would report drift for every
    member the service defaults or reorders on its own, and each apply would then issue an
    ``UpdateEvaluator`` against an evaluator that is already right.
    """
    reasons = []
    wanted = body["evaluatorConfig"]["codeBased"]["lambdaConfig"]
    live_config = ((live.get("evaluatorConfig") or {}).get("codeBased") or {}
                   ).get("lambdaConfig") or {}
    if live_config.get("lambdaArn") != wanted["lambdaArn"]:
        reasons.append("evaluatorConfig.codeBased.lambdaConfig.lambdaArn")
    if live.get("level") and live["level"] != body["level"]:
        reasons.append("level")
    return reasons


def plan(cfg, names) -> list:
    """Every call ``apply`` would make for the evaluator. Builds no client."""
    if not cfg.efficiency.enabled:
        return []
    return [
        ("ListEvaluators",
         f"find {names.evaluator} by name, every page: a one-page read of an account with "
         f"other evaluators concludes \"not there\" and the create then collides"),
        ("CreateEvaluator",
         f"{names.evaluator} at {EVALUATOR_LEVEL_SESSION} level, codeBased on "
         f"{names.evaluator_lambda} (the id carries a service-generated 10-character "
         f"suffix, so it is known only after create)"),
        ("UpdateEvaluator",
         "instead of the create above, when the recorded evaluator points at a different "
         "Lambda"),
        ("(not created)",
         "no online evaluation config references this evaluator: the fleet drives it on "
         "demand through Evaluate, because Runtime compute arrives 15-35 minutes after a "
         "session ends and only online evaluations count toward agent cost"),
    ]


def apply(control, cfg, names, manifest: dict, lambda_arn: str, printer=print) -> str:
    """Create the evaluator, or reconcile the one that is already there. Returns its id.

    Find-then-create over every page of ``ListEvaluators``, so a second apply is a no-op
    rather than a ``ConflictException`` on the name.
    """
    name = names.evaluator
    body = evaluator_body(cfg, names, lambda_arn)
    existing = agentcore.find_by_name(control, "list_evaluators", "evaluators",
                                      "evaluatorName", name)
    if existing is not None:
        identifier = existing.get("evaluatorId")
        reasons = []
        if identifier:
            live = control.get_evaluator(evaluatorId=identifier) or {}
            reasons = drift(body, live)
        if reasons and identifier:
            control.update_evaluator(evaluatorId=identifier,
                                     description=body["description"],
                                     evaluatorConfig=body["evaluatorConfig"],
                                     level=body["level"])
            printer(f"  [update] Evaluator {name} ({', '.join(reasons)})")
        elif identifier:
            printer(f"  [found ] Evaluator {name} ({identifier})")
        else:
            printer(f"  [found ] Evaluator {name} - the listing carried no evaluatorId, "
                    f"so nothing was read back or reconciled")
        manifest_module.put_resource(
            manifest, manifest_module.SLOT_EVALUATOR,
            name=name, id=identifier, arn=existing.get("evaluatorArn"),
            lambda_arn=lambda_arn, level=EVALUATOR_LEVEL_SESSION)
        return identifier or ""

    response = control.create_evaluator(**body)
    identifier = response.get("evaluatorId")
    printer(f"  [create] Evaluator {name} ({identifier})")
    manifest_module.put_resource(
        manifest, manifest_module.SLOT_EVALUATOR,
        name=name, id=identifier, arn=response.get("evaluatorArn"),
        lambda_arn=lambda_arn, level=EVALUATOR_LEVEL_SESSION)
    return identifier or ""
