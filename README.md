# Per-agent cost governance on Amazon Bedrock AgentCore

A reference implementation of **per-agent cost attribution** for a multi-agent system on
Amazon Bedrock AgentCore: four agents, each on its own runtime, doing real work over real
public market data, so that every dollar in the span stream belongs to exactly one agent
and can be read back per agent.

It exists to give you something real to look at cost against. If you have no multi-agent
system of your own yet, provision this one, drive traffic through it, and read the per-agent
figures the service enriches onto the spans.

The question it answers is the one a customer asks first: *when one team's agent calls
another team's agent, whose bill is it?*

## What it is

A **Financial Research Analyst** fleet. An orchestrator takes a research question about a
real ticker and dispatches three specialists:

| Agent | What it does | Primitives it owns |
|---|---|---|
| `orchestrator` | routes with one model call, dispatches, composes with a second | `model`, and the agent-gateway hop |
| `market_data` | SEC EDGAR filings and facts, peer derivation, a browsed page | `model`, tool `gateway`, `browser` |
| `quant` | ratios and growth in a sandbox | `model`, `code_interpreter` |
| `memo_writer` | writes the memo, remembers house style across sessions | `model`, `memory` |

Four runtimes, not one, and the reason is the whole point: **cost is attributed per runtime,
so one runtime per agent is what makes per-agent cost separable.** A single runtime hosting
four agents mixes their cost irreversibly.

## The two-gateway constraint

Read this before provisioning; it is a hard service constraint and you will hit it
immediately.

**An AgentCore Runtime target can only be added to a gateway with no protocol type set.**
So this repository provisions **two** gateways:

* a **tool gateway** with `protocolType: "MCP"`, aggregating the three Lambda tools;
* an **agent gateway** that **omits** `protocolType`, fronting the three specialist runtimes
  as `http.agentcoreRuntime` targets.

One gateway cannot do both jobs. Two further details that cost time if missed:

* a runtime target does **not** aggregate into the gateway's `tools/list`. The caller
  reaches a specialist **by path**: `POST {gatewayUrl}/{targetName}/invocations`. Both sides
  derive that name from one function, because no discovery call would tell either of them
  it had guessed wrong.
* `metadataConfiguration.allowedRequestHeaders` must allowlist `traceparent`, or the gateway
  does not forward trace context and the specialist starts a brand new trace. The symptom is
  not an error — it is cost that cannot be attributed to the session that caused it.

Source: <https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-targets.html>

## Prerequisites

* An AWS account with Amazon Bedrock AgentCore available in your region. **The account id is
  an input and is never committed**: pass `--account <account-id>` or set
  `FINRES_ACCOUNT_ID`.
* **Python 3.11 or later** for the tooling and the deployer. The agent container image
  targets Python 3.13.
* **boto3 and botocore 1.43.0 or later.** This is a floor, not a preference: an older
  botocore declares `protocolType` as required on `CreateGateway` and does not declare the
  `targetConfiguration.http` arm at all, so the agent gateway and its targets are
  **unbuildable** — the rejection happens client-side, before anything reaches AWS.
  Preflight probe 27 prints the installed version and this floor.
* **`EDGAR_USER_AGENT`**, or `[data].edgar_user_agent` in your config. SEC requires a
  descriptive User-Agent naming you and a contact address, and rate-limits the whole account
  for a vague one. `config/example.toml` ships with it empty deliberately and the loader
  refuses a placeholder.
