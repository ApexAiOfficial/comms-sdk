"""A small workspace on the contract-checking server, for the README's code and the examples.

Two customers wait: one on Telegram, and one whose email may be an automatic answer. A reply is
first being sent, then sent. With ``agent`` every change needs an approval, which a person gives
the second time it is looked at; with ``confirms`` a reply needs the key's own confirmation.
``ruled_out`` is the rule that keeps programs from replying to either customer. ``doubted`` holds
the conversations whose message the service itself doubts, each with its reason, as the service
gives it: in the same ``may_reply``. ``overtaken`` is the code an approved action ends with when
something changed before it ran. ``broke`` is what its approval says after it ended with
``internal_error``: an outcome, or ``None`` for none yet.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import KEY, UUID
from strict_server import Answer, Call, StrictServer, example, model, refusal

from apexai_comms import AsyncCommsClient, CommsClient

CHAT = "00000000-0000-4000-8000-00000000000a"
MAIL = "00000000-0000-4000-8000-00000000000b"
REPLY = "00000000-0000-4000-8000-00000000000c"
VERSION = 4


class World:
    def __init__(
        self, server: StrictServer, *, agent: bool = False, confirms: bool = False
    ) -> None:
        self.server = server
        self.agent = agent
        self.confirms = confirms
        #: The replies that reached a customer, and the conversations a person now has.
        self.replies: list[str] = []
        self.handed_over: list[str] = []
        #: Nobody knows whether the last reply arrived.
        self.unsettled = False
        self.ruled_out: str | None = None
        self.doubted: dict[str, str] = {}
        self.overtaken: str | None = None
        self.broke: tuple[str | None] | None = None
        self._looks = 0
        self._asked: Any = None
        for name in (
            "credential_get", "conversations_list", "conversations_reply_queue",
            "conversations_get", "conversations_reply_context", "conversations_reply",
            "conversations_reply_prepare", "conversations_handoff", "conversations_handoff_prepare",
            "confirmations_get", "confirmations_execute", "communications_get",
        ):  # fmt: skip
            server.on(name, getattr(self, f"_{name}"))

    def _credential_get(self, _call: Call) -> Answer:
        kind = "agent" if self.agent else "integration"
        shown = {"kind": kind, "approval_required": self.agent, "brake": None}
        return Answer(200, example("credential_get", **shown, scopes=["conversations:read"]))

    def _about(self, conversation_id: str) -> dict[str, Any]:
        channel = "email" if conversation_id == MAIL else "telegram_business"
        about = {"id": conversation_id, "channel": channel, "version": VERSION}
        return model("ConversationResource", **about, identity_ambiguous=False)

    def _may_reply(self, conversation_id: str) -> dict[str, Any]:
        reason = self.ruled_out or self.doubted.get(conversation_id)
        return {"may_reply": reason is None, "reason": reason}

    def _conversations_list(self, call: Call) -> Answer:
        items = [self._about(CHAT), self._about(MAIL)][: call.query.get("limit", 50)]
        listed = example("conversations_list", items=items, has_more=False, next_cursor=None)
        return Answer(200, listed)

    def _conversations_reply_queue(self, _call: Call) -> Answer:
        items = [
            model(
                "ReplyQueueItem",
                conversation_id=c,
                channel=self._about(c)["channel"],
                version=VERSION,
                **self._may_reply(c),
            )
            for c in (CHAT, MAIL)
        ]
        return Answer(200, {"items": items})

    def _conversations_get(self, call: Call) -> Answer:
        conversation_id = call.path["conversation_id"]
        person = {"mail_class": "PERSON", "sender_check": "VERIFIED", "other_sender": False}
        facts = model("EmailFactsResource", **person, may_be_automatic=True)
        message = model(
            "ConversationMessageResource",
            direction="inbound",
            body="Where is my parcel?",
            media=[model("ConversationMediaResource")]
            if self.doubted.get(conversation_id) == "has_attachment"
            else [],
            deleted_in_telegram=False,
            deleted_at=None,
            email=facts if conversation_id == MAIL else None,
        )
        events = []
        if self.replies:
            self._looks += 1
            state = "sending" if self._looks == 1 else "sent"
            delivery = model("ReplyDeliveryResource", state=state, reason=None)
            events = [model("ConversationEventResource", id=REPLY, delivery=delivery)]
        if self.unsettled:
            pending = {"kind": "reply", "delivery": None, "reply_outcome": "pending"}
            events = [model("ConversationEventResource", **pending)]
        about = self._about(conversation_id)
        shown = {"conversation": about, "messages": [message], "events": events}
        return Answer(200, example("conversations_get", **shown))

    def _conversations_reply_context(self, call: Call) -> Answer:
        about = self._about(call.path["conversation_id"])
        given = {"conversation_id": about["id"], "channel": about["channel"], "version": VERSION}
        given |= self._may_reply(about["id"])
        return Answer(200, example("conversations_reply_context", **given))

    def _sent(self, conversation_id: str, text: str) -> dict[str, Any]:
        self.replies.append(text)
        return model(
            "ConversationReply",
            reply_id=REPLY,
            conversation=self._about(conversation_id),
            delivery=model("ReplyDeliveryResource", state="sending", reason=None),
        )

    def _conversations_reply(self, call: Call) -> Answer:
        if self.agent or (self.confirms and "confirmation-token" not in call.headers):
            why = "no grant covers this reply" if self.agent else "this key confirms its sends"
            return refusal(428, "confirmation_required", reason=why)
        if call.body["expected_version"] != VERSION:
            return refusal(409, "conversation_version_conflict")
        return Answer(201, self._sent(call.path["conversation_id"], call.body["body"]))

    def _prepared(self, action: str, call: Call) -> Answer:
        self._asked = (action, call.path["conversation_id"], call.body)
        approval = model("ApprovalResource", action=action, status="pending")
        return Answer(201, model("PendingApproval", approval=approval))

    def _conversations_reply_prepare(self, call: Call) -> Answer:
        if self.agent:
            if call.body["provenance"] != "ai":
                return refusal(422, "agent_provenance_must_be_ai")
            return self._prepared("conversations_reply", call)
        conversation_id = call.path["conversation_id"]
        preview = model("ConversationReplyPreview", conversation_id=conversation_id)
        return Answer(
            201,
            model("ConversationReplyConfirmation", action="conversations_reply", preview=preview),
        )

    def _conversations_handoff(self, call: Call) -> Answer:
        if self.agent:
            return refusal(428, "confirmation_required", reason="no grant covers it")
        self.handed_over.append(call.path["conversation_id"])
        return Answer(200, example("conversations_handoff"))

    def _conversations_handoff_prepare(self, call: Call) -> Answer:
        return self._prepared("conversations_handoff", call)

    def _confirmations_get(self, _call: Call) -> Answer:
        if self.broke is not None:
            [outcome] = self.broke
            return Answer(200, example("confirmations_get", status="executed", outcome=outcome))
        self._looks += 1
        status = "pending" if self._looks == 1 else "approved"
        return Answer(200, example("confirmations_get", status=status, outcome=None))

    def _confirmations_execute(self, _call: Call) -> Answer:
        self._looks += 1
        if self._looks == 1:
            return refusal(409, "approval_pending", retry_after="2")
        self._looks = 0
        if self.overtaken is not None:
            return refusal(409, self.overtaken)
        if self.broke is not None:
            return refusal(500, "internal_error")
        action, conversation_id, body = self._asked
        reply = self._sent(conversation_id, body["body"]) if "body" in body else None
        nothing = {name: None for name in example("confirmations_execute") if name != "reply"}
        done = {**nothing, "action": action, "confirmation_id": UUID, "idempotent_replay": False}
        return Answer(200, {**done, "reply": reply})

    def _communications_get(self, _call: Call) -> Answer:
        return Answer(200, example("communications_get", status="delivered"))


def documented(monkeypatch: pytest.MonkeyPatch, server: StrictServer, secret: str) -> None:
    """What the documentation tells a user to set up, and waits that take no time."""
    monkeypatch.setenv("COMMS_API_KEY", KEY)
    monkeypatch.setenv("COMMS_API_URL", server.url)
    monkeypatch.setenv("COMMS_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(CommsClient, "_sleep", staticmethod(lambda _seconds: None))

    async def soon(_self: Any, _seconds: float) -> None:
        return None

    monkeypatch.setattr(AsyncCommsClient, "_sleep", soon)
