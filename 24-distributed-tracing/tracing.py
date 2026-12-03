"""Distributed tracing: follow one request through many services, then find what made it slow.

One click on "checkout" can touch ten services. When it takes two seconds, each service's own
logs show only its own slice. A *trace* stitches the slices together: every service records a
*span* (what it did, when it started and ended) tagged with the same *trace ID*, and passes
that ID to every service it calls, in an HTTP header.

Reading order:
    1. format_traceparent / parse_traceparent - the W3C header that carries the IDs.
    2. Tracer.start / finish                  - create spans; children inherit the trace ID.
    3. critical_path                          - the chain of spans that set the total latency.
    4. TailSampler                            - keep the interesting traces after they finish.

Terms used below:
    span            - one unit of work in one service: name, start, end, error flag.
    trace ID        - shared by every span of one request (32 hex characters).
    span ID         - identifies one span (16 hex characters); a child stores its parent's.
    head sampling   - decide at the first service whether to record this trace; every other
                      service obeys the "sampled" flag in the header.
    tail sampling   - record everything, decide after the trace is complete (keep errors).
    critical path   - the spans the request actually waited on; speeding up anything else
                      can't make the request faster.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass

TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")


@dataclass(frozen=True)
class SpanContext:
    """What travels between services: just enough to attach a child span."""
    trace_id: str
    span_id: str
    sampled: bool


def format_traceparent(context: SpanContext) -> str:
    flags = "01" if context.sampled else "00"
    return f"00-{context.trace_id}-{context.span_id}-{flags}"  # version-trace-parent-flags


def parse_traceparent(header: str | None) -> SpanContext | None:
    """None for a missing or malformed header: the receiver then starts a new trace."""
    match = TRACEPARENT.fullmatch(header or "")
    if not match or set(match[1]) == {"0"} or set(match[2]) == {"0"}:
        return None  # all-zero IDs can't identify anything
    return SpanContext(match[1], match[2], sampled=bool(int(match[3], 16) & 1))


@dataclass
class Span:
    service: str
    trace_id: str
    span_id: str
    parent_id: str | None  # None: this span is the root of its trace
    sampled: bool
    start: float
    end: float = 0.0
    error: bool = False

    @property
    def context(self) -> SpanContext:
        return SpanContext(self.trace_id, self.span_id, self.sampled)

    @property
    def duration(self) -> float:
        return self.end - self.start


class Tracer:
    """Creates spans and collects the finished, sampled ones (a stand-in for a collector)."""

    def __init__(self, rng: random.Random, sample_rate: float = 1.0) -> None:
        if not 0.0 <= sample_rate <= 1.0:
            raise ValueError("sample_rate must be between 0 and 1")
        self.rng = rng
        self.sample_rate = sample_rate
        self.spans: list[Span] = []

    def start(self, service: str, parent: SpanContext | None, now: float) -> Span:
        span_id = f"{self.rng.getrandbits(64):016x}"
        if parent is None:  # no usable header: this service starts a brand-new trace
            sampled = self.rng.random() < self.sample_rate  # head sampling: decided once
            return Span(service, f"{self.rng.getrandbits(128):032x}", span_id, None, sampled,
                        now)
        # A child keeps the trace ID and obeys the parent's sampling decision.
        return Span(service, parent.trace_id, span_id, parent.span_id, parent.sampled, now)

    def finish(self, span: Span, now: float, error: bool = False) -> None:
        span.end, span.error = now, error
        if span.sampled:  # unsampled spans cost almost nothing: they're never sent
            self.spans.append(span)


def traces(spans: list[Span]) -> dict[str, list[Span]]:
    grouped: dict[str, list[Span]] = {}
    for span in spans:
        grouped.setdefault(span.trace_id, []).append(span)
    return grouped


def critical_path(trace: list[Span]) -> list[Span]:
    """The spans the request waited on, in start order.

    Walk backwards from the end of a span: the child that finished last is what it was
    waiting for at the end. Before that child started, it was waiting on whichever child
    finished last before that moment, and so on. Recurse into each child the same way.
    """
    roots = [s for s in trace if s.parent_id is None]
    if len(roots) != 1:
        raise ValueError(f"a trace needs exactly one root span, found {len(roots)}")
    children: dict[str, list[Span]] = {}
    for span in trace:
        children.setdefault(span.parent_id or "", []).append(span)
    return sorted(_waited_on(roots[0], children), key=lambda s: s.start)


def _waited_on(span: Span, children: dict[str, list[Span]]) -> list[Span]:
    path, cursor = [span], span.end
    # A zero-duration call adds no wait and cannot advance the cursor.
    while before := [c for c in children.get(span.span_id, []) if c.start < c.end <= cursor]:
        child = max(before, key=lambda c: c.end)  # the last thing it waited for
        path += _waited_on(child, children)
        cursor = child.start  # everything after this moment is explained
    return path


class TailSampler:
    """Decide after a trace is complete: keep every error and every slow trace, plus a few."""

    def __init__(self, slow_ms: float, keep_rate: float, rng: random.Random) -> None:
        self.slow_ms = slow_ms
        self.keep_rate = keep_rate
        self.rng = rng

    def keep(self, trace: list[Span]) -> bool:
        root_duration = max(s.end for s in trace) - min(s.start for s in trace)
        if any(s.error for s in trace) or root_duration >= self.slow_ms:
            return True
        return self.rng.random() < self.keep_rate  # a sample of normal traffic for baselines
