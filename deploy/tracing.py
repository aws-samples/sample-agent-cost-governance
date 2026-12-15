"""Per-resource tracing: one CloudWatch Logs ``TRACES`` delivery per AgentCore resource.

``deploy/observability.py`` switches on the **account-wide** half (Transaction Search).
This module does the **per-resource** half, and without it the account-wide half shows
nothing for any primitive: AgentCore emits a service-vended span for a Runtime, Gateway,
Memory, Code Interpreter or Browser resource only when a delivery of log type ``TRACES``
exists over that resource. There is no member on any ``Create*`` call that turns it on and
no field on any ``Get*`` call that reports it — tracing is not resource state. The console's
per-resource Tracing toggle is a front end for the three calls below, and this module is the
SDK equivalent of that toggle, applied to every resource in the manifest:

1. ``PutDeliverySource(name, logType="TRACES", resourceArn=<the resource>)`` — one source
   per resource, because a source names exactly one resource;
2. ``PutDeliveryDestination(name, deliveryDestinationType="XRAY")`` — one destination,
   shared by all of them;
3. ``CreateDelivery(deliverySourceName, deliveryDestinationArn)`` — one delivery joining
   each source to it.

**``PutDeliveryDestination`` is called with no ``deliveryDestinationConfiguration`` at all,
and that omission is the point of this module.** An earlier version of this tool passed a custom
log-group ARN as ``deliveryDestinationConfiguration.destinationResourceArn``, which diverted
every vended span into that group: the console reads ``aws/spans``, so it showed cost for
model inference only and nothing for any resource. Omitting the member routes spans to
X-Ray / Transaction Search instead, which is what surfaces them in ``aws/spans`` for
Gateway, Memory, Code Interpreter and Browser, and in the agent's own
``/aws/bedrock-agentcore/runtimes/<id>-<endpoint>`` log group, ``spans`` stream, for Runtime
compute. Do not reintroduce the member to "choose" a group; there is no supported group to
choose, and choosing one is how the console went empty for weeks.

Two service behaviours shape the code:

* **``CreateDelivery`` is idempotent.** A repeat returns the same delivery id rather than
  conflicting, so a second ``apply`` is a no-op. A conflict code is still tolerated, because
  tolerating one costs nothing and a stage that returns one would otherwise fail the deploy.
* **``PutDeliverySource`` refuses a NEW ``resourceArn`` on an EXISTING source name.** The
  source name is derived from the manifest slot, which is stable, while the resource ARN
  carries the service-generated resource id, which is not. So a teardown-and-recreate cycle
  needs the old source deleted first — which ``deploy/teardown.py`` does — and a source left
  behind by a fleet this manifest does not record produces a conflict here. That is reported
  with the remedy and does not abort the rest of the deploy, because six delivered resources
  beat none.
* **AgentCore may already have created a ``TRACES`` source over the resource.** On create,
  the service can attach its own UUID-named delivery sources to a Runtime, Gateway or Memory,
  and a resource accepts only one source per log type, so ``PutDeliverySource`` answers
  ``ConflictException: This ResourceId has already been used in another Delivery Source``.
  That source is adopted rather than reported as a failure. If it already has an ``XRAY``
  delivery (the service creates one for each Runtime), the resource is delivered and nothing
  is created. If it has none (seen on Gateway and Memory), a delivery from it to this
  deployer's destination is created and recorded. The adopted source itself is recorded as
  ``adopted_source`` rather than ``source_name``, so teardown deletes only the delivery this
  deployer created, never the service's source or the service's own delivery.

Code Interpreter and Browser **are** covered, and that is what the owned tool resources in
``deploy/agentcore.py`` exist for. A delivery source names a resource by ARN, and the
AWS-managed built-ins' ARNs carry the literal string ``aws`` in the account field
(``arn:aws:bedrock-agentcore:<region>:aws:browser/aws.browser.v1``), so they are not
resources this account can attach a delivery to. ``apply`` creates one Code Interpreter and
one Browser of its own, records their ARNs, and the two slots below name them.

``aws logs describe-configuration-templates --service bedrock-agentcore`` offers
``TRACES`` → ``XRAY`` for ``code-interpreter``, ``code-interpreter-custom``, ``browser`` and
``browser-custom``, and the CloudWatch Logs ``PutDeliverySource`` API reference lists
``TRACES`` among the valid ``logType`` values for AgentCore Tools. The devguide note saying
delivery sources for tracing apply "only to memory and gateway resources" contradicts both
and is stale; the API is authoritative.

``USAGE_LOGS`` is a second, independent log type the same four resource types accept, with a
CloudWatch Logs, S3 or Firehose destination rather than ``XRAY``. It carries vCPU-hours and
GB-hours per session. Nothing here delivers it: it would be a second delivery pair per
resource and a second teardown path, for data no check in this repository reads.
"""

