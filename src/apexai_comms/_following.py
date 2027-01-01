"""Following something to its end: an approval until it is decided, its execution until it has run
or the server says what became of it, a message until its fate is known. Only ``follow_execution``
acts, under the approval's own idempotency key; the others only read."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Literal, cast, get_args

from . import _operations as ops
from . import models
from ._base import MIN_APPROVAL_POLL, Until, confirmation_id_of
from ._steps import Step, Steps, Waits, read_clock, sleep
from .errors import (
    ERROR_CLASSES,
    ApiError,
    ApprovalOutcomeUnknownError,
    ApprovalPendingError,
    ApprovalResultLostError,
    ApprovalTimeoutError,
    CommsError,
    ConfirmationInvalidError,
    DeliveryTimeoutError,
    IdempotencyInProgressError,
    NetworkError,
    ResponseValidationError,
    UnknownStateError,
)

ApprovalRef = str | models.PendingApproval | models.ApprovalResource
ApprovalState = Literal["approved", "declined", "expired", "executed"]
DeliveryState = Literal["delivered", "sent", "not_delivered", "unknown"]
#: What ``wait_for_delivery`` follows: a reply, an executed approval that sent something, a
#: message, or a message's id. For a Telegram Business reply, the reply: under its message's id the
#: API can go on saying ``PENDING`` when its end is unknown.
DeliveryTarget = (
    models.ConversationReply | models.ConfirmationExecution | models.CommunicationResource | str
)


@dataclass(frozen=True)
class ApprovalDecision:
    """How an approval ended.

    ``approved``: a person said yes and nothing has run yet; execute it within a few minutes.
    ``declined``: a person said no. ``expired``: nobody decided, or nobody executed it, in time.
    ``executed``: it ran already; ``approval.outcome`` says ``executed``, ``refused`` or
    ``unknown`` (it may have run: check before preparing it again).
    """

    state: ApprovalState
    approval: models.ApprovalResource

    @property
    def can_execute(self) -> bool:
        return self.state == "approved"


@dataclass(frozen=True)
class DeliveryReport:
    """What became of one message.

    ``delivered``: the channel confirmed it. ``sent``: Telegram accepted it, the last thing a
    Telegram Business reply reports. ``not_delivered``: it did not go out or did not arrive, and
    ``reason`` says why when the API does. ``unknown``: it may have reached the customer; Comms
    never sends it again by itself, and neither should you: a member marks it in the console.
    """

    state: DeliveryState
    status: str
    """The API's own word for it."""
    reason: str | None
    communication_id: str


def follow_approval(
    approval: ApprovalRef, *, timeout: float, poll_interval: float, max_poll_interval: float
) -> Steps[ApprovalDecision]:
    confirmation_id = confirmation_id_of(approval)
    now = yield read_clock
    waits = Waits(now, timeout, poll_interval, max_poll_interval)
    while True:
        current: models.ApprovalResource = yield lambda client: client.confirmations_get(
            confirmation_id
        )
        if current.status in get_args(ApprovalState):
            return ApprovalDecision(cast(ApprovalState, current.status), current)
        if current.status != "pending":
            raise UnknownStateError(f"approval {confirmation_id}", current.status)
        now = yield read_clock
        wait = waits.after(now)
        if wait is None:
            raise ApprovalTimeoutError(confirmation_id, timeout)
        yield sleep(wait)


#: While these answer, no person has decided or the first execution has not finished: ask again.
_STILL_WAITING = (ApprovalPendingError, IdempotencyInProgressError)
#: How often an approval is read after its action failed, while the server cannot say how it ended.
MAX_OUTCOME_READS = 4
#: The seconds one look at the approval gets even when the time is up: without it nobody would learn
#: what an execution did that failed at the end.
LAST_LOOK = 5.0
#: The states of an approval that was not executed and never can be any more: the error code the
#: service answers an execution with then, and what that means.
_NEVER_EXECUTED = {
    "declined": ("approval_declined", "a person declined the action: its approval says so"),
    "expired": ("confirmation_invalid", "the approval expired before it was used: nothing ran"),
}
#: The codes with which the service itself says that an execution failed and is over.
_ENDED_BY_THE_SERVICE = frozenset({"internal_error", "provider_failure"})


class Doubt(IntEnum):
    """What the attempts of one execution leave open. The worst of them counts, however it ended."""

    NONE = 0
    """None ran anything: it never left, or the service refused it."""
    ENDED = 1
    """One may have run the action, and is over: the service said so (``_ENDED_BY_THE_SERVICE``)."""
    OPEN = 2
    """One got no answer from the service, or the first execution had not finished: it may have run
    the action, and it may still do so."""


