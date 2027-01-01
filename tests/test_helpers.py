"""The helpers, on both clients: they wait, follow and work the queue, and never act unseen."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

import pytest
from conftest import UUID, FakeApi, answer, make_async_client, make_client, run
from strict_server import Answer, Fault, StrictServer, call, example, model, refusal

import apexai_comms
from apexai_comms import HandOver, Reply, Skip, WorkResult, errors, models, worker

OTHER = "00000000-0000-4000-8000-000000000002"
TELEGRAM = "telegram_business"


def unchecked(body: Any) -> Answer:
    """An answer the contract does not allow, as a newer server might give."""
    return Answer(200, json.dumps(body).encode())


def reads_only(server: StrictServer, *operations: str) -> bool:
    return {c.operation for c in server.calls} <= set(operations)


# ------------------------------------------------------------------ waiting for an approval


def _approval(status: str, **fields: Any) -> Answer:
    return Answer(200, example("confirmations_get", status=status, **fields))


@pytest.mark.parametrize("status", ["approved", "declined", "expired", "executed"])
def test_an_approval_is_followed_to_each_end(
    server: StrictServer, flavour: str, status: str
) -> None:
    pending = _approval("pending")
    server.on("confirmations_get", pending, pending, _approval(status))
    waits: list[float] = []
    decision = call(server, flavour, "wait_for_approval", UUID, waits=waits)
    assert decision.state == decision.approval.status == status
    assert decision.can_execute is (status == "approved")
    assert waits == [2.0, 3.0]
    assert reads_only(server, "confirmations_get"), "waiting must execute nothing"


def test_an_undecided_approval_times_out_and_still_waits(
    server: StrictServer, flavour: str
) -> None:
    server.on("confirmations_get", _approval("pending"))
    waits: list[float] = []
    with pytest.raises(errors.ApprovalTimeoutError) as caught:
        call(server, flavour, "wait_for_approval", UUID, timeout=100, waits=waits)
    assert caught.value.confirmation_id == UUID
    assert sum(waits) == pytest.approx(100)
    assert max(waits) <= 30
    assert reads_only(server, "confirmations_get")


def test_an_approval_state_this_sdk_does_not_know_is_not_guessed(
    server: StrictServer, flavour: str
) -> None:
    server.on("confirmations_get", unchecked(example("confirmations_get", status="postponed")))
    with pytest.raises(errors.UnknownStateError, match="postponed") as caught:
        call(server, flavour, "wait_for_approval", UUID)
    assert caught.value.state == "postponed"


@pytest.mark.parametrize(
    "options", [{"timeout": -1}, {"timeout": float("nan")}, {"poll_interval": 0}]
)
def test_a_wait_that_makes_no_sense_is_refused(
    server: StrictServer, flavour: str, options: dict[str, float]
) -> None:
    for name in ("wait_for_approval", "wait_for_delivery"):
        with pytest.raises(ValueError):
            call(server, flavour, name, UUID, **options)
    assert server.calls == []


@pytest.mark.parametrize("readable", [True, False])
def test_an_execution_that_has_begun_is_never_called_undecided(
    server: StrictServer, flavour: str, readable: bool
) -> None:
    """Its first answer was lost, and the server still says it runs when the time is up."""
    running = refusal(409, "idempotency_in_progress", retry_after="5")
    server.on("confirmations_execute", Fault("drop"), running)
    server.on(
        "confirmations_get",
        _approval("approved") if readable else refusal(404, "resource_not_found"),
    )
    with pytest.raises(errors.ApprovalOutcomeUnknownError) as caught:
        call(server, flavour, "execute_when_approved", UUID, timeout=60)
    assert caught.value.confirmation_id == UUID
    assert (caught.value.approval is not None) is readable
    assert isinstance(caught.value.__cause__, errors.IdempotencyInProgressError)
    assert server.violations == []


# ------------------------------------------------------------------ following a message


def _delivery(state: str, reason: str | None = None) -> dict[str, Any]:
    return model("ReplyDeliveryResource", state=state, reason=reason)


def _reply(**fields: Any) -> models.ConversationReply:
    sent = model("ConversationReply", delivery=_delivery("sending"), reply_id=OTHER, **fields)
    return models.ConversationReply.model_validate(sent)


def _with_event(state: str, reason: str | None = None, event_id: str = OTHER) -> Answer:
    event = model("ConversationEventResource", id=event_id, delivery=_delivery(state, reason))
    noise = model("ConversationEventResource", id=UUID, delivery=_delivery("sent"))
    return Answer(200, example("conversations_get", events=[noise, event]))


@pytest.mark.parametrize("state", ["sent", "not_delivered", "unknown"])
def test_a_reply_is_followed_to_its_own_fate(
    server: StrictServer, flavour: str, state: str
) -> None:
    server.on("conversations_get", _with_event("sending"), _with_event(state, "why"))
    report = call(server, flavour, "wait_for_delivery", _reply())
    assert (report.state, report.status, report.reason) == (state, state, "why")
    assert report.communication_id == UUID
    assert reads_only(server, "conversations_get"), "an unknown message is never sent again"
    assert server.violations == []


@pytest.mark.parametrize(
    "channel,status,state",
    [
        ("sms", "delivered", "delivered"),
        ("whatsapp", "read", "delivered"),
        ("sms", "undelivered", "not_delivered"),
        ("sms", "FAILED", "not_delivered"),
        ("email", "gate_denied", "not_delivered"),
        ("sms", "opted_out", "not_delivered"),
        ("voice", "busy", "not_delivered"),
        (TELEGRAM, "sent", "sent"),
    ],
)
def test_a_message_is_followed_by_its_id(
    server: StrictServer, flavour: str, channel: str, status: str, state: str
) -> None:
    body = example("communications_get", channel=channel, error_explanation="why")
    server.on(
        "communications_get",
        Answer(200, {**body, "status": "pending"}),
        Answer(200, {**body, "status": status}),
    )
    report = call(server, flavour, "wait_for_delivery", UUID)
    assert (report.state, report.status, report.reason) == (state, status, "why")
    assert reads_only(server, "communications_get")


def test_accepted_is_not_delivered(server: StrictServer, flavour: str) -> None:
    """An SMS that was only sent has no final state yet: it times out, and says what it saw."""
    server.on("communications_get", Answer(200, example("communications_get", status="sent")))
    with pytest.raises(errors.DeliveryTimeoutError, match="sent") as caught:
        call(server, flavour, "wait_for_delivery", UUID, timeout=30)
    assert caught.value.last == "sent"
    assert "pass the reply" not in str(caught.value), "that advice is for Telegram only"
    assert caught.value.advice == ""


def test_a_telegram_reply_followed_by_its_id_says_how_to_learn_its_end(
    server: StrictServer, flavour: str
) -> None:
    """Under the id it stays pending when nobody knows its end. That is not guessed: the error says
    where the answer is."""
    pending = example("communications_get", channel=TELEGRAM, status="PENDING")
    server.on("communications_get", Answer(200, pending))
    with pytest.raises(errors.DeliveryTimeoutError) as caught:
        call(server, flavour, "wait_for_delivery", UUID, timeout=30)
    assert caught.value.last == "PENDING"
    assert "pass the reply itself to wait_for_delivery" in str(caught.value)
    assert "conversations_get" in str(caught.value)
    assert caught.value.advice and str(caught.value).endswith(caught.value.advice)
    assert reads_only(server, "communications_get") and server.violations == []
    server.on("conversations_get", _with_event("unknown"))
    assert call(server, flavour, "wait_for_delivery", _reply()).state == "unknown"


def test_a_reply_missing_from_the_conversation_is_not_taken_for_another(
    server: StrictServer, flavour: str
) -> None:
    server.on("conversations_get", _with_event("sent", event_id=UUID))
    with pytest.raises(errors.DeliveryTimeoutError) as caught:
        call(server, flavour, "wait_for_delivery", _reply(), timeout=5)
    assert caught.value.last is None


def test_a_delivery_state_this_sdk_does_not_know_is_not_guessed(
    server: StrictServer, flavour: str
) -> None:
    server.on("communications_get", Answer(200, example("communications_get", status="parked")))
    with pytest.raises(errors.UnknownStateError, match="parked"):
        call(server, flavour, "wait_for_delivery", UUID)
    event = model("ConversationEventResource", id=OTHER, delivery=_delivery("parked"))
    server.on("conversations_get", unchecked(example("conversations_get", events=[event])))
    with pytest.raises(errors.UnknownStateError, match="parked"):
        call(server, flavour, "wait_for_delivery", _reply())


def test_an_executed_approval_is_followed_or_says_it_sent_nothing(
    server: StrictServer, flavour: str
) -> None:
    nothing = {"reply": None, "communication": None}
    message = model("CommunicationResource", status="delivered")
    done = models.ConfirmationExecution.model_validate(
        {**example("confirmations_execute"), "reply": None, "communication": message}
    )
    server.on("communications_get", Answer(200, message))
    assert call(server, flavour, "wait_for_delivery", done).state == "delivered"
    resolved = {**example("confirmations_execute"), **nothing, "action": "conversations_resolve"}
    with pytest.raises(TypeError, match="conversations_resolve sent no message"):
        call(
            server,
            flavour,
            "wait_for_delivery",
            models.ConfirmationExecution.model_validate(resolved),
        )


# ------------------------------------------------------------------ working the reply queue


def _facts(**fields: Any) -> dict[str, Any]:
    clean = {"mail_class": "PERSON", "may_be_automatic": False, "sender_check": "VERIFIED"}
    return model("EmailFactsResource", **{**clean, "other_sender": False, **fields})


def _inbound(**fields: Any) -> dict[str, Any]:
    clean = {"direction": "inbound", "body": "Where is my parcel?", "media": [], "email": None}
    gone = {"deleted_in_telegram": False, "deleted_at": None}
    return model("ConversationMessageResource", **{**clean, **gone, **fields})


def _by(provenance: str) -> dict[str, Any]:
    return _inbound(direction="outbound", provenance=provenance)


_PHOTO = _inbound(body=None, media=[model("ConversationMediaResource")])


def _conversation(
    *messages: dict[str, Any], channel: str = TELEGRAM, version: int = 4, **fields: Any
) -> dict[str, Any]:
    about = model(
        "ConversationResource",
        channel=channel,
        version=version,
        **{"identity_ambiguous": False, **fields},
    )
    return example("conversations_get", conversation=about, messages=list(messages))


def _waiting(
    server: StrictServer, conversation: dict[str, Any] | None = None, **item: Any
) -> dict[str, Any]:
    """One conversation in the queue, as the API would answer about it."""
    detail = conversation or _conversation(_inbound())
    about = detail["conversation"]
    given = {"channel": about["channel"], "version": 4, "may_reply": True, "reason": None, **item}
    server.on(
        "conversations_reply_queue", Answer(200, {"items": [model("ReplyQueueItem", **given)]})
    )
    server.on("conversations_get", Answer(200, detail))
    server.on(
        "conversations_reply_context",
        Answer(200, example("conversations_reply_context", version=4)),
    )
    return detail


def _answers(_task: worker.QueueTask) -> Reply:
    return Reply("It ships today.")


def _never(_task: worker.QueueTask) -> Reply:
    raise AssertionError("decide must not see this conversation")


def _work(server: StrictServer, flavour: str, decide: Any = _answers, **options: Any) -> WorkResult:
    (result,) = call(server, flavour, "work_reply_queue", decide, **options)
    assert server.violations == []
    assert isinstance(result, WorkResult)
    return result


def test_the_worker_replies_against_the_version_it_read(server: StrictServer, flavour: str) -> None:
    _waiting(server)
    seen: list[worker.QueueTask] = []

    def decide(task: worker.QueueTask) -> Reply:
        seen.append(task)
        return _answers(task)

    first, second = _work(server, flavour, decide), _work(server, flavour, decide)
    assert first.outcome == "replied" and first.reply is not None
    assert seen[0].channel == TELEGRAM and seen[0].context.version == 4
    assert seen[0].messages[0].body == "Where is my parcel?"
    one, two = server.called("conversations_reply")
    assert one.body == {"provenance": "ai", "body": "It ships today.", "expected_version": 4}
    # A worker that starts again repeats the key, so the customer gets one answer.
    assert one.headers["idempotency-key"] == two.headers["idempotency-key"]
    assert second.conversation_id == UUID
    assert "parcel" not in repr(seen[0]) and "ships" not in repr(Reply("It ships today."))


MAIL = [
    ({"mail_class": "AUTOMATIC"}, "automatic_email"),
    ({"may_be_automatic": True}, "may_be_automatic"),
    ({"sender_check": "UNVERIFIED"}, "sender_unverified"),
    ({"other_sender": True}, "other_sender"),
]


@pytest.mark.parametrize("facts,reason", MAIL, ids=[reason for _, reason in MAIL])
def test_a_doubtful_email_goes_to_a_person_before_any_program_answers(
    server: StrictServer, flavour: str, facts: dict[str, Any], reason: str
) -> None:
    _waiting(server, _conversation(_inbound(email=_facts(**facts)), channel="email"))
    result = _work(server, flavour, _never)
    assert (result.outcome, result.reason) == ("handed_over", reason)
    (handoff,) = server.called("conversations_handoff")
    assert handoff.body == {"owner": "human", "expected_version": 4}
    assert server.called("conversations_reply") == []


def test_an_email_an_older_server_says_too_little_about_goes_to_a_person(
    server: StrictServer, flavour: str
) -> None:
    facts = _facts()
    del facts["may_be_automatic"]
    detail = _conversation(_inbound(email=facts), channel="email")
    _waiting(server, detail)
    server.on("conversations_get", unchecked(detail))
    result = _work(server, flavour, _never)
    assert (result.outcome, result.reason) == ("handed_over", "may_be_automatic_unknown")


def test_an_email_from_a_person_with_every_fact_in_order_is_answered(
    server: StrictServer, flavour: str
) -> None:
    _waiting(server, _conversation(_inbound(email=_facts()), channel="email"))
    assert _work(server, flavour).outcome == "replied"


@pytest.mark.parametrize(
    "conversation,reason",
    [
        (_conversation(_inbound(), identity_ambiguous=True), "identity_ambiguous"),
        (_conversation(), "no_customer_message"),
        (_conversation(_inbound(deleted_in_telegram=True)), "message_deleted"),
        (_conversation(_inbound(), channel="email"), "email_facts_unknown"),
        (_conversation(_inbound(body=None)), "no_text"),
        (_conversation(_inbound(body="  ")), "no_text"),
        (_conversation(_PHOTO), "has_attachment"),
        (_conversation(_inbound(direction="outbound"), _inbound()), None),
        # What was written before the newest message, and not answered yet, counts too.
        (_conversation(_inbound(), _PHOTO), "has_attachment"),
        (_conversation(_inbound(), _by("automation"), _PHOTO), "has_attachment"),
        (_conversation(_inbound(), _by("human"), _PHOTO), None),
        (_conversation(_inbound(), {**_PHOTO, "deleted_in_telegram": True}), None),
    ],
    ids=lambda value: str(value) if isinstance(value, str) else "",
)
def test_what_a_program_should_not_answer(conversation: dict[str, Any], reason: str | None) -> None:
    detail = models.ConversationDetail.model_validate(conversation)
    assert worker.reason_for_a_person(detail) == reason


def test_a_reply_that_needs_approval_is_prepared_and_reported(
    server: StrictServer, flavour: str
) -> None:
    _waiting(server)
    server.on("conversations_reply", refusal(428, "confirmation_required", reason="agent"))
    server.on("conversations_reply_prepare", Answer(201, model("PendingApproval")))
    result = _work(server, flavour)
    assert result.outcome == "awaiting_approval"
    assert result.approval is not None and result.approval.approval.confirmation_id == UUID
    assert len(server.called("conversations_reply")) == 1
    assert server.called("confirmations_execute") == [], "only a person's yes runs it"


def test_a_key_that_confirms_its_own_sends_gets_the_confirmation_back(
    server: StrictServer, flavour: str
) -> None:
    _waiting(server)
    server.on("conversations_reply", refusal(428, "confirmation_required"))
    result = _work(server, flavour)
    assert result.outcome == "needs_confirmation" and result.confirmation is not None
    assert len(server.called("conversations_reply")) == 1


def test_handing_over_can_need_approval_too(server: StrictServer, flavour: str) -> None:
    _waiting(server)
    server.on("conversations_handoff", refusal(428, "confirmation_required"))
    result = _work(server, flavour, lambda _task: HandOver("asks for a refund"))
    assert (result.outcome, result.reason) == ("awaiting_approval", "asks for a refund")
    assert result.approval is not None


@pytest.mark.parametrize(
    "refused,outcome",
    [
        (refusal(409, "conversation_version_conflict"), "changed"),
        (refusal(422, "conversation_window_closed"), "refused"),
        (refusal(409, "conversation_owned_by_human"), "refused"),
        (refusal(403, "action_requires_person"), "refused"),
        (refusal(409, "idempotency_conflict"), "unknown"),
        (refusal(409, "idempotency_in_progress", retry_after="1"), "unknown"),
        (refusal(502, "provider_failure"), "unknown"),
        (refusal(500, "internal_error"), "unknown"),
        (Answer(201, b"<html>"), "unknown"),
        (Fault("drop"), "unknown"),
    ],
    ids=[
        "version",
        "window",
        "person",
        "person-only",
        "conflict",
        "running",
        "provider",
        "internal",
        "html",
        "lost",
    ],
)
def test_what_each_failed_reply_is_reported_as(
    server: StrictServer, flavour: str, refused: Answer | Fault, outcome: str
) -> None:
    _waiting(server)
    server.on("conversations_reply", refused)
    result = _work(server, flavour)
    assert result.outcome == outcome
    keys = {c.headers["idempotency-key"] for c in server.called("conversations_reply")}
    assert len(keys) == 1, "however often the client asked, it was one send"
    if outcome in ("refused", "unknown"):
        assert result.error is not None


@pytest.mark.parametrize(
    "status,code",
    [(401, "authentication_failed"), (403, "insufficient_scope"), (423, "machine_writes_paused")],
)
def test_what_would_stop_every_conversation_ends_the_work(
    server: StrictServer, flavour: str, status: int, code: str
) -> None:
    _waiting(server)
    server.on("conversations_reply", refusal(status, code))
    with pytest.raises(errors.ApiError, match=code):
        call(server, flavour, "work_reply_queue", _answers)


def test_a_conversation_that_may_not_be_answered_now_is_left(
    server: StrictServer, flavour: str
) -> None:
    _waiting(server, may_reply=False, reason="business_hours")
    result = _work(server, flavour, _never)
    assert (result.outcome, result.reason) == ("not_now", "business_hours")


def test_a_conversation_that_moved_on_is_not_decided_on(server: StrictServer, flavour: str) -> None:
    _waiting(server, _conversation(_inbound(), version=5))
    assert _work(server, flavour, _never).outcome == "changed"
    _waiting(server)
    moved = example("conversations_reply_context", version=5)
    server.on("conversations_reply_context", Answer(200, moved))
    assert _work(server, flavour, _never).outcome == "changed"


def test_a_skip_changes_nothing_and_a_wrong_decision_is_an_error(
    server: StrictServer, flavour: str
) -> None:
    _waiting(server)
    result = _work(server, flavour, lambda _task: Skip("waiting for stock"))
    assert (result.outcome, result.reason) == ("skipped", "waiting for stock")
    with pytest.raises(TypeError, match="decide must return"):
        _work(server, flavour, lambda _task: "It ships today.")
    with pytest.raises(ZeroDivisionError):
        _work(server, flavour, lambda _task: 1 // 0)
    assert all(c.operation.split("_")[-1] not in ("reply", "handoff") for c in server.calls)


class Enough(Exception):
    """A loop has looked as often as the test wants."""


class Looks(list[float]):
    """The waits of a loop that ends after so many looks."""

    def __init__(self, most: int) -> None:
        super().__init__()
        self._most = most

    def append(self, seconds: float) -> None:
        super().append(seconds)
        if len(self) >= self._most:
            raise Enough


def _loop(server: StrictServer, flavour: str, decide: Any, looks: int, **options: Any) -> Any:
    """The results of so many looks of one loop."""
    found: list[WorkResult] = []
    options = {"poll_interval": 30, "waits": Looks(looks), "into": found, **options}
    with pytest.raises(Enough):
        call(server, flavour, "work_reply_queue", decide, **options)
    assert server.violations == []
    return found


class Inbox:
    """One waiting customer, as the service keeps them: an accepted reply raises the version and
    the conversation stays in the queue until the reply's end is known."""

    def __init__(self, server: StrictServer, state: str) -> None:
        self.version, self.state, self.replied = 4, state, 0
        server.on("conversations_reply_queue", lambda _call: Answer(200, {"items": [self._item()]}))
        server.on("conversations_get", lambda _call: Answer(200, self._detail()))
        server.on("conversations_reply_context", lambda _call: Answer(200, self._context()))
        server.on("conversations_reply", self._accept)

    def _item(self) -> dict[str, Any]:
        given = {"version": self.version, "may_reply": True, "reason": None}
        return model("ReplyQueueItem", channel=TELEGRAM, **given)

    def _detail(self) -> dict[str, Any]:
        detail = _conversation(_inbound(), version=self.version)
        if self.replied:
            reply = model("ConversationEventResource", kind="reply", delivery=_delivery(self.state))
            later = model("ConversationEventResource", kind="assign", delivery=None)
            detail["events"] = [later, reply]
        return detail

    def _context(self) -> dict[str, Any]:
        return example("conversations_reply_context", version=self.version)

    def _accept(self, _call: Any) -> Answer:
        self.version += 1
        self.replied += 1
        return Answer(201, example("conversations_reply"))


