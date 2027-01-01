"""Answer a customer, waiting for a person's approval when the key needs one (asyncio).

With an agent key a reply waits for a person unless a grant the workspace set up covers it. This
program prepares the reply, says where a person approves it, and sends it only after they did.
Then it follows the message: an accepted reply is not a delivered one.

    python examples/async_reply_with_approval.py <conversation id> "The reply text"
"""

from __future__ import annotations

import asyncio
import sys

from apexai_comms import (
    ApprovalDeclinedError,
    ApprovalOutcomeUnknownError,
    ApprovalResultLostError,
    ApprovalStaleError,
    ApprovalTimeoutError,
    AsyncCommsClient,
    ConfirmationInvalidError,
    ConfirmationRequiredError,
    ConflictError,
    DeliveryTimeoutError,
    ResponseValidationError,
    models,
)


async def send(
    client: AsyncCommsClient, conversation_id: str, request: models.ConversationReplyRequest
) -> models.ConversationReply | None:
    """The accepted reply, or ``None`` after saying why there is none to follow."""
    try:
        return await client.conversations_reply(conversation_id, request)
    except ConfirmationRequiredError as needed:
        print("a person has to approve this reply:", needed.reason)
    prepared = await client.conversations_reply_prepare(conversation_id, request)
    if not isinstance(prepared, models.PendingApproval):
        print("this key confirms its own sends: see examples/reply_with_confirmation.py")
        return None
    # A path on the console's own address, where a member decides.
    print(
        "approve it in the console, at", prepared.approval.approval_url, "on your console's address"
    )
    try:
        return (await client.execute_when_approved(prepared, timeout=600)).reply
    except ApprovalDeclinedError:
        print("a person declined it: nothing was sent")
    except ConfirmationInvalidError:
        print("the approval expired or cannot be used any more: nothing was sent")
    except ApprovalStaleError:
        print("what was approved has changed: nothing was sent; read the conversation again")
    except ConflictError as conflict:
        if conflict.code != "conversation_version_conflict":
            raise
        print(
            "the customer wrote again, or the conversation changed, before the approval was used:"
        )
        print("nothing was sent; read the conversation again")
    except ApprovalTimeoutError:
        print("nobody decided yet: nothing was sent, and the approval still waits")
    except ApprovalResultLostError:
        print("it was sent, but the answer was lost: read the conversation, do not send it again")
    except ApprovalOutcomeUnknownError:
        print("it may have been sent, or may still be: read the conversation first")
    except ResponseValidationError:
        print("it was sent, but the answer cannot be read: do not send it again")
    return None


async def main(conversation_id: str, text: str) -> None:
    async with AsyncCommsClient() as client:
        context = await client.conversations_reply_context(conversation_id)
        if not context.may_reply:
            print("not now:", context.reason)
            return
        request = models.ConversationReplyRequest(
            provenance="ai", body=text, expected_version=context.version
        )
        reply = await send(client, conversation_id, request)
        if reply is None:
            return
        print("accepted:", reply.reply_id)
        try:
            report = await client.wait_for_delivery(reply, timeout=60)
        except DeliveryTimeoutError as late:
            print("still on its way:", late.last)
        else:
            print("delivery:", report.state, report.reason or "")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
