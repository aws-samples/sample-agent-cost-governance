"""Drive traffic at the orchestrator, so a run shape is flags rather than new code.

One entry point, one invocation per turn, every turn of a session sharing one session id.
That last part matters for long gaps: a pause longer than the Runtime session timeout has
to be expressed as separate invocations that keep the same session id, which is what makes
one session bill for two compute spans.

**This driver targets the orchestrator and nothing else.** The three specialists are
reached by the orchestrator, over whichever transport the payload asks for, and the
orchestrator reports which ones it dispatched and which transport each dispatch used. The
driver copies that report into the run manifest's per-turn ``reported`` block, so what you
read back afterwards is what happened rather than what was requested.

There is deliberately no direct-drive target for the Gateway. ``market_data`` crosses the
tool gateway on every run, so an agent-less path that produced Gateway spans would be a
dead branch in the one file a reader is most likely to copy. The flags that drove it
(``--gateway-url``, ``--calls-per-turn``) are gone with it.

Credentials: ``--auth`` picks the one the orchestrator's inbound edge expects, and it has
to match ``[runtime].orchestrator_inbound_auth`` because that key is what decides whether
the orchestrator was created with a JWT authorizer at all.

* ``sigv4`` (the default) — ``InvokeAgentRuntime`` through the SDK on the default AWS
  credential chain, so the account's IAM is the gate and none of the ``FINRES_OAUTH_*``
  variables is needed. The host is the one the SDK resolves for the region.
* ``oauth`` — an access token minted with the OAuth client-credentials flow and sent as a
  bearer token over plain HTTPS, because the AWS SDK cannot sign an OAuth invoke
  (``deploy/auth.py`` owns the variable names; the secret is read from the environment and
  never logged, never written to the manifest and never put in a URL).

Usage:
    # 20 sessions x 5 turns, all primitives, free routing
    python3 -m e2e.drive.activity --sessions 20 --turns 5 --concurrency 5 \\
        --runtime-arn "$FINRES_ORCHESTRATOR_ARN" --manifest run-manifest.json

    # the lifelike run the console is read against: ten sessions, one at a time, spaced,
    # each a different size (see config/activity-profiles.json)
    python3 -m e2e.drive.activity --sessions 10 --concurrency 1 \\
        --inter-session-delay 60 --session-profiles config/activity-profiles.json \\
        --primitives all --auth sigv4 --run-id lifelike

    # anything at all, without sending traffic
    python3 -m e2e.drive.activity --sessions 2 --dry-run
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from agents.common import contract
from pathlib import Path

from deploy import auth, config as deploy_config, manifest as resource_manifest
from e2e.common import config, manifest as run_manifest
from e2e.drive import sessions as session_plan
from e2e.drive.sessions import baggage_header  # re-exported: the ids are target-agnostic

SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

# The data plane is resolved from the SDK unless overridden, so nothing here pins a host.
DEFAULT_DP_ENDPOINT = ""
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TIMEOUT_SECONDS = 300.0
AGENTCORE_DATA_PLANE = "bedrock-agentcore"

# What the driver sends traffic to. One target, because the orchestrator is the system's
# one entry point. The seams below (`build_parser(targets=...)`, `bounds=`, `turn_runner=`,
# `header=` / `per_turn=`) are what a module owning another target supplies, so a target
# that needs resources this tree does not provision lives in that module instead of here.
TARGET_RUNTIME = "runtime"
ALL_TARGETS = (TARGET_RUNTIME,)

SESSION_ID_SUFFIX_LENGTH = session_plan.SESSION_ID_SUFFIX_LENGTH

TRANSPORTS = (run_manifest.TRANSPORT_RUNTIME, run_manifest.TRANSPORT_GATEWAY)

# The two credentials the orchestrator's inbound edge can expect. The same two values the
# deployer's `[runtime].orchestrator_inbound_auth` takes, from the same module, so the flag
# and the key cannot drift into naming different things.
AUTH_MODES = contract.SPECIALIST_AUTH_MODES


# --------------------------------------------------------------------------------------
# Flags
# --------------------------------------------------------------------------------------


def build_parser(targets=ALL_TARGETS):
    """The driver's parser. ``targets`` is widened by a module that adds a target."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    traffic = parser.add_argument_group("traffic shape")
    traffic.add_argument("--sessions", type=int, default=1)
    traffic.add_argument("--turns", type=int, default=1, help="turns per session")
    traffic.add_argument(
        "--concurrency", type=int, default=1, help="sessions driven in parallel"
    )
    traffic.add_argument(
        "--primitives",
        default="default",
        help="comma-separated subset of "
        f"{list(config.ALL_STEPS)}, or 'all' / 'default' / 'none'. This records the INTENT "
        "in the manifest; each runtime's own FINRES_STEP_* variables decide what actually "
        "runs, and the agents report back what they ran so the manifest holds both.",
    )
    traffic.add_argument(
        "--require-specialists",
        default="",
        help="comma-separated specialist roles the orchestrator must dispatch every turn, "
        f"from {list(contract.SPECIALIST_ROLES)}. Honoured ahead of the model's own "
        "routing; the model may still add to it, and the reported dispatch is what the run "
        "manifest records either way. Unset means the model routes freely.",
    )
    traffic.add_argument(
        "--transport",
        choices=list(TRANSPORTS),
        default=run_manifest.TRANSPORT_RUNTIME,
        help="how the orchestrator reaches a specialist: 'runtime' is InvokeAgentRuntime on "
        "the data plane, 'gateway' is a POST to {gatewayUrl}/{targetName}/invocations on "
        "the agent gateway. The orchestrator echoes the transport it used.",
    )
    traffic.add_argument(
        "--parallel-specialists",
        action="store_true",
        help="let the orchestrator fan out its dispatches within a turn",
    )
    traffic.add_argument(
        "--session-profiles",
        default=None,
        help="JSON file of one object per session, in order, each optionally carrying "
        f"{list(session_plan.PROFILE_FIELDS)}. Applied over the run-wide flags, so a run "
        "with no profiles is planned exactly as before. This is what makes a run's sessions "
        "DIFFER — turns and dispatched specialists are per session, not per run — and "
        "config/activity-profiles.json is the ten-session set the console is read against.",
    )

    attribution = parser.add_argument_group("tenant / user attribution")
    attribution.add_argument(
        "--tenants",
        default="",
        help="comma-separated tenant ids, assigned round-robin. Empty means no tenant id.",
    )
    attribution.add_argument(
        "--users", default="", help="comma-separated user ids, assigned round-robin"
    )
    attribution.add_argument(
        "--sessions-without-tenant",
        type=int,
        default=0,
        help="how many sessions to send with NO tenant id, to see them report as "
        "unassigned rather than being dropped",
    )

    timing = parser.add_argument_group("timing")
    timing.add_argument(
        "--inter-turn-delay", type=float, default=0.0, help="seconds between turns"
    )
    timing.add_argument(
        "--idle-gap-after-turn",
        type=int,
        default=None,
        help="after this turn index (0-based), sleep --idle-gap-seconds. A value longer "
        "than [runtime].session_timeout_seconds is what produces a second compute span "
        "for the same session.",
    )
    timing.add_argument("--idle-gap-seconds", type=float, default=0.0)
    timing.add_argument(
        "--inter-session-delay",
        type=float,
        default=0.0,
        help="seconds to wait between one session finishing and the next starting. Needs "
        "--concurrency 1 and is refused above it, because 'spaced apart' and 'driven in "
        "parallel' cannot both be true. Measured end-to-start rather than start-to-start, "
        "so the gap is the gap even when a session runs long.",
    )

    target = parser.add_argument_group("target")
    target.add_argument(
        "--config",
        default=os.environ.get("FINRES_CONFIG", ""),
        help="the deployer's config file (the same one passed to `deploy apply`; any "
        "name). Supplies the region, the endpoint profile, the resource manifest path, the "
        "span log group, the orchestrator's inbound auth and the invoke timeout, so none "
        "is retyped. An explicit flag still wins. Defaults to FINRES_CONFIG.",
    )
    target.add_argument(
        "--target",
        choices=list(targets),
        default=os.environ.get("FINRES_DRIVE_TARGET", TARGET_RUNTIME),
        help="what to send traffic to. Only the orchestrator runtime is driven from here.",
    )
    target.add_argument(
        "--runtime-arn",
        default=os.environ.get("FINRES_ORCHESTRATOR_ARN", ""),
        help="the orchestrator's runtime ARN. Defaults to FINRES_ORCHESTRATOR_ARN, else "
        "the orchestrator entry in the resource manifest the deployer wrote.",
    )
    target.add_argument(
        "--resource-manifest",
        default=None,
        help="resource manifest written by the deployer. Supplies the runtime ARN and the "
        "two gateway identifiers, so neither is hand-typed.",
    )
    target.add_argument(
        "--auth",
        choices=list(AUTH_MODES),
        default=None,
        help="which credential to carry at the orchestrator's inbound edge, and it must "
        "match what that runtime was created with ([runtime].orchestrator_inbound_auth). "
        f"'{contract.AUTH_MODE_SIGV4}' is the default: InvokeAgentRuntime through the SDK "
        "on the ambient credential chain, with no token minted and no FINRES_OAUTH_* "
        f"variable read. '{contract.AUTH_MODE_OAUTH}' mints a client-credentials token and "
        "sends it as a bearer token, which is what a JWT-authorized orchestrator needs. "
        "Defaults to [runtime].orchestrator_inbound_auth under --config.",
    )
    target.add_argument("--qualifier", default=contract.DEFAULT_ENDPOINT_QUALIFIER)
    target.add_argument(
        "--data-plane-endpoint",
        default=os.environ.get("FINRES_AGENTCORE_DP_ENDPOINT", DEFAULT_DP_ENDPOINT),
        help="override the data-plane host on the oauth path, where this module builds the "
        f"URL itself. Empty, and under --auth {contract.AUTH_MODE_SIGV4} always, the host "
        "is the one the SDK resolves for the region (move it with AWS_ENDPOINT_URL_*), "
        "read off the client rather than assembled here.",
    )
    target.add_argument(
        "--prompt",
        default="Summarise the most recent filing and price action for AAPL.",
        help="the research question each turn asks",
    )
    target.add_argument(
        "--session-prefix",
        default=None,
        help="prefix for generated session ids. Defaults to finres-<run id>. Use a fresh "
        "one after any telemetry change: the change's effect only shows on a NEW session, "
        "because agent-VM variables are written when the microVM is provisioned.",
    )
    target.add_argument(
        "--timeout", type=float, default=None,
        help="seconds one invocation may take, on EITHER credential path: the SDK's read "
             "timeout under --auth sigv4 and the request timeout under --auth oauth. The "
             "transport retries nothing either way, because an agent turn is not "
             "idempotent and a retried turn is charged twice to one session id. Defaults "
             "to [driver].timeout_seconds under --config, else 300.")

    output = parser.add_argument_group("output")
    output.add_argument("--manifest", default=run_manifest.DEFAULT_MANIFEST_PATH)
    output.add_argument(
        "--log-group",
        default="",
        help="the log group to record in the manifest. Defaults to the environment's. "
        "Pass [observability].span_log_group here, so the manifest names the group the "
        "spans were actually delivered to.",
    )
    output.add_argument("--run-id", default=None)
    output.add_argument(
        "--dry-run",
        action="store_true",
        help="print exactly what would be sent and write no manifest. Makes no AWS call, "
        "mints no token, builds no client and sends no traffic.",
    )
    return parser


