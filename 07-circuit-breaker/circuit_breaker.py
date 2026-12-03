"""A circuit breaker: stop calling a dependency that is failing, then test it carefully.

When a service you depend on is down, every call to it waits for a timeout and then fails.
Your threads, connections and users all wait too, and the retries pile even more load on the
struggling service. A *circuit breaker* notices the failures and, for a while, fails calls
instantly without trying, the way an electrical breaker cuts the current.

Reading order:
    1. State, CircuitOpenError, Permit - the vocabulary.
    2. CircuitBreaker.acquire          - may this call go ahead?
    3. CircuitBreaker.release          - how did it go? (this is where state changes)
    4. CircuitBreaker.call             - the two above, wrapped around a function.

Terms used below:
    CLOSED     - normal: calls go through, results are counted.
    OPEN       - tripped: calls fail immediately, nothing is sent.
    HALF_OPEN  - after a pause, let a few trial calls through to see if it has recovered.
    failure rate - failures / calls over the last `window_size` calls.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable, TypeVar

Clock = Callable[[], float]
T = TypeVar("T")


class State(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half-open"


class CircuitOpenError(RuntimeError):
    """Raised instead of calling the dependency while the breaker is open."""


@dataclass(frozen=True)
class Permit:
    generation: int  # which "era" of the breaker allowed this call


class CircuitBreaker:
    def __init__(self, window_size: int = 10, minimum_calls: int = 5,
                 failure_rate_threshold: float = 0.5, open_seconds: float = 5.0,
                 half_open_trials: int = 2, clock: Clock = time.monotonic) -> None:
        if not 1 <= minimum_calls <= window_size:
            raise ValueError("need 1 <= minimum_calls <= window_size")
        if not 0 < failure_rate_threshold <= 1:
            raise ValueError("failure_rate_threshold must be in (0, 1]")
        if open_seconds <= 0 or half_open_trials < 1:
            raise ValueError("open_seconds must be > 0 and half_open_trials >= 1")
        self.minimum_calls = minimum_calls
        self.failure_rate_threshold = failure_rate_threshold
        self.open_seconds = open_seconds
        self.half_open_trials = half_open_trials
        self._clock = clock
        self._results: deque[bool] = deque(maxlen=window_size)  # True = failure
        self._state = State.CLOSED
        self._opened_at = 0.0
        self._generation = 0
        self._trials_left = 0
        self._trial_successes = 0
        self.transitions: list[tuple[float, State, State, str]] = []  # for logs and the demo

    @property
    def state(self) -> State:
        # OPEN turns into HALF_OPEN lazily, when someone looks, instead of on a timer.
        if self._state is State.OPEN and self._clock() - self._opened_at >= self.open_seconds:
            self._move_to(State.HALF_OPEN, f"{self.open_seconds:g} s passed")
        return self._state

    def _move_to(self, new: State, reason: str) -> None:
        self.transitions.append((self._clock(), self._state, new, reason))
        self._state = new
        # A new generation makes results from calls started in the old state irrelevant.
        self._generation += 1
        if new is State.OPEN:
            self._opened_at = self._clock()
        elif new is State.HALF_OPEN:
            self._trials_left, self._trial_successes = self.half_open_trials, 0
        else:
            self._results.clear()  # back to CLOSED: start counting from scratch

    def acquire(self) -> Permit:
        """Ask to make a call. Raises CircuitOpenError if the call must not be made."""
        state = self.state
        if state is State.OPEN:
            raise CircuitOpenError("circuit is open: failing fast")
        if state is State.HALF_OPEN:
            if self._trials_left == 0:
                # Only a few trial calls at once, or a recovering service gets flattened.
                raise CircuitOpenError("circuit is half-open: trial calls already in flight")
            self._trials_left -= 1
        return Permit(self._generation)

    def release(self, permit: Permit, failed: bool) -> None:
        """Report how a permitted call went."""
        if permit.generation != self._generation:
            return  # a slow call from before the last state change: ignore it
        if self._state is State.HALF_OPEN:
            if failed:
                self._move_to(State.OPEN, "trial call failed")
                return
            self._trial_successes += 1
            if self._trial_successes == self.half_open_trials:
                self._move_to(State.CLOSED, f"{self.half_open_trials} trial calls succeeded")
            return
        self._results.append(failed)
        failures = sum(self._results)
        if (len(self._results) >= self.minimum_calls
                and failures / len(self._results) >= self.failure_rate_threshold):
            self._move_to(State.OPEN, f"{failures} of last {len(self._results)} calls failed")

    def call(self, function: Callable[[], T]) -> T:
        """Run `function` through the breaker. Any exception counts as a failure."""
        permit = self.acquire()
        try:
            result = function()
        except BaseException:
            self.release(permit, failed=True)
            raise  # the caller still sees the real error
        self.release(permit, failed=False)
        return result
