"""Following something to its end: an approval until it is decided, a message until its fate is
known. Both only read: neither executes an approval nor sends anything again."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast, get_args

from . import models
from ._base import confirmation_id_of
from ._steps import Steps, Waits, read_clock, sleep
from .errors import ApprovalTimeoutError, DeliveryTimeoutError, UnknownStateError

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
