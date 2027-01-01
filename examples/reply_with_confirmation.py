"""Answer a customer, and look at the prepared reply before it is sent.

It is for an integration key that was set up to confirm every send: the client prepares the reply,
you check the preview, and only then is it sent, once. With an agent key a person checks it instead,
in the console. The program then says where, and sends nothing.

    python examples/reply_with_confirmation.py <conversation id> "The reply text"
"""

from __future__ import annotations

import sys

from apexai_comms import CommsClient, models


def main(conversation_id: str, text: str) -> None:
    with CommsClient() as client:
        # Whoever runs this wrote the text, but what an agent key sends always counts as an AI's.
        agent = client.credential_get().kind == "agent"
        detail = client.conversations_get(conversation_id, messages_limit=1)
        request = models.ConversationReplyRequest(
            provenance="ai" if agent else "human",
            body=text,
            expected_version=detail.conversation.version,
        )
        prepared = client.conversations_reply_prepare(conversation_id, request)
        if not isinstance(prepared, models.ConversationReplyConfirmation):
            # A path on the console's own address, where a member decides.
            path = prepared.approval.approval_url
            print("an agent key: a person approves it, at", path, "on your console's address")
            print("not sent; examples/reply_with_approval.py waits for the approval and sends")
            return
        print("to", prepared.preview.destination, "on", prepared.preview.channel)
        if input("type yes to send: ").strip().lower() != "yes":
            print("not sent")
            return
        # The confirmation object carries the token; it is never printed.
        reply = client.conversations_reply(conversation_id, request, confirmation=prepared)
        print("accepted:", reply.reply_id)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
