"""One set of rules for both clients: a helper is a generator of steps, and each client runs them.

A step is a function of the client. The synchronous client calls it; the asynchronous one also
awaits what it returns. An SDK error a step raises is raised inside the generator, which decides
what it means; anything else ends the helper as it is.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Callable, Generator
from functools import partial
from typing import Any, TypeVar

from .errors import CommsError

T = TypeVar("T")
Step = Callable[[Any], Any]
Steps = Generator[Step, Any, T]


def drive(client: Any, steps: Steps[T]) -> T:
    """Run the steps on a synchronous client."""
    resume = partial(next, steps)
    while True:
        try:
            step = resume()
        except StopIteration as done:
            result: T = done.value
            return result
        try:
            value = step(client)
        except CommsError as error:
            resume = partial(steps.throw, error)
        except StopIteration as stray:  # a caller's function let one out: it is no end of ours
            raise RuntimeError("the function you passed raised StopIteration") from stray
        else:
            resume = partial(steps.send, value)


async def adrive(client: Any, steps: Steps[T]) -> T:
    """Run the steps on an asynchronous client."""
    resume = partial(next, steps)
    while True:
        try:
            step = resume()
        except StopIteration as done:
            result: T = done.value
            return result
        try:
            value = step(client)
            if inspect.isawaitable(value):
                value = await value
        except CommsError as error:
            resume = partial(steps.throw, error)
        except StopIteration as stray:  # a caller's function let one out: it is no end of ours
            raise RuntimeError("the function you passed raised StopIteration") from stray
        else:
            resume = partial(steps.send, value)


def read_clock(client: Any) -> Any:
    return client._clock()


def sleep(seconds: float) -> Step:
    return lambda client: client._sleep(seconds)


class Waits:
    """The waits of one polling loop: each longer than the last, up to ``longest``, and none past
    the deadline."""

    def __init__(self, now: float, timeout: float, first: float, longest: float) -> None:
        if not (math.isfinite(timeout) and timeout >= 0):
            raise ValueError("timeout must be zero or more seconds")
        if not (math.isfinite(first) and first > 0 and math.isfinite(longest)):
            raise ValueError("poll_interval must be a positive number of seconds")
        self.deadline = now + timeout
        self._next = first
        self._longest = max(first, longest)

    def after(self, now: float) -> float | None:
        """Seconds to wait before asking again; ``None`` once the time is up."""
        remaining = self.deadline - now
        if remaining <= 0:
            return None
        wait = min(self._next, remaining)
        self._next = min(self._next * 1.5, self._longest)
        return wait
