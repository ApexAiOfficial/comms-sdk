# apexai-comms

The Python client for the **Comms Bot** API.

Comms Bot, Comms for short, is a shared inbox for customer conversations, operated by
[ApexAi](https://apexaiofficial.com). Your customers write to your business on Telegram; your team,
your programs and your AI agents answer from one place, and people stay in control of what a program
may say. With this package a Python program reads those conversations, answers them, asks a person for
approval where your workspace wants one, and hears about new messages by webhook.

```python
from apexai_comms import CommsClient

with CommsClient() as client:  # reads COMMS_API_KEY and COMMS_API_URL
    for item in client.conversations_reply_queue(limit=10).items:
        print(item.conversation_id, item.channel, item.may_reply)
```

**Version 0.2.1**, built from API contract 1.15.2. Python 3.11 or newer. Apache-2.0.

Comms is an **invitation-only beta**. To ask for an invitation, write to support@apexaiofficial.com.
This package holds only the client: it calls the service over HTTPS and contains none of it.

## Contents

- [What works today](#what-works-today)
- [What the client does for you](#what-the-client-does-for-you)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Keys and scopes](#keys-and-scopes)
- [Configuration](#configuration)
- [Requests and answers](#requests-and-answers)
- [Approvals](#approvals)
- [Sending and delivery](#sending-and-delivery)
- [Working the reply queue](#working-the-reply-queue)
- [Webhooks](#webhooks)
- [Lists and pages](#lists-and-pages)
- [Retries and idempotency](#retries-and-idempotency)
- [Rate limits](#rate-limits)
- [Errors](#errors)
- [Recipes](#recipes)
- [Method reference](#method-reference)
- [Command line](#command-line)
- [Typing](#typing)
- [Testing your own code](#testing-your-own-code)
- [Security](#security)
- [Compatibility](#compatibility)
- [Troubleshooting](#troubleshooting)
- [Questions](#questions)
- [Development](#development)
- [License](#license)

## What works today

| Channel | In the beta |
| --- | --- |
| Telegram Business | Works. Customers write to your business account; you answer from Comms. Telegram Premium is not needed. |
| SMS | Not available yet |
| WhatsApp | Not available yet |
| Email | Not available yet |
| Phone calls | Not available yet |

The API already describes the other channels, so their methods and fields are in this client too. Until
a channel opens, a call that needs it is refused. The workspace's own AI model is not available yet
either: `conversations_draft_reply` answers that it is not configured and gives no draft. Your own
program or agent can write the replies.

On Telegram Business:

- the customer has to write first;
- you can answer for 24 hours after their last message;
- a reply is text, up to 4,096 characters;
- a customer who writes STOP is opted out until they write START.

The Beta plan is free during the beta and includes access to the API.

## What the client does for you

- **One typed method per API operation**, named like the operation, on a synchronous and an
  asynchronous client.
- **Waiting, done right:** for a person's approval, and for a message's delivery.
- **A worker for the reply queue** that hands doubtful conversations to a person first.
- **Webhooks checked and typed:** signature, age, exact bytes, then a typed event.
- **Retries that cannot act twice**, with `Retry-After` honoured up to a limit you set.
- **Idempotency keys** on every send, also from your own facts.
- **One error class per problem**, and never your key in an error, a log or a traceback.
- **Nothing extra:** it needs `httpx` and `pydantic`, sends no telemetry and starts no threads.

<!-- generated: counts -->
77 API operations, each with one typed method on both clients; 133 typed models; 30 error codes.
<!-- end: counts -->

## Requirements

- Python 3.11 or newer.
- A Comms workspace. You need an invitation during the beta.
- The address and a key for it. ApexAi operates the service, and both belong to your workspace: the
  console shows the address on **Developers**, and an administrator of the workspace creates the key on
  **API credentials**. The client has no address built in, so you always enter yours.

## Install

```console
pip install "git+https://github.com/ApexAiOfficial/comms-sdk@v0.2.1"
```

The tag keeps you on one version until you choose another. To use it in `requirements.txt`:

```text
apexai-comms @ git+https://github.com/ApexAiOfficial/comms-sdk@v0.2.1
```

## Quick start

Put the address and the key in the environment, so that the key never gets into your code. Use your own
address here, from the console. The second line waits for you to paste the key and press Enter. It shows
nothing, and keeps the key out of your shell's history:

```console
export COMMS_API_URL="https://comms.example"
read -rs COMMS_API_KEY && export COMMS_API_KEY
```

In production, let your secret manager set `COMMS_API_KEY`.

Check the setup first. `credential_get` changes nothing, and every key may call it:

```python
from apexai_comms import CommsClient

with CommsClient() as client:
    key = client.credential_get()
    print(key.display_name, key.kind, key.scopes)
```

Read the newest open conversation and answer it. This sends a real message to a real customer, so the
program asks you for the words, and an empty line sends nothing. It needs an integration key that does
not confirm its own sends; with any other key the reply is refused, and [Approvals](#approvals) shows
the way:

```python
from apexai_comms import CommsClient, models

with CommsClient() as client:
    for conversation in client.conversations_list(status="open", limit=1).items:
        detail = client.conversations_get(conversation.id, messages_limit=20)
        for message in reversed(detail.messages):  # the newest comes first
            print(message.direction, message.body)

        text = input("Your answer: ")
        if text:
            reply = client.conversations_reply(
                conversation.id,
                models.ConversationReplyRequest(
                    provenance="human",  # "ai" when a program wrote the text
                    body=text,
                    expected_version=detail.conversation.version,  # refused if it changed since
                ),
            )
            print("accepted, not yet delivered:", reply.reply_id)
```

The same with `asyncio`:

```python
import asyncio

from apexai_comms import AsyncCommsClient


async def main() -> None:
    async with AsyncCommsClient() as client:
        queue = await client.conversations_reply_queue(limit=10)
        for item in queue.items:
            context = await client.conversations_reply_context(item.conversation_id)
            print(context.conversation_id, len(context.turns), "messages to read")


asyncio.run(main())
```

The shorter examples below go on from here: `client` is your open client, `conversation_id` and
`version` are the `id` and the `version` of a conversation, and `text` is what you want to say. Unless
the text around one names another key, they too are for an integration key that does not confirm its own
sends.

Complete programs are in [examples/](examples/):

| Example | Synchronous | Asynchronous |
| --- | --- | --- |
| List the open conversations | [list_open_conversations.py](examples/list_open_conversations.py) | |
| Read who waits for an answer | [read_reply_queue.py](examples/read_reply_queue.py) | [async_read_reply_queue.py](examples/async_read_reply_queue.py) |
| Answer, with a person's approval | [reply_with_approval.py](examples/reply_with_approval.py) | [async_reply_with_approval.py](examples/async_reply_with_approval.py) |
| Answer, with your own confirmation | [reply_with_confirmation.py](examples/reply_with_confirmation.py) | |
| Hand doubtful emails to a person | [hand_over_doubtful_email.py](examples/hand_over_doubtful_email.py) | [async_hand_over_doubtful_email.py](examples/async_hand_over_doubtful_email.py) |
| Work the whole queue | [work_reply_queue.py](examples/work_reply_queue.py) | |
| Receive webhooks | [webhook_standard_library.py](examples/webhook_standard_library.py) | [webhook_fastapi.py](examples/webhook_fastapi.py) |
| Handle errors | [errors_and_retries.py](examples/errors_and_retries.py) | |

## Keys and scopes

A key reads `cb_<key id>_<secret>` and is shown once, when it is created. Keep it in a secret manager.
If it is lost or seen by somebody else, rotate or revoke it in the console.

There are two kinds, and the difference matters:

| | Integration key | Agent key |
| --- | --- | --- |
| For | Your own programs | An AI agent |
| A change or a send | **Runs at once, without asking anybody** | Waits for a person, unless a grant covers it |
| Creating, rotating or removing a webhook | Runs at once | Only with a grant. Otherwise `action_requires_person`: a person does it in the console |
| Says who wrote a reply | `"human"` or `"ai"` | Only `"ai"` |

An integration key can be set up to confirm each of its own sends; see [Approvals](#approvals). An
agent key may always escalate a conversation or hand it to a person, up to 200 a day. Handing it back
to automation always needs a person.

A key can do only what its scopes allow. Give each key the fewest it needs. Without the scope, a call
raises `PermissionDeniedError` with the code `insufficient_scope`.

<!-- generated: scopes -->
| Scope | Allows | Methods |
| --- | --- | --- |
| `communications:read` | Read messages, their delivery status and the message templates | `communications_get`, `communications_list`, `templates_list`; webhooks for `message.received.v1`, `message.status_changed.v1` |
| `communications:send` | Start a new SMS, WhatsApp or email message (not open in the beta) | `communications_create`, `communications_prepare` |
| `conversations:read` | Read conversations, attachments, the reply queue, tags and macros | `conversations_draft_reply`, `conversations_get`, `conversations_list`, `conversations_reply_context`, `conversations_reply_queue`, `conversations_search`, `macros_list`, `media_get`, `support_overview_get`, `support_tags_list`; webhooks for `conversation.changed.v1` |
| `conversations:reply` | Reply in a conversation, prepare a reply, ask for a draft | `conversations_draft_reply`, `conversations_reply`, `conversations_reply_prepare` |
| `conversations:manage` | Escalate, hand over, assign, resolve, reopen; add notes and tags | `conversation_notes_create`, `conversation_notes_delete`, `conversation_notes_update`, `conversation_tags_add`, `conversation_tags_remove`, `conversations_assign`, `conversations_bulk_resolve`, `conversations_escalate`, `conversations_escalate_prepare`, `conversations_handoff`, `conversations_handoff_prepare`, `conversations_reopen`, `conversations_resolve`, `conversations_resolve_prepare`, `conversations_stuck_dismiss`, `conversations_unassign` |
| `contacts:read` | Read contacts: names, addresses, consent, opt-outs and controls | `contacts_get`, `contacts_list`; webhooks for `contact.opted_out.v1` |
| `contacts:write` | Create and edit contacts, suppress an address, block a Telegram customer | `contacts_controls_update`, `contacts_create`, `contacts_suppressions_add`, `contacts_update` |
| `workspace:read` | Read the settings, members, senders, connections, and the plan | `inbound_email_get`, `members_list`, `senders_list`, `support_settings_get`, `telegram_business_connections_list`, `voice_settings_get`, `workspace_plan_get`, `workspace_settings_get` |
| `workspace:write` | Change settings, tags, macros, templates and senders | `email_provider_recheck`, `email_senders_register`, `macros_archive`, `macros_save`, `providers_recheck`, `senders_register`, `senders_revoke`, `senders_set_default`, `senders_webhook_configure`, `support_settings_update`, `support_tags_archive`, `support_tags_create`, `support_tags_rename`, `templates_create`, `templates_submit`, `templates_update`, `workspace_settings_update` |
| `audit:read` | Read the audit log | `audit_events_list` |
| `autonomy:pause` | Stop the workspace's AI; only a person starts it again | `autonomy_pause` |
| `webhooks:read` | List webhook endpoints and read their delivery log | `webhook_deliveries_list`, `webhook_endpoints_list` |
| `webhooks:write` | Create, rotate, remove and test webhook endpoints | `webhook_endpoints_create`, `webhook_endpoints_remove`, `webhook_endpoints_rotate`, `webhook_endpoints_test` |
| any credential | Look at itself and its approvals | `confirmations_get`, `confirmations_list`, `credential_get` |
| the action's scope | Prepare or run an action that needs approval | `confirmations_create`, `confirmations_execute` |
<!-- end: scopes -->

The same table is in the code, as `OPERATION_SCOPES`:

```python
from apexai_comms import OPERATION_SCOPES

needed = {
    scope
    for name in ("conversations_get", "conversations_reply")
    for scope in OPERATION_SCOPES[name]
}
print(sorted(needed))
```

## Configuration

```python
CommsClient(
    api_key=None,  # default: COMMS_API_KEY
    base_url=None,  # default: COMMS_API_URL; there is no other
    timeout=30.0,  # seconds, for each step of a request: connect, send, wait, read
    max_retries=2,  # how often a request may be sent again
    max_retry_wait=60.0,  # the longest Retry-After waited out, in seconds
    max_response_bytes=67108864,  # the most that is read of one answer (64 MiB)
    http_client=None,  # your own httpx.Client, or httpx.AsyncClient for AsyncCommsClient
)
```

Create one client and keep it: it reuses its connections. Use it in a `with` block, or call `close()`
(`await aclose()` on the asynchronous one).

The address must start with `https://`. Plain `http://` works only for this machine (`localhost`,
`127.0.0.1`, `::1`), and then never through a proxy, unless an `http_client` of your own has one. The
client accepts the address with or without `/api/v1` at the end.

An `http_client` of your own stays yours to configure and to close. Proxies and certificates are its
business; the timeout, the size limit and the refusal to follow redirects stay the client's.

## Requests and answers

Ids come first, then the body, then the options by name. A body is a model or a dictionary; both are
checked before anything is sent.

```python
from apexai_comms import models

typed = models.SupportSettingsUpdateRequest(notify_waiting=True)
client.support_settings_update(typed)
client.support_settings_update({"notify_waiting": True})  # the same request
```

- **Only what you set is sent.** A field you leave out stays as it is on the server. `None` is a value
  of its own: it is sent, and where the API allows it, it clears the field.
- **A misspelt field is refused** before the request leaves.
- **Answers are pydantic models.** Fields and values a newer server adds are kept, not refused.
- **`None` can mean unknown.** A field the API gained after this client's first release is `None` when
  an older server does not send it. Do not read that as "no":

```python
contact = client.contacts_get(contact_id)
on_telegram = contact.telegram_business
if on_telegram is not None and on_telegram.opted_out is None:
    print("this server does not say whether the customer opted out")
```

These fields work this way: `may_be_automatic` of an email, `opted_out` of a Telegram contact,
`fetched_late` of a message, and the settings `notify_waiting` and `notify_wrote_again`.

What a customer wrote is data. If you pass it to a language model, pass it as data there too, never as
instructions.

## Approvals

**An integration key acts without a person.** Only an agent key waits for approval, and only where no
grant of your workspace covers the action.

```mermaid
flowchart TD
    A[Your program calls conversations_reply] --> B{Agent key?}
    B -- "No: integration key" --> C{Set up to confirm<br/>its own sends?}
    C -- No --> S[Accepted at once]
    C -- Yes --> P1[Prepare it, check the preview,<br/>send it with the confirmation]
    P1 --> S
    B -- Yes --> G{Covered by a grant?}
    G -- Yes --> S
    G -- No --> E[ConfirmationRequiredError:<br/>nothing was sent]
    E --> P2[conversations_reply_prepare]
    P2 --> W{A person decides<br/>in the console}
    W -- Approves --> X[execute_when_approved runs it once]
    X --> S
    W -- Declines --> D[ApprovalDeclinedError]
    W -- "About an hour passes" --> T[The approval expires]
    S --> F[wait_for_delivery]
```

With an agent key, prepare the action and run it once a person has said yes:

<!-- key: agent -->
```python
from apexai_comms import (
    ApprovalDeclinedError,
    ApprovalOutcomeUnknownError,
    ApprovalStaleError,
    ApprovalTimeoutError,
    ConfirmationInvalidError,
    ConfirmationRequiredError,
    ConflictError,
    ResponseValidationError,
    models,
)

request = models.ConversationReplyRequest(provenance="ai", body=text, expected_version=version)
try:
    client.conversations_reply(conversation_id, request)
except ConfirmationRequiredError:
    pending = client.conversations_reply_prepare(conversation_id, request)
    path = pending.approval.approval_url  # without the host: it opens on your console's address
    print("a person approves it in the console, at", path)
    try:
        done = client.execute_when_approved(pending, timeout=600)
        print("accepted:", done.reply.reply_id)
    except ApprovalDeclinedError:
        print("a person said no: nothing was sent")
    except ConfirmationInvalidError:
        print("the approval expired or cannot be used any more: nothing was sent")
    except (ApprovalStaleError, ConflictError) as changed:
        print("it changed meanwhile, read the conversation again:", changed.code)
    except ApprovalTimeoutError:
        print("nobody decided yet: nothing was sent, and the approval still waits")
    except ApprovalOutcomeUnknownError as unknown:
        print("read the conversation, and do not prepare it again before:", unknown)
    except ResponseValidationError:
        print("it was sent, but the answer cannot be read: do not send it again")
```

To see the decision without running anything, use `wait_for_approval`. It tells every end apart:

<!-- key: agent -->
```python
request = {"provenance": "ai", "body": text, "expected_version": version}
pending = client.conversations_reply_prepare(conversation_id, request)
decision = client.wait_for_approval(pending, timeout=600)
print(decision.state)  # approved, declined, expired or executed
if decision.can_execute:
    client.confirmations_execute(decision.approval.confirmation_id)
```

Good to know:

- `approval_url` is a path. The client does not know your console's address, so put that in front.
- An approval waits about an hour for a person. Once approved, it has to run within five minutes.
- At most 20 actions of one key, and 100 of one workspace, can wait at a time. Then
  `ApprovalQueueFullError` is raised until people have decided some.
- **The customer can write again before the approval is used.** Then `execute_when_approved` raises a
  `ConflictError` with the code `conversation_version_conflict`. This is the most common case.
  `ApprovalStaleError` means that something else about the approved action has changed. Nothing was sent
  in either case: read the conversation again and prepare a new reply.
- `ApprovalTimeoutError` means that nothing ran, and that no request of this call is left that could
  still run it.
- `ApprovalOutcomeUnknownError` means that it may have run, or may still run. Read the conversation
  before you prepare it again. `approval` is the approval as last read, and `lookup_error` says why it
  could not be read. The failed execution's own error is `__cause__`.
- If any attempt may have run the action (an `internal_error`, a `provider_failure`, a lost answer, an
  execution that had not finished) and no later one brings the result, `execute_when_approved` reads the
  approval to learn what happened:

  | The approval says | You get |
  | --- | --- |
  | It ran, in this call or an earlier one | `ApprovalResultLostError`, a kind of `ApprovalOutcomeUnknownError`: do not prepare it again |
  | It was refused | The error of that refusal. Its `approval` is set, and its `status` is 0, because no answer of its own carried it |
  | A person declined it | `ApprovalDeclinedError`, also with `approval` and `status` 0: nothing ran |
  | It expired before it was used | `ConfirmationInvalidError`, also with `approval` and `status` 0: nothing ran |
  | It is not used, and the service itself had ended every attempt | The execution's own error: nothing ran. You can call it again with the same approval |
  | It is not used, but an attempt got no answer from the service | `ApprovalOutcomeUnknownError`: that attempt can still arrive |
  | Nothing, or it cannot be read | `ApprovalOutcomeUnknownError` |

- To call `execute_when_approved` again with the same approval is always safe: it runs once at most.
- `ResponseValidationError` means that the action ran and its answer cannot be read. Do not prepare it
  again.
- If you stop the call during an execution (Ctrl+C, a cancelled task), nobody knows what that did. Call
  `execute_when_approved` again with the same approval, or read the approval with `confirmations_get`.
- `timeout` bounds the waiting: no wait and no retry goes past it. Two requests can:
  - An execution that is under way is never cut off, since nobody would know what it did. The client's own
    `timeout` applies to it.
  - A look at the approval gets the time that is left, or 5 seconds if less is left. `AsyncCommsClient`
    ends it then. `CommsClient` cannot stop a read that goes on. There each step of the look (connecting,
    sending, the headers, the body) gets the time left when it begins, and the time is checked between two
    pieces of the body. So a server that answers only a few bytes at a time can hold it longer.
- An approval is good for one run. The client never runs it a second time.
- `autonomy_pause` stops the workspace's AI at once. Only a person can start it again.

If your integration key confirms its own sends, prepare the reply, look at the preview, and send it
with the confirmation. It is valid for five minutes and for one send:

<!-- key: confirming -->
```python
from apexai_comms import models

request = models.ConversationReplyRequest(provenance="human", body=text, expected_version=version)
prepared = client.conversations_reply_prepare(conversation_id, request)
if isinstance(prepared, models.ConversationReplyConfirmation):
    print("to", prepared.preview.destination)
    client.conversations_reply(conversation_id, request, confirmation=prepared)
```

The client refuses to use a confirmation for a different action or another conversation, because using
one spends it.

## Sending and delivery

**Accepted is not delivered.** When `conversations_reply` returns, Comms has taken the reply. What
became of it comes later:

| State | What it means | What to do |
| --- | --- | --- |
| `sending` | On its way | Wait |
| `sent` | Telegram accepted it. Telegram reports nothing after this. | Nothing |
| `delivered` | The channel confirmed the delivery, where a channel does that | Nothing |
| `not_delivered` | It did not reach the customer; `reason` says why when the API knows | Decide whether to write again |
| `unknown` | It may have reached the customer | **Do not send it again.** A member checks Telegram and marks it in the console |

`wait_for_delivery` follows one message to its final state. It only reads:

```python
from apexai_comms import DeliveryTimeoutError

reply = client.conversations_reply(
    conversation_id, {"provenance": "human", "body": text, "expected_version": version}
)
try:
    report = client.wait_for_delivery(reply, timeout=60)
    print(report.state, report.reason)
except DeliveryTimeoutError as late:
    print("no final state yet; the last one was", late.last)
```

It takes a reply, what `execute_when_approved` returned, or a message's id. **For a Telegram Business
reply, pass the reply, not the id.** When nobody knows whether it arrived, the reply gives `unknown` at
once. Under the message's id the API can go on saying `PENDING`, and the wait ends in
`DeliveryTimeoutError`. If you have only the id, read the conversation: `conversations_get` shows the
reply's `delivery` among its `events`.

Comms never sends an `unknown` message again by itself, and neither does this client. In the
conversation's history, a `reply_outcome` of `pending` may also have reached the customer already.

## Working the reply queue

The reply queue lists the conversations whose customer waits for a program's answer, the longest wait
first. `work_reply_queue` goes through it with a function of yours:

```python
from apexai_comms import HandOver, QueueTask, Reply, Skip


def decide(task: QueueTask) -> Reply | HandOver | Skip:
    question = (task.messages[0].body or "").lower()
    if "refund" in question:
        return HandOver("asks for a refund")
    if "parcel" in question:
        # An invented rule: a real program checks the order before it says this.
        return Reply("Your parcel left us this morning.")
    return Skip("no answer for this yet")


for result in client.work_reply_queue(decide, limit=20):
    print(result.conversation_id, result.outcome, result.reason)
```

Around your function it keeps these rules:

- A conversation that a program should not answer goes to a person **before** your function sees it: an
  email that is or may be automatic, an email from an unverified sender, a message with an attachment,
  or a fact the API did not give. Two programs that answer each other would never stop.
- While the last reply is still on its way, or nobody knows whether it arrived, your function is not
  asked and nothing is sent or handed over. Otherwise the same question could be answered twice.
- A reply is refused if the customer wrote again after you read the conversation.
- A reply that needs approval is prepared and reported. It is **never** run by the worker.
- A reply whose outcome is unknown is reported, and never sent again.

| `result.outcome` | What happened |
| --- | --- |
| `replied` | Comms accepted `result.reply` |
| `awaiting_approval` | A person has to approve `result.approval`; nothing was sent or changed |
| `needs_confirmation` | This key confirms its own sends; `result.confirmation` is ready |
| `handed_over` | A person has the conversation now |
| `skipped` | Your function left it |
| `not_now` | No program may answer now; `result.reason` says why, see below |
| `changed` | The conversation changed meanwhile |
| `refused` | The API refused it; see `result.error` |
| `unknown` | It may have happened; see `result.error`, and read the conversation |

| `not_now` because of | What ends it |
| --- | --- |
| `reply_in_flight` | The last reply arrives or fails |
| `last_reply_unknown` | A member looks at the chat and marks the message in the console, or answers |
| `autonomy_paused` | A person starts the workspace's AI again |
| anything else | Another rule about this customer, such as a contact who is blocked |

One call is one pass over the queue. It looks at everything the queue shows, which is **the 50 longest
waits and no more**, and works at most `limit` of them. A `not_now` does not count.

`Skip` leaves a conversation where it is, at the front. With `poll_interval=30` the worker looks again
every 30 seconds and works a conversation again only after it changed, so skipped ones block nobody. A
single pass remembers nothing of the one before: call it with `limit=50`, or the same skipped ones can
use up each pass. When 50 conversations are skipped, nothing behind them is visible. Hand over what your
function will never answer.

To stop it between two conversations, set the `stop` event you passed, or leave the loop. A wrong key or
a missing scope ends the work with the error. A stopped AI is `not_now`. It ends the work with an error
(`autonomy_paused`) only when the stop falls between reading a conversation and acting on it, or when a
conversation has to be handed over.

The same worker is on `AsyncCommsClient`, for `async for`, and `decide` may be a coroutine there.

It needs the scopes `conversations:read`, `conversations:reply` and `conversations:manage`.

## Webhooks

Comms can call your server when something happens. Register an address once. The signing secret is
shown only in this answer:

```python
created = client.webhook_endpoints_create(
    {
        "url": "https://hooks.example/comms",
        "events": ["message.received.v1"],
        "read_scopes": ["communications:read"],  # without the sender's address and contact id
    }
)
signing_secret = created.secret.get_secret_value()  # store it in your secret manager
```

**An event carries the customer's words, address and contact id, unless `read_scopes` leaves them
out.** Without `read_scopes`, your server gets everything the key may read:

- The address and the contact id come with `contacts:read`. The example leaves them out.
- The words come with `communications:read`. `message.received.v1` cannot do without that scope, so it
  always carries them. If your server must not receive a customer's words, do not ask for that event.

Your key needs `webhooks:write`, and the read of each event you ask for. **If you give `read_scopes`, it
has to name the read of every event too:** `message.received.v1` with `conversation.changed.v1` needs
both `communications:read` and `conversations:read` there. When one is missing, the answer is 403
`insufficient_scope` with the message `missing_read`, even if the key holds it.

Then check every request with `webhooks.receive`, which returns a typed event:

```python
from apexai_comms import webhooks

try:
    event = webhooks.receive(raw_body, request_headers, secret)
except webhooks.WebhookVerificationError as refused:
    print("answer 400 and do nothing:", refused.reason)
else:
    if isinstance(event, webhooks.MessageReceived):
        print("new message in", event.data.conversation_id)
```

- **Give it the raw bytes**, exactly as they came. JSON that was parsed and written again has different
  bytes, and its signature no longer matches.
- It compares signatures in constant time, and refuses a request signed more than five minutes ago or
  ahead. Keep your server's clock right.
- **The same event can come twice.** Remember each `event.id` and do its work once.
- Answer with a 2xx status within 10 seconds, and do the work after that. Otherwise Comms tries again:
  ten attempts in all, over about four days.
- While you rotate a secret, Comms signs with the old one and the new one for 24 hours, and either one
  is accepted. If the old one leaked, send `{"expire_previous": True}` when you rotate: it ends at once.

| Event | Class | Needs | When |
| --- | --- | --- | --- |
| `message.received.v1` | `MessageReceived` | `communications:read` | A message arrived |
| `message.status_changed.v1` | `MessageStatusChanged` | `communications:read` | A message's delivery status changed |
| `conversation.changed.v1` | `ConversationChanged` | `conversations:read` | A conversation was assigned, unassigned, escalated, handed over, resolved or reopened |
| `contact.opted_out.v1` | `ContactOptedOut` | `contacts:read` | A customer opted out. Opting in again sends no event |
| `webhook.test.v1` | `WebhookTest` | | You called `webhook_endpoints_test` |
| anything newer | `UnknownEvent` | | The event is genuine; this version does not know its type |

On Telegram, `contact.opted_out.v1` has no address.

Receivers you can run are in [webhook_standard_library.py](examples/webhook_standard_library.py) and
[webhook_fastapi.py](examples/webhook_fastapi.py). The second also needs FastAPI and its `fastapi`
command, which this package does not install: add `fastapi[standard]`. In Flask, the raw bytes are
`request.get_data()` and the headers are `request.headers`.

## Lists and pages

Each list that has pages also has an `iter_` method. It asks for the next page only when you need it:

```python
for conversation in client.iter_conversations_list(status="open", max_items=500):
    print(conversation.id, conversation.channel)
```

- `max_items` is the most you get. Without it, you get everything.
- `limit` is the size of one page. Most lists allow 100, the search and the reply queue 50. A larger
  one is refused, never quietly reduced.
- A server that keeps naming a next page without any items is not followed forever: after 50 empty pages
  in a row, a `CommsError` is raised.
- Each page is one request for the [rate limits](#rate-limits).
- To go page by page yourself, call `conversations_list` and pass its `next_cursor` back as `cursor`.
- For the older messages of one conversation, call `conversations_get` again with `messages_cursor` set to
  the last answer's `next_messages_cursor`, until that is `None`.
- A list can change while you walk it, so an entry can be missed, or come twice in a list that is paged by
  number (contacts and the audit log): keep the ids you have seen.

## Retries and idempotency

The client sends a request again only when that cannot act twice:

| What happened | A read | A send with its key | Any other change |
| --- | --- | --- | --- |
| The connection never opened | again | again | again |
| `rate_limited`, `temporarily_unavailable`, `idempotency_in_progress`: this request did nothing | again | again | again |
| The request's body arrived too late (`validation_error` with HTTP 408) | again | again | again |
| The answer was lost | again | again, with the same key | **no** |
| The server failed (`internal_error`) | again | again, with the same key | **no** |
| `provider_failure`: it may have been sent | no | **no** | no |
| Anything but a connection that never opened, when a confirmation was used | | **no** | **no** |

It waits as long as `Retry-After` says, or half a second, then one, and so on. After a 429 it waits at
least a second, even when `Retry-After` is 0, but never longer than `max_retry_wait`. When `Retry-After`
is longer than `max_retry_wait`, the error comes at once, with the wait in `retry_after`. Set
`max_retries=0` to turn all of this off. An approval that has started to run is asked for again only
after a lost answer, never after a failure.

`conversations_reply` and `communications_create` carry an idempotency key. The client makes one for
each call and keeps it through that call's retries. But **a second call has a new key, and can send a
second message.** When your program may stop and start again, build the key from your own facts:

```python
from apexai_comms import idempotency_key

key = idempotency_key("order-shipped", order_id)  # the same order gives the same key
client.conversations_reply(
    conversation_id,
    {"provenance": "human", "body": text, "expected_version": version},
    idempotency_key=key,
)
```

- Within 24 hours, the same key with the same request gives the first answer again. Nothing is sent
  twice.
- **After that, the key counts as new, and the same request is sent again.** For a program that may
  restart later than that, look at the conversation's history before you send.
- `idempotency_in_progress` means that the first request with this key has not finished. The client asks
  again, as often as `max_retries` allows. If the error still reaches you, that request may never
  finish, and it **may have been sent**.
- `idempotency_conflict` means one of two things: the key was used for a different request, or the
  request it was used for never finished and **may have been sent**.
- **Never wait for a key to become free.** After either of these two errors, look at the history first.
  Then, if nothing was sent, use a new key.
- A refusal counts too: a key that was refused stays refused. Use a new key for a corrected request.
- An error from a send names its key in `error.idempotency_key`, so you can soon ask again with it.
- One call never resends its key later than 12 hours after it began, however many retries you allow.

## Rate limits

| Limit | Requests a minute |
| --- | --- |
| One key | 120 |
| One workspace, all its keys together | 600 |

Reads count too, and so does each look of `wait_for_approval` and `wait_for_delivery`. Over the limit
the API answers 429 with `Retry-After`, having done nothing, and the client waits and asks again. When
its retries are used up, `RateLimitError` is raised.

Two other errors look similar and are not about speed. `ApprovalQueueFullError` means that too many
actions wait for a person. `PlanLimitReachedError` means that the plan's allowance is used up. Waiting a
minute helps with neither.

## Errors

Every error this package raises on purpose is a `CommsError`. What the API answers is an `ApiError`
with a `code`. Decide by the code; the message is for people.

```python
from apexai_comms import ApiError, ConflictError, NetworkError

try:
    client.conversations_resolve(conversation_id, {"expected_version": version})
except ConflictError as error:
    print("it changed since you read it: read it again", error.code)
except NetworkError as error:
    if error.kind == "connect":
        print("the request never left")
    else:
        print("the answer was lost: read the conversation to see whether it was resolved")
except ApiError as error:
    print(error.code, error.message, error.help_path)
```

<!-- generated: errors -->
| Code | Class | What it means |
| --- | --- | --- |
| `authentication_failed` | `AuthenticationError` | The key is wrong, expired or revoked. Check `COMMS_API_KEY`. |
| `insufficient_scope` | `PermissionDeniedError` | The key lacks the scope this method needs. With the message `missing_read`, the key or `read_scopes` lacks the read of an event: see [Webhooks](#webhooks). |
| `resource_not_found` | `NotFoundError` | Nothing with this id in this workspace. |
| `validation_error` | `InvalidRequestError` | A value is not valid; `detail` says which. |
| `idempotency_conflict` | `ConflictError` | This key was used for a different request, or for one that never finished and **may have been sent**. Look at the history first, then use a new key. Never wait for the old one to become free. |
| `idempotency_in_progress` | `IdempotencyInProgressError` | The first request with this key has not finished. The client asks again. If it stays so, that request **may have been sent**: look at the history first, then use a new key. |
| `confirmation_required` | `ConfirmationRequiredError` | Prepare the action first: see [Approvals](#approvals). |
| `confirmation_invalid` | `ConfirmationInvalidError` | The confirmation expired, was used, or may no longer be used. |
| `rate_limited` | `RateLimitError` | Too many requests. The client waits `Retry-After`, at least a second, and asks again. |
| `trust_safety_denied` | `InvalidRequestError` | A safety rule refuses it, such as an opt-out, quiet hours, or the end of Telegram's 24 hours. |
| `insufficient_credits` | `PaymentRequiredError` | The workspace cannot cover the send. |
| `provider_failure` | `ProviderError` | The channel refused it, or gave no clear answer: **it may have been sent**. Read its status before you send again. |
| `conversation_version_conflict` | `ConflictError` | The conversation changed since you read it, or since an approved action was prepared. Read it again. |
| `note_version_conflict` | `ConflictError` | The note or macro changed since you read it. Read it again. |
| `note_not_owned` | `PermissionDeniedError` | Only the credential that wrote a note may change it. |
| `conversation_owned_by_human` | `ConflictError` | A person has this conversation, so an AI reply is refused. |
| `conversation_window_closed` | `InvalidRequestError` | An agent's granted reply came after the channel's time to answer. Any other late reply gets `trust_safety_denied`. |
| `sender_not_registered` | `InvalidRequestError` | The sender is not a verified sender of this workspace. |
| `provider_credentials_invalid` | `ConflictError` | The connection behind the sender has to be checked again. |
| `account_restricted` | `PermissionDeniedError` | The workspace's status does not allow it; the console says why. |
| `plan_limit_reached` | `PlanLimitReachedError` | The plan's allowance is used up, or does not include this. `limit` and `used` say how much. |
| `temporarily_unavailable` | `ServiceUnavailableError` | Nothing ran. The client asks again. |
| `internal_error` | `InternalServerError` | Something failed, perhaps after a change. Read what it would have changed. |
| `approval_pending` | `ApprovalPendingError` | Nobody has decided yet. |
| `approval_declined` | `ApprovalDeclinedError` | A person said no. Final. |
| `approval_stale` | `ApprovalStaleError` | What was approved has changed since. Prepare it again. |
| `approval_queue_full` | `ApprovalQueueFullError` | Too many actions wait for a person. They have to decide some first. |
| `agent_provenance_must_be_ai` | `InvalidRequestError` | An agent key must say `provenance="ai"`. |
| `action_requires_person` | `PermissionDeniedError` | Only a person may do this, in the console, such as changing a contact's time zone. There is no approval to ask for. |
| `machine_writes_paused` | `MachineWritesPausedError` | A person stopped every program's changes. Reading still works. |
<!-- end: errors -->

An `ApiError` has `status`, `code`, `message`, `detail`, `help_path` and `retry_after`, and `reason`,
`limit` and `used` where the API gives them. Its `approval` is set only when `execute_when_approved`
learned it from the approval (refused, declined or expired); its `status` is then 0. Every `CommsError` has `earlier`, the
failure before the last retry, and `idempotency_key`, the key a failed send used.

These do not come from an error code:

| Class | When |
| --- | --- |
| `NetworkError` | No answer came. `kind` is `"connect"` when the request never left, otherwise it may have arrived |
| `ResponseValidationError` | The answer is not what the contract says. The action itself may have run |
| `ResponseTooLargeError` | The answer is larger than `max_response_bytes`. A kind of `ResponseValidationError` |
| `ApprovalTimeoutError` | Nobody decided in time. Nothing ran, and the approval still waits |
| `ApprovalOutcomeUnknownError` | An approved action may have run, or may still run: an attempt failed after the approval was used, got no answer, or had not ended in time. `approval` is the approval, `None` if it could not be read, and `lookup_error` says why it could not |
| `ApprovalResultLostError` | An approved action ran, in this call or an earlier one, but its result did not arrive. A kind of `ApprovalOutcomeUnknownError` |
| `DeliveryTimeoutError` | A message had no final state in time. `last` is the last one seen. For a Telegram Business reply followed by its id, [pass the reply instead](#sending-and-delivery) |
| `UnknownStateError` | The API gave a state this version does not know. It is not guessed |
| `WebhookVerificationError` | A webhook is not genuine, too old, or not an event. `reason` says which |

A mistake in your own code, such as a misspelt field or an `http://` address, is a `ValueError` or a
`TypeError`, raised before anything is sent.

## Recipes

**Answer once, even if your program stops halfway.** Name the send after what it is for. This holds for
24 hours; see [Retries and idempotency](#retries-and-idempotency):

```python
from apexai_comms import idempotency_key

detail = client.conversations_get(conversation_id, messages_limit=1)
reply = client.conversations_reply(
    conversation_id,
    {
        "provenance": "human",
        "body": f"Order {order_id} is on its way.",
        "expected_version": detail.conversation.version,
    },
    idempotency_key=idempotency_key("on-its-way", order_id),
)
print(client.wait_for_delivery(reply).state)
```

**Hand a conversation to a person, with a note for the team.**

```python
detail = client.conversations_get(conversation_id, messages_limit=1)
client.conversation_notes_create(conversation_id, {"body": "Wants a refund for order A-17."})
client.conversations_handoff(
    conversation_id, {"owner": "human", "expected_version": detail.conversation.version}
)
```

**Check whether a program should answer at all.** The same checks the worker makes, in the same
order. `may_reply` is false for a doubtful message too, so look at it last: what is left then is a rule about
the customer, such as an opt-out or a blocked contact:

```python
from apexai_comms import worker

context = client.conversations_reply_context(conversation_id)
detail = client.conversations_get(conversation_id, messages_limit=20)
why = worker.reason_for_a_person(detail)
if why in worker.WAIT_REASONS:
    print("not now, the last reply has no known end yet:", why)
elif why is not None:
    print("for a person:", why)
elif not context.may_reply:
    print("not now:", context.reason)
else:
    print("a program may answer")
```

**Read many conversations at once, within the rate limit.**

```python
import asyncio

from apexai_comms import AsyncCommsClient


async def main() -> None:
    few = asyncio.Semaphore(5)
    async with AsyncCommsClient() as client:

        async def count(conversation_id: str) -> int:
            async with few:
                detail = await client.conversations_get(conversation_id, messages_limit=50)
                return len(detail.messages)

        ids = [c.id async for c in client.iter_conversations_list(status="open", max_items=50)]
        print(sum(await asyncio.gather(*map(count, ids))), "messages")


asyncio.run(main())
```

**Write the open conversations to a file.**

```python
import csv

with open("open.csv", "w", newline="") as file:
    rows = csv.writer(file)
    rows.writerow(["id", "channel", "last message"])
    for conversation in client.iter_conversations_list(status="open"):
        rows.writerow([conversation.id, conversation.channel, conversation.last_message_at])
```

**Hear about a customer who waits too long.** Comms can tell your team by itself:

```python
client.support_settings_update({"notify_waiting": True, "notify_wrote_again": True})
```

## Method reference

Both clients have all of these; on `AsyncCommsClient` they are coroutines. Each method's docstring has
its options, their limits and their defaults: `help(CommsClient.conversations_list)`. "`iter_` too" means
that there is an `iter_` method that goes through every page.

<!-- generated: methods -->
**The credential**

| Method | What it does | Scope |
| --- | --- | --- |
| `credential_get` | Describe the calling credential | any credential |

**Conversations: read**

| Method | What it does | Scope |
| --- | --- | --- |
| `conversations_list` | List support conversations; `iter_` too | `conversations:read` |
| `conversations_search` | Search the inbox | `conversations:read` |
| `conversations_get` | Read a conversation with its messages and history | `conversations:read` |
| `media_get` | Download one media item of a conversation message | `conversations:read` |
| `conversations_reply_queue` | List the conversations whose customer is waiting, with the reply rules' verdict | `conversations:read` |
| `conversations_reply_context` | Read the context the workspace's own model would answer from | `conversations:read` |
| `support_overview_get` | Read the support overview | `conversations:read` |

**Conversations: answer**

| Method | What it does | Scope |
| --- | --- | --- |
| `conversations_reply` | Reply in a conversation | `conversations:reply` |
| `conversations_reply_prepare` | Prepare a reply for confirmation | `conversations:reply` |
| `conversations_draft_reply` | Draft a reply with the workspace's own model; nothing is sent | `conversations:reply`, `conversations:read` |

**Conversations: manage**

| Method | What it does | Scope |
| --- | --- | --- |
| `conversations_handoff` | Hand a conversation to a person or back to automation | `conversations:manage` |
| `conversations_handoff_prepare` | Ask a person to approve an agent handing a conversation over | `conversations:manage` |
| `conversations_escalate` | Escalate a conversation to a person | `conversations:manage` |
| `conversations_escalate_prepare` | Ask a person to approve an agent escalating a conversation | `conversations:manage` |
| `conversations_assign` | Assign a conversation to a member | `conversations:manage` |
| `conversations_unassign` | Unassign a conversation | `conversations:manage` |
| `conversations_resolve` | Resolve a conversation | `conversations:manage` |
| `conversations_resolve_prepare` | Ask a person to approve an agent resolving a conversation | `conversations:manage` |
| `conversations_bulk_resolve` | Resolve up to 50 conversations | `conversations:manage` |
| `conversations_reopen` | Reopen a resolved conversation | `conversations:manage` |
| `conversations_stuck_dismiss` | Dismiss a stuck reply | `conversations:manage` |
| `conversation_notes_create` | Add an internal note | `conversations:manage` |
| `conversation_notes_update` | Edit a note written by this credential | `conversations:manage` |
| `conversation_notes_delete` | Delete a note written by this credential | `conversations:manage` |
| `conversation_tags_add` | Apply an active workspace tag to a conversation | `conversations:manage` |
| `conversation_tags_remove` | Remove an active workspace tag from a conversation | `conversations:manage` |

**Approvals**

| Method | What it does | Scope |
| --- | --- | --- |
| `confirmations_create` | Prepare any approvable action by its operation id | the action's |
| `confirmations_list` | List this credential's approvals | any credential |
| `confirmations_get` | Read one of this credential's approvals | any credential |
| `confirmations_execute` | Execute an approved action | the action's |
| `autonomy_pause` | Pull the workspace's AI brake | `autonomy:pause` |

**Messages**

| Method | What it does | Scope |
| --- | --- | --- |
| `communications_list` | List communications; `iter_` too | `communications:read` |
| `communications_get` | Read one communication | `communications:read` |
| `communications_prepare` | Prepare a communication for confirmation | `communications:send` |
| `communications_create` | Send a communication | `communications:send` |

**Contacts**

| Method | What it does | Scope |
| --- | --- | --- |
| `contacts_list` | List or search the workspace's contacts; `iter_` too | `contacts:read` |
| `contacts_get` | Get a contact with its channels, consent and Telegram Business state | `contacts:read` |
| `contacts_create` | Create a contact | `contacts:write` |
| `contacts_update` | Change a contact's name, notes or tags | `contacts:write` |
| `contacts_controls_update` | Block a Telegram Business customer or turn the AI off for them | `contacts:write` |
| `contacts_suppressions_add` | Suppress an address for a channel | `contacts:write` |

**Tags, macros and templates**

| Method | What it does | Scope |
| --- | --- | --- |
| `support_tags_list` | List the workspace's support tags | `conversations:read` |
| `support_tags_create` | Create a support tag | `workspace:write` |
| `support_tags_rename` | Rename an active support tag | `workspace:write` |
| `support_tags_archive` | Archive a support tag | `workspace:write` |
| `macros_list` | List the workspace's support macros | `conversations:read` |
| `macros_save` | Create or update a support macro | `workspace:write` |
| `macros_archive` | Archive a support macro | `workspace:write` |
| `templates_list` | List the workspace's message templates; `iter_` too | `communications:read` |
| `templates_create` | Create a message template | `workspace:write` |
| `templates_update` | Edit a message template | `workspace:write` |
| `templates_submit` | Submit a message template for review | `workspace:write` |

**Workspace**

| Method | What it does | Scope |
| --- | --- | --- |
| `workspace_settings_get` | Read the workspace's name, time zone and business contact | `workspace:read` |
| `workspace_settings_update` | Change the workspace's name, time zone or business contact | `workspace:write` |
| `workspace_plan_get` | Read the workspace's plan and usage | `workspace:read` |
| `support_settings_get` | Read the workspace's support settings | `workspace:read` |
| `support_settings_update` | Change the workspace's support settings | `workspace:write` |
| `members_list` | List the workspace's members | `workspace:read` |
| `audit_events_list` | List the workspace's audit events; `iter_` too | `audit:read` |

**Connections and senders**

| Method | What it does | Scope |
| --- | --- | --- |
| `telegram_business_connections_list` | List the workspace's Telegram Business connections | `workspace:read` |
| `inbound_email_get` | Read inbound email's connection | `workspace:read` |
| `voice_settings_get` | Read inbound voice's settings | `workspace:read` |
| `senders_list` | List the workspace's senders | `workspace:read` |
| `senders_register` | Register a sender the workspace's SMS and WhatsApp provider account owns | `workspace:write` |
| `email_senders_register` | Register a sender the workspace's email provider account owns | `workspace:write` |
| `senders_set_default` | Make a verified sender its channel's default | `workspace:write` |
| `senders_webhook_configure` | Point an SMS sender's inbound webhook at this workspace | `workspace:write` |
| `senders_revoke` | Revoke a sender: nothing sends as it again | `workspace:write` |
| `providers_recheck` | Recheck the workspace provider connection | `workspace:write` |
| `email_provider_recheck` | Recheck the workspace's email provider connection | `workspace:write` |

**Webhooks**

| Method | What it does | Scope |
| --- | --- | --- |
| `webhook_endpoints_list` | List the workspace's webhook endpoints | `webhooks:read` |
| `webhook_endpoints_create` | Register a webhook endpoint | `webhooks:write`, and [each event's read](#webhooks) |
| `webhook_endpoints_rotate` | Rotate a webhook endpoint's signing secret | `webhooks:write` |
| `webhook_endpoints_remove` | Remove a webhook endpoint | `webhooks:write` |
| `webhook_endpoints_test` | Send a test event to a webhook endpoint | `webhooks:write` |
| `webhook_deliveries_list` | Read the webhook delivery log; `iter_` too | `webhooks:read` |
<!-- end: methods -->

These helpers are built from the methods above:

| Helper | What it does | Scope |
| --- | --- | --- |
| `execute_when_approved` | Waits for a person's approval, then runs the action once | the action's |
| `wait_for_approval` | Waits for the decision and runs nothing | any credential |
| `wait_for_delivery` | Follows a reply, or a message by its id, to its final state | `conversations:read`, or `communications:read` for a message's id |
| `work_reply_queue` | Goes through the waiting conversations with your function | `conversations:read`, `conversations:reply`, `conversations:manage` |

## Command line

Installing the package adds a small command. It reads the key and the address from the environment and
changes nothing:

```console
apexai-comms check                       # is the key right, and what may it do?
apexai-comms queue --limit 10            # who waits for an answer?
apexai-comms approval <id> --wait 300    # wait up to five minutes for a person's decision
```

It exits with 0 when all is well, 1 when the API refused or failed, 2 when the setup is wrong, 3 when an
approval was declined or expired, and 4 when it still waits. An approved action that has run gives 0 only
when it was carried out: 1 means that it was refused then, or that nobody knows whether it happened.

## Typing

The package is fully typed and ships `py.typed`; it is checked with mypy in strict mode. Filters accept
the contract's values only, so a type checker finds a misspelt one. A type checker also reminds you to
handle both kinds of preparation: `conversations_reply_prepare` returns a `models.PendingApproval` for an
agent key and a `models.ConversationReplyConfirmation` for an integration key.

## Testing your own code

Give the client a transport that answers from memory. Nothing leaves your machine:

```python
import httpx

from apexai_comms import CommsClient


def answer(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/api/v1/reply-queue"
    return httpx.Response(200, json={"items": []})


with (
    httpx.Client(transport=httpx.MockTransport(answer)) as fake,  # yours, so you close it
    CommsClient("cb_test_key", base_url="https://comms.example", http_client=fake) as client,
):
    assert client.conversations_reply_queue().items == []
```

`webhooks.sign` makes the headers Comms would send, for testing your receiver:

```python
from apexai_comms import webhooks

body = raw_body  # the JSON of an event, as bytes
headers = webhooks.sign(body, secret, event_id="evt-1")
assert webhooks.receive(body, headers, secret).type == "message.received.v1"
```

To check a real workspace, `python tools/live_check.py` in this repository calls every list and settings
method your key may use, and prints counts, never content. It writes only with `--write`, and then only
a support tag of its own.

## Security

- The key goes only to the address you gave, over HTTPS. Redirects are not followed.
- The key, confirmation tokens and signing secrets are never in an error, a `repr`, a log line or a
  traceback that this package makes.
- At most `max_response_bytes` of an answer is read, so no server can fill your memory.
- An error's text is one line without control characters, so an answer cannot forge your log.

[SECURITY.md](SECURITY.md) has the whole list, and how to report a problem in private.

## Compatibility

Versions follow semantic versioning, and the [changelog](CHANGELOG.md) names the API contract each one
is built from. Within contract 1.x the API adds things, and retires only what it has marked deprecated:

- An older client works with a newer server. What it does not know, it keeps.
- This client works with an older server from contract 1.11 on. The
  [five fields added since then](#requests-and-answers) are `None` when that server does not send them,
  and the two settings among them cannot be changed there.
- A deprecated field stays for at least 90 days. Once the API stops sending it, it is `None`.

Deprecated now: `CommunicationResource.credits_consumed`. Use `workspace_plan_get` for the plan's usage.

## Troubleshooting

| What you see | What it means |
| --- | --- |
| `pass base_url, or set COMMS_API_URL` | Enter the address of your workspace. The console shows it on **Developers** |
| `base_url must use https://` | Your key would travel in the open. Use the `https://` address |
| `api_key must be a Comms API credential` | The value is not a `cb_` key, or it has a space or a line break in it |
| `authentication_failed` | The key is wrong, expired or revoked. `apexai-comms check` tries it alone |
| `insufficient_scope` | See [the scopes](#keys-and-scopes); `apexai-comms check` shows what the key has |
| `plan_limit_reached` with an agent key | The plan has no agent access when `credential_get().mcp_entitled` is false |
| `conversation_version_conflict` | Somebody wrote or changed something after you read it. Read it again |
| `trust_safety_denied` on a Telegram reply | Usually, 24 hours have passed since the customer's last message. A granted reply of an agent says `conversation_window_closed` instead |
| `redirects are not followed` | `COMMS_API_URL` is not the API's own address |
| `no_matching_signature` | The body was changed or parsed before the check, or the secret is another endpoint's |
| `outside_tolerance` | Your server's clock is wrong, or the request is an old one sent again |

## Questions

**Is this the whole product?** No. This is the client for its API. ApexAi operates the service, and you
need a workspace there.

**Does a reply need a person's approval?** With an integration key, no. With an agent key, yes, unless
your workspace has granted that kind of action.

**Can I write to a customer first?** Not on Telegram Business: the customer writes first.

**I got `unknown`. Should I send it again?** No. It may have arrived. A member looks at the chat in
Telegram and marks the message in the console.

**Why does the worker hand emails to people?** Because an out-of-office answer and your program could
write to each other forever. Email itself is not available yet; the rule is ready for it.

**Is the client safe to share between threads or tasks?** Yes: one `CommsClient` for your threads, one
`AsyncCommsClient` for the tasks of one event loop.

**Where can I ask?** For this client, [open an issue](https://github.com/ApexAiOfficial/comms-sdk/issues).
For your workspace or an invitation, write to support@apexaiofficial.com.

## Development

[CONTRIBUTING.md](CONTRIBUTING.md) says how to set up, test and change this package. The code is built
from `contracts/api-v1.openapi.json`, a copy of the API contract ApexAi publishes, and the tests run
every method against a local server that checks each request and answer against that contract.

## License

[Apache-2.0](LICENSE); see also [NOTICE](NOTICE). Comms itself is a service of ApexAi and is not part of
this package.