UNSETTLED = [("sending", "reply_in_flight"), ("unknown", "last_reply_unknown")]


@pytest.mark.parametrize("state,reason", UNSETTLED)
def test_nobody_is_answered_twice_while_the_last_reply_is_unsettled(
    server: StrictServer, flavour: str, state: str, reason: str
) -> None:
    Inbox(server, state)
    looks = _loop(server, flavour, _answers, 3)
    assert [(r.outcome, r.reason) for r in looks] == [
        ("replied", None), ("not_now", reason), ("not_now", reason),
    ]  # fmt: skip
    assert len(server.called("conversations_reply")) == 1
    assert server.called("conversations_handoff") == []


@pytest.mark.parametrize("state,reason", UNSETTLED)
def test_two_runs_of_one_pass_answer_once_too(
    server: StrictServer, flavour: str, state: str, reason: str
) -> None:
    inbox = Inbox(server, state)
    assert _work(server, flavour).outcome == "replied"
    second = _work(server, flavour, _never)
    assert (second.outcome, second.reason) == ("not_now", reason)
    assert inbox.replied == 1 and server.called("conversations_handoff") == []
    # Once its end is known, the customer's next question is answered, with the same words too.
    inbox.state = "sent"
    assert _work(server, flavour).outcome == "replied"
    keys = [c.headers["idempotency-key"] for c in server.called("conversations_reply")]
    assert len(set(keys)) == 2, "the same words to a later question are another send"


