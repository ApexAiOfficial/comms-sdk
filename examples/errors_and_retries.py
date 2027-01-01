"""Branch on error codes, and tune how the client retries.

The client sends a request again by itself after rate limiting and short outages, honouring the
server's Retry-After; it never resends an action that might run twice. Everything else is an
exception whose `code` is the API's error code.

    python examples/errors_and_retries.py <conversation id>
"""

from __future__ import annotations

import sys

from apexai_comms import (
    ApiError,
    CommsClient,
    ConflictError,
    MachineWritesPausedError,
    NetworkError,
    NotFoundError,
    RateLimitError,
)


def main(conversation_id: str) -> None:
    with CommsClient(max_retries=4, max_retry_wait=30, timeout=20) as client:
        try:
            conversation = client.conversations_get(conversation_id, messages_limit=5)
            client.conversations_resolve(
                conversation_id, {"expected_version": conversation.conversation.version}
            )
            print("resolved")
        except NotFoundError:
            print("no such conversation in this workspace")
        except ConflictError as conflict:
            if conflict.code == "conversation_version_conflict":
                print("it changed since it was read: read it again and decide again")
            else:
                print("conflict:", conflict.code)
        except MachineWritesPausedError:
            print("a person paused machine writes for this workspace; reads still work")
        except RateLimitError as limited:
            if limited.code == "approval_queue_full":  # a RateLimitError, but never resent
                print("too many actions wait for a person: they have to decide some first")
            else:  # 120 requests a minute per key, 600 per workspace
                print("still rate limited; try again in", limited.retry_after, "seconds")
        except NetworkError as failed:
            if failed.kind == "connect":
                print("the request never left: nothing was done")
            else:  # a resolve is not sent again by itself: it may have happened
                print("the answer was lost: read the conversation to see whether it is resolved")
        except ApiError as error:
            print(error.code, error.message, error.help_path)


if __name__ == "__main__":
    main(sys.argv[1])
