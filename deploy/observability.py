"""Transaction Search: read the state, enable it if it is off, and record which it was.

This is an **account-wide singleton**, shared with every other workload in the account, and
that single fact decides the whole module's shape. If it lived in a CloudFormation stack, a
teardown would switch span indexing off for unrelated services. So:

* the current state is read first and recorded in the manifest as
  ``{previous_state, enabled_by_us, indexing_percentage}``;
* it is enabled only if it was off;
* if it was already on, the existing indexing percentage is **printed and left alone**,
  because silently lowering someone else's indexing rate would corrupt their data too;
* teardown reverts it only when ``enabled_by_us`` is true.
"""

from __future__ import annotations

from deploy import manifest as manifest_module

# X-Ray's segment destination. "CloudWatchLogs" is Transaction Search enabled; "XRay" is the
# classic destination, which is the off state for our purposes.
DESTINATION_ENABLED = "CloudWatchLogs"
DESTINATION_DISABLED = "XRay"

# The probabilistic indexing rule Transaction Search samples by.
INDEXING_RULE_NAME = "Default"


class ObservabilityError(RuntimeError):
    """Transaction Search could not be read or changed."""


def read_state(xray) -> dict:
    """The current destination, its status and the indexing percentage."""
    destination = xray.get_trace_segment_destination()
    rules = xray.get_indexing_rules()
    percentage = None
    for rule in rules.get("IndexingRules") or []:
        probabilistic = (rule.get("Rule") or {}).get("Probabilistic") or {}
        if "ActualSamplingPercentage" in probabilistic:
            percentage = probabilistic["ActualSamplingPercentage"]
        elif "DesiredSamplingPercentage" in probabilistic:
            percentage = probabilistic["DesiredSamplingPercentage"]
    return {
        "destination": destination.get("Destination"),
        "status": destination.get("Status"),
        "indexing_percentage": percentage,
    }


def enabled(state: dict) -> bool:
    return state.get("destination") == DESTINATION_ENABLED


def plan(cfg) -> list:
    """What ``apply`` would do, without reading anything."""
    return [
        ("xray:GetTraceSegmentDestination", "read the current destination"),
        ("xray:GetIndexingRules", "read the current indexing percentage"),
        ("xray:UpdateTraceSegmentDestination",
         f"set destination {DESTINATION_ENABLED} ONLY if it is currently "
         f"{DESTINATION_DISABLED}"),
        ("xray:UpdateIndexingRule",
         f"set indexing to {cfg.observability.transaction_search_indexing_percentage}% "
         "ONLY if this deployer is the one enabling Transaction Search"),
    ]


def apply(xray, cfg, manifest: dict, printer=print) -> dict:
    """Enable Transaction Search if it is off; otherwise report and leave it alone."""
    state = read_state(xray)
    if enabled(state):
        printer(
            f"  Transaction Search is already on, indexing "
            f"{state['indexing_percentage']}%. Left alone: it is account-wide, and "
            "lowering another workload's indexing rate would corrupt its data too."
        )
        record = {"previous_state": state["destination"], "enabled_by_us": False,
                  "indexing_percentage": state["indexing_percentage"]}
    else:
        printer(f"  Transaction Search is {state['destination']}; enabling it.")
        xray.update_trace_segment_destination(Destination=DESTINATION_ENABLED)
        wanted = cfg.observability.transaction_search_indexing_percentage
        xray.update_indexing_rule(
            Name=INDEXING_RULE_NAME,
            Rule={"Probabilistic": {"DesiredSamplingPercentage": wanted}},
        )
        printer(f"  indexing set to {wanted}%.")
        record = {"previous_state": state["destination"], "enabled_by_us": True,
                  "indexing_percentage": wanted}
    # ``enabled_by_us`` stays: it is not an ownership field for a resource but a record of
    # who changed an account-wide setting, and teardown's refusal to revert someone else's
    # Transaction Search depends on it.
    manifest_module.put_resource(manifest, manifest_module.SLOT_TRANSACTION_SEARCH,
                                 **record)
    if record["indexing_percentage"] is not None and record["indexing_percentage"] < 100:
        printer(
            f"  WARNING  indexing is {record['indexing_percentage']}%, so roughly "
            f"{100 - record['indexing_percentage']}% of spans will not be queryable and "
            "every per-session count the assertions make is an under-count."
        )
    return record


def revert(xray, manifest: dict, printer=print) -> bool:
    """Put the destination back, but only if this deployer was the one that enabled it."""
    record = manifest_module.get_resource(manifest,
                                          manifest_module.SLOT_TRANSACTION_SEARCH)
    if not record.get("enabled_by_us"):
        printer(
            "  SKIP  Transaction Search was not enabled by this deployer, so it is left "
            "on. It is account-wide: switching it off would stop span indexing for every "
            "other workload in this account."
        )
        return False
    previous = record.get("previous_state") or DESTINATION_DISABLED
    xray.update_trace_segment_destination(Destination=previous)
    printer(f"  Transaction Search reverted to {previous}.")
    return True
