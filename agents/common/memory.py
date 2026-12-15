"""Memory: the turn's events written short-term, house style and prior workups read back.

``memo_writer`` is the only role with Memory permissions, which is what makes a Memory cost
line attributable to it without any bookkeeping on our side.

Two namespaces, both derived in the agent from one base variable exactly as the deployer
derived them when it created the strategies — ``<namespace>/style`` for the house style a
user-preference strategy extracts, and ``<namespace>/workups`` for the prior workups a
semantic strategy indexes. Deriving on both sides from one variable is what stops the two
disagreeing about which strategy owns which suffix.

**A zero-record retrieval is a success, not a failure.** Long-term extraction is
asynchronous, so an early turn legitimately retrieves nothing; the step reports the count
and a note, and still produces its own priced span. Treating it as an error would make the
first turn of every fresh deployment look broken.
"""

from __future__ import annotations

import time

from agents.common import contract, errors

RETRIEVAL_TOP_K = 3

ZERO_RECORDS_NOTE = (
    "zero records: expected on an early turn, because long-term extraction is "
    "asynchronous. The retrieval still produced its own priced span."
)


def namespaces(base: str) -> dict:
    return contract.memory_namespaces(base)


def write_turn(client, *, memory_id: str, actor_id: str, session_id: str, text: str,
               calls=None) -> dict:
    """``create_event`` — the turn's content into short-term memory."""
    try:
        if calls is not None:
            calls.record("bedrock-agentcore:CreateEvent")
        answer = client.create_event(
            memoryId=memory_id,
            actorId=actor_id,
            sessionId=session_id,
            eventTimestamp=int(time.time()),
            payload=[{"conversational": {"role": "USER", "content": {"text": text}}}],
        )
    except Exception as exc:  # noqa: BLE001 — translated into a step-scoped error
        raise errors.translate(exc, context="create_event") from exc
    return {"event_id": (answer.get("event") or {}).get("eventId", ""),
            "characters": len(text)}


def retrieve(client, *, memory_id: str, namespace: str, query: str,
             top_k: int = RETRIEVAL_TOP_K, calls=None) -> dict:
    """``retrieve_memory_records`` against one namespace."""
    try:
        if calls is not None:
            calls.record(f"bedrock-agentcore:RetrieveMemoryRecords({namespace})")
        answer = client.retrieve_memory_records(
            memoryId=memory_id,
            namespace=namespace,
            searchCriteria={"searchQuery": query, "topK": top_k},
        )
    except Exception as exc:  # noqa: BLE001
        raise errors.translate(exc, context=f"retrieve from {namespace}") from exc
    summaries = answer.get("memoryRecordSummaries") or []
    result = {"namespace": namespace, "records": len(summaries),
              "content": [_text_of(summary) for summary in summaries]}
    if not summaries:
        result["note"] = ZERO_RECORDS_NOTE
    return result


def read_reference_material(client, *, memory_id: str, base_namespace: str, query: str,
                            calls=None) -> dict:
    """Both long-term namespaces, style first, so a prompt can be assembled from one call.

    Style first because it is the stronger instruction: a memo drafted in the wrong style
    with the right precedent reads worse than the other way round.
    """
    spaces = namespaces(base_namespace)
    return {
        "style": retrieve(client, memory_id=memory_id, namespace=spaces["style"],
                          query=query, calls=calls),
        "workups": retrieve(client, memory_id=memory_id, namespace=spaces["workups"],
                            query=query, calls=calls),
    }


def _text_of(summary: dict) -> str:
    content = summary.get("content") or {}
    return str(content.get("text") or "")[:1000]
