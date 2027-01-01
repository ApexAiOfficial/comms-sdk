"""The two clients: ``CommsClient`` (synchronous) and ``AsyncCommsClient``."""

from __future__ import annotations

import math
from types import TracebackType

import httpx
from pydantic import SecretStr

from . import models
from ._base import (
    DEFAULT_MAX_RESPONSE_BYTES,
    MIN_APPROVAL_POLL,
    ClientConfig,
    confirmation_id_of,
    is_plain_http,
    secret_key,
)
from ._following import follow_failed_execution, leaves_the_outcome_open
from ._helpers import AsyncHelpers, SyncHelpers
from ._steps import adrive, drive
from .errors import (
    ApiError,
    ApprovalPendingError,
    ApprovalTimeoutError,
    CommsError,
    IdempotencyInProgressError,
)

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_RETRY_WAIT = 60.0
DEFAULT_APPROVAL_TIMEOUT = 900.0
DEFAULT_APPROVAL_POLL = 5.0

ApprovalRef = str | models.PendingApproval | models.ApprovalResource

#: While these answer, no person has decided or the first execution has not finished: ask again.
_STILL_WAITING = (ApprovalPendingError, IdempotencyInProgressError)


def _check_wait(timeout: float, poll_interval: float) -> None:
    if not (math.isfinite(timeout) and timeout >= 0):
        raise ValueError("timeout must be zero or more seconds")
    if not (math.isfinite(poll_interval) and poll_interval > 0):
        raise ValueError("poll_interval must be a positive number of seconds")


def _next_wait(waiting: ApiError, poll_interval: float, remaining: float) -> float:
    """The server's ``Retry-After`` (or ``poll_interval``), at least ``MIN_APPROVAL_POLL`` so a
    ``Retry-After: 0`` cannot spin, and never past the deadline."""
    wait = waiting.retry_after if waiting.retry_after is not None else poll_interval
    return min(max(wait, MIN_APPROVAL_POLL), remaining)


class CommsClient(SyncHelpers):
    """A synchronous client for a Comms workspace's API.

    ``api_key`` is the workspace's API credential (``cb_...``) and ``base_url`` the API's address
    (the console's Developers page shows it). Without them the client reads ``COMMS_API_KEY`` and
    ``COMMS_API_URL``. Use it as a context manager, or call ``close()``.

    Each method is one API operation, named by its operation id. Requests the server refused
    because of load are sent again after the ``Retry-After`` it gave, up to ``max_retries`` times
    and only when the wait is at most ``max_retry_wait`` seconds; a request that may already have
    acted is sent again only when it cannot act twice (README "Retries and idempotency").
    """

    def __init__(
        self,
        api_key: str | SecretStr | None = None,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_wait: float = DEFAULT_MAX_RETRY_WAIT,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        http_client: httpx.Client | None = None,
    ) -> None:
        api_key = secret_key(api_key)  # no frame below holds the key as text
        self._config = ClientConfig.create(
            api_key,
            base_url,
            timeout=timeout,
            max_retries=max_retries,
            max_retry_wait=max_retry_wait,
            max_response_bytes=max_response_bytes,
        )
        self._owns_http = http_client is None
        # Plain http goes only to this machine: never through a proxy the environment names.
        self._http = (
            http_client
            if http_client is not None
            else httpx.Client(timeout=timeout, trust_env=not is_plain_http(self._config.base_url))
        )

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def __repr__(self) -> str:
        config = getattr(self, "_config", None)  # none when the constructor refused
        return f"CommsClient(base_url={config and config.base_url!r})"

    def close(self) -> None:
        """Close the connection pool, unless it was passed in as ``http_client``."""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> CommsClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def execute_when_approved(
        self,
        approval: ApprovalRef,
        *,
        timeout: float = DEFAULT_APPROVAL_TIMEOUT,
        poll_interval: float = DEFAULT_APPROVAL_POLL,
    ) -> models.ConfirmationExecution:
        """Run an agent's prepared action once a person approves it, and return the result.

        ``approval`` is the ``PendingApproval`` a prepare call returned, an ``ApprovalResource``,
        or its ``confirmation_id``. While no person has decided, the server answers
        ``approval_pending`` with ``Retry-After``; this waits that long (or ``poll_interval``, and
        at least a second) and asks again, for at most ``timeout`` seconds, then raises
        ``ApprovalTimeoutError``. Nothing runs before a person approves. A decline raises
        ``ApprovalDeclinedError``; an approval that no longer matches what the action resolves to
        raises ``ApprovalStaleError``. If the customer wrote, or the conversation changed, before
        the approval was used, it is a ``ConflictError`` with the code
        ``conversation_version_conflict``. After each of these three nothing was sent; after the
        last two, read the conversation again and prepare a new action.

        The confirmation id is the execution's idempotency key, so it runs once. If the execution
        fails and may have run (``internal_error``, ``provider_failure``, a lost answer), this does
        not execute again: it reads the approval and raises what that says.

        * ``ApprovalOutcomeUnknownError``: nobody can say whether it ran. Check before preparing it
          again. Also when it had begun and not ended when the time was up, and when the approval
          could not be read. While the approval is used but has no outcome yet, it is read again
          every ``poll_interval`` seconds, three times at most and within ``timeout``.
        * ``ApprovalResultLostError``, a kind of the above: it ran, and only its result is missing.
        * The refusal, as the error class of its code: the service refused the action.
        * The failure itself: the approval was not used, so nothing had run. Call this again with
          the same approval, not a new one: then a request that is only late cannot run twice.
        """
        _check_wait(timeout, poll_interval)
        confirmation_id = confirmation_id_of(approval)
        deadline = self._clock() + timeout
        begun = False
        while True:
            failure: CommsError
            try:
                return self.confirmations_execute(confirmation_id)
            except _STILL_WAITING as waiting:
                remaining = deadline - self._clock()
                begun = isinstance(waiting, IdempotencyInProgressError)
                if remaining > 0:
                    self._sleep(_next_wait(waiting, poll_interval, remaining))
                    continue
                if not begun:
                    raise ApprovalTimeoutError(confirmation_id, timeout) from waiting
                failure = waiting  # a person did decide, and nobody can say yet how it ends
            except CommsError as error:
                if not leaves_the_outcome_open(error, begun=begun):
                    raise
                failure = error
            said = drive(
                self,
                follow_failed_execution(
                    confirmation_id, failure, deadline=deadline, poll_interval=poll_interval
                ),
            )
            if said is failure:
                raise failure
            raise said from failure