def parse_args(argv=None):
    return build_parser().parse_args(argv)


def apply_config(args, environ=None):
    """Fill every flag the user left unset from ``--config``; return what was applied.

    Explicit flags win. The region is exported as ``AWS_REGION`` because every client this
    module builds resolves its region from there, and a shell whose CLI default points at
    another region would otherwise send the whole run to a data plane with no fleet in it.
    """
    env = os.environ if environ is None else environ
    notes = []
    if args.config:
        # dry_run=True relaxes only [data].edgar_user_agent, which nothing here reads.
        cfg = deploy_config.load(args.config, dry_run=True)
        if env.get("AWS_REGION") and env["AWS_REGION"] != cfg.region:
            notes.append(f"AWS_REGION was {env['AWS_REGION']!r}; {args.config} sets "
                         f"{cfg.region!r}, which wins")
        env["AWS_REGION"] = cfg.region
        env["AWS_DEFAULT_REGION"] = cfg.region
        if not args.dry_run:
            notes.extend(deploy_config.apply_endpoint_overrides(
                deploy_config.endpoint_overrides(cfg), env))
        if not args.resource_manifest and not env.get(resource_manifest.MANIFEST_PATH_ENV_VAR):
            args.resource_manifest = str(REPO_ROOT / deploy_config.resource_manifest_path(cfg))
        if not args.log_group:
            args.log_group = cfg.observability.span_log_group
        if args.auth is None:
            args.auth = cfg.runtime.orchestrator_inbound_auth
        if args.timeout is None:
            args.timeout = float(cfg.driver.timeout_seconds)
        notes.append(f"config {args.config}: region {cfg.region}, resource manifest "
                     f"{args.resource_manifest or resource_manifest.default_path()}, "
                     f"auth {args.auth}, span log group {args.log_group}")
    if args.auth is None:
        args.auth = contract.DEFAULT_ORCHESTRATOR_AUTH_MODE
    if args.timeout is None:
        args.timeout = DEFAULT_TIMEOUT_SECONDS
    return notes


