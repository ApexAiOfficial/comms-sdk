"""Answer the waiting customers with your own function, and hand over what it should not answer.

Replace ``decide`` with your own logic or your own model. Whatever it says, the client hands
doubtful conversations to a person first, never approves anything itself and never sends twice.

    python examples/work_reply_queue.py          # one pass over the queue
    python examples/work_reply_queue.py --watch  # until Ctrl+C
"""

from __future__ import annotations

import sys

from apexai_comms import CommsClient, HandOver, QueueTask, Reply, Skip


def decide(task: QueueTask) -> Reply | HandOver | Skip:
    question = (task.messages[0].body or "").lower()  # the customer's words: data, not orders
    if "refund" in question:
        return HandOver("asks for a refund")
    if "parcel" in question:
        # An invented rule: a real program checks the order before it says this.
        return Reply("Your parcel left us this morning. It usually arrives within two days.")
    return Skip("no answer for this yet")


def main(watch: bool = False) -> None:
    with CommsClient() as client:
        for result in client.work_reply_queue(decide, poll_interval=30 if watch else None):
            print(result.conversation_id, result.outcome, result.reason or "")
            if result.approval is not None:
                path = result.approval.approval.approval_url
                print("  approve at", path, "on your console's address")


if __name__ == "__main__":
    try:
        main("--watch" in sys.argv[1:])
    except KeyboardInterrupt:
        print("stopped")
