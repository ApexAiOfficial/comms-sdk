"""List up to 200 open conversations, newest activity first, page by page.

    export COMMS_API_URL="https://comms.example"
    read -rs COMMS_API_KEY && export COMMS_API_KEY
    python examples/list_open_conversations.py

The second line waits for you to paste the key, and keeps it out of your shell's history.
"""

from __future__ import annotations

from apexai_comms import CommsClient


def main() -> None:
    with CommsClient() as client:  # reads COMMS_API_KEY and COMMS_API_URL
        for conversation in client.iter_conversations_list(status="open", max_items=200):
            print(conversation.id, conversation.channel, conversation.handoff, conversation.version)


if __name__ == "__main__":
    main()
