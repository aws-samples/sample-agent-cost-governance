"""Baggage, spans and trace context — the three things every role does identically.

Two mechanisms, and the order matters for one of them:

**The baggage span processor is registered at import time, before the server starts.** A
``BaggageSpanProcessor`` copies baggage onto a span *at span start*, and the span S9 (tenant,
user and tag attribution) depends on is the ``kind: SERVER`` span the ADOT server
instrumentation creates for the inbound invocation — which starts before any application
code runs. Registering the processor inside a request handler would therefore be too late
for the one span that matters most. ``main.py`` imports this module first, and the
registration happens here at module scope.

**The payload-echo fallback stays, and it stays in every role.** Whether the inbound
``baggage`` HTTP header is extracted into the process's OTel context at instrumentation time
depends on the propagator list, and the deployer sets ``OTEL_PROPAGATORS=tracecontext,baggage``
for exactly that reason. If it is not extracted, the SERVER span carries no ids — but every
span the agent itself starts still does, because the ids arrive a second time in the
application payload and ``attach_ids`` puts them back into baggage before any step runs. The
orchestrator reads them out of the invocation payload; a specialist reads the same three out
of its MCP tool arguments, which is what ``ids_in_arguments`` is for. The two paths are
idempotent and mutually consistent, so having both costs nothing and losing the ids costs the
whole attribution report.

Nothing here computes or stamps a cost attribute. Cost enrichment happens service-side,
after the span is vended, which is why no price appears anywhere in this repository.
"""

from __future__ import annotations

import os

from opentelemetry import baggage, context, trace
from opentelemetry.propagators.textmap import Setter
from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.baggage.propagation import W3CBaggagePropagator

from agents.common import contract

TRACER_NAME = "finres.agent"

# The keys promoted from baggage onto every span the container emits. A variable rather than
# a literal because the key set is the first thing a reader changes for their own tenancy
# model; the default is the three ids the attribution chain reads.
DEFAULT_PROMOTED_KEYS = (
    contract.SESSION_ID_KEY,
    contract.TENANT_ID_KEY,
    contract.USER_ID_KEY,
)

_TRACE_CONTEXT = TraceContextTextMapPropagator()
_BAGGAGE = W3CBaggagePropagator()


def promoted_keys(environ=None) -> tuple:
    """The declared key set, from ``FINRES_BAGGAGE_SPAN_ATTRIBUTES``.

    Declared rather than implicit: a span attribute that appears because some library
    happened to promote it is an attribute nobody can assert on.
    """
    raw = (environ if environ is not None else os.environ).get(
        contract.ENV_BAGGAGE_SPAN_ATTRIBUTES, "")
    keys = tuple(key.strip() for key in raw.split(",") if key.strip())
    return keys or DEFAULT_PROMOTED_KEYS


class BaggageSpanProcessor(SpanProcessor):
    """Copies the declared baggage keys onto every span, at span start.

    At start and not at end, because an exporter may already have seen the span's
    attributes by the time it ends, and because the sampler and any attribute-based
    processing downstream read what is set at start.
    """

    def __init__(self, keys=DEFAULT_PROMOTED_KEYS):
        self.keys = tuple(keys)

    def on_start(self, span, parent_context=None):
        for key in self.keys:
            value = baggage.get_baggage(key, parent_context)
            if value:
                span.set_attribute(key, str(value))

    def on_end(self, span):
        return None

    def shutdown(self):
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def register_baggage_span_processor(keys=None, provider=None):
    """Register the processor on the active tracer provider, and say whether it took.

    Under the ADOT distro the provider is a real SDK provider and this is a one-line
    registration. Under the bare API — which is what a unit test sees — the provider is a
    proxy with no ``add_span_processor``, so the registration is reported as not taken
    rather than raising: the module still has to import, because everything else in it
    works without an SDK.
    """
    processor = BaggageSpanProcessor(keys or promoted_keys())
    target = provider or trace.get_tracer_provider()
    register = getattr(target, "add_span_processor", None)
    if register is None:
        return processor, False
    register(processor)
    return processor, True


# Registered HERE, at import time, before any server is constructed. ``main.py`` imports
# this module before it builds its app, so the processor is in place before the first
# inbound span can start.
PROMOTED_KEYS = promoted_keys()
PROCESSOR, REGISTERED = register_baggage_span_processor(PROMOTED_KEYS)


def tracer():
    return trace.get_tracer(TRACER_NAME)


def step_span(name: str, attributes: dict = None):
    """A span for one step. ``INTERNAL``: the priced spans are the service's, not ours."""
    return tracer().start_as_current_span(
        name, kind=SpanKind.INTERNAL, attributes=dict(attributes or {}))


def mark_error(span, message: str) -> None:
    span.set_status(Status(StatusCode.ERROR, message))


def parse_baggage_header(raw: str) -> dict:
    """Parse a W3C ``baggage`` value. Tolerant: a malformed pair is skipped, never fatal."""
    parsed = {}
    for item in (raw or "").split(","):
        item = item.split(";", 1)[0].strip()      # drop per-entry baggage metadata
        if not item or "=" not in item:
            continue
        key, value = (part.strip() for part in item.split("=", 1))
        if key and value:
            parsed[key] = value
    return parsed


def attach_ids(ids: dict, raw_baggage: str = ""):
    """Put the cost-governance ids into baggage and return a detach token.

    ``ids`` is keyed by span attribute key (``session.id``, ``aws.tenant.id``, ``user.id``),
    so one dict feeds both the baggage entries and the step-span attributes.
    """
    ctx = context.get_current()
    for key, value in ids.items():
        if value:
            ctx = baggage.set_baggage(key, str(value), context=ctx)
    for key, value in parse_baggage_header(raw_baggage).items():
        if key not in ids:
            ctx = baggage.set_baggage(key, value, context=ctx)
    return context.attach(ctx)


def ids_in_arguments(arguments: dict) -> dict:
    """The attribution ids a specialist was called with, keyed by span attribute key.

    The orchestrator→specialist hop carries the ids twice — the ``baggage`` header member of
    the carrier, and ``tenant_id``/``user_id``/``session_id`` in the MCP arguments — and only
    the second survives a transport that does not forward the header. So the arguments are
    the specialist's payload echo, and one dict feeds both ``attach_ids`` and the step-span
    attributes, exactly as in the orchestrator.
    """
    names = {contract.SESSION_ID_KEY: "session_id",
             contract.TENANT_ID_KEY: "tenant_id",
             contract.USER_ID_KEY: "user_id"}
    return {key: str(arguments.get(name))
            for key, name in names.items() if arguments.get(name)}


def detach(token) -> None:
    if token is not None:
        context.detach(token)


class _DictSetter(Setter):
    def set(self, carrier, key, value):
        carrier[key] = value


_SETTER = _DictSetter()


def carrier() -> dict:
    """``{"traceparent", "tracestate", "baggage"}`` for the current context.

    This is what makes a specialist's spans children of the orchestrator's turn span, and
    what carries the tenant and user ids across the hop. On the gateway transport the
    headers are not the orchestrator's to set, so the same ids also travel in the MCP
    arguments — see ``runtime_invoke``.
    """
    headers: dict = {}
    _TRACE_CONTEXT.inject(headers, setter=_SETTER)
    _BAGGAGE.inject(headers, setter=_SETTER)
    return headers


def extract(headers: dict):
    """Attach an inbound carrier's trace context and baggage. Returns a detach token."""
    ctx = _TRACE_CONTEXT.extract(headers or {})
    ctx = _BAGGAGE.extract(headers or {}, context=ctx)
    return context.attach(ctx)
