# Cost efficiency: cost measured against task outcome

`uv run python -m efficiency` scores each session's cost against whether the session achieved
its goal. It reads the cost-enriched spans AgentCore writes, joins each session to its
`Builtin.GoalSuccessRate` result, and scores the session with a **code-based AgentCore custom
evaluator** at `SESSION` level.

- [Why task outcome belongs in the analysis](#why-task-outcome-belongs-in-the-analysis)
- [How it is implemented](#how-it-is-implemented)
- [The metric](#the-metric)
- [Usage](#usage)
- [Reading the results](#reading-the-results)
- [Limits](#limits)

## Why task outcome belongs in the analysis

Cost is recorded on the same spans that already show whether the work succeeded, how long it
took and how good the answer was. A ranking of sessions by dollars alone cannot tell you
whether the money was well spent. In one measured window of the sample fleet:

- Two sessions that cost 0.514596 USD and 0.526079 USD are 2.2% apart, yet the first
  succeeded and the second failed. No ordering by cost separates them.
- A session that cost 0.991391 USD succeeded, while two cheaper sessions, at 0.837191 and
  0.942821 USD, failed. Ranked by dollars, the successful session looks like one of the worst.

Averages hide the same effect. Ten sessions cost 5.480725 USD, an average of 0.548072 USD
each, but only five delivered. The **cost per successful session** is 1.096145 USD, twice the
average. Track it alongside average cost per session, so the cost of failed and retried work
is not hidden.

With per-session scores you can also:

- compare each component's cost in failed sessions with its cost in successful ones, to find
  what drives spend when work fails;
- compare two agent versions on the same tasks, and gate a release on a cost-versus-quality
  regression;
- use the score as a reward signal that prefers the cheaper path that still succeeds.

## How it is implemented

Two parts: an evaluator that scores one session, and a runner that drives it over a cohort.

**The evaluator** is a Lambda, `tools/cost_efficiency/handler.py`, registered with
`CreateEvaluator` through the `codeBased.lambdaConfig` arm of `evaluatorConfig`.
`uv run python -m deploy apply` creates it (`infra/50-evaluator.yaml` holds the function and
its role) when `[efficiency].enabled = true`. The service calls the function with
`evaluationInput.sessionSpans` and the reference inputs. The function answers
`{label, value, explanation}`, or `{errorCode, errorMessage}` when it cannot score the
session. It is code, not an LLM judge, because the metric is a sum of decimals and one
division. The function:

- **reads cost and never recomputes it:** it sums `aws.cost.total` over the priced spans it
  receives, and holds no rate table;
- asserts that `aws.cost.currency` is uniform across those spans;
- computes the inference share from the spans that carry `aws.cost.inference.token.input`;
- sums money as `Decimal` over `str(value)`, never float, so a session total matches the
  console's;
- is a pure function of its input (no AWS call, network or clock), so the same code runs in
  the Lambda and in process under `--score-locally`.

**The runner** is this package. Each module does one step:

| Module | Step |
|---|---|
| `spans.py` | Read the window's spans from CloudWatch Logs (`aws/spans` and the runtime log groups), every page, with the window widened 60 s before and 2100 s after |
| `outcomes.py` | Read `Builtin.GoalSuccessRate` results from `/aws/bedrock-agentcore/evaluations/results/*`, keeping only the orchestrator's |
| `metric.py` | Roll each session up, derive the cohort baseline and the cost per successful session |
| `__main__.py` | Call `Evaluate` once per session, carrying that session's outcome and the baseline as a reference input |
| `report.py` | Print the table and the baseline, tolerance and cohort figures it was measured with; optionally write JSON |

Only `spans.py` and `outcomes.py` talk to AWS, and both accept saved files instead
(`--spans-file`, `--results-file`), so a report can be reproduced offline.

**Why on demand, not online.** AgentCore can attach an evaluator to an online evaluation
config, but this one is driven on demand with `Evaluate`:

- Runtime compute is written after the agent's microVM stops, 15 to 35 minutes after the
  session ends. An online score, fired at the session timeout, would see an inference-only
  cost.
- The outcome score has to exist before efficiency can be judged, and only an on-demand run
  can order the two.

## The metric

```
cost_ratio = session_cost / baseline_cost

value      = 0.0                                   when the session's outcome score is 0
             min(2.0, outcome_score / cost_ratio)  otherwise
             absent                                when the session has no outcome score

label      = "Efficient"      outcome > 0  and cost_ratio <= tolerance
             "Costly success" outcome > 0  and cost_ratio >  tolerance
             "Cheap failure"  outcome == 0 and cost_ratio <= tolerance
             "Wasted spend"   outcome == 0 and cost_ratio >  tolerance
             "Unscored"       no outcome score for this session
```

The score is a ratio because a cheap session that produced nothing is not efficient: 1.0 is
success at exactly baseline cost, 0.5 is success at twice baseline, and 0.0 is a session that
delivered nothing, however little it spent.

### Baseline and tolerance

The evaluator needs two figures the session's own spans do not hold: the baseline and the
session's outcome. If no baseline arrives, the function returns an error instead of inventing
one. The runner chooses the baseline in this order:

1. `--baseline`, if given;
2. the **median cost of the cohort's successful sessions** (recommended);
3. `[efficiency].baseline_cost_usd` from the config, when nothing in the cohort succeeded.

A median of comparable successful sessions is used because per-session cost is a
distribution: in one sample, session cost spanned a 21× range, so an absolute dollar
threshold would fire on normal variance. The tolerance, `[efficiency].tolerance`, defaults to
1.5×. Changing either relabels the whole cohort, so the report always prints both.

### Joining the outcome on the right keys

The outcome is the `Builtin.GoalSuccessRate` result for the same session, and the join needs
two keys:

1. **`session.id`.** Every result event carries it, and so does every priced span except the
   tool-gateway ones.
2. **The evaluation configuration.** All four agents share one session id, so each of the four
   online evaluation configs scores the same session from its own perspective, and their
   verdicts can disagree. The runner keeps only results whose
   `aws.evaluation.target.cloud.resource_id` begins with the **orchestrator's** runtime ARN:
   the orchestrator is the only entry point and the one agent that owns the user's goal. When
   a session has several results, the latest one is used.

## Usage

Prerequisites: `deploy apply` has run with `[evaluation]` enabled (which produces the outcome
scores) and `[efficiency].enabled = true` (which creates the evaluator), and the sessions
ended at least `[efficiency].settle_seconds` ago (2100 s by default).

```bash
# The plan: every read and call, with no AWS client constructed
uv run python -m efficiency --config config/mine.toml --dry-run

# Score a window through the deployed evaluator
uv run python -m efficiency --config config/mine.toml \
    --start 2026-12-01T22:14:42Z --end 2026-12-01T23:00:56Z

# Same, scored in process (no Evaluate calls); rows are labelled `local`
uv run python -m efficiency --config config/mine.toml \
    --start 2026-12-01T22:14:42Z --end 2026-12-01T23:00:56Z --score-locally

# Score chosen sessions only, and keep the report
uv run python -m efficiency --config config/mine.toml --start <start> \
    --session <session id> --session <session id> --json report.json
```

For a run driven by `e2e/drive/steady_traffic.sh`, take `--start` from the first line of
`.runs/<run name>/progress.log`. End the window 35 minutes after its `done` line so compute
spans have arrived. `efficiency` scores every session in the window, so other traffic in the
account during that time is included.

| Flag | Meaning |
|---|---|
| `--config` | The deployer's config file (any name) |
| `--start`, `--end` | Window, ISO-8601 or epoch seconds. `--start` is required for a real read; `--end` defaults to now |
| `--session` | Score only this session; repeatable |
| `--baseline` | Override the baseline (decimal string) |
| `--score-locally` | Run the evaluator's scoring in process instead of calling `Evaluate` |
| `--spans-file`, `--results-file` | Read spans or outcome results from saved JSON instead of CloudWatch |
| `--json` | Also write the report as JSON |
| `--manifest` | Resource manifest path, if not the one the config derives |
| `--dry-run` | Print the plan and construct no AWS client |

A session whose newest span is younger than `settle_seconds` is reported as settling, not
scored, because its compute cost is still arriving.

## Reading the results

The sample cohort below was scored by `Evaluate` against a baseline of 0.081722 USD and a
tolerance of 1.5×:

| Session (suffix) | Turns | Profile | USD | Inference | Ratio | Outcome | value | label |
|---|---|---|---|---|---|---|---|---|
| …83e57d9b0575a0fe | 1 | quant only, Code Interpreter | 0.057294 | 61.8% | 0.70× | Yes | 1.426 | Efficient |
| …aae674d7723b0e60 | 1 | memo only, Memory | 0.069992 | 63.0% | 0.86× | Yes | 1.168 | Efficient |
| …95e55ff0b7df5a35 | 1 | market data only, Gateway and Browser | 0.081722 | 72.9% | 1.00× | Yes | 1.000 | Efficient |
| …8af373ac050c7d9b | 2 | data, then numbers | 0.255323 | 88.1% | 3.12× | No | 0.000 | Wasted spend |
| …9ab8688e5278148b | 2 | data, then memo | 0.514596 | 91.1% | 6.30× | Yes | 0.159 | Costly success |
| …a684b049224ea54c | 2 | numbers, then memo | 0.526079 | 91.3% | 6.44× | No | 0.000 | Wasted spend |
| …a2889bc5317dccd3 | 3 | whole fleet, multi-period | 0.837191 | 92.9% | 10.24× | No | 0.000 | Wasted spend |
| …80125c028b442be3 | 3 | whole fleet | 0.942821 | 94.0% | 11.54× | No | 0.000 | Wasted spend |
| …8521dc3283f4e674 | 3 | whole fleet, peers included | 0.991391 | 93.8% | 12.13× | Yes | 0.082 | Costly success |
| …8b427242f7f5d68b | 4 | whole fleet, peers and multi-period | 1.204316 | 94.6% | 14.74× | No | 0.000 | Wasted spend |

What each label suggests:

- **Costly success** rows are the ones to optimise. A session at 6.3× baseline that achieved
  its goal may benefit from trimmed context. The row at 12.13× is why the label exists: a
  dollar ranking puts it among the worst sessions, yet it delivered while the two cheaper
  sessions below it did not.
- **Wasted spend** rows are the first to investigate: they paid the full cost and delivered
  nothing.
- **Cheap failure** does not occur in this cohort, because a session that got far enough to
  fail had already paid for its turns. In your data it often points to an early failure, such
  as a configuration or access error.

Cost rises with the number of turns and the breadth of the profile, and inference is the
largest share, growing as sessions get more complex. That makes inference the first place to
look to reduce spend. These figures reflect the work attempted. To attribute spend to
failures, compare component-level cost between failed and successful sessions.

### Every score is reviewable

Each result carries its own explanation. For example:

> Session finres-lifelike3-20261201-2214-0000-fa109c0375bb4501aae674d7723b0e60 cost 0.069992
> USD, summed from aws.cost.total over 74 priced spans of 103 read. Inference was 0.044077
> USD, 63.0% of the session, over 2489 input and 1105 output tokens; the rest is the
> primitives the session held. Against a baseline of 0.081722 USD the cost ratio is 0.86×,
> and the tolerance is 1.5×. Its outcome score is Yes 1, so value = outcome / cost ratio =
> 1.168 (capped at 2): Efficient. Nothing was excluded: every priced span read carried
> session.id. Cost is an AWS estimate from public list rates, not an invoice.

Every explanation states the session cost and the number of spans read, the inference share
and token counts, the baseline and tolerance, the outcome score, anything excluded, and that
cost is an estimate from public list rates.

## Limits

- **Cost is an estimate** from public list rates, not an invoice.
- **Tool-gateway spans carry no `session.id`**, so their cost (fractions of a cent per call)
  cannot be attributed to a session. The report says so.
- **No cost per turn**: the span stream carries no reliable turn marker.
- **No per-agent cost inside a session**: that view comes from the console's per-runtime
  attribution.
- **Evaluation cost is not part of session cost.** Online evaluation results carry their own
  `aws.cost.total`. The runner scores only the work the session did, and records the outcome
  judge's cost separately as `judge_cost` in the `--json` report.
- **Reads are slow for long windows.** The runner downloads every span in the window, so a
  multi-hour, multi-hundred-session window takes a long time to read.