def resolve_primitives(raw):
    """Turn --primitives into an explicit ``{step: bool}`` map. Never partial."""
    raw = (raw or "").strip().lower()
    if raw in ("", "default"):
        return dict(config.STEP_DEFAULTS)
    if raw == "all":
        return {step: True for step in config.ALL_STEPS}
    if raw == "none":
        return {step: False for step in config.ALL_STEPS}
    requested = {part.strip() for part in raw.split(",") if part.strip()}
    unknown = requested - set(config.ALL_STEPS)
    if unknown:
        raise config.ConfigError(
            f"--primitives names unknown step(s) {sorted(unknown)}. "
            f"Valid steps: {list(config.ALL_STEPS)}"
        )
    return {step: step in requested for step in config.ALL_STEPS}


def resolve_required_specialists(raw):
    """``--require-specialists`` as a validated list, or a ConfigError naming the roles."""
    requested = [part.strip() for part in (raw or "").split(",") if part.strip()]
    unknown = [role for role in requested if role not in contract.SPECIALIST_ROLES]
    if unknown:
        raise config.ConfigError(
            f"--require-specialists names {unknown}, which are not specialists. Only "
            f"{list(contract.SPECIALIST_ROLES)} can be pinned; the orchestrator is the "
            "entry point and is never dispatched to."
        )
    return requested


def load_session_profiles(path):
    """``--session-profiles`` as a list of validated objects, or a ConfigError.

    Why profiles exist at all: ``--turns`` and ``--require-specialists`` are one value for
    the whole run, so every session of a run is the same size, and ten identical sessions
    give a console reader nothing to compare. A profile is the per-session override of the
    handful of flags that change what a session costs.

    **What differs between the profiles, and why it costs more or less.** Nothing here pads
    a session; each lever is a real unit of work:

    * ``turns`` multiplies everything below. One invocation per turn, and each turn is two
      orchestrator model calls plus the specialists it dispatches.
    * ``require_specialists`` is the floor on who is engaged, and each specialist carries
      its own priced primitives: ``market_data`` crosses the tool Gateway and reads a
      filing in the Browser, ``quant`` runs Python in the Code Interpreter, ``memo_writer``
      retrieves from and writes to Memory. Every one of them also makes its own model call.
      It is a FLOOR, not a cap: the routing model may add specialists the profile did not
      ask for, so what a session actually engaged is read out of the run manifest's
      ``reported`` block rather than out of this file.
    * ``prompt`` decides the token volume of every model call in the session, and — because
      the orchestrator routes on it — which specialists the model adds to the floor. A
      narrow question routes narrowly; a full workup engages the fleet.

    What is NOT a lever: ``--primitives``. It records intent in the manifest, while what
    actually runs is each runtime's own ``FINRES_STEP_*`` variables, fixed when the microVM
    was provisioned. A profile cannot switch a primitive on for one session and off for
    another, which is exactly why cost varies by turns, specialists and prompt instead.
    """
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
    except OSError as exc:
        raise config.ConfigError(f"--session-profiles {path}: {exc}")
    except ValueError as exc:
        raise config.ConfigError(f"--session-profiles {path} is not valid JSON: {exc}")
    if not isinstance(loaded, list):
        raise config.ConfigError(
            f"--session-profiles {path} must hold a JSON list of objects, one per session, "
            f"and holds {type(loaded).__name__}."
        )
    profiles = []
    for index, entry in enumerate(loaded):
        where = f"--session-profiles {path}, profile {index}"
        if not isinstance(entry, dict):
            raise config.ConfigError(f"{where} is {type(entry).__name__}, not an object.")
        unknown = sorted(set(entry) - set(session_plan.PROFILE_FIELDS))
        if unknown:
            raise config.ConfigError(
                f"{where} names unknown field(s) {unknown}. A profile may set "
                f"{list(session_plan.PROFILE_FIELDS)}; a typo'd field that was ignored "
                "would silently plan a different session than the file describes."
            )
        if "turns" in entry and not (isinstance(entry["turns"], int)
                                     and not isinstance(entry["turns"], bool)
                                     and entry["turns"] >= 1):
            raise config.ConfigError(
                f"{where} has turns={entry['turns']!r}; it must be an integer of 1 or more."
            )
        if "require_specialists" in entry:
            value = entry["require_specialists"]
            if not isinstance(value, list):
                raise config.ConfigError(
                    f"{where} has require_specialists={value!r}; it must be a list of "
                    f"roles from {list(contract.SPECIALIST_ROLES)}."
                )
            resolve_required_specialists(",".join(str(role) for role in value))
        profiles.append(dict(entry))
    return profiles


def resolve_inter_session_delay(args):
    """``--inter-session-delay`` as seconds, refused when the run is concurrent.

    The two flags cannot silently contradict each other: a run told to space its sessions
    and to drive five at once is a run whose spacing means nothing, and a reader of the
    manifest could not tell which instruction won.
    """
    delay = float(getattr(args, "inter_session_delay", 0.0) or 0.0)
    if delay < 0:
        raise config.ConfigError("--inter-session-delay cannot be negative.")
    if delay and int(getattr(args, "concurrency", 1) or 1) > 1:
        raise config.ConfigError(
            f"--inter-session-delay {delay} needs --concurrency 1 and was given "
            f"--concurrency {args.concurrency}. Sessions spaced apart in time are driven "
            "one at a time by definition; drop one of the two flags."
        )
    return delay


def session_id_bounds(target):
    """``(min, max, pattern or None)`` for a target's data plane. See ``drive/sessions.py``."""
    return session_plan.runtime_bounds()


def build_session_plan(args, run_id, intended_steps, bounds=None, extra_fields=None):
    return session_plan.build_plan(
        args,
        run_id,
        intended_steps,
        bounds=bounds or session_id_bounds(args.target),
        extra_fields=extra_fields,
        profiles=load_session_profiles(getattr(args, "session_profiles", None)),
    )


def expected_priced_spans(plan, per_turn_override=None):
    """An UPPER BOUND the manifest records, never an expectation check 3 asserts.

    Check 3 asserts against what the agents reported doing, because a freely routed turn
    legitimately skips a specialist and ``turns x a constant`` would fail a correct run.
    This figure survives only so the report can say "more priced spans arrived than any
    reading of the traffic explains", which is worth a look and never a failure.
    """
    per_turn_override = per_turn_override or {}
    totals = {}
    for session in plan:
        for step, enabled in session["enabled_steps"].items():
            if not enabled or step in config.UNPRICED_STEPS:
                continue
            per_turn = per_turn_override.get(
                step, config.EXPECTED_PRICED_SPANS_PER_TURN.get(step, 1)
            )
            totals[step] = totals.get(step, 0) + session["turns"] * per_turn
    return totals


