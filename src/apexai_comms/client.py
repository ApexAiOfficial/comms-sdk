"""The two clients: ``CommsClient`` (synchronous) and ``AsyncCommsClient``."""

from __future__ import annotations

import math
from types import TracebackType

import httpx
from pydantic import SecretStr

from . import models
from ._base import (
    DEFAULT_MAX_RESPONSE_BYTES,
    ClientConfig,
    confirmation_id_of,
    is_plain_http,
    secret_key,
)
from ._following import follow_execution
from ._helpers import AsyncHelpers, SyncHelpers
from ._steps import adrive, drive

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_RETRY_WAIT = 60.0
DEFAULT_APPROVAL_TIMEOUT = 900.0
DEFAULT_APPROVAL_POLL = 5.0

ApprovalRef = str | models.PendingApproval | models.ApprovalResource


def _check_wait(timeout: float, poll_interval: float) -> None:
    if not (math.isfinite(timeout) and timeout >= 0):
        raise ValueError("timeout must be zero or more seconds")
    if not (math.isfinite(poll_interval) and poll_interval > 0):
        raise ValueError("poll_interval must be a positive number of seconds")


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

        The confirmation id is the execution's idempotency key, so it runs once. If an attempt may
        have run it (``internal_error``, ``provider_failure``, a lost answer, an execution that had
        not finished), and no later attempt brings the result, this reads the approval and raises
        what that says:

        * ``ApprovalOutcomeUnknownError``: nobody can say whether it ran, or whether it still will.
          Check before you prepare it again. An approval that is not used yet does not settle it
          after an attempt that got no answer: that one can still arrive. While the approval does
          not say, it is read again every ``poll_interval`` seconds, three times at most and within
          ``timeout``. If it could not be read, ``lookup_error`` says why.
        * ``ApprovalResultLostError``, a kind of the above: it ran, and only its result is missing.
          Also when an earlier call ran it.
        * The refusal, as the error class of its code: the service refused the action. If a person
          declined it, that is ``ApprovalDeclinedError``; if the approval expired before it was
          used, ``ConfirmationInvalidError``. The ``approval`` of each is the approval that said
          so, and the ``status`` is 0.
        * The failure itself: nothing ran, and no attempt of this call can run it any more. Call
          this again with the same approval if that is still to be used.

        ``ResponseValidationError`` (an answer that cannot be read) means that the action ran: do
        not prepare it again. If this call is stopped during an execution (Ctrl+C, a cancelled
        task), nobody knows what that did: call it again with the same approval, which runs once at
        most, or read the approval.

        ``timeout`` bounds the waiting: no wait and no retry goes past it. Two requests can. An
        execution under way is never cut off, because nobody would know what it did: the client's
        own ``timeout`` applies to it. And a look at the approval gets the time that is left, or 5
        seconds if less is left. ``AsyncCommsClient`` ends it then. ``CommsClient`` cannot stop a
        read that goes on: each step of the look (connecting, sending, the headers, the body) gets
        the time left when it begins, and the time is checked between two pieces of the body, so a
        server that answers a few bytes at a time can hold it longer.
        """
        _check_wait(timeout, poll_interval)
        return drive(
            self,
            follow_execution(
                confirmation_id_of(approval), timeout=timeout, poll_interval=poll_interval
            ),
        )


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
        return await adrive(
            self,
            follow_execution(
                confirmation_id_of(approval), timeout=timeout, poll_interval=poll_interval
            ),
        )