class AsyncCommsClient(AsyncHelpers):
    """The asynchronous client: the same methods as ``CommsClient``, as coroutines.

    ``iter_*`` methods are async iterators. Use it as an async context manager, or await
    ``aclose()``.
    """

    def __init__(
        self,
        api_key: str | SecretStr | None = None,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_wait: float = DEFAULT_MAX_RETRY_WAIT,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        api_key = secret_key(api_key)  # no frame below holds the key as text
        self._config = ClientConfig.create(
            api_key,
            base_url,
            timeout=timeout,
            max_retries=max_retries,
            max_retry_wait=max_retry_wait,
            max_response_bytes=max_response_bytes,
        )
        self._owns_http = http_client is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(
                timeout=timeout, trust_env=not is_plain_http(self._config.base_url)
            )
        )

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def __repr__(self) -> str:
        config = getattr(self, "_config", None)  # none when the constructor refused
        return f"AsyncCommsClient(base_url={config and config.base_url!r})"

    async def aclose(self) -> None:
        """Close the connection pool, unless it was passed in as ``http_client``."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncCommsClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def execute_when_approved(
        self,
        approval: ApprovalRef,
        *,
        timeout: float = DEFAULT_APPROVAL_TIMEOUT,
        poll_interval: float = DEFAULT_APPROVAL_POLL,
    ) -> models.ConfirmationExecution:
        """As ``CommsClient.execute_when_approved``."""
        _check_wait(timeout, poll_interval)
        confirmation_id = confirmation_id_of(approval)
        deadline = self._clock() + timeout
        begun = False
        while True:
            failure: CommsError
            try:
                return await self.confirmations_execute(confirmation_id)
            except _STILL_WAITING as waiting:
                remaining = deadline - self._clock()
                begun = isinstance(waiting, IdempotencyInProgressError)
                if remaining > 0:
                    await self._sleep(_next_wait(waiting, poll_interval, remaining))
                    continue
                if not begun:
                    raise ApprovalTimeoutError(confirmation_id, timeout) from waiting
                failure = waiting  # a person did decide, and nobody can say yet how it ends
            except CommsError as error:
                if not leaves_the_outcome_open(error, begun=begun):
                    raise
                failure = error
            said = await adrive(
                self,
                follow_failed_execution(
                    confirmation_id, failure, deadline=deadline, poll_interval=poll_interval
                ),
            )
            if said is failure:
                raise failure
            raise said from failure
