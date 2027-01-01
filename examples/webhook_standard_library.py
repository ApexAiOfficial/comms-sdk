"""Receive Comms webhooks with nothing but Python's standard library.

    read -rs COMMS_WEBHOOK_SECRET && export COMMS_WEBHOOK_SECRET
    python examples/webhook_standard_library.py

The first line waits for you to paste the secret, and keeps it out of your shell's history.

Put it behind your HTTPS proxy: Comms calls https:// addresses only. In production, keep the event
ids in your database, not in memory, and do an event's work after answering.
"""

from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from apexai_comms import webhooks

MOST = 1_000_000  # bytes: no event is larger, so nothing larger is read
seen: set[str] = set()


def handle(event: webhooks.Event) -> None:
    """Your work, once for each event."""
    if isinstance(event, webhooks.MessageReceived):
        print("message in conversation", event.data.conversation_id, "on", event.data.channel)
    elif isinstance(event, webhooks.ContactOptedOut):
        print("opted out on", event.data.channel)
    else:
        print("event", event.type)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or int(length) > MOST:
            self.answer(413)
            return
        body = self.rfile.read(int(length))  # the raw bytes: the signature covers exactly these
        secret = os.environ["COMMS_WEBHOOK_SECRET"]
        try:
            event = webhooks.receive(body, self.headers, secret)
        except webhooks.WebhookVerificationError as refused:
            print("refused:", refused.reason)
            self.answer(400)
            return
        if event.id not in seen:  # a retry repeats the id
            seen.add(event.id)
            handle(event)
        self.answer(204)

    def answer(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
