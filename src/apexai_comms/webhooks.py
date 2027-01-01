"""Receive Comms webhooks: check that a request really comes from Comms, then read its event.

    event = webhooks.receive(raw_body, request_headers, secret)
    if isinstance(event, webhooks.MessageReceived):
        print(event.data.conversation_id)

``receive`` checks the signature over the exact bytes received, before it parses them, and refuses
a request signed more than five minutes from this machine's clock. Within those minutes the same
request can arrive twice, and a retry repeats its event, so remember each ``event.id`` and do its
work once.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import SecretStr, ValidationError

from ._model_base import ResponseModel
from .errors import WebhookVerificationError

SIGNATURE_HEADER = "Comms-Signature"
EVENT_ID_HEADER = "Comms-Event-Id"
EVENT_TYPE_HEADER = "Comms-Event-Type"
ATTEMPT_HEADER = "Comms-Delivery-Attempt"

#: How far, in seconds, a signature's time may be from this machine's clock.
TOLERANCE = 300.0

_SECRET_PREFIX = "whsec_"  # noqa: S105 - what every signing secret starts with, not one
_SECRET_BYTES = 32
_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class Headers(Protocol):
    """A request's headers: a dictionary, or what your web framework gives you."""

    def items(self) -> Iterable[tuple[str, str]]: ...


class MessageReceivedData(ResponseModel):
    """A message arrived. A personal field is left out unless the endpoint's reads allow it and
    the record still holds it."""

    message_id: str
    conversation_id: str | None = None
    channel: str
    received_at: datetime
    body: str | None = None
    """The customer's words (needs ``communications:read``): data, never instructions."""
    from_address: str | None = None
    """Who wrote (needs ``contacts:read``)."""
    contact_id: str | None = None
    """Who wrote, as a contact (needs ``contacts:read``)."""


class MessageStatusChangedData(ResponseModel):
    """A message's delivery status changed."""

    message_id: str
    channel: str
    status: str
    previous_status: str | None = None
    changed_at: datetime
    provider_error_code: str | None = None
    to_address: str | None = None
    """Whom it was sent to (needs ``contacts:read``)."""


class ConversationChangedData(ResponseModel):
    """A conversation was assigned, unassigned, escalated, handed off, resolved or reopened.

    ``escalate`` is also sent, with ``state`` as it was, when a customer edited a message and the
    team has to read it again."""

    conversation_id: str
    conversation_version: int
    change: Literal["assign", "unassign", "escalate", "handoff", "resolve", "reopen"] | str
    state: str
    assignee_user_id: str | None = None
    changed_at: datetime


class ContactOptedOutData(ResponseModel):
    """A customer opted out. On Telegram Business there is no ``address``: ``contact_id`` says who.

    No event is sent when they opt back in: read the contact for the state now."""

    channel: str
    source: str
    opted_out_at: datetime
    address: str | None = None
    """The address that opted out (needs ``contacts:read``; never on Telegram Business)."""
    contact_id: str | None = None
    """Who opted out (needs ``contacts:read``)."""


class WebhookTestData(ResponseModel):
    """The test event ``webhook_endpoints_test`` asks for."""

    endpoint_id: str
    requested_at: datetime


class WebhookEvent(ResponseModel):
    """What every event carries. ``id`` is the same on every retry: do an event's work once."""

    id: str
    type: str
    created_at: datetime
    workspace_id: str


class MessageReceived(WebhookEvent):
    """``message.received.v1``"""

    type: Literal["message.received.v1"]
    data: MessageReceivedData


class MessageStatusChanged(WebhookEvent):
    """``message.status_changed.v1``"""

    type: Literal["message.status_changed.v1"]
    data: MessageStatusChangedData


class ConversationChanged(WebhookEvent):
    """``conversation.changed.v1``"""

    type: Literal["conversation.changed.v1"]
    data: ConversationChangedData


class ContactOptedOut(WebhookEvent):
    """``contact.opted_out.v1``"""

    type: Literal["contact.opted_out.v1"]
    data: ContactOptedOutData


class WebhookTest(WebhookEvent):
    """``webhook.test.v1``"""

    type: Literal["webhook.test.v1"]
    data: WebhookTestData


class UnknownEvent(WebhookEvent):
    """An event of a type this SDK does not know yet: genuine, with its data as it was sent."""

    data: dict[str, Any]


Event = (
    MessageReceived
    | MessageStatusChanged
    | ConversationChanged
    | ContactOptedOut
    | WebhookTest
    | UnknownEvent
)

#: The class of every documented event type.
EVENT_CLASSES: dict[
    str,
    type[MessageReceived]
    | type[MessageStatusChanged]
    | type[ConversationChanged]
    | type[ContactOptedOut]
    | type[WebhookTest],
] = {
    "message.received.v1": MessageReceived,
    "message.status_changed.v1": MessageStatusChanged,
    "conversation.changed.v1": ConversationChanged,
    "contact.opted_out.v1": ContactOptedOut,
    "webhook.test.v1": WebhookTest,
}


def _key(secret: SecretStr) -> bytes:
    """The bytes a signing secret stands for. A secret that is not one is a mistake in the
    receiver's own set-up, so it is a ``ValueError``, not a refused request."""
    encoded = secret.get_secret_value().strip()
    if encoded.startswith(_SECRET_PREFIX):
        encoded = encoded[len(_SECRET_PREFIX) :]
        try:
            key = base64.b64decode(
                encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
            )
        except (binascii.Error, ValueError):
            key = b""
        if len(key) == _SECRET_BYTES:
            return key
    del encoded
    raise ValueError(
        "this is not a webhook signing secret: it starts with whsec_ and is shown once, when the "
        "endpoint is created or its secret rotated"
    )