* `finch` or `docker buildx` to build the agent image for `linux/arm64`.
* Credentials on the default chain. There is no `--profile` flag anywhere in this
  repository, on purpose: a reference implementation that takes one teaches readers to
  commit a profile name. The principal that runs `apply` needs the AgentCore control-plane
  creates — including `bedrock-agentcore:CreateCodeInterpreter` and
  `bedrock-agentcore:CreateBrowser` on
  `arn:aws:bedrock-agentcore:<region>:<account-id>:code-interpreter/*` and `.../browser/*`,
  with the matching `List*` and `Delete*` for a second `apply` and for `teardown` — plus
  `logs:CreateLogGroup` and `logs:PutRetentionPolicy` on each runtime's
  `/aws/bedrock-agentcore/runtimes/*` log group (created ahead of the first invoke, because
  the online evaluation configs name it), plus
  `logs:PutDeliverySource`, `logs:PutDeliveryDestination` and `logs:CreateDelivery` for the
  per-resource `TRACES` deliveries. These are the deployer's permissions and are not in any
  template here: the templates create the roles the *service* assumes.

* **A container registry login for ECR**, done before `apply`. `apply` runs `finch push` (or
  `docker push`) but does not log in, so without it the push fails with `no basic auth
  credentials`. The repository itself is created by the foundation stack; the login only
  needs your account and region:
  ```bash
  aws ecr get-login-password --region <region> \
    | finch login --username AWS --password-stdin <account-id>.dkr.ecr.<region>.amazonaws.com
  ```
  Use `docker login` in place of `finch login` if that is your builder. The token lasts 12
  hours. If `apply` fails at the push, log in and re-run it. A re-run stops at preflight
  probe 28 (`name collision with an unrecorded resource`) because the first run's foundation
  stack was created but never recorded. Re-run with `--skip-preflight` in that case, and only
  when the named stack is the one your own failed run created.
```bash
uv sync --extra agents
cp config/example.toml config/mine.toml   # then fill in edgar_user_agent
```

## 1. Preflight, first

Not doing this first is the most expensive mistake available here. Run it before
provisioning anything:

```bash
uv run python -m deploy preflight --config config/mine.toml
```

28 probes, every one read-only or non-mutating, each printing its own finding and a GO or
NO-GO. Two phases, and both matter:

* **pre-provision** probes gate provisioning — credentials, the control plane, each
  primitive's authorisation, the model, the stacks;
* **pre-assert** probes gate *reading the cost back* — Transaction Search, the span log
  group, the X-Ray OTLP endpoint. The deployer is what creates those, so before `apply`
  they only WARN rather than block.

A pre-assert NO-GO is not cosmetic. Driving a hundred turns into an account whose span
source cannot be read spends money and shows you nothing.

```bash
uv run python -m deploy preflight --config config/mine.toml --dry-run   # prints all 28, calls nothing
```

## 2. Provision

```bash
uv run python -m deploy plan  --config config/mine.toml            # every stack and every API call
uv run python -m deploy apply --config config/mine.toml            # four stacks, then the control plane
uv run python -m deploy seed  --config config/mine.toml            # one house-style record, one prior workup
```

`apply` is idempotent find-then-create: a second run creates nothing and changes nothing
else. What it provisions lands in a resource manifest
(`.finres/<prefix>-<region>.resources.json`) that every later command reads, so no ARN is
ever retyped, **and that record is what teardown deletes**. Preflight refuses to provision
over a resource that holds one of these names and is not in the manifest, which is what
makes the record trustworthy: the remedy it prints is a different `name_prefix`.

`--dry-run` works on all three and constructs no AWS client at all.

### Inbound auth, and the two keys that move it

There are two inbound edges, each with its own key, and both default to `"sigv4"`:

- `[runtime].orchestrator_inbound_auth` — how the external driver reaches the
  **orchestrator**. Under the default the driver signs `InvokeAgentRuntime` through the SDK
  and the caller's IAM is the gate.
- `[runtime].specialist_inbound_auth` — how the orchestrator reaches a **specialist**.
  Under the default the specialists carry no authorizer either, and the IAM statements in
  `infra/40-agent-roles.yaml` are the gate: they allow the orchestrator's role to invoke any
  fleet specialist and Deny it on its own ARN.

