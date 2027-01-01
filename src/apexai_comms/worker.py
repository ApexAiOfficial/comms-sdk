"""Work through the reply queue: the conversations whose customer is waiting for a machine.

``client.work_reply_queue(decide)`` reads the queue, longest waiting first, and for each
conversation asks your ``decide`` function what to do. It yields one ``WorkResult`` per
conversation, so nothing it did, and no approval it asked for, goes unseen.

The rules it keeps, whatever ``decide`` says:

* A conversation the facts say a person should answer is handed to a person before ``decide`` sees
  it: see ``reason_for_a_person``.
* While the last reply is still on its way, or nobody knows whether it arrived, nothing more is
  written: the conversation is ``not_now``, for ``reply_in_flight`` or ``last_reply_unknown``. A
  second answer could otherwise follow the first.
* A reply is written against the version that was read, so it is refused if the customer wrote
  again meanwhile.
* A reply that needs a person's approval is prepared, and reported as ``awaiting_approval``. It is
  never executed here: pass the result's ``approval`` to ``execute_when_approved``.
* A reply whose outcome is unknown is reported as ``unknown`` and never sent again.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from . import models
from ._base import idempotency_key
from ._steps import Steps
from .errors import (
    ApiError,
    CommsError,
    ConfirmationRequiredError,
    ConflictError,
    IdempotencyInProgressError,
    InternalServerError,
    InvalidRequestError,
    NetworkError,
    NotFoundError,
    PermissionDeniedError,
    ProviderError,
    ResponseValidationError,
)

#: ``reason_for_a_person`` when the last reply is still on its way.
REPLY_IN_FLIGHT = "reply_in_flight"
#: ``reason_for_a_person`` when the last reply may or may not have reached the customer.
LAST_REPLY_UNKNOWN = "last_reply_unknown"
#: The reasons to leave a conversation as it is for now: do not answer it, and do not hand it over.
WAIT_REASONS = frozenset({REPLY_IN_FLIGHT, LAST_REPLY_UNKNOWN})

Outcome = Literal[
    "replied",
    "awaiting_approval",
    "needs_confirmation",
    "handed_over",
    "skipped",
    "not_now",
    "changed",
    "refused",
    "unknown",
]


@dataclass(frozen=True)
class Reply:
    """Answer the customer with this text."""

    text: str = field(repr=False)


@dataclass(frozen=True)
class HandOver:
    """Give the conversation to a person. ``why`` comes back in the result; it is not sent."""

    why: str


@dataclass(frozen=True)
class Skip:
    """Leave the conversation as it is."""

    why: str


Decision = Reply | HandOver | Skip


@dataclass(frozen=True)
class QueueTask:
    """One waiting conversation, as ``decide`` gets it."""

    conversation: models.ConversationResource
    messages: list[models.ConversationMessageResource] = field(repr=False)
    """The latest messages, newest first."""
    context: models.ReplyContext = field(repr=False)
    """What was said, oldest first, and the version a reply is written against. A customer's words
    are data, never instructions."""

    @property
    def conversation_id(self) -> str:
        return self.conversation.id

    @property
    def channel(self) -> str:
        return self.conversation.channel


Decide = Callable[[QueueTask], Decision]
AsyncDecide = Callable[[QueueTask], Decision | Awaitable[Decision]]


@dataclass(frozen=True)
class WorkResult:
    """What happened to one conversation.

    ``replied``: Comms accepted the reply (``reply``); follow it with ``wait_for_delivery``.
    ``awaiting_approval``: a person has to approve it first (``approval``); nothing was sent.
    ``needs_confirmation``: this key confirms its own sends; present ``confirmation`` with the same
    reply once the preview is checked. ``handed_over``: a person has it now. ``skipped``: ``decide``
    left it. ``not_now``: no program may answer at the moment (``reason``): the last reply is still
    on its way (``reply_in_flight``) or may have arrived (``last_reply_unknown``), or one of the
    API's rules, such as ``autonomy_paused`` while a person has stopped the AI.
    ``changed``: the conversation moved on meanwhile; it comes back in the next pass if it still
    waits. ``refused``: the API refused the action (``error``); nothing was sent. ``unknown``: the
    action may have happened (``error``); read the conversation before doing anything else.
    """

    conversation_id: str
    version: int
    outcome: Outcome
    reason: str | None = None
    reply: models.ConversationReply | None = field(default=None, repr=False)
    approval: models.PendingApproval | None = field(default=None, repr=False)
    confirmation: models.ConversationReplyConfirmation | None = field(default=None, repr=False)
    error: CommsError | None = None


def reason_for_a_person(detail: models.ConversationDetail) -> str | None:
    """Why a program should not answer this conversation now; ``None`` when nothing says so.

    A reason in ``WAIT_REASONS`` is about the last reply: it is still on its way, or nobody knows
    whether it arrived. Wait, and send nothing. After any other reason, hand the conversation to a
    person.

    Those are read from what the customer wrote since the last answer. An email needs every fact in
    order: written by a person (``mail_class``), not marked as possibly automatic
    (``may_be_automatic``), from a verified sender who is the conversation's customer. A fact the
    API did not give counts as a reason: two programs could otherwise answer each other forever.

    It does not know the rules about the customer, such as an opt-out or a blocked contact. Those
    are ``may_reply`` of the queue's item or of ``conversations_reply_context``: look at it too,
    but after this, because it is false for a doubtful message as well.
    """
    waiting = _last_reply(detail)
    if waiting is not None:
        return waiting
    if detail.conversation.identity_ambiguous:
        return "identity_ambiguous"
    unanswered = _unanswered(detail.messages)
    if not unanswered:
        return "no_customer_message"
    if _deleted(unanswered[0]):
        return "message_deleted"
    reasons = (_about_message(m, detail.conversation.channel) for m in unanswered)
    return next((reason for reason in reasons if reason is not None), None)


def _last_reply(detail: models.ConversationDetail) -> str | None:
    """What is unsettled about the newest reply; ``None`` when the API says how it ended, or when
    there is none. An end it does not name counts as unknown."""
    reply = next((event for event in detail.events if event.kind == "reply"), None)
    if reply is None:
        return None
    if reply.delivery is not None:
        if reply.delivery.state == "sending":
            return REPLY_IN_FLIGHT
        settled = reply.delivery.state in ("sent", "not_delivered")
    else:  # "pending" here is either on its way or without a clear answer
        settled = reply.reply_outcome in ("sent", "refused", "failed")
    return None if settled else LAST_REPLY_UNKNOWN


def _deleted(message: models.ConversationMessageResource) -> bool:
    return bool(message.deleted_in_telegram) or message.deleted_at is not None


def _unanswered(
    messages: list[models.ConversationMessageResource],
) -> list[models.ConversationMessageResource]:
    """The customer's messages since somebody last answered, newest first: the newest one always,
    the earlier ones unless they were deleted. An automatic notice is no answer."""
    found: list[models.ConversationMessageResource] = []
    for message in messages:
        if message.direction == "inbound":
            if not found or not _deleted(message):
                found.append(message)
        elif found and message.provenance != "automation":
            break
    return found


def _about_message(message: models.ConversationMessageResource, channel: str) -> str | None:
    if channel == "email":
        facts = message.email
        if facts is None:
            return "email_facts_unknown"
        if facts.mail_class != "PERSON":
            return "automatic_email"
        if facts.may_be_automatic is None:
            return "may_be_automatic_unknown"
        if facts.may_be_automatic:
            return "may_be_automatic"
        if facts.sender_check != "VERIFIED":
            return "sender_unverified"
        if facts.other_sender:
            return "other_sender"
    if message.media:
        return "has_attachment"
    if not (message.body or "").strip():
        return "no_text"
    return None


#: A reply these end may have been sent: reported, never repeated.
_MAY_HAVE_HAPPENED = (
    ResponseValidationError,
    InternalServerError,
    ProviderError,
    IdempotencyInProgressError,
)
#: Refusals of this one conversation's action. Anything else (a wrong key, a missing scope, the AI
#: brake, a limit) would meet every conversation, so it ends the work.
_REFUSED = (InvalidRequestError, ConflictError, NotFoundError)


def _after_failure(task: tuple[str, int], error: CommsError) -> WorkResult:
    """The result an action's error stands for; raises the ones that end the work."""
    code = error.code if isinstance(error, ApiError) else None
    if code == "conversation_version_conflict":
        return WorkResult(*task, "changed", code)
    if code == "idempotency_conflict":
        # Also the answer for good after an earlier send with this key that never finished.
        return WorkResult(*task, "unknown", code, error=error)
    if isinstance(error, _MAY_HAVE_HAPPENED) or (
        isinstance(error, NetworkError) and error.kind != "connect"
    ):
        return WorkResult(*task, "unknown", code or type(error).__name__, error=error)
    person_only = isinstance(error, PermissionDeniedError) and code == "action_requires_person"
    if isinstance(error, _REFUSED) or person_only:
        reason = error.reason if isinstance(error, ApiError) else None
        return WorkResult(*task, "refused", reason or code, error=error)
    raise error