def doubt_about(failure: CommsError | None) -> Doubt:
    """The worst of the attempt that ended in ``failure`` and the earlier ones of the same call.

    ``idempotency_conflict`` is no refusal here: it is also the answer after an execution that never
    finished. Any other server error, with a code or without, may come from something in between,
    which says nothing about the service.
    """
    worst = Doubt.NONE
    while failure is not None:
        if isinstance(failure, NetworkError):
            worst = max(worst, Doubt.NONE if failure.kind == "connect" else Doubt.OPEN)
        elif isinstance(failure, ApiError):
            if failure.code in ("idempotency_in_progress", "idempotency_conflict"):
                worst = Doubt.OPEN
            elif failure.code in _ENDED_BY_THE_SERVICE:
                worst = max(worst, Doubt.ENDED)
            elif failure.status >= 500 and failure.code != "temporarily_unavailable":
                worst = Doubt.OPEN
        failure = failure.earlier
    return worst


def _next_wait(waiting: CommsError, poll_interval: float, remaining: float) -> float:
    """The server's ``Retry-After`` (or ``poll_interval``), at least ``MIN_APPROVAL_POLL`` so a
    ``Retry-After: 0`` cannot spin, and never past the deadline."""
    asked = waiting.retry_after if isinstance(waiting, ApiError) else None
    return min(max(poll_interval if asked is None else asked, MIN_APPROVAL_POLL), remaining)


def _execute(confirmation_id: str, until: Until) -> Step:
    path = {"confirmation_id": confirmation_id}
    return lambda client: client._call(
        ops.CONFIRMATIONS_EXECUTE, path=path, query={}, body=None, until=until
    )


def _look_up(confirmation_id: str, until: Until) -> Step:
    path = {"confirmation_id": confirmation_id}
    return lambda client: client._call(
        ops.CONFIRMATIONS_GET, path=path, query={}, body=None, until=until
    )


def follow_execution(
    confirmation_id: str, *, timeout: float, poll_interval: float
) -> Steps[models.ConfirmationExecution]:
    """Execute an approval once a person has given it, and raise what became of it if that fails.

    Every attempt of the whole call counts, not only the last one: an early attempt that got no
    answer may run the action after later ones were refused.
    """
    now = yield read_clock
    deadline = now + timeout
    doubt = Doubt.NONE
    while True:
        failure: CommsError
        try:
            done: models.ConfirmationExecution = yield _execute(
                confirmation_id, Until(deadline, cuts=False)
            )
        except CommsError as error:
            failure = error
        else:
            return done
        doubt = max(doubt, doubt_about(failure))
        now = yield read_clock
        if not isinstance(failure, _STILL_WAITING) or now >= deadline:
            break
        yield sleep(_next_wait(failure, poll_interval, deadline - now))
    said = failure
    if isinstance(failure, ResponseValidationError):
        pass  # the action ran, and the error says so
    elif doubt or isinstance(failure, ConfirmationInvalidError):
        said = yield from _what_became_of_it(
            confirmation_id, failure, doubt, deadline=deadline, poll_interval=poll_interval
        )
    if said is not failure:
        raise said from failure
    if isinstance(failure, ApprovalPendingError):
        raise ApprovalTimeoutError(confirmation_id, timeout) from failure
    raise failure


def _what_became_of_it(
    confirmation_id: str,
    failure: CommsError,
    doubt: Doubt,
    *,
    deadline: float,
    poll_interval: float,
) -> Steps[CommsError]:
    """The error a failed execution comes to: ``failure`` itself, or what the approval says.

    An approval that does not say it is read again after ``poll_interval`` seconds, at most
    ``MAX_OUTCOME_READS`` times in all and not after the deadline. Nobody can say then.
    """
    approval: models.ApprovalResource | None = None
    for reads_left in reversed(range(MAX_OUTCOME_READS)):
        now = yield read_clock
        until = Until(max(deadline, now + LAST_LOOK), cuts=True)
        try:
            current: models.ApprovalResource = yield _look_up(confirmation_id, until)
        except CommsError as error:
            return ApprovalOutcomeUnknownError(confirmation_id, approval, lookup_error=error)
        approval = current
        said = _what_the_approval_says(current, failure, doubt)
        if said is not None:
            return said
        now = yield read_clock
        if not reads_left or now >= deadline:
            break
        yield sleep(min(max(poll_interval, MIN_APPROVAL_POLL), deadline - now))
    return ApprovalOutcomeUnknownError(confirmation_id, approval)


