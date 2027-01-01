"""Show who waits for an answer, how many turns there are to read, and whether a program may reply.

python examples/read_reply_queue.py
"""

from __future__ import annotations

from apexai_comms import CommsClient


def main() -> None:
    with CommsClient() as client:
        for item in client.conversations_reply_queue(limit=10).items:
            context = client.conversations_reply_context(item.conversation_id)
            verdict = "may reply" if context.may_reply else f"not now: {context.reason}"
            print(item.conversation_id, item.channel, f"{len(context.turns)} turns", verdict)


if __name__ == "__main__":
    main()
