"""Time, date and timezone related utilities."""

import abc
import asyncio
import sys
import time
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from functools import singledispatch
from types import TracebackType
from typing import Callable, NamedTuple, Optional, Union, cast

from .text import pluralize

__all__ = [
    "Bucket",
    "Seconds",
    "TokenBucket",
    "humanize_seconds",
    "humanize_seconds_ago",
    "rate",
    "rate_limit",
    "want_seconds",
]

TIME_MONOTONIC: Callable[[], float]
if sys.platform == "win32":
    TIME_MONOTONIC = time.time
else:
    TIME_MONOTONIC = time.monotonic

#: Seconds can be expressed as float or `~datetime.timedelta`,
Seconds = Union[timedelta, float, str]


class Unit(NamedTuple):
    name: str
    value: float
    format: Callable[[float], str]


TIME_UNITS: list[Unit] = [
    Unit("day", 60 * 60 * 24.0, lambda n: format(n, ".2f")),
    Unit("hour", 60 * 60.0, lambda n: format(n, ".2f")),
    Unit("minute", 60.0, lambda n: format(n, ".2f")),
    Unit("second", 1.0, lambda n: format(n, ".2f")),
]

#: What the characters in a "rate" string means.
#: E.g. 8/s is "eight in one second"
RATE_MODIFIER_MAP: Mapping[str, Callable[[float], float]] = {
    "s": lambda n: n,
    "m": lambda n: n / 60.0,
    "h": lambda n: n / 60.0 / 60.0,
    "d": lambda n: n / 60.0 / 60.0 / 24,
}


class Bucket(AbstractAsyncContextManager):
    """Rate limiting state.

    A bucket "pours" tokens at a rate of ``rate`` per second (or over').

    Calling `bucket.pour()`, pours one token by default, and returns
    :const:`True` if that amount can be poured now, or :const:`False` if the
    caller has to wait.

    If this returns :const:`False`, it's prudent to either sleep or raise
    an exception:

    ```python
    if not bucket.pour():
        await asyncio.sleep(bucket.expected_time())
    ```

    If you want to consume multiple tokens in one go then specify the number:

    ```python
    if not bucket.pour(10):
        await asyncio.sleep(bucket.expected_time(10))
    ```

    This class can also be used as an async. context manager, but in that case
    can only consume one tokens at a time:

    ```python
    async with bucket:
        # do something
    ```

    By default the async. context manager will suspend the current coroutine
    and sleep until as soon as the time that a token can be consumed.

    If you wish you can also raise an exception, instead of sleeping, by
    providing the `raises` keyword argument:

    ```python
    # hundred tokens in one second, and async with: raises TimeoutError

    class MyError(Exception):
        pass

    bucket = Bucket(100, over=1.0, raises=MyError)

    async with bucket:
        # do something
    ```
    """

    rate: float
    over: float
    capacity: float

    _fill_rate: Optional[float]
    _tokens: float

    def __init__(
        self,
        rate: Seconds,
        over: Seconds = 1.0,
        *,
        fill_rate: Optional[Seconds] = None,
        capacity: Optional[Seconds] = None,
        raises: Optional[type[BaseException]] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        self.rate = want_seconds(rate)
        self.over = want_seconds(over)
        self._fill_rate = (
            None if fill_rate is None else want_seconds(fill_rate)
        )
        #: How many tokens the bucket holds, and so can pour at once.
        self.capacity = 1.0 if capacity is None else want_seconds(capacity)
        self.raises = raises
        self.loop = loop
        self._tokens = self.capacity
        self.__post_init__()

    def __post_init__(self) -> None: ...

    @abc.abstractmethod
    def pour(self, tokens: int = 1) -> bool: ...

    @abc.abstractmethod
    def expected_time(self, tokens: int = 1) -> float: ...

    @property
    @abc.abstractmethod
    def tokens(self) -> float: ...

    @property
    def fill_rate(self) -> float:
        #: Tokens per second, defaults to rate/over! If you want the bucket
        #: to fill up faster/slower, then pass `fill_rate` or override this.
        if self._fill_rate is not None:
            return self._fill_rate
        return self.rate / self.over

    async def __aenter__(self) -> "Bucket":
        if not self.pour():
            if self.raises:
                raise self.raises()
            expected_time = self.expected_time()
            await asyncio.sleep(expected_time)
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]] = None,
        exc_val: Optional[BaseException] = None,
        exc_tb: Optional[TracebackType] = None,
    ) -> Optional[bool]:
        return None