@pytest.mark.parametrize(
    "event,reason",
    [
        ({"delivery": None, "reply_outcome": "pending"}, "last_reply_unknown"),
        ({"delivery": None, "reply_outcome": None}, "last_reply_unknown"),
        ({"delivery": None, "reply_outcome": "someday"}, "last_reply_unknown"),
        ({"delivery": {**_delivery("sent"), "state": "parked"}}, "last_reply_unknown"),
        ({"delivery": _delivery("sending"), "reply_outcome": "pending"}, "reply_in_flight"),
        ({"delivery": _delivery("not_delivered"), "reply_outcome": "pending"}, None),
        ({"delivery": None, "reply_outcome": "sent"}, None),
        ({"delivery": None, "reply_outcome": "failed"}, None),
        ({"delivery": None, "reply_outcome": "refused"}, None),
    ],
)
def test_only_a_known_end_settles_a_reply(event: dict[str, Any], reason: str | None) -> None:
    newest = model("ConversationEventResource", kind="reply", **event)
    older = model("ConversationEventResource", kind="reply", delivery=_delivery("unknown"))
    detail = models.ConversationDetail.model_validate(
        {**_conversation(_inbound()), "events": [newest, older]}
    )
    assert worker.reason_for_a_person(detail) == reason
    assert (reason in worker.WAIT_REASONS) is (reason is not None)