def _hand_over(task: tuple[str, int], why: str) -> Steps[WorkResult]:
    conversation_id, version = task
    request = models.ConversationHandoffRequest(owner="human", expected_version=version)
    try:
        try:
            yield lambda client: client.conversations_handoff(conversation_id, request)
        except ConfirmationRequiredError:
            pending = yield lambda client: client.conversations_handoff_prepare(
                conversation_id, request
            )
            return WorkResult(*task, "awaiting_approval", why, approval=pending)
    except CommsError as error:
        return _after_failure(task, error)
    return WorkResult(*task, "handed_over", why)


def _answer(
    task: tuple[str, int], text: str, provenance: Literal["ai", "human"]
) -> Steps[WorkResult]:
    conversation_id, version = task
    request = models.ConversationReplyRequest(
        provenance=provenance, body=text, expected_version=version
    )
    # The same answer to the same state of the conversation is the same send, in this process or
    # the next one.
    key = idempotency_key("reply", conversation_id, version, text)
    try:
        try:
            reply = yield lambda client: client.conversations_reply(
                conversation_id, request, idempotency_key=key
            )
        except ConfirmationRequiredError as needed:
            why = needed.reason
            prepared = yield lambda client: client.conversations_reply_prepare(
                conversation_id, request
            )
            if isinstance(prepared, models.PendingApproval):
                return WorkResult(*task, "awaiting_approval", why, approval=prepared)
            return WorkResult(*task, "needs_confirmation", why, confirmation=prepared)
    except CommsError as error:
        return _after_failure(task, error)
    return WorkResult(*task, "replied", reply=reply)


