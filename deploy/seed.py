"""``python -m deploy seed`` — one house-style record and one prior workup.

Memory's two long-term namespaces are empty on a fresh deploy, so ``memo_writer``'s first
retrieval returns nothing and the step reports ``ok`` with zero records. That is a correct
result and a confusing first run, so the deployer writes one record into each namespace.

Idempotent on a content hash: each seed event carries its hash in the event payload, and a
second run that would write the same content skips it. This is data, not infrastructure,
which is why it is a separate command rather than part of ``apply``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from deploy import agentcore, manifest as manifest_module

# The seed content. Short on purpose: the point is that a retrieval returns something
# attributable, not that the memo is good.
HOUSE_STYLE = (
    "House style for an investment memo: open with the recommendation in one sentence; "
    "state the three figures it rests on with their period and source; name the single "
    "assumption that would reverse it; keep it under one page."
)

PRIOR_WORKUP = (
    "Prior workup: a large-cap hardware issuer, reviewed on revenue growth, gross margin "
    "trend and net cash. Conclusion was hold on valuation rather than on fundamentals, and "
    "the reversing assumption was services growth below ten per cent."
)

# The actor and session a seed record is written under. Both are constants so a seeded
# record is recognisable in the event stream and can never be mistaken for traffic.
SEED_ACTOR_ID = "finres-seed"
SEED_SESSION_ID = "finres-seed-session-0000000000000000"


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def seed_records(cfg) -> list:
    """The records to write, each with the namespace it belongs in and its content hash."""
    namespaces = agentcore.memory_namespaces(cfg)
    return [
        {"namespace": namespaces["style"], "kind": "house_style", "text": HOUSE_STYLE,
         "hash": content_hash(HOUSE_STYLE)},
        {"namespace": namespaces["workups"], "kind": "prior_workup", "text": PRIOR_WORKUP,
         "hash": content_hash(PRIOR_WORKUP)},
    ]


def plan(cfg) -> list:
    """What ``seed`` would write. Builds no client."""
    return [("bedrock-agentcore:CreateEvent",
             f"{record['kind']} -> {record['namespace']} (content hash {record['hash']})")
            for record in seed_records(cfg)]


def already_seeded(manifest: dict, record: dict) -> bool:
    seeded = manifest_module.get_resource(manifest,
                                          manifest_module.SLOT_MEMORY).get("seeded") or {}
    return seeded.get(record["kind"]) == record["hash"]


def apply(data_plane, cfg, manifest: dict, printer=print) -> list:
    """Write each seed record that is not already present. Returns what it wrote."""
    memory_id = manifest_module.memory_id(manifest)
    if not memory_id:
        raise RuntimeError(
            "no Memory id is recorded in the manifest, so there is nothing to seed. Run "
            "`python -m deploy apply` first."
        )
    seeded = dict(manifest_module.get_resource(
        manifest, manifest_module.SLOT_MEMORY).get("seeded") or {})
    written = []
    for record in seed_records(cfg):
        if already_seeded(manifest, record):
            printer(f"  [skip  ] {record['kind']} is already seeded "
                    f"(content hash {record['hash']})")
            continue
        data_plane.create_event(
            memoryId=memory_id,
            actorId=SEED_ACTOR_ID,
            sessionId=SEED_SESSION_ID,
            # REQUIRED by CreateEvent, and omitting it failed client-side in botocore's
            # own parameter validation before any call left the machine:
            # `Missing required parameter in input: "eventTimestamp"`. The seed is
            # idempotent on the content hash rather than on this value, so "now" is right:
            # a re-seed that would write the same content is skipped before it gets here.
            eventTimestamp=datetime.now(timezone.utc),
            payload=[{"conversational": {
                "role": "ASSISTANT",
                "content": {"text": json.dumps({
                    "kind": record["kind"],
                    "namespace": record["namespace"],
                    "content_hash": record["hash"],
                    "text": record["text"],
                })},
            }}],
        )
        printer(f"  [write ] {record['kind']} -> {record['namespace']}")
        seeded[record["kind"]] = record["hash"]
        written.append(record["kind"])
    manifest_module.put_resource(manifest, manifest_module.SLOT_MEMORY, seeded=seeded)
    return written