def per_turn_expectation(args):
    """Per-target overrides of the upper bound above. The orchestrator path has none."""
    return {}


# --------------------------------------------------------------------------------------
# The access token for the orchestrator's JWT authorizer, used by --auth oauth alone
# --------------------------------------------------------------------------------------


class TokenProvider:
    """Mints and caches a client-credentials access token.

    The client secret is read from the environment and is never printed, never written to
    the manifest and never put in a URL. ``deploy/auth.py`` owns the variable names and can
    populate all four from the auth stack's outputs, so none of them is pasted by hand.
    """

    TOKEN_URL_VAR = auth.OAUTH_ENV["TokenUrl"]
    CLIENT_ID_VAR = auth.OAUTH_ENV["ClientId"]
    SCOPE_VAR = auth.OAUTH_ENV["AllowedScope"]
    SECRET_VAR = auth.SECRET_ENV

    def __init__(self, environ=None):
        env = os.environ if environ is None else environ
        self._token = None
        self._expires_at = 0.0
        self._lock = threading.Lock()
        self.token_url = (env.get(self.TOKEN_URL_VAR) or "").strip()
        self.client_id = (env.get(self.CLIENT_ID_VAR) or "").strip()
        self.scope = (env.get(self.SCOPE_VAR) or "").strip()
        self._client_secret = env.get(self.SECRET_VAR, "")

    def validate(self):
        missing = [
            name
            for name, value in (
                (self.TOKEN_URL_VAR, self.token_url),
                (self.CLIENT_ID_VAR, self.client_id),
                (self.SECRET_VAR, self._client_secret),
            )
            if not value
        ]
        if missing:
            raise config.ConfigError(
                f"--auth {contract.AUTH_MODE_OAUTH} needs an access token, so the "
                f"orchestrator's JWT authorizer accepts the call. Missing: {missing}. They "
                "are outputs of the auth stack, which is deployed only when an inbound "
                f"edge selects \"{contract.AUTH_MODE_OAUTH}\". If this fleet was deployed "
                f"with [runtime].orchestrator_inbound_auth = "
                f"\"{contract.AUTH_MODE_SIGV4}\", drop the flag and the default path signs "
                "the invoke instead."
            )
        if not self.token_url.startswith("https://"):
            raise config.ConfigError(f"{self.TOKEN_URL_VAR} must be an https URL.")

    def get(self):
        with self._lock:
            if self._token and time.time() < self._expires_at - 60:
                return self._token
            self._token, self._expires_at = self._mint()
            return self._token

    def _mint(self):
        body = {"grant_type": "client_credentials"}
        if self.scope:
            body["scope"] = self.scope
        data = urllib.parse.urlencode(body).encode()
        basic = base64.b64encode(f"{self.client_id}:{self._client_secret}".encode()).decode()
        request = urllib.request.Request(
            self.token_url,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {basic}",
            },
            method="POST",
        )
        _require_http_url(self.token_url)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            raise config.ConfigError(
                f"Could not mint an access token (HTTP {exc.code}): {detail}\n"
                f"Check {self.CLIENT_ID_VAR} / {self.SECRET_VAR} / {self.SCOPE_VAR}, and "
                "that the app client has the client-credentials grant and that scope."
            )
        except urllib.error.URLError as exc:
            raise config.ConfigError(f"Token endpoint unreachable: {exc.reason}")
        token = payload.get("access_token")
        if not token:
            raise config.ConfigError(
                f"The token endpoint returned no access_token (keys: {sorted(payload)})."
            )
        return token, time.time() + float(payload.get("expires_in", 300))


# --------------------------------------------------------------------------------------
# Invocation
# --------------------------------------------------------------------------------------


def data_plane_endpoint(args, region=None):
    """The data-plane host, read off a resolved client rather than assembled here.

    ``--data-plane-endpoint`` overrides it; otherwise a client is built for the region and
    its own resolved endpoint is used, so a deployment behind a VPC or FIPS endpoint needs
    no code change — the ``AWS_ENDPOINT_URL_*`` variables the stage profile exports do it.
    """
    if args.data_plane_endpoint:
        return args.data_plane_endpoint
    from deploy import aws

    region = region or config.Endpoints().region
    return aws.resolved_endpoint(aws.client(AGENTCORE_DATA_PLANE, region))