from __future__ import annotations

from deploy import manifest as manifest_module

# The log type that carries service-vended spans. APPLICATION_LOGS is a different log type
# with a different default destination (/aws/vendedlogs/bedrock-agentcore/...), and
# delivering it would not produce a single span.
LOG_TYPE_TRACES = "TRACES"

# X-Ray / Transaction Search. The destination type is sent explicitly so the request says
# where spans go rather than inheriting it.
DELIVERY_DESTINATION_TYPE_XRAY = "XRAY"

# Which manifest slots name a resource that can vend spans.
#
# FOUR runtime slots, not one: every agent gets its own runtime, so every agent needs its
# own delivery source. A source names exactly one resource, so there is no way to cover four
# runtimes with fewer than four sources. All four point at the one shared destination.
#
# BOTH gateway slots: the fleet has a tool gateway and an agent gateway, and reading only
# one of them would leave the other's spans undelivered while every assertion reported
# "no gateway spans" about a gateway that is working.
#
# A slot the manifest does not record is skipped rather than failed — `agent_gateway =
# false` is a supported configuration, and so is a partially provisioned fleet.
# BOTH owned tool resources: the Code Interpreter `quant` computes in and the Browser
# `market_data` reads the filing in. These are the two slots that make a Code Interpreter or
# Browser span exist at all, and they are addressable only because the resources are owned —
# a built-in identifier's ARN names the account `aws`.
SOURCE_SLOTS = (
    manifest_module.SLOT_GATEWAY_TOOLS,
    manifest_module.SLOT_GATEWAY_AGENTS,
    manifest_module.SLOT_MEMORY,
    manifest_module.SLOT_CODE_INTERPRETER,
    manifest_module.SLOT_BROWSER,
    *manifest_module.RUNTIME_SLOTS.values(),
)

# The codes that mean "that name is already taken". Tolerated on CreateDelivery, which is
# idempotent anyway, and reported with a remedy on PutDeliverySource, which is not.
# ``ValidationException`` is deliberately NOT here: it is the catch-all, and reading it as
# "already exists" would print a success for a request the service actually rejected.
CONFLICT_CODES = ("ConflictException", "ResourceAlreadyExistsException")

SOURCE_CONFLICT_REMEDY = (
    "a delivery source of this name already exists over a DIFFERENT resource, and "
    "PutDeliverySource will not repoint one. Delete it with `aws logs "
    "delete-delivery-source --name <name>` and re-run, or use a different name_prefix. "
    "Nothing else in this deploy is affected."
)


ADOPTED_SOURCE_NOTE = (
    "the service already holds a TRACES source over this resource, and a resource accepts "
    "only one per log type"
)


def source_name(prefix: str, slot: str) -> str:
    """One source per slot, named from the slot so the mapping is readable in the console."""
    return f"{prefix}-{slot}-src"


def destination_name(prefix: str) -> str:
    return f"{prefix}-traces-dst"


def destination_arn(account: str, region: str, name: str) -> str:
    """The fallback destination ARN, built from the account id the run resolved.

    ``PutDeliveryDestination``'s response carries the ARN and that is what is used; this
    exists only for a response shape that omits it. The account id is a run-time input
    (``--account``, ``FINRES_ACCOUNT_ID``, or ``sts:GetCallerIdentity``) and is never
    written down anywhere in this repository.
    """
    return f"arn:aws:logs:{region}:{account}:delivery-destination:{name}"


def collect_sources(manifest: dict, prefix: str) -> list:
    """Every recorded resource that can vend spans, with the source name to use for it."""
    found = []
    for slot in SOURCE_SLOTS:
        arn = manifest_module.get_resource(manifest, slot).get("arn")
        if arn:
            found.append({"slot": slot, "resource_arn": arn,
                          "name": source_name(prefix, slot)})
    return found


