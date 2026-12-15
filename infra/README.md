# `infra/` — what each stack owns, and what is API-driven instead

Five plain CloudFormation templates and the three MCP tool schemas. No CDK, no macro, no
transform: `aws cloudformation deploy` or `uv run python -m deploy apply` is enough, and a reader
can paste a single resource into their own stack without installing anything.

Deploy order is the file-name order, and it is a real dependency order rather than a
convention: it follows from the export/import graph in the Depends-on column below.

| Stack | Owns | Depends on |
|---|---|---|
| `10-foundation.yaml` | The artifact bucket (versioned, SSE, public access blocked, TLS-only) and the ECR repository (immutable tags, scan on push, lifecycle policy, `EmptyOnDelete`) | nothing |
| `20-tools.yaml` | Three `AWS::Lambda::Function` (arm64, Python 3.13) and one execution role each | `10` (the bucket the code zips come from) |
| `30-auth.yaml` | The Cognito user pool, resource server, hosted domain and **two** machine-to-machine clients behind the runtimes' `customJWTAuthorizer`. **Deployed only when an inbound edge asks for it** — see below | nothing |
| `40-agent-roles.yaml` | Eight IAM roles: four runtime execution roles, two gateway execution roles, the Memory execution role and the evaluation execution role | `10` (image pull), `20` (the three function ARNs) and, when `CognitoAuth=true`, `30` (the user pool ARN the orchestrator's one Cognito read is scoped to) |
| `50-evaluator.yaml` | The cost-efficiency custom evaluator's `AWS::Lambda::Function` (arm64, Python 3.13) and its one execution role, which may write its own log group and nothing else. Deployed only when `[efficiency].enabled` is on | `10` (the bucket its code zip comes from) |

## The identity provider is provisioned when it is asked for, and not otherwise

Both inbound-auth keys default to `"sigv4"`, so the default `apply` deploys **four** stacks
— `10`, `20`, `40` and `50` — and creates no identity provider at all: no user pool, no resource server, no hosted domain,
no app client, and nothing to delete afterwards. `deploy/stacks.py` adds `30-auth.yaml` to
the plan when `[runtime].orchestrator_inbound_auth` or `[runtime].specialist_inbound_auth`
selects `"oauth"`, and `deploy plan` prints the omission with its reason rather than leaving
a reader to notice a missing stack. `40-agent-roles.yaml` takes a `CognitoAuth` parameter
from the same decision: the orchestrator's one `cognito-idp:DescribeUserPoolClient`
statement imports the pool ARN that only `30-auth.yaml` exports, so under the default it is
omitted and the stack creates with no such export in the account.

`30-auth.yaml` is still in this tree rather than left to the operator, and the alternative
was considered: document the pool as a prerequisite for whoever selects `"oauth"`. It was
rejected because a published quick-start would then become "create a user pool with a
resource server, two custom scopes, a hosted domain and two confidential m2m clients, then
come back". That is four resource kinds and five properties where a wrong `AllowedOAuthFlows`
yields a token endpoint answering `invalid_client`, and the failure appears at invoke time
rather than at deploy time. This repository's premise is that it provisions what the scenario
needs.

The honest cost, stated rather than hidden: on a fleet that selects `"oauth"`, `apply`
creates an identity provider in your account, and `teardown` deletes it — including the
hosted domain, whose prefix is globally unique and takes time to become reusable. An
operator with a corporate IdP should point
`DiscoveryUrl` and the two client ids at it and skip this stack; that is a supported
variation, not the default.

### Two app clients, and what one would delete

| Client | Scope | On whose `allowedClients` |
|---|---|---|
| `AppClient` | `<identifier>/invoke` | the orchestrator runtime's |
| `SpecialistAppClient` | `<identifier>/invoke-specialist` | each specialist runtime's |

The asymmetry is the access control. With one shared client, a token the orchestrator can
mint would also be accepted *by* the orchestrator — re-opening the self-invocation loop
`OrchestratorRole`'s `NeverInvokeItself` Deny exists to close — and any holder of a driver
token could invoke a specialist directly, bypassing routing and the per-agent cost story.
`allowedClients` is the gate rather than `allowedScopes`: both members exist in the model, but
a client-id allowlist is what a live 200 proved on this path, while a scope list's
any-vs-all semantics are unverified here. The scopes exist so the two tokens are
distinguishable in an access log.

Neither secret is an output. No output name contains "secret" and the string
`ClientSecret` does not appear in the template at all.

Under the default `[runtime].specialist_inbound_auth = "sigv4"` the specialists carry no
authorizer and caller IAM is their gate instead. `InvokeAnyFleetSpecialist` and
`NeverInvokeItself` stay in `40-agent-roles.yaml` under **both** values: under `"sigv4"` they
are the gate, and under `"oauth"` they are a second independent layer around a guard whose
trigger — the routing prompt — is attacker-influenced input.

## Why the rest is API-driven

A resource is CloudFormation here when a stable public resource type exists, the resource is
addressable through the default regional endpoint, and its lifecycle is the stack's. The
AgentCore control plane fails at least one of those for every resource it owns, so Memory,
both gateways, the six gateway targets, the four runtimes, their DEFAULT endpoints and the
four online evaluation configs are created by `deploy/agentcore.py` with boto3.

Four reasons, in order of weight:

1. **One code path that also works against a non-default control-plane endpoint.**
   CloudFormation offers no per-service endpoint override — its resource handlers call the
   regional endpoint the service team registered — so a CloudFormation-only path could not
   be exercised anywhere else. A boto3 path honours the `AWS_ENDPOINT_URL_*` variables the
   stage-selected endpoint profile exports, so it runs in both places with one
   implementation.
2. **Ordering across two planes.** A runtime needs the image digest, a tool target needs a
   Lambda ARN, an agent target needs a runtime ARN that exists only after that runtime is
   created, and the orchestrator's discovery needs tags on runtimes created last. In
   CloudFormation that is custom resources and a parameter-passing dance.
3. **Error text.** When an AgentCore create fails, the actionable detail is the service's
   own `failureReason` string. A `CREATE_FAILED` stack event summarises; the deployer prints
   the service's words verbatim, which is what the preflight gate and the troubleshooting
   notes depend on.
4. **Idempotency is cheap.** Every create is a find-then-create helper keyed by name, so
   a second run creates nothing. What the deployer provisions is recorded in the manifest,
   and teardown deletes what is recorded.

Two things in the design are deliberately **not** in `10-foundation.yaml`:

- **The four agent log groups.** AgentCore Runtime creates
  `/aws/bedrock-agentcore/runtimes/<name>-<id>-DEFAULT` itself, and the id is generated at
  create time, so the name is unknowable when the stack is written. The deployer applies
  `logs:PutRetentionPolicy` to each resolved group and records
  `{runtime, log_group, retention}` in the manifest.
- **Transaction Search.** It is an account-wide setting shared with every other workload in
  the account. In a stack, a teardown would switch tracing off for unrelated services.
  `deploy/observability.py` reads the current state, records whether this deployer was the
  one that enabled it, and teardown reverts it only in that case.

## The two gateways

Not tidiness, and not one decision but two that happen to agree.

**The service constraint.** An AgentCore Runtime target can only be added to a gateway with
no protocol type set; it cannot be added to an MCP protocol-type gateway. So
`<prefix>-tools-gateway` sets `protocolType: "MCP"` for its three aggregated Lambda targets
and `<prefix>-agents-gateway` omits the member entirely.

**The access-control constraint.** `bedrock-agentcore:InvokeGateway` is scopable to a
gateway and not to a target inside it. One gateway carrying both would mean that letting the
orchestrator reach `quant` also lets it reach the three EDGAR tools, and the
expected-owner table that makes Gateway cost attributable to `market_data` would stop being
enforceable by IAM.

Hence two execution roles in `40-agent-roles.yaml`. The agent gateway's role holds
`bedrock-agentcore:InvokeAgentRuntime` **and** `bedrock-agentcore:InvokeAgentRuntimeForUser`
on three per-specialist ARN patterns — never on `runtime/<prefix>_*` — so even a mistakenly
created orchestrator target could not be invoked through it. Both actions, because the
service authorizes both when a call carries `X-Amzn-Bedrock-AgentCore-Runtime-User-Id`; the
orchestrator's own `NeverInvokeItself` Deny names both for the same reason, so the
self-invocation guard cannot be walked around by sending a user id. It holds no `s3:GetObject`, because no agent target carries a schema: an MCP
runtime gets a default schema applied automatically.

## The one grant that returns a secret

`OrchestratorRole` holds `cognito-idp:DescribeUserPoolClient` on the imported user pool ARN,
and nothing else in this stack reads a secret. It is scoped to that one resource rather than
`*` for an obvious reason: the action returns app client secrets, so a wildcard would hand
the orchestrator every one in the account.

It exists so that the `"oauth"` posture needs no credential on the runtime. The alternatives:
`environmentVariables` would put a long-lived secret in a resource readable by anyone with
`GetAgentRuntime`, and rotating it would then need `UpdateAgentRuntime` and a new runtime
version; Secrets Manager would add a resource, a statement, a manifest slot and a teardown
obligation to carry a value Cognito already serves.

## `tool-schemas/`

Three `ToolDefinition` documents, one per MCP tool, inlined by the deployer as
`toolSchema.inlinePayload` on each tool gateway target. They are provisioning **input**, not
documentation: `ToolDefinition` requires `name`, `description` and `inputSchema`, and the
`name` inside the file — not the target name — is what the gateway's `tools/list` returns and
what `market_data` calls. Each file's `name` equals its filename stem; keep it that way, or
the target the deployer creates and the tool the agent calls stop matching.

One deviation from the design worth knowing before you add a field: the service's
`SchemaDefinition` shape has exactly `type`, `properties`, `required`, `items` and
`description` and **no** `pattern`, `minimum` or `maximum`. Numeric and length bounds
therefore cannot be structural. They are written in each property's `description` in the
canonical `low..high` form, which is readable and matches the `INPUT_BOUNDS` table each
handler validates against.

## Inferences in these templates

One action name could not be verified against a service model offline and is labelled in
place rather than presented as a fact, and one is granted on purpose beyond the documented
set:

- `bedrock-agentcore:InvokeGateway` (**I-19**) — the MCP endpoint is not a modelled
  operation, so the action name behind it is an inference. Preflight probe 8 prints each
  existing gateway's `authorizerType`, and the first real run settles the name. It is one
  policy statement.
- `xray:PutSpans` — a **deliberate extra**, not an unknown. The documented AgentCore Runtime
  execution role grants four X-Ray actions (`PutTraceSegments`, `PutTelemetryRecords`,
  `GetSamplingRules`, `GetSamplingTargets`) and `PutSpans` is not among them, per
  [IAM permissions for AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-permissions.html).
  It is kept because the ADOT exporter posts OTLP spans to the X-Ray span endpoint and an
  agent that cannot write spans produces no evidence for any assertion here. Delete the one
  line in `40-agent-roles.yaml` for the documented set and nothing more.

The `aws`-account-segment ARN forms for the built-in Browser and Code Interpreter
(`arn:<partition>:bedrock-agentcore:<region>:aws:browser/*`) are **I-22**, carried over from
a working execution policy rather than from a model.
