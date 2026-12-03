# 07 · Circuit Breaker

> When a dependency is failing, stop calling it for a while, so one broken service doesn't take yours down too.

![Circuit breaker states and the demo's timeline](../assets/07-circuit-breaker.svg)

## The problem

Your checkout service calls a recommendations service. One day recommendations hangs: every call waits 2 seconds for a timeout, then fails. Checkout now spends 2 seconds per request waiting on something it doesn't even need. Its threads and connections fill up with stuck calls, new requests queue behind them, and checkout goes down too. That's a **cascading failure**. Meanwhile your retries keep hammering recommendations, so it can't recover either.

A **circuit breaker** wraps calls to a dependency and watches the results. When too many fail, it **opens**: calls fail instantly, without being sent, so you can show a fallback right away. After a pause it lets a few trial calls through to check whether the dependency has recovered.

## How it works

Three states:

- **CLOSED** (normal): calls go through. The breaker records whether each one failed over a **sliding window** of the last N calls. When the **failure rate** reaches a threshold, after at least a minimum number of calls so 1 failure out of 1 doesn't trip it, it opens.
- **OPEN**: every call fails immediately with `CircuitOpenError`. Nothing is sent. This protects your service (no waiting) and the dependency (no load while it recovers).
- **HALF-OPEN**: after `open_seconds`, a limited number of **trial calls** are let through. If they all succeed, the breaker closes and starts counting from scratch. If one fails, it opens again for another pause. A cancelled trial counts as a failure, so the caller sees the cancellation and the breaker can probe again after the next pause.

The limit on trial calls matters. If half-open let everything through, a recovering service would be flattened by the full load the moment it came back.

## The code

All in [circuit_breaker.py](circuit_breaker.py):

- The API is split into [`acquire`](circuit_breaker.py#L90-L100) (may I call?) and [`release`](circuit_breaker.py#L102-L118) (here's how it went), with [`call`](circuit_breaker.py#L120-L129) as a convenience wrapper. The split exists because real calls overlap: a call can start while the breaker is CLOSED and finish after it has opened.
- Every state change bumps a **generation** number, and each permit remembers the generation that issued it. [Lines 104-105](circuit_breaker.py#L104-L105) ignore results from an older generation. Without this, a slow timeout from before the trip could arrive during HALF-OPEN and slam the breaker shut again for no reason.
- [`state`](circuit_breaker.py#L71-L76) moves OPEN to HALF-OPEN *lazily*, when someone asks, instead of with a timer thread.
- [`_move_to`](circuit_breaker.py#L78-L88) records every transition with a reason. In production those records are your alerts and dashboards.

## Run it

```bash
python demo.py
python -m unittest
```

The demo is a simulation: a request every 0.1 s, and a pretend dependency that's down from t=5 to t=15. It's event-driven, so calls overlap and each result arrives when its latency says it would, as in a real server. Real output:

![Animated recording of python demo.py](../assets/demos/07-circuit-breaker.svg)

The same output as text:

<!-- demo-output:start -->
```text
SIMULATION: 300 requests, one every 0.1 s; the dependency is down from t=5 to t=15

[1/2] Breaker state changes (trip at >=50% failures over the last 10 calls,
      stay open 3 s, then allow 2 trial calls)
      t= 7.40     closed -> open       5 of last 10 calls failed
      t=10.40       open -> half-open  3 s passed
      t=12.40  half-open -> open       trial call failed
      t=15.40       open -> half-open  3 s passed
      t=15.55  half-open -> closed     2 trial calls succeeded
      When it first tripped, 20 requests were already in flight to the dead service.

[2/2] What callers experienced
                                         no breaker   breaker
      requests that waited for a timeout        100        27
      seconds spent waiting in total          210.0      63.8
      failed fast, in 0 s                         0        77
      succeeded                                 200       196
      The cost: 4 requests that would have succeeded were refused between t=15
      (dependency back) and t=15.55 (breaker closed).

RESULT: the breaker turned 73 slow timeouts into instant failures, saving 146.2 s of waiting,
        and sent 27 requests (not 100) to a service that was down.
```
<!-- demo-output:end -->

Read it the way an on-call engineer would:

- **The breaker tripped 2.4 seconds late.** The dependency died at t=5, but failures only *arrive* 2 seconds later, when the timeouts expire. By then 20 more requests were already in flight. A breaker can only react as fast as failures come back, so **shorter timeouts make the breaker faster**.
- **The first trial at t=10.4 failed** (the dependency was still down), so the breaker paused again. That's half-open protecting a service that isn't ready.
- **It wasn't free.** The dependency came back at t=15, but the breaker stayed open until 15.4, refusing 4 requests that would have succeeded. In exchange, 73 requests failed instantly instead of hanging for 2 seconds each: 146 seconds of waiting saved.

## Trade-offs

| Setting | Lower value | Higher value |
|---|---|---|
| Failure rate threshold | Trips on smaller blips | Tolerates more failure before protecting you |
| Window / minimum calls | Reacts fast, but noisy at low traffic | Stable, but slow to notice |
| Open duration | Finds recovery sooner, more failed trials | Fewer trials, longer outage as seen by your users |
| Trial calls | Gentler on a recovering dependency | Closes faster |

- **Decide what counts as a failure.** This chapter counts every exception. Production breakers should count timeouts, connection errors and 5xx responses, but *not* 4xx: a `404 Not Found` means the dependency is working fine.
- **A breaker is not a retry policy.** Retries *inside* a breaker multiply the load on a failing service. Retry a little, behind the breaker, and stop when it's open.
- **Have a fallback.** Failing fast only helps if you do something useful instead: serve a cached value, a default, or hide the feature. "Recommendations unavailable" beats a checkout timeout.
- **One breaker per dependency**, sometimes per host. A single shared breaker lets one bad dependency block calls to healthy ones.
- **What this chapter leaves out:** thread safety, a time-based window (failures in the last 10 s rather than the last 10 calls), treating *slow* calls as failures, and a timeout for trial calls. Here, a trial that never reports back would leave the breaker half-open forever.

## How it's done in production

- **Martin Fowler's "CircuitBreaker"** article (2014) is the standard description of the pattern: the breaker calls the protected function when closed and returns an error when open, and the half-open state lets a trial call through to test whether the problem is fixed.
- **Resilience4j** (Java) has the three normal states, CLOSED, OPEN and HALF_OPEN, plus special ones: METRICS_ONLY, DISABLED and FORCED_OPEN. Its defaults show how conservative real breakers are: `failureRateThreshold` 50%, `slidingWindowSize` 100 calls, `minimumNumberOfCalls` 100, `waitDurationInOpenState` 60 seconds, and 10 permitted calls in half-open. At low traffic, 100 minimum calls means it may never trip, which is worth checking in your own config.
- **Netflix Hystrix** made the pattern popular, but its README says it is no longer in active development and is in maintenance mode. It points new projects to libraries such as Resilience4j.
- **Envoy** uses the words "circuit breaking" for something else: limits on maximum connections, pending requests, requests, active retries and concurrent connection pools to an upstream cluster. Removing failing hosts based on errors (such as consecutive 5xx responses) is a separate feature called **outlier detection**. In an interview, saying which one you mean shows you've used them.

## Interview angle

1. "What problem does a circuit breaker solve?" Cascading failure: a slow or dead dependency ties up your threads and connections until you fail too, while your retries stop it from recovering. *Likely follow-up:* why not just use timeouts? Timeouts bound each call. A breaker stops you making calls you already know will fail.
2. "Walk through the states." CLOSED counts failures; OPEN fails fast; HALF-OPEN lets a few trials through. Then explain why half-open limits the number of trials.
3. "Your breaker never trips even though the dependency is clearly failing. Why?" The minimum-calls threshold is higher than your traffic in the window, 4xx responses are counted as successes, or the timeout is so long that failures arrive too late to matter.
4. "Where do you put the breaker: client, sidecar, or the dependency itself?" On the caller's side: client library or a service mesh sidecar. The point is to protect the caller and shed load *before* it reaches the dependency.
5. "How do breakers and retries interact?" Retries go inside the decision to call, with a budget. When the breaker is open, don't retry; return the fallback.
6. "Count-based or time-based window: which, and when?" A count-based window (last 100 calls) can cover minutes of history when traffic is low, so it reacts to old news. A time-based window (the last 10 seconds) reflects the present but may hold only a handful of calls, which is why both kinds need a minimum number of calls before tripping.
7. "You run 100 instances, each with its own breaker. The dependency fails and then recovers. What happens?" They tripped at about the same time, so with the same open duration they all half-open at the same moment and probe together: 100 instances times the trial calls each, all at once. Add random jitter to the open duration so the probes spread out.
8. "How do you know the breaker and fallback actually work?" Inject faults on purpose: add latency or errors to the dependency in staging, or carefully in production, and check that the breaker opens, the fallback is served, and the alert fires. Unit-test the state machine with a fake clock, as this chapter does, so timing edge cases run in milliseconds.

## Red flags

What makes an interviewer mark you down on this topic:

- Counting 4xx client errors as failures.
- Retrying inside an open breaker, multiplying load on a failing service.
- A breaker with no fallback behaviour.
- Letting half-open send full traffic to a recovering service.

## Challenges

Build these yourself in the chapter's code, then run `python challenges.py`. Its tests fail until each challenge works, and pass when you've got it.

1. **Slow calls count as failures:** a 9-second success is still a failure. *Hint:* in `release`, turn `failed` to True when `duration` is over the threshold, before recording.
2. **Jittered open duration:** stop 100 instances half-opening at the same moment. *Hint:* decide how long to stay open at the moment you trip, and store it.

## Go further

- Martin Fowler, [CircuitBreaker](https://martinfowler.com/bliki/CircuitBreaker.html) (2014).
- Resilience4j, [CircuitBreaker](https://resilience4j.readme.io/docs/circuitbreaker): states, sliding windows and the default settings.
- Netflix, [Hystrix README](https://github.com/Netflix/Hystrix): maintenance-mode status.
- Envoy, [Circuit breaking](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/circuit_breaking) and [Outlier detection](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/outlier).
