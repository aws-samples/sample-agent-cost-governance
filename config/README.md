# Configuration

One TOML file is the input to every command: `preflight`, `plan`, `apply`, `seed`,
`teardown` and the test driver all read it, so all of them agree on what is enabled.

`activity-profiles.json` is the one other file here, and it configures traffic rather than
the deployment: ten session profiles, each a different size, for
`uv run python -m e2e.drive.activity --session-profiles`. What each profile costs and why is
documented at `load_session_profiles` in `e2e/drive/activity.py`.

```sh
cp config/example.toml config/mine.toml
# edit data.edgar_user_agent, then:
uv run python -m deploy preflight --config config/mine.toml --account <account-id>
```

## What is not in this file, and why

| Input | Where it comes from |
|---|---|
| Account id | `--account <12 digits>`, else `FINRES_ACCOUNT_ID`, else `sts:GetCallerIdentity`. The loader **rejects** any 12-digit value in the config: a config file in a published repository is the file readers copy, edit and commit, and a flag cannot leak that way. |
| Endpoint URLs | An endpoint profile selected by `stage`. The loader rejects any `http(s)://` value except `[data].non_bedrock_model`, which names a model endpoint rather than an AWS one. |

Unknown keys are errors. A typo'd toggle that silently defaulted to `false` would produce
a run that looks exactly like a missing-span failure, so the loader names the known keys
instead of guessing.

## Stage and endpoint profiles

`stage` selects a set of endpoints and **nothing else**. No stack, role, runtime, bucket or
log-group name contains it, because the endpoint profile already separates the environments
and a name carrying a stage token would be redundant. Where two deployments must coexist in
one account, `name_prefix` is the namespace.

A profile is a file of assignments, applied to the environment before any client is built:

```sh
export AWS_ENDPOINT_URL_BEDROCK_AGENTCORE_CONTROL=https://...
export AWS_ENDPOINT_URL_BEDROCK_AGENTCORE=https://...
export AWS_ENDPOINT_URL_CLOUDWATCH_LOGS=https://...
export AWS_ENDPOINT_URL_XRAY=https://...
export FINRES_XRAY_OTLP_URL=https://...        # only if the OTLP host differs
```

Nothing else is accepted: a line that is not one of those two variable kinds, blank, or a
`#` comment is a `ConfigError` naming the file and the line number, so a profile cannot
smuggle in arbitrary environment variables. Environment variables rather than an
`endpoint_url=` argument, because the agents, Strands and the ADOT exporter all build
clients this repository never sees, and the variables reach all of them. Service-specific
endpoint configuration is a documented SDK feature, so a reader recognises it.

This repository ships exactly one profile, `prod`, and it is **empty** — meaning the SDK's
standard resolution for `region`. If a profile sets a variable that is already exported
with a different value, the profile wins and a warning names both: a run half-pointed at
the wrong plane is worse than a stale shell export.

## Every key