def _crowd(server: StrictServer, *may_reply: bool) -> list[str]:
    """So many customers wait, each in a conversation of their own."""
    ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(1, len(may_reply) + 1)]
    items = [
        model(
            "ReplyQueueItem",
            conversation_id=i,
            version=4,
            may_reply=may,
            reason=None if may else "autonomy_paused",
        )
        for i, may in zip(ids, may_reply, strict=True)
    ]
    server.on(
        "conversations_reply_queue",
        lambda call: Answer(200, {"items": items[: call.query["limit"]]}),
    )
    server.on("conversations_get", Answer(200, _conversation(_inbound())))
    server.on(
        "conversations_reply_context",
        Answer(200, example("conversations_reply_context", version=4)),
    )
    return ids


def test_skipped_customers_at_the_front_block_nobody(server: StrictServer, flavour: str) -> None:
    ids = _crowd(server, *[True] * 25)
    asked = iter(range(25))

    def decide(_task: worker.QueueTask) -> Reply | Skip:
        return Skip("no answer for this") if next(asked) < 20 else Reply("It ships today.")

    found = _loop(server, flavour, decide, 2, limit=20)
    assert [r.conversation_id for r in found] == ids
    assert [r.outcome for r in found] == ["skipped"] * 20 + ["replied"] * 5