def plan(names) -> list:
    """What ``apply`` would do. Reads nothing and builds no client.

    The slot list is printed rather than the resource ARNs: the ARNs come from the manifest,
    and a ``--dry-run`` resolves no account and reads no manifest.
    """
    lines = [
        ("logs:PutDeliveryDestination",
         f"{destination_name(names.prefix)}, type {DELIVERY_DESTINATION_TYPE_XRAY}, with "
         "NO deliveryDestinationConfiguration: that is what routes spans to X-Ray / "
         "Transaction Search instead of a custom log group"),
    ]
    for slot in SOURCE_SLOTS:
        lines.append(("logs:PutDeliverySource",
                      f"{source_name(names.prefix, slot)} over the {slot} resource, "
                      f"logType {LOG_TYPE_TRACES} (skipped if the manifest has no ARN "
                      "for it)"))
    lines.append(("logs:CreateDelivery",
                  "one per source above, joining it to the destination"))
    return lines


def apply(logs, names, manifest: dict, printer=print) -> dict:
    """Create the destination, then a source and a delivery per recorded resource.

    Returns ``{destination, deliveries, failures}``. Every failure is collected and reported
    rather than raised: one resource whose source is refused must not cost the other six
    their span delivery.
    """
    sources = collect_sources(manifest, names.prefix)
    if not sources:
        printer(
            "  SKIP  the manifest records no gateway, memory or runtime ARN, so there is "
            "no resource for a delivery source to name. Nothing was created."
        )
        return {"destination": None, "deliveries": [], "failures": []}

    failures = []
    dst_name = destination_name(names.prefix)
    try:
        response = logs.put_delivery_destination(
            name=dst_name,
            deliveryDestinationType=DELIVERY_DESTINATION_TYPE_XRAY,
        )
    except Exception as exc:  # noqa: BLE001 - reported, not raised; see the docstring
        printer(f"  [FAILED] PutDeliveryDestination {dst_name}: {exc}")
        printer("  No delivery can be created without a destination, so no resource vends "
                "a span until this is fixed.")
        return {"destination": None, "deliveries": [],
                "failures": [{"operation": "PutDeliveryDestination", "name": dst_name,
                              "error": str(exc)}]}
    dst_arn = ((response.get("deliveryDestination") or {}).get("arn")
               or destination_arn(names.account, names.region, dst_name))
    printer(f"  [create] DeliveryDestination {dst_name} "
            f"({DELIVERY_DESTINATION_TYPE_XRAY}, no destination configuration) -> "
            f"{dst_arn}")
    manifest_module.put_resource(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                 destination_name=dst_name, destination_arn=dst_arn,
                                 destination_type=DELIVERY_DESTINATION_TYPE_XRAY,
                                 log_type=LOG_TYPE_TRACES)

    deliveries = []
    existing = _ExistingTraces(logs)
    for source in sources:
        try:
            logs.put_delivery_source(name=source["name"], logType=LOG_TYPE_TRACES,
                                     resourceArn=source["resource_arn"])
        except Exception as exc:  # noqa: BLE001 - one slot's refusal, not the deploy's
            adopted = (_adopt_existing_source(logs, existing, source, dst_arn, manifest,
                                              printer)
                       if _code(exc) in CONFLICT_CODES else None)
            if adopted and adopted.get("ok"):
                deliveries.append({"slot": source["slot"], "id": adopted.get("id")})
                continue
            if adopted:
                failures.append(adopted["failure"])
                continue
            detail = (SOURCE_CONFLICT_REMEDY if _code(exc) in CONFLICT_CODES
                      else str(exc))
            printer(f"  [FAILED] PutDeliverySource {source['name']}: {exc}")
            printer(f"           {detail}")
            failures.append({"operation": "PutDeliverySource", "name": source["name"],
                             "error": str(exc)})
            continue
        printer(f"  [create] DeliverySource {source['name']} ({LOG_TYPE_TRACES}) <- "
                f"{source['resource_arn']}")
        # Recorded before CreateDelivery, so a source that exists is always recorded and
        # teardown always has the name it needs to delete it.
        manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                   source["slot"], source_name=source["name"],
                                   resource_arn=source["resource_arn"], error="")
        try:
            created = logs.create_delivery(deliverySourceName=source["name"],
                                           deliveryDestinationArn=dst_arn)
        except Exception as exc:  # noqa: BLE001
            if _code(exc) in CONFLICT_CODES:
                printer(f"  [found ] Delivery for {source['name']}: already exists")
                continue
            printer(f"  [FAILED] CreateDelivery {source['name']}: {exc}")
            manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                       source["slot"], error=str(exc))
            failures.append({"operation": "CreateDelivery", "name": source["name"],
                             "error": str(exc)})
            continue
        delivery = created.get("delivery") or {}
        printer(f"  [create] Delivery {source['name']} -> id {delivery.get('id')}")
        manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                   source["slot"], delivery_id=delivery.get("id"),
                                   delivery_arn=delivery.get("arn"), error="")
        deliveries.append({"slot": source["slot"], "id": delivery.get("id")})

    printer(f"  {len(deliveries)} delivery(ies) created or confirmed over "
            f"{len(sources)} recorded resource(s).")
    printer("  USAGE_LOGS is NOT delivered: the same four tool resource types accept it, "
            "with a CWL/S3/Firehose destination rather than XRAY, but it is a second "
            "delivery pair per resource for data nothing here reads.")
    if failures:
        printer(f"  {len(failures)} tracing operation(s) failed; each is named above and "
                "recorded in the manifest.")
    return {"destination": {"name": dst_name, "arn": dst_arn},
            "deliveries": deliveries, "failures": failures}