| Key | Default | Bounds | Blast radius if wrong |
|---|---|---|---|
| `region` | — | `[a-z]{2}(-[a-z]+)+-\d` | Everything is created in it. Changing it after `apply` creates a second deployment rather than moving the first. |
| `stage` | — | must be a key of `[endpoints]` | An unknown stage is a `ConfigError` listing the known profiles. |
| `name_prefix` | — | `[a-z][a-z0-9]{2,11}` | Namespaces every name. Runtimes and Memory take underscores (`AgentRuntimeName` is `[a-zA-Z][a-zA-Z0-9_]{0,47}`: no dashes, 48 characters); stacks, Lambdas, buckets and ECR take dashes. Both are derived from this one input. |
| `model.primary` | — | an inference-profile id | The model every agent calls. A bare regional model id is rejected by Bedrock for on-demand throughput. |
| `model.secondary` | — | an inference-profile id | A second model, so a session can make calls against two of them. |
| `data.edgar_user_agent` | — | non-empty, contains `@`, no `example.com`, no `<` | SEC requires a descriptive User-Agent naming you and a contact email. A placeholder gets the whole account rate limited. |
| `data.peer_limit` | 4 | 1..20 | Each peer is one more EDGAR round trip per turn. |
| `data.non_bedrock_model` | unset | a URL | A model endpoint outside Bedrock, for comparing what its spans carry against a Bedrock model's. The one URL-carrying key. |
| `primitives.*` | all `true` | booleans only, and a known toggle key | Switches a primitive off end to end: the step is reported `skipped` in the run manifest and no span is expected, so a switched-off primitive is distinguishable from one whose span went missing. `evaluation` is provisioning-level: it has no step and no runtime environment variable. |
| `tools.browser_id` | `aws.browser.v1` | non-empty | The AWS-managed built-in, used as a **fallback only**. `apply` creates a customer-owned Browser and writes its id onto the `market_data` runtime; this value is what the runtime gets when the manifest records no owned resource. A built-in cannot carry a `TRACES` delivery, because its ARN names the account `aws`. |
| `tools.code_interpreter_id` | `aws.codeinterpreter.v1` | non-empty | As above, for the `quant` runtime. |
| `memory.namespace` | `/finres/research` | `/[a-zA-Z0-9\-_/]+`, no trailing slash | Two namespaces are derived from it, `<namespace>/style` and `<namespace>/workups`, one per strategy. |
| `memory.short_term_expiry_days` | 7 | 3..365 | `eventExpiryDuration` is an integer number of **days**, not an ISO duration, and it governs short-term memory: the raw event stream. |
| `evaluation.sampling_percentage` | 100 | 0.01..100 | A low rate means fewer evaluation results, and the assertions can only see what was sampled. |
| `evaluation.session_timeout_minutes` | 5 | 1..1440 | The inactivity after which a session is evaluated. |
| `evaluation.evaluator_ids` | `[]` | each matches `EvaluatorId` | Empty means the built-in SESSION evaluators are resolved at deploy time, so no built-in id is hardcoded here. |
| `evaluation.max_evaluators` | 2 | 1..25 | `evaluators` takes at most 25 array members. The floor of 1 is this project's choice, not the API's: a config with no evaluator scores nothing, so the deployer refuses to create one. |
| `efficiency.enabled` | `true` | bool | Whether `infra/50-evaluator.yaml` and the cost-efficiency custom evaluator are created. Off leaves no Lambda and no IAM role to tear down, and `uv run python -m efficiency` then has nothing to call. Independent of `[evaluation]`: that block produces the per-session outcome score, this one produces the evaluator that reads cost next to it. |
| `efficiency.baseline_cost_usd` | `"0.10"` | a positive decimal **string** | The cost a session is expected to take when the work goes right, against which every label is measured. A string because it is money: every figure derived from it is summed as `Decimal` over `str(value)`, so a TOML float would put a binary rounding into the ruler. There is no good default — ten measured sessions spanned 0.057294 to 1.204316 USD, a 21.0x range — so run `uv run python -m efficiency` once and use the cohort median it prints. |
| `efficiency.tolerance` | 1.5 | 1.0..10.0 | How far above the baseline still counts as at baseline. It is what separates `Efficient` from `Costly success` and `Cheap failure` from `Wasted spend`, so changing it relabels the whole cohort. |
| `efficiency.settle_seconds` | 2100 | 0..7200 | How long after a session's newest span the runner waits before scoring it. Runtime compute is written after the agent's machine stops and arrives about 15 to 35 minutes after the session ends — 10.7% to 33.4% of the multi-turn sessions measured — so a session scored earlier reports a cost that is wrong rather than incomplete. |
| `runtime.session_timeout_seconds` | 900 | 60..28800 | `lifecycleConfiguration.idleRuntimeSessionTimeout`. 28800 is the tighter of the two models' maxima (the other is 1209600), so a config that loads here is sendable by either SDK. A microVM's compute span is emitted only after the machine stops, so this value is how long after the last turn a session's cost becomes final. |
| `runtime.max_lifetime_seconds` | 28800 | 60..28800 | `lifecycleConfiguration.maxLifetime`, same two models and the same reason. |
| `runtime.log_retention_days` | 30 | one of 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653 | Applied per agent log group. CloudFormation rejects any other value and the error is unhelpful. |
| `runtime.network_mode` | `PUBLIC` | `PUBLIC` or `VPC` | `VPC` requires both `subnet_ids` and `security_group_ids`; `networkConfiguration` is a required member and a half-specified VPC arm fails at create time. |
| `runtime.subnet_ids` | `[]` | 1..16 when `VPC` | — |
| `runtime.security_group_ids` | `[]` | 1..16 when `VPC` | — |
| `runtime.agent_gateway` | `true` | bool | Off removes the agent gateway, its execution role and its three runtime targets, so `--transport gateway` has nothing to send through and only the direct Runtime data plane remains. |
| `runtime.gateway_only_specialists` | `false` | bool | AWS recommends restricting a fronted runtime to its gateway. Off by default because the default transport is the direct Runtime data plane, so enforcing it would make every default-path dispatch fail. |
| `runtime.specialist_inbound_auth` | `"sigv4"` | `"oauth"` or `"sigv4"` | Which credential the orchestrator's hop to a specialist carries, and therefore whether the three specialist runtimes get a `customJWTAuthorizer`. Read by the create call **and** by the orchestrator's environment, so the two cannot disagree — and a disagreement is a 403 at the platform's verifier, before any agent code runs. Changing it needs a re-apply. Under the default the specialists carry no authorizer and the IAM statements in `40-agent-roles.yaml` are the gate; those statements stay in place under both values. |
| `runtime.orchestrator_inbound_auth` | `"sigv4"` | `"oauth"` or `"sigv4"` | The orchestrator's **own** inbound edge: which credential the external driver must carry. Under the default the driver signs `InvokeAgentRuntime` through the SDK and caller IAM is the gate; `"oauth"` creates the orchestrator with a `customJWTAuthorizer` allowlisting the driver's app client, and the driver must then be run as `uv run python -m e2e.drive.activity --auth oauth` with the four `FINRES_OAUTH_*` variables set. `infra/30-auth.yaml` is deployed when **either** auth key selects `"oauth"`, and skipped when neither does — which is what makes the default path need no identity provider. |
| `runtime.mcp_protocol_version` | unset | `YYYY-MM-DD` | Pins the MCP revision every outbound MCP call sends, and disables negotiation. Unset — the default — means negotiate: the agents send the revision they prefer and, on `-32600 Unsupported protocol version`, take the highest revision their own list and the server's `supported` list share, retry once and reuse it. A pinned revision the server refuses is an error naming this key, never a downgrade, which is the point of pinning. Set on the two roles that send MCP (orchestrator, `market_data`) and on neither of the others. |
| `observability.span_log_group` | `aws/spans` | `[.\-_/#A-Za-z0-9]+` | Where the cost-enriched spans are read from, and the log group each evaluation config watches. |
| `observability.ancestry_warn_fraction` | 0.25 | 0..1 | Above this fraction of priced spans attributed by trace ancestry, the report WARNs: heavy reliance means the primitives are not stamping agent identity. |
| `observability.transaction_search_indexing_percentage` | 100 | 1..100 | Below 100 the span stream is sampled, so every per-session count the assertions make is an under-count. |
| `driver.session_prefix` | `finres` | non-empty | Session ids are built from it and must stay within 33..256 characters. |
| `driver.timeout_seconds` | 300 | 1..3600 | Bounds one invocation, not the whole run. |