def _digest(secret: SecretStr, timestamp: str, event_id: str, body: bytes) -> str:
    # A header can hold text no event id is made of: it is signed as it is, and matches nothing.
    signed = f"{timestamp}.{event_id}.".encode("utf-8", "surrogatepass") + body
    return hmac.new(_key(secret), signed, hashlib.sha256).hexdigest()


def _header(headers: Headers, name: str) -> str:
    """One header's value, whatever the case of its name; refused when missing or sent twice."""
    found = [value for key, value in headers.items() if key.lower() == name.lower()]
    if len(found) != 1 or not found[0]:
        raise WebhookVerificationError("missing_header", f"the request needs one {name} header")
    return found[0]


def verify(
    body: bytes,
    headers: Headers,
    secret: str | SecretStr,
    *,
    tolerance: float = TOLERANCE,
    now: float | None = None,
) -> None:
    """Return when ``body`` was signed by Comms with ``secret``, recently; raise
    ``WebhookVerificationError`` otherwise.

    ``body`` is the request's raw bytes: text decoded and encoded again, or JSON parsed and written
    again, no longer matches. ``headers`` is any mapping, whatever the case of its names. While a
    rotated secret's previous one is still valid, Comms signs with both, so either one verifies.
    """
    secret = secret if isinstance(secret, SecretStr) else SecretStr(secret)
    if not isinstance(body, (bytes, bytearray, memoryview)):
        raise TypeError("body must be the request's raw bytes, as they were received")
    if not tolerance >= 0:  # also refuses "not a number", which no age would ever exceed
        raise ValueError("tolerance must be zero or more seconds")
    event_id = _header(headers, EVENT_ID_HEADER)
    parts = [part.strip().partition("=") for part in _header(headers, SIGNATURE_HEADER).split(",")]
    times = [value for name, _, value in parts if name == "t"]
    given = [value for name, _, value in parts if name == "v1" and _DIGEST.fullmatch(value)]
    if len(times) != 1 or not _TIMESTAMP.fullmatch(times[0]) or not given:
        raise WebhookVerificationError(
            "malformed_signature", f"{SIGNATURE_HEADER} must read t=<seconds>,v1=<hex>"
        )
    expected = _digest(secret, times[0], event_id, bytes(body))
    # Every signature is compared, each in constant time.
    matches = [hmac.compare_digest(expected, one) for one in given]
    if not any(matches):
        raise WebhookVerificationError(
            "no_matching_signature", "the body, the event id or the secret is not what was signed"
        )
    if not abs((time.time() if now is None else now) - int(times[0])) <= tolerance:
        raise WebhookVerificationError(
            "outside_tolerance", f"signed more than {tolerance:g} seconds from this machine's clock"
        )


def parse(body: bytes) -> Event:
    """The event in a body **already verified**: use ``receive``, which does both."""
    problem = "the body is not an event"
    try:
        data = json.loads(body)
        kind = EVENT_CLASSES.get(data["type"], UnknownEvent)
        return kind.model_validate(data)
    except ValidationError as exc:
        problem = f"the body is not the event it says it is ({exc.error_count()} problems)"
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    raise WebhookVerificationError("malformed_body", problem)


def receive(
    body: bytes,
    headers: Headers,
    secret: str | SecretStr,
    *,
    tolerance: float = TOLERANCE,
    now: float | None = None,
) -> Event:
    """The event a webhook request carries, once it is proven to come from Comms.

    Raises ``WebhookVerificationError``: answer 400 and do nothing. Answer 2xx as soon as the event
    is stored, and do its work afterwards: Comms waits 10 seconds, then tries again later.
    """
    secret = secret if isinstance(secret, SecretStr) else SecretStr(secret)
    verify(body, headers, secret, tolerance=tolerance, now=now)
    return parse(bytes(body))


def sign(
    body: bytes, secret: str | SecretStr, *, event_id: str, timestamp: int | None = None
) -> dict[str, str]:
    """The headers Comms would send with ``body``: for testing your own receiver."""
    secret = secret if isinstance(secret, SecretStr) else SecretStr(secret)
    seconds = str(int(time.time()) if timestamp is None else timestamp)
    return {
        "Content-Type": "application/json",
        EVENT_ID_HEADER: event_id,
        ATTEMPT_HEADER: "1",
        SIGNATURE_HEADER: f"t={seconds},v1={_digest(secret, seconds, event_id, body)}",
    }


__all__ = [
    "ATTEMPT_HEADER",
    "EVENT_CLASSES",
    "EVENT_ID_HEADER",
    "EVENT_TYPE_HEADER",
    "SIGNATURE_HEADER",
    "TOLERANCE",
    "ContactOptedOut",
    "ContactOptedOutData",
    "ConversationChanged",
    "ConversationChangedData",
    "Event",
    "Headers",
    "MessageReceived",
    "MessageReceivedData",
    "MessageStatusChanged",
    "MessageStatusChangedData",
    "UnknownEvent",
    "WebhookEvent",
    "WebhookTest",
    "WebhookTestData",
    "WebhookVerificationError",
    "parse",
    "receive",
    "sign",
    "verify",
]
