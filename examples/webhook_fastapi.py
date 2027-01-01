"""Receive Comms webhooks with FastAPI.

    read -rs COMMS_WEBHOOK_SECRET && export COMMS_WEBHOOK_SECRET
    fastapi run examples/webhook_fastapi.py

The first line waits for you to paste the secret, and keeps it out of your shell's history. The
second needs FastAPI and its ``fastapi`` command, which the SDK does not install: add
``fastapi[standard]``.

Read the body with ``request.body()``: the signature covers the raw bytes, and a body FastAPI has
parsed into a model no longer has them. Keep the event ids in your database in production.
"""

from __future__ import annotations

import os

from fastapi import BackgroundTasks, FastAPI, Request, Response

from apexai_comms import webhooks

app = FastAPI()
seen: set[str] = set()


def handle(event: webhooks.Event) -> None:
    """Your work, once for each event, after the answer has gone out."""
    print("event", event.type, event.id)


@app.post("/comms")
async def receive(request: Request, background: BackgroundTasks) -> Response:
    body = await request.body()
    secret = os.environ["COMMS_WEBHOOK_SECRET"]
    try:
        event = webhooks.receive(body, request.headers, secret)
    except webhooks.WebhookVerificationError:
        return Response(status_code=400)
    if event.id not in seen:  # a retry repeats the id
        seen.add(event.id)
        background.add_task(handle, event)
    return Response(status_code=204)