def test_customers_nobody_may_answer_now_block_nobody(server: StrictServer, flavour: str) -> None:
    _crowd(server, *[False] * 20, *[True] * 5)
    found = _loop(server, flavour, _answers, 2, limit=5)
    first = [("not_now", "autonomy_paused")] * 20 + [("replied", None)] * 5
    assert [(r.outcome, r.reason) for r in found] == first + first[:20]
    # The second look reads none of them again: the queue says that nothing changed.
    assert len(server.called("conversations_get")) == 25


def test_a_customer_ruled_out_for_another_reason_is_looked_at_again(
    server: StrictServer, flavour: str
) -> None:
    looks = [
        (4, "autonomy_paused"),
        (4, "contact_blocked"),
        (5, "contact_blocked"),
        (5, "contact_blocked"),
    ]
    queues = [
        {"items": [model("ReplyQueueItem", version=v, may_reply=False, reason=why)]}
        for v, why in looks
    ]
    server.on("conversations_reply_queue", *[Answer(200, queue) for queue in queues])
    read = [Answer(200, _conversation(_inbound(), version=v)) for v in (4, 4, 5)]
    server.on("conversations_get", *read)
    found = _loop(server, flavour, _never, 4)
    assert [(r.version, r.reason) for r in found] == looks
    assert len(server.called("conversations_get")) == 3, "nothing changed before the last look"