class TokenBucket(Bucket):
    """Rate limiting using the token bucket algorithm."""

    _tokens: float
    _last_pour: float

    def __post_init__(self) -> None:
        self._last_pour = TIME_MONOTONIC()

    def pour(self, tokens: int = 1) -> bool:
        need = tokens
        have = self.tokens
        if have < need:
            return False
        self._tokens -= tokens
        return True

    def expected_time(self, tokens: int = 1) -> float:
        have = self._tokens
        need = max(tokens, have)
        time_left = (need - have) / self.fill_rate
        return max(time_left, 0.0)

    @property
    def tokens(self) -> float:
        now = TIME_MONOTONIC()
        if now < self._last_pour:
            return self._tokens
        if self._tokens < self.capacity:
            delta = self.fill_rate * (now - self._last_pour)
            self._tokens = min(self.capacity, self._tokens + delta)
        # Also when the bucket is full, or it would fill up again right after
        # pouring with the tokens for the time that it was full.
        self._last_pour = now
        return self._tokens


@singledispatch
def rate(r: Optional[Union[float, str]]) -> float:
    """Convert rate string (`"100/m"`, `"2/h"` or `"0.5/s"`) to seconds."""
    # The parameter is annotated with every type this dispatches on, as
    # `functools.singledispatch` requires the registered types to be
    # subtypes of the fallback implementation's first argument.
    # Anything reaching the fallback is already a rate in seconds.
    return cast(float, r)


@rate.register(str)
def _rate_str(r: str) -> float:
    ops, _, modifier = r.partition("/")
    return RATE_MODIFIER_MAP[modifier or "s"](float(ops)) or 0


@rate.register(int)
def _rate_int(r: int) -> float:
    return float(r)


@rate.register(type(None))
def _rate_None(r: None) -> float:
    return 0.0


def rate_limit(
    rate: float,
    over: Seconds = 1.0,
    *,
    bucket_type: type[Bucket] = TokenBucket,
    fill_rate: Optional[Seconds] = None,
    capacity: Optional[Seconds] = None,
    raises: Optional[type[BaseException]] = None,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> Bucket:
    """Create rate limiting manager."""
    return bucket_type(
        rate,
        over,
        fill_rate=fill_rate,
        capacity=capacity,
        raises=raises,
        loop=loop,
    )


@singledispatch
def want_seconds(s: Seconds) -> float:
    """Convert `Seconds` to float."""
    # `str` and `timedelta` have registered implementations below, so the
    # fallback only ever sees numbers.  The parameter is annotated with the
    # full `Seconds` union because `functools.singledispatch` requires the
    # registered types to be subtypes of it.
    return cast(float, s)


@want_seconds.register(str)
def _want_seconds_str(s: str) -> float:
    return rate(s)


@want_seconds.register(timedelta)
def _want_seconds_timedelta(s: timedelta) -> float:
    return s.total_seconds()


def humanize_seconds(
    secs: float,
    *,
    prefix: str = "",
    suffix: str = "",
    sep: str = "",
    now: str = "now",
    microseconds: bool = False,
) -> str:
    """Show seconds in human form.

    For example, 60 becomes "1 minute", and 7200 becomes "2 hours".

    Arguments:
        secs: Seconds to format (as `float` or `int`).
        prefix (str): can be used to add a preposition to the output
            (e.g., 'in' will give 'in 1 second', but add nothing to 'now').
        suffix (str): same as prefix, adds suffix unless 'now'.
        sep (str): separator between prefix and number.
        now (str): Literal 'now'.
        microseconds (bool): Include microseconds.
    """
    secs = float(format(float(secs), ".2f"))
    for unit, divider, formatter in TIME_UNITS:
        if secs >= divider:
            w = formatter(secs / float(divider))
            # singular only when the number shown is one, not 1.50 etc.
            n = 1 if float(w) == 1 else 2
            return f"{prefix}{sep}{w} {pluralize(n, unit)}{suffix}"
    if microseconds and secs > 0.0:
        return f"{prefix}{sep}{secs:.2f} seconds{suffix}"
    return now


def humanize_seconds_ago(
    secs: float,
    *,
    prefix: str = "",
    suffix: str = " ago",
    sep: str = "",
    now: str = "just now",
    microseconds: bool = False,
) -> str:
    """Show seconds in "3.33 seconds ago" form.

    If seconds are less than one, returns "just now".
    """
    return humanize_seconds(
        secs,
        prefix=prefix,
        suffix=suffix,
        sep=sep,
        now=now,
        microseconds=microseconds,
    )
