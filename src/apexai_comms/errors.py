"""Errors the SDK raises.

Branch on ``error.code``, not on the message: the code is the API's contract, the message is for
people and may be reworded. Every code the contract names maps to one class below; a code this SDK
does not know yet (from a newer server) still raises ``ApiError``, chosen by its HTTP status.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

#: The longest exception text: a server's message goes into logs and terminals.
_MAX_TEXT = 1000


def _one_line(text: str, limit: int = _MAX_TEXT) -> str:
    """Server text fit for a log or a terminal: one line, no control characters, bounded."""
    shown = "".join(c if c.isprintable() else repr(c)[1:-1] for c in text[:limit])
    return shown if len(text) <= limit else shown + "..."


class CommsError(Exception):
    """The base of every error this SDK raises on purpose.

    For a call the client sent more than once, ``earlier`` is the failure before its last attempt
    (and that one's ``earlier`` the one before). For a send, ``idempotency_key`` is the key every
    attempt carried: call again within 24 hours with ``idempotency_key=`` set to it and the server
    answers with the first outcome instead of sending again. Later the key counts as new.
    """

    earlier: CommsError | None = None
    idempotency_key: str | None = None


class NetworkError(CommsError):
    """The request did not complete: no connection, a timeout, or a broken response stream.

    ``kind`` is ``"connect"`` when the request did not leave (no connection opened, or none came
    free in the pool), and ``"other"`` when it may have reached the server. The transport's own
    exception is not chained: its frames hold the request as it was sent.
    """

    def __init__(self, message: str, *, operation: str, kind: str = "other") -> None:
        super().__init__(message)
        self.operation = operation
        self.kind = kind


class ResponseValidationError(CommsError):
    """The server's answer does not match this SDK's copy of the contract.

    Usually the server is on a newer contract than this SDK: upgrade ``apexai-comms``. ``problems``
    says where the answer and the contract disagree (pydantic's errors, without the values), and
    ``raw`` holds the answer with its secrets left out (it can still hold customer data, so neither
    is ever part of the message).
    """

    def __init__(
        self,
        message: str,
        *,
        operation: str,
        raw: Any = None,
        problems: list[Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.raw = raw
        self.problems = problems or []


class ResponseTooLargeError(ResponseValidationError):
    """The server's answer is larger than the client's ``max_response_bytes``, so it was not read.

    The request itself was answered: an action it asked for has run. For a send, calling again with
    the same ``idempotency_key`` within 24 hours returns the first result instead of sending twice.
    """


class UnknownStateError(CommsError):
    """The server reports a state this SDK does not know (a newer contract): it is not guessed at.

    ``state`` is the server's word. Upgrade ``apexai-comms``, or read the resource yourself.
    """

    def __init__(self, what: str, state: str) -> None:
        super().__init__(f"{what}: this SDK does not know the state {_one_line(state, 60)!r}")
        self.state = state


class DeliveryTimeoutError(CommsError):
    """The message reached no final state within the time ``wait_for_delivery`` was given.

    It may still arrive, or may have arrived: do not send it again. ``last`` is the last word the
    server gave about it (``None`` when it never mentioned the message). Call
    ``wait_for_delivery`` again to keep following it.

    A Telegram Business reply followed by its message's id can end here although its conversation
    says ``unknown``: under the id it stays ``PENDING``. The error's text then says how to learn
    it: pass the reply itself, or read the conversation. ``advice`` is that part of the text, ``""``
    for every other message.
    """

    def __init__(self, what: str, timeout: float, last: str | None, advice: str = "") -> None:
        super().__init__(
            f"{what} has no final state after {timeout:g} seconds (last seen: "
            f"{_one_line(last or 'nothing', 60)}); do not send it again, it may still arrive"
            + (f". {advice}" if advice else "")
        )
        self.timeout = timeout
        self.last = last
        self.advice = advice


class WebhookVerificationError(CommsError):
    """A webhook request is not proven to come from Comms: do not act on it, and answer 400.

    ``reason`` is one of ``missing_header``, ``malformed_signature``, ``outside_tolerance`` (the
    signature's time is too far from this machine's clock), ``no_matching_signature`` and
    ``malformed_body`` (signed, but not an event).
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason


class ApprovalOutcomeUnknownError(CommsError):
    """The approved action may have run, or may still run: an attempt to execute it failed after
    the approval was used, got no answer, or had begun and not ended when the time was up.

    Do not prepare it again before checking: read the conversation or the communication (the
    approval's ``conversation_id`` or ``communication_id``) to see whether it happened. To call
    ``execute_when_approved`` again with the same approval is safe: it runs once at most.

    ``approval`` is the ``ApprovalResource`` as the server last reported it, ``None`` if it could
    not be read. While its ``status`` is ``pending`` or ``approved``, nothing has run so far, but an
    attempt that got no answer can still arrive. ``lookup_error`` is the error that ended the
    reading of the approval, ``None`` if there was none. The failure of the execution is
    ``__cause__``.
    """

    def __init__(
        self, confirmation_id: str, approval: Any, lookup_error: CommsError | None = None
    ) -> None:
        text = self._text(confirmation_id, getattr(approval, "status", None))
        if lookup_error is not None:
            text += f" (reading the approval failed: {lookup_error})"
        super().__init__(_one_line(text))
        self.confirmation_id = confirmation_id
        self.approval = approval
        self.lookup_error = lookup_error

    def _text(self, confirmation_id: str, status: str | None) -> str:
        if status in ("pending", "approved"):
            return (
                f"approval {confirmation_id} is not used yet, but an attempt to execute it got no "
                "answer and can still run it: do not prepare it again; read the approval later, or "
                "execute the same one again"
            )
        return (
            f"approval {confirmation_id} {'was' if status == 'executed' else 'may have been'} used "
            "and its outcome is unknown: check whether the action happened before preparing it "
            "again"
        )


class ApprovalResultLostError(ApprovalOutcomeUnknownError):
    """The approved action ran, as its approval says, but its result did not arrive. Also when an
    earlier call ran it and ``execute_when_approved`` is called again with the same approval.

    Do not prepare it again. Read the conversation or the communication to see what it did, such as
    a message's delivery. It is an ``ApprovalOutcomeUnknownError``, so code that catches that one
    and checks first is right for this too.
    """

    def _text(self, confirmation_id: str, status: str | None) -> str:
        return (
            f"approval {confirmation_id} was used and its action ran, but the result did not "
            "arrive: do not prepare it again, read what it did"
        )


class ApprovalTimeoutError(CommsError):
    """No person decided on the approval within the time the wait was given.

    Nothing ran: an execution that has begun, or an attempt that got no answer, is never reported as
    this. The approval still waits until its ``expires_at``; call the same method again to keep
    waiting.
    """

    def __init__(self, confirmation_id: str, timeout: float) -> None:
        super().__init__(
            f"approval {confirmation_id} is still waiting for a person after {timeout:g} seconds"
        )
        self.confirmation_id = confirmation_id
        self.timeout = timeout


class ApiError(CommsError):
    """The API answered with an error.

    ``code`` is the contract's error code (``None`` only when the answer was not the API's own
    error shape, for example from a proxy). ``retry_after`` is the ``Retry-After`` header in
    seconds, when the server sent one. ``status`` is the HTTP status of the answer.

    What ``execute_when_approved`` learned by reading the approval (that the action was refused or
    declined, or that the approval expired) came with no answer of its own: its ``status`` is 0, and
    ``approval`` is the ``ApprovalResource`` that told it. For every other error ``approval`` is
    ``None``.
    """

    approval: Any = None

    def __init__(
        self,
        *,
        status: int,
        code: str | None,
        message: str,
        operation: str,
        detail: str | None = None,
        help_path: str | None = None,
        reason: str | None = None,
        limit: int | None = None,
        used: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        text = f"{code or (f'HTTP {status}' if status else 'no code')}: {message}"
        if detail:
            text += f" ({detail})"
        super().__init__(_one_line(text))
        self.status = status
        self.code = code
        self.message = message
        self.operation = operation
        self.detail = detail
        self.help_path = help_path
        self.reason = reason
        self.limit = limit
        self.used = used
        self.retry_after = retry_after


class AuthenticationError(ApiError):
    """``authentication_failed``: the key is missing, malformed, revoked or expired."""


class PermissionDeniedError(ApiError):
    """The key may not do this: a missing scope, an action only a person may take, a note this
    key did not write, or the workspace's account state."""


class NotFoundError(ApiError):
    """``resource_not_found``. Also what another workspace's resource looks like."""


class InvalidRequestError(ApiError):
    """The request is not acceptable as sent: validation, a safety rule or a customer's opt-out
    (``trust_safety_denied``), a closed reply window, an unregistered sender, or an agent claiming
    a human reply. Nothing was sent."""


class ConflictError(ApiError):
    """The request conflicts with the current state: a stale ``expected_version``, a reused
    idempotency key, a conversation a person owns, or an unverified provider connection.

    ``conversation_version_conflict`` is also what ``execute_when_approved`` raises when the
    customer wrote, or the conversation changed, before the approval was used: nothing was sent.
    Read the conversation again and prepare a new action.

    ``idempotency_conflict`` can also mean that the key's first request never finished and may have
    been sent. Look at the history first, then use a new key. Do not wait for the key to become
    free: once the service has forgotten it, the same request would run again.
    """


class IdempotencyInProgressError(ConflictError):
    """``idempotency_in_progress``: the first request with this key has not finished. The client
    asks again after a pause by itself, up to ``max_retries`` times.

    When it still says so, the first request may never finish, and it may have been sent. Look at
    the history first, then use a new key. Do not wait for the key to become free: the service
    forgets it some time after 24 hours, and the same request would then run again.
    """


class ConfirmationRequiredError(ApiError):
    """``confirmation_required``: this key needs a person's approval (or a confirmation token) for
    this action. ``reason`` says why, for an agent key. Prepare the action, then either present the
    token it returns or wait for the approval with ``execute_when_approved``."""


class ConfirmationInvalidError(ApiError):
    """``confirmation_invalid``: the token or approval is unknown, spent, expired, or was issued for
    another request or key.

    Before preparing again, read the approval (``confirmations_get``). If its ``outcome`` is
    ``executed``, the action ran: do not prepare it again. If its ``status`` is ``executed`` and its
    ``outcome`` is ``unknown`` or empty, the action may have run. ``execute_when_approved`` does
    this check itself: it raises ``ApprovalResultLostError`` for the first and
    ``ApprovalOutcomeUnknownError`` for the second. Where it raises this error, nothing ran: most
    often the approval expired before it was used, or an earlier execution was refused."""


class ApprovalPendingError(ApiError):
    """``approval_pending``: no person has decided yet. Nothing ran. Ask again after
    ``retry_after`` seconds, or let ``execute_when_approved`` wait."""


class ApprovalDeclinedError(ApiError):
    """``approval_declined``: a person declined this exact action. Final for this approval."""


class ApprovalStaleError(ApiError):
    """``approval_stale``: what the action resolves to changed after it was approved. Final for
    this approval: prepare again, and a person decides again.

    A customer who wrote meanwhile is the more common case, and a ``ConflictError`` with the code
    ``conversation_version_conflict``."""


class RateLimitError(ApiError):
    """``rate_limited``: nothing ran. The client retries after ``Retry-After``, or a second if that
    is less, by itself, within its ``max_retries`` and ``max_retry_wait``.

    The API counts requests in one-minute windows: 120 a minute per credential and 600 per
    workspace, reads included (README "Rate limits"). ``retry_after`` says how long to wait.
    """


class ApprovalQueueFullError(RateLimitError):
    """``approval_queue_full``: as many approvals wait as this key or workspace may have. Not
    retried automatically: people have to decide, or approvals have to expire, first."""


class PaymentRequiredError(ApiError):
    """``insufficient_credits``: the workspace's balance does not cover this action."""


class PlanLimitReachedError(PaymentRequiredError):
    """``plan_limit_reached``: the plan's allowance for this period is used, or the plan does
    not include the feature (an agent credential on a plan without MCP access gets ``limit`` 0).

    ``limit`` and ``used`` say how much.
    """


class MachineWritesPausedError(ApiError):
    """``machine_writes_paused``: a person pulled the workspace's AI brake. Reads still work."""


class ProviderError(ApiError):
    """``provider_failure``: the messaging provider refused the message, or gave no clear answer;
    ``message`` says when it may have been sent. Never resent by the client, and the idempotency
    key keeps this answer: read the message's status before you decide to send a new one."""


class ServiceUnavailableError(ApiError):
    """``temporarily_unavailable``: a check could not be made safely. Nothing ran; retried by
    the client."""


class InternalServerError(ApiError):
    """``internal_error``, or another server failure. A change may have been made before it: read
    what the call would have changed, and repeat it only if it was not made."""


#: The class for every code the contract names. ``tests/test_errors.py`` keeps it complete.
ERROR_CLASSES: dict[str, type[ApiError]] = {
    "authentication_failed": AuthenticationError,
    "insufficient_scope": PermissionDeniedError,
    "resource_not_found": NotFoundError,
    "validation_error": InvalidRequestError,
    "idempotency_conflict": ConflictError,
    "idempotency_in_progress": IdempotencyInProgressError,
    "confirmation_required": ConfirmationRequiredError,
    "confirmation_invalid": ConfirmationInvalidError,
    "rate_limited": RateLimitError,
    "trust_safety_denied": InvalidRequestError,
    "insufficient_credits": PaymentRequiredError,
    "provider_failure": ProviderError,
    "conversation_version_conflict": ConflictError,
    "note_version_conflict": ConflictError,
    "note_not_owned": PermissionDeniedError,
    "conversation_owned_by_human": ConflictError,
    "conversation_window_closed": InvalidRequestError,
    "sender_not_registered": InvalidRequestError,
    "provider_credentials_invalid": ConflictError,
    "account_restricted": PermissionDeniedError,
    "plan_limit_reached": PlanLimitReachedError,
    "temporarily_unavailable": ServiceUnavailableError,
    "internal_error": InternalServerError,
    "approval_pending": ApprovalPendingError,
    "approval_declined": ApprovalDeclinedError,
    "approval_stale": ApprovalStaleError,
    "approval_queue_full": ApprovalQueueFullError,
    "agent_provenance_must_be_ai": InvalidRequestError,
    "action_requires_person": PermissionDeniedError,
    "machine_writes_paused": MachineWritesPausedError,
}

_STATUS_CLASSES: dict[int, type[ApiError]] = {
    401: AuthenticationError,
    402: PaymentRequiredError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    422: InvalidRequestError,
    423: MachineWritesPausedError,
    429: RateLimitError,
    502: ProviderError,
    503: ServiceUnavailableError,
}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def error_from_response(
    response: httpx.Response, *, operation: str, retry_after: float | None
) -> ApiError:
    """The error an unsuccessful answer stands for."""
    return error_from_body(
        response.status_code, response.content, operation=operation, retry_after=retry_after
    )


def error_from_body(
    status: int, content: bytes | None, *, operation: str, retry_after: float | None
) -> ApiError:
    """As ``error_from_response``, from the status and the body (``None``: too large to read)."""
    body: Any = None
    try:
        body = json.loads(content or b"")
    except (ValueError, RecursionError):
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or not isinstance(error.get("code"), str):
        cls = _STATUS_CLASSES.get(status, InternalServerError if status >= 500 else ApiError)
        hint = " (redirects are not followed: check base_url)" if 300 <= status < 400 else ""
        return cls(
            status=status,
            code=None,
            message=f"unexpected HTTP {status} answer to {operation}{hint}",
            operation=operation,
            retry_after=retry_after,
        )
    code: str = error["code"]
    cls = ERROR_CLASSES.get(code) or _STATUS_CLASSES.get(
        status, InternalServerError if status >= 500 else ApiError
    )
    return cls(
        status=status,
        code=code,
        message=_text(error.get("message")) or code,
        operation=operation,
        detail=_text(error.get("detail")),
        help_path=_text(error.get("help_path")),
        reason=_text(error.get("reason")),
        limit=_count(error.get("limit")),
        used=_count(error.get("used")),
        retry_after=retry_after,
    )


__all__ = [
    "ERROR_CLASSES",
    "ApiError",
    "ApprovalDeclinedError",
    "ApprovalOutcomeUnknownError",
    "ApprovalPendingError",
    "ApprovalQueueFullError",
    "ApprovalResultLostError",
    "ApprovalStaleError",
    "ApprovalTimeoutError",
    "AuthenticationError",
    "CommsError",
    "ConfirmationInvalidError",
    "ConfirmationRequiredError",
    "ConflictError",
    "DeliveryTimeoutError",
    "IdempotencyInProgressError",
    "InternalServerError",
    "InvalidRequestError",
    "MachineWritesPausedError",
    "NetworkError",
    "NotFoundError",
    "PaymentRequiredError",
    "PermissionDeniedError",
    "PlanLimitReachedError",
    "ProviderError",
    "RateLimitError",
    "ResponseTooLargeError",
    "ResponseValidationError",
    "ServiceUnavailableError",
    "UnknownStateError",
    "WebhookVerificationError",
    "error_from_response",
]