def test_a_pass_works_no_more_than_its_limit(server: StrictServer, flavour: str) -> None:
    _crowd(server, *[True] * 8)
    assert len(call(server, flavour, "work_reply_queue", _answers, limit=3)) == 3
    assert len(server.called("conversations_reply")) == 3


def test_a_decide_that_lets_a_stop_iteration_out_is_named(
    server: StrictServer, flavour: str
) -> None:
    _waiting(server)
    with pytest.raises(RuntimeError, match="the function you passed"):
        _work(server, flavour, lambda _task: next(iter(())))


def _queue(*items: tuple[str, int]) -> Any:
    shown = [
        model("ReplyQueueItem", conversation_id=i, version=v, may_reply=True) for i, v in items
    ]
    return answer(body={"items": shown})


def _detail(version: int) -> Any:
    return answer(body=_conversation(_inbound(), version=version))


def _context(version: int) -> Any:
    return answer(body=example("conversations_reply_context", version=version))


def _passes() -> FakeApi:
    """A conversation, unchanged in the second pass, changed in the third."""
    first = [_queue((UUID, 4)), _detail(4), _context(4)]
    return FakeApi(*first, _queue((UUID, 4)), _queue((UUID, 5)), _detail(5), _context(5))


def test_a_loop_works_a_conversation_again_only_once_it_changed() -> None:
    client, sleeps = make_client(_passes())
    work = client.work_reply_queue(lambda _task: Skip("later"), poll_interval=10)
    assert [next(work).version, next(work).version] == [4, 5]
    assert sleeps == [10, 10]

    async def go() -> list[int]:
        aclient, _ = make_async_client(_passes())

        async def decide(_task: worker.QueueTask) -> Skip:
            await asyncio.sleep(0)
            return Skip("later")

        awork = aclient.work_reply_queue(decide, poll_interval=10)
        return [(await anext(awork)).version, (await anext(awork)).version]

    assert run(go()) == [4, 5]


