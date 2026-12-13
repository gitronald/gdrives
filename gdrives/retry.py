"""Retry Google API calls with exponential backoff and jitter.

Which failures are worth retrying depends on whether the call is safe to repeat.
A read, or a write that overwrites a fixed range with fixed values, lands in
the same state however many times it runs, so any transient failure (a rate
limit or a 5xx) is retried. A call that adds something (an appended row, an
inserted row or column, a new rule) may already have been applied when the
server answered 5xx, and repeating it would apply it twice, so only a 429,
which the API returns before doing anything, is retried.

A transport failure (a timeout, a dropped or refused connection, a host that
does not resolve) is not an ``HttpError``, and the request may have been applied
before the connection was lost, the same as one answered with a 5xx. So it is
retried only where a 5xx is: the calls that add something pass
``transport=False``. It gets fewer attempts than a status, since each attempt
that timed out has already waited out the client's HTTP timeout.

A wait is silent unless someone asks: ``on_retry`` is called before each one,
and :func:`retry_notices` sets that callback for every call inside a block,
the wrappers' own included. :func:`print_retry` is the callback the CLI uses.
"""

import errno
import random
import ssl
import sys
import time
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypeVar

import httplib2
from googleapiclient.errors import HttpError

_T = TypeVar("_T")

#: Statuses retried for an idempotent call: reads and range overwrites.
IDEMPOTENT_STATUSES = frozenset({429, 500, 502, 503, 504})

#: Statuses retried for a call that is not safe to repeat: the rate limit only.
RATE_LIMIT_STATUSES = frozenset({429})


@dataclass(frozen=True)
class RetryNotice:
    """One wait of :func:`with_retry`: why, how long, and which attempt is next.

    ``status`` is the status the API returned, or None when the request
    failed in transport and no answer came back; ``error`` is then the
    exception's class name. ``delay`` is the seconds about to be waited,
    ``attempt`` the 1-based attempt that follows the wait, and ``attempts`` the
    most that will be made for this kind of failure.
    """

    status: int | None
    delay: float
    attempt: int
    attempts: int
    error: str = ""


#: A callback told of each wait before it starts.
OnRetry = Callable[[RetryNotice], None]

# The callback of the enclosing retry_notices block, if any. A context
# variable, so it does not reach another thread or outlive its block.
_notices: ContextVar[OnRetry | None] = ContextVar("gdrives_retry_notices", default=None)


def print_retry(notice: RetryNotice) -> None:
    """Say on stderr that a call is being retried, so a wait does not look hung.

    The message the ``gdrives`` commands print, and the callback
    :func:`retry_notices` uses when it is given none.
    """
    if notice.status is None:
        what = f"Google API request failed ({notice.error})"
    else:
        what = f"Google API returned {notice.status}"
    print(
        f"{what}; retrying in {notice.delay:.0f}s "
        f"(attempt {notice.attempt} of {notice.attempts})",
        file=sys.stderr,
    )


@contextmanager
def retry_notices(callback: OnRetry | None = None) -> Generator[None, None, None]:
    """Tell ``callback`` of every wait of a :func:`with_retry` inside the block.

    With no ``callback``, each wait is printed to stderr by :func:`print_retry`.

    The value wrappers call :func:`with_retry` themselves, so a caller cannot
    pass them ``on_retry``; this sets it for every call in the block that was
    given none. Blocks nest, the inner one winning, and the callback is unset
    when its block ends.
    """
    token = _notices.set(print_retry if callback is None else callback)
    try:
        yield
    finally:
        _notices.reset(token)


# The errno names the API client retries for an OSError that is none of the
# classes below. Matched by name, since the numbers differ by platform.
_TRANSIENT_ERRNO = frozenset(
    {"WSAETIMEDOUT", "ETIMEDOUT", "EPIPE", "ECONNABORTED", "ECONNREFUSED", "ECONNRESET"}
)


def _is_transport_failure(error: Exception) -> bool:
    """Whether ``error`` is a transport failure the API client counts as transient.

    The list is the one ``googleapiclient.http._retry_request`` retries when a
    request is given ``num_retries`` (google-api-python-client 2.x):
    ``ssl.SSLError``, a socket timeout (``TimeoutError``), ``ConnectionError``,
    an ``OSError`` whose errno names a timeout or a lost or refused connection,
    and ``httplib2.ServerNotFoundError``.
    """
    if isinstance(error, HttpError):
        return False
    if isinstance(
        error,
        (ssl.SSLError, TimeoutError, ConnectionError, httplib2.ServerNotFoundError),
    ):
        return True
    if isinstance(error, OSError) and error.errno is not None:
        return errno.errorcode.get(error.errno) in _TRANSIENT_ERRNO
    return False


def with_retry(
    call: Callable[[], _T],
    *,
    statuses: Collection[int] = IDEMPOTENT_STATUSES,
    attempts: int = 5,
    transport: bool = True,
    transport_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 32.0,
    sleep: Callable[[float], None] | None = None,
    jitter: Callable[[], float] | None = None,
    on_retry: OnRetry | None = None,
) -> _T:
    """Run ``call``, retrying an ``HttpError`` whose status is in ``statuses``.

    Makes up to ``attempts`` calls that end in such a status. Before retry
    ``n`` (0-based) it waits ``base_delay * 2**n`` seconds plus up to one
    ``base_delay`` of jitter, capped at ``max_delay``, so clients that failed
    together do not retry in step. Any other error, and the last retryable
    one, propagates unchanged.

    With ``transport`` set, a transport failure (see
    :func:`_is_transport_failure`) is retried too, up to ``transport_attempts``
    calls that end in one. The two counts are kept apart: a call that met two
    503s and then a timeout has used two of ``attempts`` and one of
    ``transport_attempts``. The wait grows with the retries made so far of
    either kind. Pass ``transport=False`` for a call that is not safe to
    repeat, since a request that timed out may have been applied.

    ``sleep`` and ``jitter`` (a source of floats in ``[0, 1)``) default to
    :func:`time.sleep` and :func:`random.random`, looked up at call time; tests
    pass their own so they never wait and always see the same delays.

    ``on_retry`` is called with a :class:`RetryNotice` before each wait, and
    defaults to the callback of the enclosing :func:`retry_notices` block.
    With neither, a wait is silent.
    """
    if attempts < 1:
        raise ValueError(f"attempts must be at least 1, got {attempts}")
    if transport_attempts < 1:
        raise ValueError(
            f"transport_attempts must be at least 1, got {transport_attempts}"
        )
    pause = time.sleep if sleep is None else sleep
    draw = random.random if jitter is None else jitter
    notify = on_retry if on_retry is not None else _notices.get()
    status_failures = 0
    transport_failures = 0
    while True:
        try:
            return call()
        except HttpError as e:
            if e.resp.status not in statuses:
                raise
            status_failures += 1
            if status_failures >= attempts:
                raise
            notice = (e.resp.status, status_failures + 1, attempts, "")
        except Exception as e:
            if not transport or not _is_transport_failure(e):
                raise
            transport_failures += 1
            if transport_failures >= transport_attempts:
                raise
            notice = (
                None,
                transport_failures + 1,
                transport_attempts,
                type(e).__name__,
            )
        retries = status_failures + transport_failures - 1
        delay = min(max_delay, base_delay * (2**retries + draw()))
        if notify is not None:
            status, attempt, of, error = notice
            notify(RetryNotice(status, delay, attempt, of, error))
        pause(delay)