**So the default path needs no identity provider.** `apply` deploys four stacks and skips
`infra/30-auth.yaml` entirely: it creates no Cognito user pool, mints no token and reads no
secret; `plan` prints the omitted stack with
its reason. Nothing is missing from the fleet: every edge is authorized, by IAM rather than
by a JWT verifier.

Set either key to `"oauth"` and `apply` deploys `infra/30-auth.yaml` — a user pool with two
machine-to-machine app clients — and creates the runtimes on that edge with
`authorizerConfiguration.customJWTAuthorizer`. Two app clients rather than one, because the
orchestrator's client is deliberately **not** in the orchestrator's own `allowedClients`: a
self-invocation loop is then refused by the verifier, and not only by the IAM Deny that also
covers it. With `orchestrator_inbound_auth = "oauth"` the driver is run as
`uv run python -m e2e.drive.activity --auth oauth`, which mints a bearer token instead of signing.

No client secret is ever written down on that path. `apply` reads the driver's at run time
into its own environment, and the orchestrator reads its own inside the microVM with
`cognito-idp:DescribeUserPoolClient`, scoped to the one pool. Neither is a stack output, an
environment variable on a runtime, or a manifest field.

The plan states the posture it will apply, per runtime, before anything is created — here
with both keys on their default:

```
CreateAgentRuntime  finres_orchestrator (protocol HTTP (omitted), inbound auth none (IAM/SigV4))
CreateAgentRuntime  finres_quant        (protocol MCP, inbound auth none (IAM/SigV4))
```

## 3. Drive traffic

Nothing is visible until the fleet has done some work. One command generates it, and it is
the same command whether you want two sessions or two hundred:

```bash
uv run python -m e2e.drive.activity --config config/mine.toml --sessions 2 --dry-run    # exactly what would be sent, nothing sent
uv run python -m e2e.drive.activity --config config/mine.toml --sessions 20 --turns 5 --concurrency 5 --manifest run-manifest.json
```

`--config` is the file you passed to `deploy apply`, whatever you named it. The driver reads
the region, the resource manifest the deployer wrote
(`.finres/<name_prefix>-<region>.resources.json`), the span log group, the orchestrator's
inbound auth and the invoke timeout from it, so a shell whose AWS CLI default points at
another region still drives the right fleet. An explicit flag (`--resource-manifest`,
`--auth`, `--timeout`, `--log-group`) wins over the config, and `FINRES_CONFIG` can stand in
for the flag.

Every run writes a **run manifest** — the session ids it used, the steps each turn reported
taking, the window the traffic occupied — and that file is how you find your own sessions
afterwards: the span stream in a shared account carries everyone's.

`--primitives` selects which primitives the turns engage, `--transport gateway` sends the
orchestrator's dispatch through the agent gateway instead of the Runtime data plane, and
`--tenants` and `--users` stamp tenant and user ids so cost can be read along those axes
too. `--help` lists every lever.

For something closer to real usage — ten sessions driven one at a time, spaced apart in
time, each a different size — pass the shipped session profiles:

```bash
uv run python -m e2e.drive.activity --config config/mine.toml \
    --sessions 10 --concurrency 1 --inter-session-delay 60 \
    --session-profiles config/activity-profiles.json --primitives all \
    --run-id lifelike --manifest run-manifest-lifelike.json
```

Each profile sets its own turn count, the specialists its turns must engage and the question
it asks, so the per-session cost figures differ for reasons a reader can name rather than by
padding; `load_session_profiles` in `e2e/drive/activity.py` documents each lever. One session
is one microVM, and a microVM's compute span is emitted only after it stops — so the
measurement window has to run past the last turn by `[runtime].session_timeout_seconds`, 900
by default.

### Traffic for hours, on a schedule

`--inter-session-delay` spaces sessions out one at a time, end to start. For parallel
batches on a fixed cadence, `e2e/drive/steady_traffic.sh` starts one driver run per time
slot, start to start, from a plan file:

```bash
e2e/drive/steady_traffic.sh --config config/mine.toml --dry-run    # validate; dry-run one batch per scenario
e2e/drive/steady_traffic.sh --config config/mine.toml --batches 9 --interval 30 --run-name trial   # live trial, ~8 min, 45 sessions
caffeinate -i nohup e2e/drive/steady_traffic.sh --config config/mine.toml --run-name five-hours > /dev/null 2>&1 &
tail .runs/five-hours/progress.log
```

`--plan` defaults to `config/traffic-plan.json`: 150 batches, one every 2 minutes (5 hours,
730 sessions), rotating through scenarios that each exercise something different. They
cover the whole fleet over the Runtime data plane and over the agent gateway, intra-turn
fan-out, single-primitive sessions, the lifelike profiles, free routing and sessions with no
tenant id. Once an hour, one session idles past the Runtime session timeout so it bills for
two compute spans. Every batch is stamped with tenants `acme`, `globex` and `initech` and
users `u1` to `u4`. Each scenario has a `what` line explaining it; change the traffic by
editing the plan, not the script.

`--run-name` (default `traffic-<UTC timestamp>`) names the run. Its sessions' ids start
with `finres-<run name>-b<N>-`, so they can be found in the console, and its output goes to
`.runs/<run name>/` (git-ignored; `--out` takes an explicit path instead). A run name whose
folder already holds a run is refused, and `--dry-run` writes to a temporary folder so the
name stays free. The folder gets `progress.log`,
`plan-manifest.json` mapping every batch to its scenario, and one log and run manifest per
batch. The run stops if the machine sleeps or the credentials expire; `caffeinate -i` keeps
a Mac awake. Every batch is real Bedrock usage in your account, roughly $0.08 per
full-fleet turn.
## 4. Read the cost

No code here computes a cost. AgentCore enriches each span it vends with `aws.cost.total`,
and those spans land in the log group named by `[observability].span_log_group` —
`aws/spans` by default — once Transaction Search is on. That log group is what the cost
console reads, and it is what `uv run python -m efficiency` below reads too.

Three things make those spans separable per agent, and all three are provisioning
decisions rather than reporting ones:

* **One runtime per agent.** Cost is attributed per runtime, so four runtimes give four
  separable figures. A single runtime hosting four agents mixes their cost irreversibly,
  and no amount of reporting can unmix it afterwards.
* **`traceparent` on the gateway's `allowedRequestHeaders`.** Without it the specialist
  starts a new trace, and its cost stops belonging to the session that caused it. The
  symptom is not an error — it is cost that cannot be attributed.
* **`session.id` in baggage.** The driver sets it on every turn, and the baggage span
  processor in `agents/common/telemetry.py` copies it onto each span at span start, which
  is what lets a figure be rolled up per session.

**Every figure comes from `aws.cost.total` on a span.** Nothing in this repository
multiplies a usage figure by a price: cost enrichment is server-side, and a client-side
recomputation would make any reconciliation a statement about this code rather than about
the service. One consequence worth knowing before you read a tenant column: tenant and
user ids on **service-vended** spans arrive by propagation rather than from the caller's
own instrumentation, so treat per-tenant figures as unverified unless you have checked the
propagation held for that run.

### Was the money well spent?

A dollar figure says what a session cost. It does not say whether the money bought anything.
`uv run python -m efficiency` scores each session's cost against that session's outcome, through a
**code-based AgentCore custom evaluator** at `SESSION` level — a Lambda the deployer creates
and drives on demand with `Evaluate`:

```bash
uv run python -m efficiency --config config/mine.toml --dry-run          # the plan, no AWS client
uv run python -m efficiency --config config/mine.toml \
    --start 2026-12-01T22:14:42Z --end 2026-12-01T23:00:56Z        # score a window
```