def test_a_loop_stops_between_two_conversations() -> None:
    def script() -> FakeApi:
        return FakeApi(_queue((UUID, 4), (OTHER, 4)), _detail(4), _context(4))

    api = script()
    client, _ = make_client(api)
    stop = threading.Event()
    found = []
    for result in client.work_reply_queue(lambda _t: Skip("-"), poll_interval=60, stop=stop):
        found.append(result.conversation_id)
        stop.set()
    assert found == [UUID] and len(api.requests) == 3

    async def go() -> list[str]:
        aclient, _ = make_async_client(script())
        astop = asyncio.Event()
        seen = []
        work = aclient.work_reply_queue(lambda _t: Skip("-"), poll_interval=60, stop=astop)
        async for result in work:
            seen.append(result.conversation_id)
            astop.set()
        return seen

    assert run(go()) == [UUID]


@pytest.mark.parametrize("options", [{"limit": 0}, {"limit": 51}, {"poll_interval": 0.5}])
def test_a_queue_read_that_makes_no_sense_is_refused(
    server: StrictServer, flavour: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        call(server, flavour, "work_reply_queue", _answers, **options)
    assert server.calls == []


# ------------------------------------------------------------------ keys and limits


def test_an_idempotency_key_is_the_same_for_the_same_facts_only() -> None:
    key = apexai_comms.idempotency_key("order shipped", "A-17", 2)
    assert key == apexai_comms.idempotency_key("order shipped", "A-17", 2)
    assert key.startswith("order-shipped-") and "A-17" not in key and len(key) < 100
    others = [("order shipped", "A-1", 72), ("order shipped", "A-17"), ("order", "A-17", 2)]
    assert len({key, *(apexai_comms.idempotency_key(*o) for o in others)}) == 4
    assert apexai_comms.idempotency_key("a", "b", "c") != apexai_comms.idempotency_key("a", "b,c")
    for wrong in (("order", ""), ("order", None), ("order", True)):
        with pytest.raises(TypeError):
            apexai_comms.idempotency_key(*wrong)  # type: ignore[arg-type]
    for nothing in (("order",), ("", "A-17")):
        with pytest.raises(ValueError):
            apexai_comms.idempotency_key(*nothing)


@pytest.mark.parametrize(
    "most,found,pages", [(0, 0, 0), (1, 1, 1), (3, 3, 1), (4, 4, 2), (9, 6, 2)]
)
def test_max_items_reads_no_page_it_does_not_need(
    server: StrictServer, flavour: str, most: int, found: int, pages: int
) -> None:
    three = [model("ConversationResource") for _ in range(3)]
    first = example("conversations_list", items=three, has_more=True, next_cursor="c")
    last = example("conversations_list", items=three, has_more=False, next_cursor=None)
    server.on("conversations_list", Answer(200, first), Answer(200, last))
    items = call(server, flavour, "iter_conversations_list", max_items=most)
    assert (len(items), len(server.calls)) == (found, pages)
    with pytest.raises(ValueError, match="max_items"):
        call(server, flavour, "iter_conversations_list", max_items=-1)
