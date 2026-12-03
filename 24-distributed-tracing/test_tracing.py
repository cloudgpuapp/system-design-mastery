from __future__ import annotations

import random
import unittest

from tracing import (Span, SpanContext, TailSampler, Tracer, critical_path,
                     format_traceparent, parse_traceparent, traces)

TRACE, PARENT = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"


def span(name: str, parent: str | None, start: float, end: float, error: bool = False) -> Span:
    return Span(name, TRACE, name, parent, True, start, end, error)


class Header(unittest.TestCase):
    def test_round_trip(self) -> None:
        context = SpanContext(TRACE, PARENT, sampled=True)
        header = format_traceparent(context)
        self.assertEqual(header, f"00-{TRACE}-{PARENT}-01")
        self.assertEqual(parse_traceparent(header), context)

    def test_sampled_flag_is_the_lowest_bit(self) -> None:
        self.assertFalse(parse_traceparent(f"00-{TRACE}-{PARENT}-00").sampled)  # type: ignore
        self.assertTrue(parse_traceparent(f"00-{TRACE}-{PARENT}-03").sampled)  # type: ignore

    def test_malformed_headers_are_ignored(self) -> None:
        for bad in (None, "", "garbage", f"00-{TRACE.upper()}-{PARENT}-01",
                    f"00-{TRACE[:-1]}-{PARENT}-01", f"00-{'0' * 32}-{PARENT}-01",
                    f"00-{TRACE}-{'0' * 16}-01"):
            self.assertIsNone(parse_traceparent(bad), bad)


class Propagation(unittest.TestCase):
    def test_child_keeps_trace_id_and_points_at_parent(self) -> None:
        tracer = Tracer(random.Random(1))
        root = tracer.start("a", None, 0)
        child = tracer.start("b", root.context, 1)
        self.assertEqual(child.trace_id, root.trace_id)
        self.assertEqual(child.parent_id, root.span_id)
        self.assertIsNone(root.parent_id)
        self.assertEqual(len(root.trace_id), 32)
        self.assertEqual(len(root.span_id), 16)

    def test_missing_context_starts_a_new_trace(self) -> None:
        tracer = Tracer(random.Random(1))
        first, second = tracer.start("a", None, 0), tracer.start("b", None, 0)
        self.assertNotEqual(first.trace_id, second.trace_id)

    def test_head_sampling_decision_is_inherited_and_unsampled_spans_are_not_kept(self) -> None:
        tracer = Tracer(random.Random(1), sample_rate=0.0)
        root = tracer.start("a", None, 0)
        child = tracer.start("b", root.context, 1)
        tracer.finish(child, 2)
        tracer.finish(root, 3)
        self.assertFalse(child.sampled)
        self.assertEqual(tracer.spans, [])

    def test_rejects_bad_sample_rate(self) -> None:
        with self.assertRaises(ValueError):
            Tracer(random.Random(1), sample_rate=1.5)

    def test_traces_groups_by_trace_id(self) -> None:
        tracer = Tracer(random.Random(1))
        for _ in range(3):
            root = tracer.start("a", None, 0)
            tracer.finish(tracer.start("b", root.context, 0), 1)
            tracer.finish(root, 2)
        self.assertEqual(sorted(len(t) for t in traces(tracer.spans).values()), [2, 2, 2])


class CriticalPath(unittest.TestCase):
    def test_sequential_stages_and_parallel_calls(self) -> None:
        # root calls auth, then (fast, slow) in parallel, then pay.
        trace = [span("root", None, 0, 100), span("auth", "root", 5, 15),
                 span("fast", "root", 15, 30), span("slow", "root", 15, 60),
                 span("pay", "root", 60, 95)]
        self.assertEqual([s.service for s in critical_path(trace)],
                         ["root", "auth", "slow", "pay"])

    def test_zero_duration_spans_do_not_extend_the_wait(self) -> None:
        trace = [span("root", None, 0, 20), span("auth", "root", 0, 5),
                 span("db", "root", 5, 10), span("cache", "root", 12, 12)]
        self.assertEqual([s.service for s in critical_path(trace)],
                         ["root", "auth", "db"])

    def test_recurses_into_children(self) -> None:
        trace = [span("root", None, 0, 50), span("svc", "root", 0, 45),
                 span("db", "svc", 5, 40)]
        self.assertEqual([s.service for s in critical_path(trace)], ["root", "svc", "db"])

    def test_needs_exactly_one_root(self) -> None:
        with self.assertRaises(ValueError):
            critical_path([span("a", None, 0, 1), span("b", None, 0, 1)])


class Tail(unittest.TestCase):
    def test_keeps_errors_and_slow_traces_drops_normal_ones(self) -> None:
        sampler = TailSampler(slow_ms=100, keep_rate=0.0, rng=random.Random(1))
        self.assertTrue(sampler.keep([span("r", None, 0, 10, error=True)]))
        self.assertTrue(sampler.keep([span("r", None, 0, 150)]))
        self.assertFalse(sampler.keep([span("r", None, 0, 10)]))


if __name__ == "__main__":
    unittest.main()