## Derived names

Nothing is spelled twice: one table in `deploy/config.py` derives every name from
`name_prefix`.

```
stacks          <prefix>-foundation | -tools | -auth | -agent-roles | -evaluator
bucket          <prefix>-artifacts-<account-id>-<region>
ecr repository  <prefix>-agent
lambdas         <prefix>-edgar-facts | -edgar-filings | -peers
                <prefix>-cost-efficiency   (the custom evaluator's Lambda)
gateways        <prefix>-tools-gateway | <prefix>-agents-gateway
tool targets    <prefix>-edgar-facts | -edgar-filings | -peers
agent targets   <prefix>-market-data | <prefix>-quant | <prefix>-memo-writer
memory          <prefix>_memory  (strategies <prefix>_house_style, <prefix>_workups)
runtimes        <prefix>_orchestrator | _market_data | _quant | _memo_writer
eval configs    <prefix>_<role>_eval
evaluator       <prefix>_cost_efficiency   (CreateEvaluator appends a 10-char suffix)
roles           <prefix>-runtime-<role> | <prefix>-tool-<tool> | <prefix>-tools-gateway
                <prefix>-agents-gateway | <prefix>-memory | <prefix>-evaluation
                <prefix>-evaluator
manifest        .finres/<prefix>-<region>.resources.json   (gitignored)
```

The account id appears in the bucket name because S3 is globally namespaced. It is
computed at run time from the resolved account and is never committed.