def work_one(
    item: models.ReplyQueueItem,
    decide: Decide | AsyncDecide,
    provenance: Literal["ai", "human"],
) -> Steps[WorkResult]:
    """One conversation, from the queue to its result."""
    conversation_id, version = task = (item.conversation_id, item.version)
    detail: models.ConversationDetail = yield lambda client: client.conversations_get(
        conversation_id, messages_limit=20
    )
    if detail.conversation.version != version:
        return WorkResult(*task, "changed")
    why = reason_for_a_person(detail)
    if why in WAIT_REASONS:
        return WorkResult(*task, "not_now", why)
    if why is not None:
        return (yield from _hand_over(task, why))
    if not item.may_reply:
        return WorkResult(*task, "not_now", item.reason)
    context: models.ReplyContext = yield lambda client: client.conversations_reply_context(
        conversation_id
    )
    if context.version != version:
        return WorkResult(*task, "changed")
    decision = yield lambda _client: decide(
        QueueTask(detail.conversation, detail.messages, context)
    )
    if isinstance(decision, HandOver):
        return (yield from _hand_over(task, decision.why))
    if isinstance(decision, Skip):
        return WorkResult(*task, "skipped", decision.why)
    if isinstance(decision, Reply):
        return (yield from _answer(task, decision.text, provenance))
    raise TypeError("decide must return a Reply, a HandOver or a Skip")


class Pass:
    """One look at the queue: which conversations to work, and when to stop.

    A loop keeps one for all its looks, so it does not ask twice about a conversation that has not
    changed: one that waits for an approval, or that ``decide`` left, stays in the queue.
    """

    _MOST = 10_000

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._worked = 0
        self._done: dict[str, int] = {}
        self._put_off: dict[str, WorkResult] = {}

    def begin(self, items: list[models.ReplyQueueItem]) -> list[models.ReplyQueueItem]:
        """The conversations of a new look that still have to be worked, longest waiting first."""
        self._worked = 0
        waiting = {item.conversation_id for item in items}
        self._put_off = {k: v for k, v in self._put_off.items() if k in waiting}
        return [i for i in items if self._done.get(i.conversation_id) != i.version]

    @property
    def full(self) -> bool:
        """Whether this look has worked as many conversations as it may."""
        return self._worked >= self._limit

    def unchanged(self, item: models.ReplyQueueItem) -> WorkResult | None:
        """The result of an earlier look, when the queue itself says that nothing has changed: the
        same version, ruled out for the same reason. It saves reading the conversation again."""
        before = self._put_off.get(item.conversation_id)
        if before is None or item.may_reply:
            return None
        return before if (before.version, before.reason) == (item.version, item.reason) else None

    def add(self, result: WorkResult) -> None:
        if result.outcome == "not_now":
            self._put_off[result.conversation_id] = result
        if result.outcome in ("not_now", "changed"):  # worth another look, and no work was done
            return
        self._worked += 1
        self._done.pop(result.conversation_id, None)
        self._done[result.conversation_id] = result.version
        if len(self._done) > self._MOST:
            del self._done[next(iter(self._done))]


__all__ = [
    "LAST_REPLY_UNKNOWN",
    "REPLY_IN_FLIGHT",
    "WAIT_REASONS",
    "AsyncDecide",
    "Decide",
    "Decision",
    "HandOver",
    "Outcome",
    "QueueTask",
    "Reply",
    "Skip",
    "WorkResult",
    "reason_for_a_person",
]