class _ExistingTraces:
    """The account's TRACES sources and deliveries, read once and only when needed."""

    def __init__(self, logs):
        self._logs = logs
        self._sources = None
        self._deliveries = None

    def _all(self, operation: str, key: str) -> list:
        items, token = [], None
        while True:
            response = getattr(self._logs, operation)(**({"nextToken": token} if token
                                                         else {}))
            items.extend(response.get(key) or [])
            token = response.get("nextToken")
            if not token:
                return items

    def source_over(self, resource_arn: str):
        if self._sources is None:
            self._sources = self._all("describe_delivery_sources", "deliverySources")
        for item in self._sources:
            if (item.get("logType") == LOG_TYPE_TRACES
                    and resource_arn in (item.get("resourceArns") or [])):
                return item
        return None

    def xray_delivery_from(self, source_name: str):
        if self._deliveries is None:
            self._deliveries = self._all("describe_deliveries", "deliveries")
        for item in self._deliveries:
            if (item.get("deliverySourceName") == source_name
                    and item.get("deliveryDestinationType") == DELIVERY_DESTINATION_TYPE_XRAY):
                return item
        return None


def _adopt_existing_source(logs, existing, source, dst_arn, manifest, printer):
    """Deliver through a TRACES source the service already holds over this resource.

    Returns ``None`` when no such source exists, so the caller reports the original
    conflict (a source of OUR name over a different resource). Otherwise returns
    ``{"ok": True, "id": ...}`` or ``{"ok": False, "failure": {...}}``.
    """
    held = existing.source_over(source["resource_arn"])
    if not held:
        return None
    held_name = held.get("name")
    record = {"adopted_source": held_name, "resource_arn": source["resource_arn"],
              "error": ""}
    already = existing.xray_delivery_from(held_name)
    if already and already.get("deliveryDestinationArn") == dst_arn:
        # Ours, from an earlier apply: recorded as delivery_id so teardown deletes it.
        printer(f"  [found ] Delivery {held_name} -> id {already.get('id')} "
                f"({ADOPTED_SOURCE_NOTE}; delivery created by this deployer)")
        manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                   source["slot"], delivery_id=already.get("id"),
                                   delivery_arn=already.get("arn"), **record)
        return {"ok": True, "id": already.get("id")}
    if already:
        printer(f"  [found ] Delivery {held_name} -> {already.get('deliveryDestinationArn')} "
                f"({ADOPTED_SOURCE_NOTE}; it already delivers to X-Ray)")
        manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                   source["slot"], existing_delivery_id=already.get("id"),
                                   **record)
        return {"ok": True, "id": already.get("id")}
    printer(f"  [adopt ] DeliverySource {held_name} ({LOG_TYPE_TRACES}) <- "
            f"{source['resource_arn']} ({ADOPTED_SOURCE_NOTE})")
    manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                               source["slot"], **record)
    try:
        created = logs.create_delivery(deliverySourceName=held_name,
                                       deliveryDestinationArn=dst_arn)
    except Exception as exc:  # noqa: BLE001
        printer(f"  [FAILED] CreateDelivery {held_name}: {exc}")
        manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                                   source["slot"], error=str(exc))
        return {"ok": False, "failure": {"operation": "CreateDelivery", "name": held_name,
                                         "error": str(exc)}}
    delivery = created.get("delivery") or {}
    printer(f"  [create] Delivery {held_name} -> id {delivery.get('id')}")
    manifest_module.put_member(manifest, manifest_module.SLOT_TRACE_DELIVERIES,
                               source["slot"], delivery_id=delivery.get("id"),
                               delivery_arn=delivery.get("arn"), error="")
    return {"ok": True, "id": delivery.get("id")}


def _code(exc) -> str:
    """The botocore error code, or "" for an exception that carries none."""
    response = getattr(exc, "response", None) or {}
    return (response.get("Error") or {}).get("Code") or ""
