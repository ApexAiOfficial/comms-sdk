"""Hand over the waiting conversations a program should not answer, like automatic emails (asyncio).

Two programs that answer each other never stop. So before any program writes, this one looks at
what each waiting customer wrote last: an email that is or may be automatic, one from an unverified
sender, a picture or a file, or a fact the API did not give all mean that a person should look. It
changes nothing while the last reply has no known end. When there is nothing to doubt, `may_reply`
says whether a program may answer: it may not after an opt-out, for example, or a block.

    python examples/async_hand_over_doubtful_email.py
"""

from __future__ import annotations

import asyncio

from apexai_comms import AsyncCommsClient, ConfirmationRequiredError, models, worker


async def main() -> None:
    async with AsyncCommsClient() as client:
        for item in (await client.conversations_reply_queue(limit=20)).items:
            detail = await client.conversations_get(item.conversation_id, messages_limit=20)
            why = worker.reason_for_a_person(detail)
            if why in worker.WAIT_REASONS:  # the last reply has no known end yet: leave it alone
                print(item.conversation_id, "not now:", why)
                continue
            if why is None:  # nothing to doubt: what is left are the rules about the customer
                verdict = "a program may answer" if item.may_reply else f"not now: {item.reason}"
                print(item.conversation_id, verdict)
                continue
            request = models.ConversationHandoffRequest(
                owner="human", expected_version=detail.conversation.version
            )
            try:
                await client.conversations_handoff(item.conversation_id, request)
                print(item.conversation_id, "handed to a person:", why)
            except ConfirmationRequiredError:
                pending = await client.conversations_handoff_prepare(item.conversation_id, request)
                path = pending.approval.approval_url
                print(item.conversation_id, "approve at", path, "on your console's address")


if __name__ == "__main__":
    asyncio.run(main())