def _what_the_approval_says(
    approval: models.ApprovalResource, failure: CommsError, doubt: Doubt
) -> CommsError | None:
    """The error the failed execution comes to; ``None`` while the server cannot say."""
    outcome = approval.outcome
    if outcome is None:
        if approval.status in _NEVER_EXECUTED:
            return _learned(approval, failure, *_NEVER_EXECUTED[approval.status])
        # Not used. That settles it only when no attempt can use it any more.
        unused = approval.status in ("pending", "approved")
        return failure if unused and doubt is not Doubt.OPEN else None
    if outcome == "executed":
        # Also after ``confirmation_invalid`` alone: an earlier call ran it, and whoever asks again
        # does not know that.
        return ApprovalResultLostError(approval.confirmation_id, approval)
    if outcome == "refused":
        if isinstance(failure, ConfirmationInvalidError) and doubt is Doubt.NONE:
            return failure  # it was used before this call, and nothing ran
        message = "the approved action was refused: its approval says so"
        return _learned(approval, failure, approval.outcome_code, message)
    return ApprovalOutcomeUnknownError(approval.confirmation_id, approval)


def _learned(
    approval: models.ApprovalResource, failure: CommsError, code: str | None, message: str
) -> CommsError:
    """The error of ``code``, which the approval told and no answer carried; ``failure`` itself if
    its own answer said the same."""
    if code is not None and isinstance(failure, ApiError) and failure.code == code:
        return failure
    error = ERROR_CLASSES.get(code or "", ApiError)(
        status=0, code=code, message=message, operation="confirmations_execute"
    )
    error.approval = approval
    return error


#: What to do when a Telegram Business reply that was followed by its id has no end there.
_ASK_THE_CONVERSATION = (
    "For a Telegram Business reply, this id can stay PENDING when nobody knows its end: pass the "
    "reply itself to wait_for_delivery, or read its conversation with conversations_get"
)
_NOT_DELIVERED = frozenset(
    {
        "failed",
        "undelivered",
        "gate_denied",
        "rate_limited",
        "opted_out",
        "no_answer",
        "busy",
        "canceled",
    }
)


def report_on_message(message: models.CommunicationResource) -> DeliveryReport | None:
    """A message's end, from its status; ``None`` while it has none."""
    status = message.status.lower()
    state: DeliveryState
    if status in ("delivered", "read"):
        state = "delivered"
    elif status in _NOT_DELIVERED:
        state = "not_delivered"
    elif status == "sent" and message.channel == "telegram_business":
        state = "sent"  # Telegram reports nothing after it
    elif status in ("pending", "sent"):
        return None
    else:
        raise UnknownStateError(f"message {message.id}", message.status)
    reason = message.error_explanation or message.error_code or message.gate_reason_code
    return DeliveryReport(state, message.status, reason, message.id)


def report_on_reply(
    delivery: models.ReplyDeliveryResource, communication_id: str
) -> DeliveryReport | None:
    """A Telegram Business reply's end, from its delivery; ``None`` while it is being sent."""
    if delivery.state == "sending":
        return None
    if delivery.state not in get_args(DeliveryState):
        raise UnknownStateError(f"message {communication_id}", delivery.state)
    return DeliveryReport(
        cast(DeliveryState, delivery.state), delivery.state, delivery.reason, communication_id
    )


def _what_to_follow(target: DeliveryTarget) -> tuple[str, models.ConversationReply | None]:
    """The message's id and, for a reply whose conversation reports its delivery, the reply."""
    if isinstance(target, models.ConfirmationExecution):
        sent = target.reply or target.communication
        if sent is None:
            raise TypeError(f"{target.action} sent no message: there is no delivery to follow")
        target = sent
    if isinstance(target, models.ConversationReply):
        return target.communication.id, target if target.delivery is not None else None
    if isinstance(target, models.CommunicationResource):
        return target.id, None
    if isinstance(target, str) and target:
        return target, None
    raise TypeError("pass a reply, an executed approval, a message or a message's id")


def follow_delivery(
    target: DeliveryTarget, *, timeout: float, poll_interval: float, max_poll_interval: float
) -> Steps[DeliveryReport]:
    message_id, reply = _what_to_follow(target)
    now = yield read_clock
    waits = Waits(now, timeout, poll_interval, max_poll_interval)
    last: str | None = None
    advice = ""
    while True:
        report: DeliveryReport | None = None
        if reply is not None:
            detail: models.ConversationDetail = yield lambda client: client.conversations_get(
                reply.conversation.id, messages_limit=1
            )
            for event in detail.events:
                if event.id == reply.reply_id and event.delivery is not None:
                    last = event.delivery.state
                    report = report_on_reply(event.delivery, message_id)
        else:
            message: models.CommunicationResource = yield lambda client: client.communications_get(
                message_id
            )
            last = message.status
            advice = _ASK_THE_CONVERSATION if message.channel == "telegram_business" else ""
            report = report_on_message(message)
        if report is not None:
            return report
        now = yield read_clock
        wait = waits.after(now)
        if wait is None:
            raise DeliveryTimeoutError(f"message {message_id}", timeout, last, advice)
        yield sleep(wait)
