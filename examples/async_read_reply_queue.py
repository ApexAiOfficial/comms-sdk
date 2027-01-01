"""Show who waits for an answer, reading every conversation's context at the same time.

python examples/async_read_reply_queue.py
"""

from __future__ import annotations

import asyncio

from apexai_comms import AsyncCommsClient


async def main() -> None:
    async with AsyncCommsClient() as client:
        queue = await client.conversations_reply_queue(limit=10)
        contexts = await asyncio.gather(
            *(client.conversations_reply_context(item.conversation_id) for item in queue.items)
        )
        for context in contexts:
            verdict = "may reply" if context.may_reply else f"not now: {context.reason}"
            print(context.conversation_id, context.channel, f"{len(context.turns)} turns", verdict)


if __name__ == "__main__":
    asyncio.run(main())