def _require_http_url(url):
    """Only http(s) may reach urlopen; it would also open file: and custom schemes."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise config.ConfigError(f"Refusing to open a non-http(s) URL: {url}")
def invocation_url(endpoint, runtime_arn, qualifier):
    encoded = urllib.parse.quote(runtime_arn, safe="")
    return f"{endpoint.rstrip('/')}/runtimes/{encoded}/invocations?qualifier={qualifier}"


def invocation_payload(args, session, turn, run_id):
    """The body one turn sends. Keys the orchestrator does not know are not sent.

    The question and the pinned specialists are read off the SESSION, which is where
    ``build_plan`` put them after applying any profile over the run-wide flags. A session
    with no profile carries the flags' own values, so this is one path, not two.
    """
    payload = {
        "run_id": run_id,
        "session_id": session["session_id"],
        "turns": 1,
        "turn_index": turn,
        "prompt": session.get("prompt") or args.prompt,
        "transport": args.transport,
        "parallel_specialists": bool(args.parallel_specialists),
        "baggage": baggage_header(session),
    }
    required = session.get("require_specialists")
    if required is None:
        required = resolve_required_specialists(args.require_specialists)
    if required:
        payload["require_specialists"] = list(required)
    # S9 needs a request with NO tenant id. Absent means absent: the key is omitted, not
    # sent as null or as an empty string.
    for key in ("tenant_id", "user_id"):
        if session.get(key):
            payload[key] = session[key]
    return payload


class SigV4Invoker:
    """Carries each turn through the SDK, signed by the ambient credential chain.

    A class rather than a function because the client is built once per run and shared by
    every session thread: one per turn would re-resolve the endpoint and re-load the
    credential chain on every invocation. It is built lazily, so constructing this on a
    dry-run path still constructs no client — which ``deploy/aws.py``'s guard turns into a
    test rather than a promise.

    **The client is configured, never defaulted.** botocore's defaults are a 60s
    ``read_timeout`` and the legacy retry mode's five attempts, which together turn one
    slow turn into five server-side invocations of a non-idempotent agent — all of them
    billed to the same session id, and all of them invisible to this driver, which sees
    only the final failure. So ``--timeout`` is the read timeout and the transport retries
    nothing; a turn is sent exactly once on both credential paths.
    """

    # Connecting is not the slow part and must not inherit --timeout: a genuinely
    # unreachable endpoint should fail in seconds rather than hang for the whole budget.
    CONNECT_TIMEOUT = 10

    def __init__(self, region=None, client=None, timeout=None):
        self._client = client
        self._region = region
        self._timeout = timeout
        self._lock = threading.Lock()

    def client(self):
        with self._lock:
            if self._client is None:
                from botocore.config import Config

                from deploy import aws

                self._client = aws.client(
                    AGENTCORE_DATA_PLANE,
                    self._region or config.Endpoints().region,
                    config=Config(connect_timeout=self.CONNECT_TIMEOUT,
                                  read_timeout=self._timeout,
                                  retries={"total_max_attempts": 1}),
                )
            return self._client

    def endpoint(self):
        """The host the SDK resolved, read off the client so what is recorded is what ran."""
        from deploy import aws

        return aws.resolved_endpoint(self.client())


def invoke_turn(args, credential, session, turn, run_id, endpoint=None):
    """One ``InvokeAgentRuntime`` at the orchestrator, and what it reported back.

    ``credential`` is whichever carrier ``--auth`` selected: a :class:`SigV4Invoker` or a
    :class:`TokenProvider`. The payload, the session id and the baggage are identical on
    both paths — only the credential and the sender differ — so a run is comparable across
    the two and the manifest does not have to record which one produced it.
    """
    if args.auth == contract.AUTH_MODE_SIGV4:
        result = _invoke_turn_sigv4(args, credential, session, turn, run_id)
    else:
        result = _invoke_turn_oauth(args, credential, session, turn, run_id, endpoint)
    return _warn_if_longer_than_the_budget(result, args.timeout, session, turn)


def _warn_if_longer_than_the_budget(result, timeout, session, turn) -> dict:
    """Say so in the run log when a turn outran ``--timeout``.

    A turn can outlive the read timeout and still succeed, because that timeout bounds one
    read of the response stream and not the whole invocation. It is worth a line anyway:
    this is the duration at which a transport that retried would have re-invoked the turn,
    and retry inflation is otherwise visible only as a surprising span count afterwards.
    """
    seconds = result.get("end_epoch", 0) - result.get("start_epoch", 0)
    if timeout and seconds > timeout:
        print(f"  [warn] session {session['session_id']} turn {turn} took "
              f"{seconds:.1f}s, longer than the --timeout budget of {timeout:.0f}s. The "
              f"transport retries nothing, so this turn ran once.")
    return result


def _invoke_turn_sigv4(args, invoker, session, turn, run_id):
    """``invoke_agent_runtime`` on the ambient credentials. The SDK signs and resolves."""
    payload = invocation_payload(args, session, turn, run_id)
    request = {
        "agentRuntimeArn": args.runtime_arn,
        "qualifier": args.qualifier,
        "runtimeSessionId": session["session_id"],
        "contentType": "application/json",
        "accept": "application/json",
        "baggage": payload["baggage"],
        "payload": json.dumps(payload).encode(),
    }
    if session.get("user_id"):
        request["runtimeUserId"] = session["user_id"]
    started = time.time()
    try:
        answer = invoker.client().invoke_agent_runtime(**request)
        raw = answer["response"].read().decode("utf-8", "replace")
        status = int(answer.get("statusCode") or 200)
    except Exception as exc:  # noqa: BLE001 - one failed turn is recorded, never raised
        return {
            "turn": turn,
            "start_epoch": started,
            "end_epoch": time.time(),
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}{_sigv4_hint(exc)}",
        }
    return _turn_result(raw, turn, started, status)


def _sigv4_hint(exc) -> str:
    """The one hint worth printing, and only for the code it applies to."""
    code = ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", "")
    if code in ("AccessDeniedException", "UnauthorizedException", "AccessDenied"):
        return (" The caller's identity policy must allow "
                "bedrock-agentcore:InvokeAgentRuntime on this runtime's ARN. If the "
                "orchestrator was created with a JWT authorizer "
                f"([runtime].orchestrator_inbound_auth = \"{contract.AUTH_MODE_OAUTH}\"), "
                f"a signed call is refused at the edge: re-run with --auth "
                f"{contract.AUTH_MODE_OAUTH}.")
    return ""


def _invoke_turn_oauth(args, token_provider, session, turn, run_id, endpoint=None):
    """The bearer-token path: plain HTTPS, because the SDK cannot sign an OAuth invoke."""
    payload = invocation_payload(args, session, turn, run_id)
    body = json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {token_provider.get()}",
        SESSION_HEADER: session["session_id"],
        "baggage": payload["baggage"],
    }
    url = invocation_url(endpoint or data_plane_endpoint(args), args.runtime_arn,
                         args.qualifier)
    started = time.time()
    _require_http_url(url)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:  # nosec B310
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:500].decode("utf-8", "replace")
        hint = ""
        if exc.code in (401, 403):
            hint = (
                " The inbound JWT authorizer rejected the call. Confirm the token's client "
                "id is in the runtime's allowedClients and that the token has not expired."
            )
        return {
            "turn": turn,
            "start_epoch": started,
            "end_epoch": time.time(),
            "status": "error",
            "http_status": exc.code,
            "error": f"HTTP {exc.code}: {detail}{hint}",
        }
    except urllib.error.URLError as exc:
        return {
            "turn": turn,
            "start_epoch": started,
            "end_epoch": time.time(),
            "status": "error",
            "error": f"unreachable: POST {url} failed with {type(exc).__name__}: "
            f"{exc.reason}. Override the host with --data-plane-endpoint.",
        }

    return _turn_result(raw, turn, started, status)


def _turn_result(raw, turn, started, status) -> dict:
    """One turn's record, read out of whatever the orchestrator answered.

    Shared by both credential paths: the agent's report is the same JSON either way, and
    every assertion downstream reads this shape rather than the transport's.
    """
    result = {
        "turn": turn,
        "start_epoch": started,
        "end_epoch": time.time(),
        "status": "ok",
        "http_status": status,
    }
    try:
        parsed = json.loads(raw)
    except ValueError:
        result["agent_response_chars"] = len(raw)
        return result
    if isinstance(parsed, dict):
        result["agent_report"] = parsed
        result["agent_session_id"] = parsed.get("session_id")
        result["agent_session_id_source"] = parsed.get("session_id_source")
        result["agent_step_summary"] = parsed.get("step_summary")
        result["agent_step_errors"] = collect_step_errors(parsed)
    return result


def collect_step_errors(parsed):
    errors = []
    for turn in parsed.get("turns", []) or []:
        for step, outcome in (turn.get("steps") or {}).items():
            if outcome.get("status") == "error":
                errors.append(
                    {
                        "turn": turn.get("turn"),
                        "step": step,
                        "message": (outcome.get("error") or {}).get("message"),
                        "remedy": (outcome.get("error") or {}).get("remedy"),
                    }
                )
        for role, outcome in (turn.get("specialists") or {}).items():
            if outcome.get("status") == "error":
                errors.append(
                    {
                        "turn": turn.get("turn"),
                        "step": f"specialist:{role}",
                        "message": (outcome.get("error") or {}).get("message"),
                        "remedy": (outcome.get("error") or {}).get("remedy"),
                    }
                )
    return errors


# --------------------------------------------------------------------------------------
# The per-turn reported block
# --------------------------------------------------------------------------------------


def reported_from_response(invocation, fallback_turn=0):
    """Turn one invocation's agent report into the manifest's per-turn records.

    The orchestrator reports one entry per turn it ran, each carrying its own steps, the
    specialists it dispatched and the transport each dispatch used. A specialist's own
    steps are folded in under its name, so check 3 can tell that ``market_data`` reported
    using the browser even though the orchestrator never touches one.
    """
    report = invocation.get("agent_report") or {}
    turns = report.get("turns") or []
    if not turns:
        return []
    records = []
    for turn in turns:
        steps = {}
        for name, outcome in (turn.get("steps") or {}).items():
            if isinstance(outcome, dict) and outcome.get("status"):
                steps[name] = {
                    "status": outcome["status"],
                    "calls": int(outcome.get("calls") or 0),
                }
        dispatched = []
        for role, outcome in sorted((turn.get("specialists") or {}).items()):
            dispatched.append(role)
            for name, nested in (outcome.get("steps") or {}).items():
                if not isinstance(nested, dict) or not nested.get("status"):
                    continue
                merged = steps.setdefault(name, {"status": nested["status"], "calls": 0})
                # Any agent reporting `ok` makes the primitive ok for the turn: the
                # assertion is "something was billed for it", not "everyone used it".
                if nested["status"] == run_manifest.STATUS_OK:
                    merged["status"] = run_manifest.STATUS_OK
                elif merged["status"] != run_manifest.STATUS_OK:
                    merged["status"] = nested["status"]
                merged["calls"] = int(merged.get("calls") or 0) + int(nested.get("calls") or 0)
        records.append(
            run_manifest.reported_turn(
                turn.get("turn", fallback_turn),
                dispatched,
                turn.get("transport") or report.get("transport")
                or run_manifest.TRANSPORT_RUNTIME,
                steps,
            )
        )
    return records


# --------------------------------------------------------------------------------------
# Driving
# --------------------------------------------------------------------------------------


def drive_session(args, credential, session, run_id, printer, turn_runner=None):
    """Drive one session's turns and return its record.

    ``turn_runner(args, session, turn)`` replaces the per-turn call for a target this
    module does not own. Everything after it — the idle gaps, the reported block, the
    record shape — is the same for every target, which is why it is one function.
    """
    started = time.time()
    invocations = []
    reported = []
    for turn in range(session["turns"]):
        if turn_runner is not None:
            invocation = turn_runner(args, session, turn)
        else:
            invocation = invoke_turn(args, credential, session, turn, run_id)
        invocations.append(invocation)
        reported.extend(reported_from_response(invocation, fallback_turn=turn))
        if args.idle_gap_after_turn is not None and turn == args.idle_gap_after_turn:
            printer(
                f"  {session['session_id']}: idle gap of {args.idle_gap_seconds}s after "
                f"turn {turn}"
            )
            time.sleep(args.idle_gap_seconds)
        elif args.inter_turn_delay and turn < session["turns"] - 1:
            time.sleep(args.inter_turn_delay)
    ended = time.time()

    record = dict(session)
    record.update(
        {
            "start_epoch": started,
            "end_epoch": ended,
            "invocations": invocations,
            "turns_ok": sum(1 for inv in invocations if inv["status"] == "ok"),
            "turns_failed": sum(1 for inv in invocations if inv["status"] != "ok"),
            run_manifest.REPORTED: reported,
        }
    )
    printer(
        f"  {record['session_id']}  start={record['start_epoch']:.3f} "
        f"end={record['end_epoch']:.3f}  turns ok={record['turns_ok']} "
        f"failed={record['turns_failed']}"
    )
    return record


def drive_spaced(args, credential, plan, run_id, printer, turn_runner=None) -> list:
    """Every session in turn, with ``--inter-session-delay`` between them.

    A separate path from the pool because the gap is measured from one session's END to the
    next session's START. Sleeping in a submission loop instead would make the gap collapse
    to nothing whenever a session outran the delay — and a session here runs for minutes,
    not seconds, so that is the normal case rather than the edge one.
    """
    records = []
    for index, session in enumerate(plan):
        if index:
            printer(f"  waiting {args.inter_session_delay}s before the next session")
            time.sleep(args.inter_session_delay)
        try:
            records.append(
                drive_session(args, credential, session, run_id, printer, turn_runner)
            )
        except Exception as exc:  # noqa: BLE001 - one session must not kill the run
            printer(f"  session driver raised: {exc}")
    return records


def run_sessions(args, credential, plan, manifest, run_id, turn_runner=None) -> int:
    """Drive every session, write the run manifest, report. Shared by every target."""
    print_lock = threading.Lock()

    def printer(message):
        with print_lock:
            print(message, flush=True)

    run_started = time.time()
    delay = resolve_inter_session_delay(args)
    print(
        f"\n[run]  {len(plan)} session(s), {sum(s['turns'] for s in plan)} turn(s) in all, "
        f"at concurrency {args.concurrency}"
        f"{f', {delay}s between sessions' if delay else ''}; run id {run_id}\n"
    )
    if delay:
        records = drive_spaced(args, credential, plan, run_id, printer, turn_runner)
    else:
        records = []
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, args.concurrency)) as pool:
            futures = [
                pool.submit(
                    drive_session, args, credential, session, run_id, printer, turn_runner
                )
                for session in plan
            ]
            for future in concurrent.futures.as_completed(futures):
                try:
                    records.append(future.result())
                except Exception as exc:  # noqa: BLE001 - one session must not kill the run
                    printer(f"  session driver raised: {exc}")
    run_ended = time.time()

    records.sort(key=lambda record: record["session_id"])
    manifest["sessions"] = records
    manifest["start_epoch"] = run_started
    manifest["end_epoch"] = run_ended
    manifest["totals"] = {
        "sessions": len(records),
        "turns_attempted": sum(record["turns"] for record in records),
        "turns_ok": sum(record["turns_ok"] for record in records),
        "turns_failed": sum(record["turns_failed"] for record in records),
    }
    manifest["upper_bound_priced_spans"] = expected_priced_spans(
        records, per_turn_expectation(args)
    )
    # Which MCP revision actually carried the traffic, read back out of what the agents
    # reported rather than out of what this driver would have sent: the agents are the ones
    # that negotiate, and in a fleet the driver does not share a process with.
    manifest[run_manifest.MCP_PROTOCOL] = run_manifest.mcp_protocol_block(manifest)
    manifest["flags"] = run_manifest.flags(manifest)
    run_manifest.save(manifest, args.manifest)

    step_errors = [
        error
        for record in records
        for inv in record["invocations"]
        for error in inv.get("agent_step_errors", []) or []
    ]
    print(
        f"\n[run]  sessions={len(records)} turns_ok={manifest['totals']['turns_ok']} "
        f"turns_failed={manifest['totals']['turns_failed']}"
    )
    print(f"[run]  window {run_started:.3f} .. {run_ended:.3f} (epoch seconds)")
    protocol = manifest[run_manifest.MCP_PROTOCOL]
    print(f"[run]  mcp revision on the wire: "
          f"{', '.join(protocol['observed']) or '(none reported)'}"
          f"{' (' + ', '.join(protocol['sources']) + ')' if protocol['sources'] else ''}")
    print(f"[out]  manifest -> {args.manifest}")
    if manifest["flags"]:
        print(f"[out]  manifest flags: {manifest['flags']}")
    if step_errors:
        print(f"\n[run]  {len(step_errors)} step-level failure(s) inside the agents:")
        for error in step_errors[:10]:
            print(f"         turn {error['turn']} {error['step']}: {error['message']}")
            if error.get("remedy"):
                print(f"           remedy: {error['remedy']}")
    print(
        "\nNext: spans take 20-60s to appear, and a session's compute span only after its "
        "microVM stops - which is [runtime].session_timeout_seconds after the last turn, "
        "900s by default. Until then a session's cost is incomplete rather than final.\n"
        f"  the session ids this run used are in {args.manifest}\n"
    )
    return 0 if manifest["totals"]["turns_failed"] == 0 else 1


# --------------------------------------------------------------------------------------
# The manifest skeleton and the dry run
# --------------------------------------------------------------------------------------


def build_manifest_skeleton(args, run_id, plan, intended_steps, account, resources=None):
    """What the manifest records before any traffic: the plan, and where to look for spans."""
    endpoints = config.Endpoints()
    resources = resources or {}
    manifest = run_manifest.new_manifest(
        run_id,
        region=endpoints.region,
        account=account,
        data_plane_endpoint=args.data_plane_endpoint,
        logs_endpoint=endpoints.logs_endpoint,
        log_group=getattr(args, "log_group", "") or endpoints.log_group,
        log_stream=endpoints.log_stream,
        target=args.target,
        # The ARNs check 1 expects in cloud.resource_id. Four runtimes mean four of them,
        # so the orchestrator's is named separately from the fleet it dispatches to.
        runtime_arn=args.runtime_arn,
        runtime_arns=fleet_arns(resources, args.runtime_arn),
        gateways=gateway_identifiers(resources),
        resource_manifest_path=args.resource_manifest or resource_manifest.default_path(),
        qualifier=args.qualifier,
        transport=args.transport,
        require_specialists=resolve_required_specialists(args.require_specialists),
        parallel_specialists=bool(args.parallel_specialists),
        intended_steps=intended_steps,
        enabled_steps=run_manifest.enabled_steps_union([intended_steps]),
        upper_bound_priced_spans=expected_priced_spans(plan, per_turn_expectation(args)),
        driver_flags={
            "sessions": args.sessions,
            "turns": args.turns,
            "concurrency": args.concurrency,
            "primitives": args.primitives,
            "tenants": args.tenants,
            "users": args.users,
            "sessions_without_tenant": args.sessions_without_tenant,
            "inter_turn_delay": args.inter_turn_delay,
            "inter_session_delay": args.inter_session_delay,
            "idle_gap_after_turn": args.idle_gap_after_turn,
            "idle_gap_seconds": args.idle_gap_seconds,
            "session_prefix": args.session_prefix,
            "prompt": args.prompt,
            "session_profiles": args.session_profiles,
        },
    )
    manifest["sessions"] = plan
    return manifest


def fleet_arns(resources, orchestrator_arn=""):
    """Every runtime ARN the resource manifest knows, which is what check 1 accepts."""
    arns = {}
    for role in contract.ROLES:
        arn = resource_manifest.runtime_arn(resources, role)
        if arn:
            arns[role] = arn
    if orchestrator_arn:
        arns.setdefault(contract.ROLE_ORCHESTRATOR, orchestrator_arn)
    return arns


def gateway_identifiers(resources):
    """The two gateway identifiers, which decide whose a priced ``gateway`` span is."""
    found = {}
    tools = resource_manifest.tool_gateway_url(resources) or resource_manifest.get_resource(
        resources, resource_manifest.SLOT_GATEWAY_TOOLS
    ).get("arn")
    agents = resource_manifest.agent_gateway_url(resources) or resource_manifest.get_resource(
        resources, resource_manifest.SLOT_GATEWAY_AGENTS
    ).get("arn")
    if tools:
        found[run_manifest.GATEWAY_TOOLS] = tools
    if agents:
        found[run_manifest.GATEWAY_AGENTS] = agents
    return found


def printable_auth(args) -> str:
    """How the banner names the selected credential, and what it requires.

    One function so the dry run and the live run say the same thing: a reader comparing a
    dry run against what a failed run reported has to be able to tell that the credential
    did not change between them.
    """
    if args.auth == contract.AUTH_MODE_SIGV4:
        return (f"{contract.AUTH_MODE_SIGV4}, InvokeAgentRuntime signed by the ambient "
                "credential chain (no token, no FINRES_OAUTH_* variable)")
    return (f"{contract.AUTH_MODE_OAUTH}, bearer token from the client-credentials flow "
            f"({TokenProvider.CLIENT_ID_VAR})")


def print_dry_run(manifest, plan, args, header=None, per_turn=None):
    """Print exactly what would be sent.

    ``header`` and ``per_turn`` are the two target-specific blocks; everything between
    them is the same for every target.
    """
    print("\n==== DRY RUN -- no AWS calls, no client built, no token minted, no traffic ====\n")
    print(f"target               : {args.target}")
    if header is not None:
        header(args)
    else:
        print(f"orchestrator ARN     : {args.runtime_arn or '<not set: pass --runtime-arn>'}")
        print(
            "invocation URL       : "
            + invocation_url(
                args.data_plane_endpoint or "<resolved by the SDK for the region>",
                args.runtime_arn or "<ARN>",
                args.qualifier,
            )
        )
        print(f"inbound auth         : {printable_auth(args)}")
        print(f"specialist transport : {args.transport}")
        required = resolve_required_specialists(args.require_specialists)
        if args.session_profiles and not required:
            print("pinned specialists   : per profile, listed with the sessions below")
        else:
            print(f"pinned specialists   : "
                  f"{required or '<free routing: the model decides>'}")
        print(f"intra-turn fan-out   : {bool(args.parallel_specialists)}")
    print(f"sessions             : {args.sessions}")
    turns_each = [session["turns"] for session in plan]
    print(f"turns per session    : per profile {turns_each}"
          if len(set(turns_each)) > 1 else f"turns per session    : {args.turns}")
    print(f"total invocations    : {sum(turns_each)}")
    print(f"concurrency          : {args.concurrency}")
    print(f"inter-turn delay     : {args.inter_turn_delay}s")
    if args.inter_session_delay:
        print(f"inter-session delay  : {args.inter_session_delay}s, end to start")
    if args.session_profiles:
        print(f"session profiles     : {args.session_profiles}")
    if args.idle_gap_after_turn is not None:
        print(f"idle gap             : {args.idle_gap_seconds}s after turn "
              f"{args.idle_gap_after_turn}")
    print(f"span log group       : {manifest['log_group']} "
          f"@ {manifest['logs_endpoint'] or 'the endpoint the SDK resolves'}")
    for name, identifier in sorted(manifest.get("gateways", {}).items()):
        print(f"{name + ' gateway':<21}: {identifier}")
    print("\nintended steps (each runtime's own FINRES_STEP_* variables have the final say):")
    for step, enabled in manifest["intended_steps"].items():
        print(f"  {step:<18} {'ENABLED' if enabled else 'disabled'}")
    print("\nupper bound on priced spans (reported if exceeded, never asserted):")
    for step, count in sorted(manifest["upper_bound_priced_spans"].items()):
        print(f"  {step:<18} {count}")
    # Every session when profiles are in play, because "the sessions differ" is the claim a
    # reader is checking and a truncated list does not show it; otherwise the first five,
    # since a 20-session run of identical sessions says everything in one row.
    shown = len(plan) if args.session_profiles else min(5, len(plan))
    print(f"\nfirst {shown} of {len(plan)} sessions:" if shown < len(plan)
          else f"\nall {len(plan)} session(s):")
    for session in plan[:shown]:
        print(
            f"  {session['session_id']}  tenant={session['tenant_id'] or '<none>'}  "
            f"user={session['user_id'] or '<none>'}  turns={session['turns']}"
            f"  pinned={session.get('require_specialists') or '<free routing>'}"
            f"  {session.get('label') or ''}"
        )
    if shown < len(plan):
        print(f"  ... {len(plan) - shown} more")
    no_tenant = [s["session_id"] for s in plan if not s["tenant_id"]]
    if no_tenant:
        print(f"\nsessions with NO tenant id ({len(no_tenant)}): {no_tenant[:5]}")
    example = plan[0] if plan else {"session_id": "<session>", "turns": 1}
    if per_turn is not None:
        per_turn(args, example, bool(plan))
    else:
        print("\nPer turn, one POST would be sent carrying:")
        print(f"  {SESSION_HEADER}: {example['session_id']}")
        print(f"  baggage: {baggage_header(example) if plan else '<ids>'}")
        print("  body:   " + json.dumps(
            invocation_payload(args, example, 0, manifest["run_id"])
        ))
    print(f"\nWould write the manifest to: {args.manifest}")
    print("Dry run complete. Nothing was sent.\n")


def resolve_account(args):
    """The account id for the manifest.

    A dry run makes no AWS call, so it records the account only when the environment
    supplied one. A real run resolves it from STS.
    """
    if args.dry_run:
        return (
            config.resolve_account_id(allow_sts=False)
            if os.environ.get("E2E_ACCOUNT_ID")
            else None
        )
    return config.resolve_account_id(allow_sts=True)


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        for note in apply_config(args):
            print(f"[cfg]  {note}")
    except deploy_config.ConfigError as exc:
        print(f"\nconfiguration error: {exc}\n", file=sys.stderr)
        return 2
    if args.dry_run:
        # Enforced, not remembered: deploy/aws.py raises DryRunViolation if any client is
        # requested while this is set, which is what makes the promise a test.
        from deploy import aws

        aws.set_dry_run(True)
    try:
        return _main(args)
    finally:
        if args.dry_run:
            from deploy import aws

            aws.set_dry_run(False)


def _main(args) -> int:
    run_id = args.run_id or uuid.uuid4().hex[:8]

    # The orchestrator's ARN and the two gateway identifiers come from the resource
    # manifest unless given explicitly, so nothing is retyped between deploying and
    # driving.
    resources = resource_manifest.load(
        args.resource_manifest or resource_manifest.default_path()
    )
    if not args.runtime_arn:
        args.runtime_arn = (
            resource_manifest.runtime_arn(resources, contract.ROLE_ORCHESTRATOR) or ""
        )
        if args.runtime_arn:
            print(f"[in]   orchestrator ARN from the resource manifest: {args.runtime_arn}")
    try:
        intended_steps = resolve_primitives(args.primitives)
        resolve_required_specialists(args.require_specialists)
        resolve_inter_session_delay(args)
        account = resolve_account(args)
        plan = build_session_plan(args, run_id, intended_steps)
        manifest = build_manifest_skeleton(
            args, run_id, plan, intended_steps, account, resources
        )
    except config.ConfigError as exc:
        print(f"\nconfiguration error: {exc}\n", file=sys.stderr)
        return 2

    if args.dry_run:
        print_dry_run(manifest, plan, args)
        return 0

    if not args.runtime_arn:
        print(
            "error: no orchestrator runtime ARN. Normally it is read from the resource "
            f"manifest ({args.resource_manifest or resource_manifest.default_path()}), "
            "which `python3 -m deploy apply` writes. Deploy first, or pass --runtime-arn "
            "/ export FINRES_ORCHESTRATOR_ARN.",
            file=sys.stderr,
        )
        return 2

    # One carrier per run, built before any traffic, and the OAuth one is validated and
    # exercised here rather than on the first turn: a missing coordinate found three turns
    # in has already been paid for. Nothing on the SigV4 path reads a FINRES_OAUTH_*
    # variable, so `validate()` is not called there at all.
    try:
        if args.auth == contract.AUTH_MODE_SIGV4:
            credential = SigV4Invoker(config.Endpoints().region, timeout=args.timeout)
            endpoint = credential.endpoint()
            print("[auth] sigv4: the SDK signs each invoke with the ambient credentials; "
                  "no token is minted")
        else:
            credential = TokenProvider()
            credential.validate()
            credential.get()
            print("[auth] oauth: minted an access token for the orchestrator's JWT "
                  "authorizer")
            endpoint = data_plane_endpoint(args)
    except config.ConfigError as exc:
        print(f"\nconfiguration error: {exc}\n", file=sys.stderr)
        return 2
    args.data_plane_endpoint = endpoint
    manifest["data_plane_endpoint"] = endpoint
    print(f"[dp]   invoking at {endpoint}")

    return run_sessions(args, credential, plan, manifest, run_id)


if __name__ == "__main__":
    sys.exit(main())