Each session comes back `Efficient`, `Costly success`, `Cheap failure`, `Wasted spend` or
`Unscored`, with the cohort's baseline and its cost per successful session beside it. On one
measured window of ten sessions a session that cost 0.514596 USD succeeded while one that
cost 0.526079 USD failed — 2.2% apart, opposite verdicts — which is the case a dollar column
cannot rank. Over that cohort, cost per successful session was 1.096145 USD against an
average session cost of 0.548072 USD: half the spend bought nothing.

Two limits the report states in its own output rather than leaving you to infer. It does
not compute cost per turn, because the span stream carries no turn marker that holds; and
it does not compute per-agent cost *inside* a session — that axis is the console's, from
the per-runtime attribution above. `--score-locally` runs the evaluator's scoring functions
in process instead of calling `Evaluate`, which is the path before `apply` has created the
evaluator; every row is then labelled `local` so a local verdict is never mistaken for one
the service returned.

## 5. Teardown

```bash
uv run python -m deploy teardown --config config/mine.toml                    # prints the plan, deletes nothing
uv run python -m deploy teardown --config config/mine.toml --confirm-delete   # acts
```

Teardown is **dry-run by default and takes no flag to be safe**: without `--confirm-delete`
it sets the same no-client guard the `--dry-run` paths use, so a delete call on that path
raises rather than relying on a branch being right. It deletes what the manifest records and
nothing else: a resource holding one of this deployment's names that the manifest does not
record is listed with its identifier and left alone, exit status `3` says that happened, and
`--delete-unrecorded` removes it too once you have read the list. The account-wide
Transaction Search setting is reverted only if this deployer enabled it.

## Cost warning

**Running this costs money, and two of its characteristics make that easy to underestimate.**

* **Turns multiply.** `--sessions 20 --turns 5` is 100 turns, and each turn makes at least
  two model calls and crosses the tool gateway. Model inference is the largest line by an
  order of magnitude, so a figure you chose casually on the command line is the figure that
  sets the bill.
* **Compute is billed per microVM lifetime, not per turn.** A session left idle keeps its
  machine until the session timeout expires, so `--idle-gap-seconds` costs real money
  without a single call being made.
* **`apply` itself invokes each specialist once.** It confirms that the agent gateway's
  path actually reaches each specialist runtime, because a target can report `READY` and
  reach nothing. The probe carries a task the specialists answer without running a step, so
  it makes no model call and writes nothing to Memory; what it costs is three short-lived
  microVMs per `apply`.

Three things that limit the bill: start with `--dry-run` on everything, which prints the
full plan and calls nothing; drive a small run and read its cost before driving a large one;
and run `teardown` when you are done, because Memory, the gateways, the four runtimes and
the owned Code Interpreter and Browser persist until deleted. One thing to know before you
provision at all: **Transaction Search is an account-wide setting**, shared with every other
workload in the account. `apply` enables it if it is off, records that it was the one that
did, and `teardown --restore-account-settings` reverts it only in that case.

## Before you spend anything

Every entry point takes `--dry-run`, and it means one thing: print what would happen and
**construct no AWS client at all**. `deploy/aws.py` raises `DryRunViolation` if a client is
requested while the flag is set, so the promise is enforced rather than conventional.

```bash
uv run python -m compileall -q agents tools deploy e2e efficiency
uv run python -m deploy preflight --config config/mine.toml --dry-run   # all 28 probes, calls nothing
uv run python -m deploy plan      --config config/mine.toml --dry-run   # every stack, every API call
uv run python -m e2e.drive.activity --config config/mine.toml --sessions 2 --dry-run   # every header and body, sends nothing
uv run python -m efficiency --config config/mine.toml --dry-run         # the scoring plan
```

What this cannot tell you, stated plainly: whether the AgentCore APIs accept the bodies the
deployer sends, whether cost attributes appear where expected, or whether per-agent
attribution holds against real spans. Those need an account.

## Licence

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
