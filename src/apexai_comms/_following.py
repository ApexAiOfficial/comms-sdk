"""Following something to its end: an approval until it is decided, its failed execution until the
server says what became of it, a message until its fate is known. All three only read: none executes
an approval or sends anything again."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast, get_args

from . import models
from ._base import MIN_APPROVAL_POLL, confirmation_id_of
from ._steps import Steps, Waits, read_clock, sleep
from .errors import (
    ERROR_CLASSES,
    ApiError,
    ApprovalOutcomeUnknownError,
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


#: How often an approval is read after its action failed, while the server cannot say how it ended.
MAX_OUTCOME_READS = 4
#: The states of an approval that nothing has used: its action never began.
_UNUSED = frozenset({"pending", "approved", "declined", "expired"})


def _may_have_run(failure: CommsError | None) -> bool:
    """Whether the execution that ended in ``failure``, or an earlier attempt of the same call, may
    have run the action.

    It may not have when the request never left, or the server refused it. ``idempotency_conflict``
    is no such refusal: it is also the answer after an execution that never finished.
    """
    while failure is not None:
        if isinstance(failure, NetworkError):
            doubtful = failure.kind != "connect"
        elif isinstance(failure, ApiError):
            doubtful = failure.code in ("idempotency_in_progress", "idempotency_conflict") or (
                failure.status >= 500 and failure.code != "temporarily_unavailable"
            )
        else:
            doubtful = False
        if doubtful:
            return True
        failure = failure.earlier
    return False


def leaves_the_outcome_open(failure: CommsError, *, begun: bool) -> bool:
    """Whether only the approval can say what this failed execution did. ``begun``: the server said
    just before that an execution was running.

    Never for an answer that could not be read: the action ran, and the error says so.
    """
    if isinstance(failure, ResponseValidationError):
        return False
    return begun or isinstance(failure, ConfirmationInvalidError) or _may_have_run(failure)


def _what_the_approval_says(
    approval: models.ApprovalResource, failure: CommsError
) -> CommsError | None:
    """The error the failed execution comes to; ``None`` while the server cannot say."""
    outcome = approval.outcome
    if outcome is None:
        # A running execution holds its key a moment before it uses the approval.
        unused = approval.status in _UNUSED and not isinstance(failure, IdempotencyInProgressError)
        return failure if unused else None
    if outcome in ("executed", "refused"):
        if isinstance(failure, ConfirmationInvalidError) and not _may_have_run(failure):
            return failure  # it was used before this call, and the server said so
        if outcome == "executed":
            return ApprovalResultLostError(approval.confirmation_id, approval)
        code = approval.outcome_code
        if isinstance(failure, ApiError) and failure.code == code:
            return failure
        return ERROR_CLASSES.get(code or "", ApiError)(
            status=200,
            code=code,
            message="the approved action was refused: its approval says so",
            operation="confirmations_execute",
        )
    return ApprovalOutcomeUnknownError(approval.confirmation_id, approval)


def follow_failed_execution(
    confirmation_id: str, failure: CommsError, *, deadline: float, poll_interval: float
) -> Steps[CommsError]:
    """The error to raise for an execution that failed and may have run: ``failure`` itself, or what
    the approval says became of it.

    An approval that is used and has no outcome yet is read again after ``poll_interval`` seconds,
    at most ``MAX_OUTCOME_READS`` times in all and never past the deadline. Nobody can say then.
    """
    approval: models.ApprovalResource | None = None
    for reads_left in reversed(range(MAX_OUTCOME_READS)):
        try:
            current: models.ApprovalResource = yield lambda client: client.confirmations_get(
                confirmation_id
            )
        except CommsError:
            break
        approval = current
        said = _what_the_approval_says(current, failure)
        if said is not None:
            return said
        now = yield read_clock
        if not reads_left or now >= deadline:
            break
        yield sleep(min(max(poll_interval, MIN_APPROVAL_POLL), deadline - now))
    return ApprovalOutcomeUnknownError(confirmation_id, approval)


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
