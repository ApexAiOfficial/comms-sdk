"""Checked by mypy (strict), never run: the types a caller relies on.

``warn_unused_ignores`` is on, so each ``type: ignore`` below fails the check if the SDK ever
stops refusing that mistake.
"""

from __future__ import annotations

from apexai_comms import AsyncCommsClient, CommsClient, models


def sync_usage(client: CommsClient) -> None:
    page: models.ConversationPage = client.conversations_list(status="open", limit=20)
    first: models.ConversationResource = page.items[0]
    version: int = first.version
    request = models.ConversationReplyRequest(provenance="ai", body="Hi", expected_version=version)
    prepared = client.conversations_reply_prepare(first.id, request)
    if isinstance(prepared, models.PendingApproval):
        done: models.ConfirmationExecution = client.execute_when_approved(prepared)
        reply: models.ConversationReply | None = done.reply
        del reply
    else:
        sent: models.ConversationReply = client.conversations_reply(
            first.id, request, confirmation=prepared
        )
        del sent
    senders: models.SenderPage = client.senders_list(channel="email")
    del senders
    for item in client.iter_conversations_list(channel="sms", queue="unassigned"):
        identifier: str = item.id
        del identifier
    media: bytes = client.media_get("token")
    del media

    models.ConversationReplyRequest(provenance="robot")  # type: ignore[arg-type]
    client.conversations_reply(first.id)  # type: ignore[call-arg]
    client.conversations_get()  # type: ignore[call-arg]
    client.conversations_resolve(first.id, idempotency_key="k")  # type: ignore[call-arg]
    client.conversations_list(status="opened")  # type: ignore[arg-type]
    client.iter_communications_list(channel="fax")  # type: ignore[arg-type]


async def async_usage(client: AsyncCommsClient) -> None:
    queue: models.ReplyQueue = await client.conversations_reply_queue(limit=5)
    for item in queue.items:
        context: models.ReplyContext = await client.conversations_reply_context(
            item.conversation_id
        )
        del context
    async for contact in client.iter_contacts_list(q="smith"):
        summary: models.ContactSummaryResource = contact
        del summary
