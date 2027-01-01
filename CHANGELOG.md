# Changelog

All notable changes to `apexai-comms`, the Python client for Comms Bot. Versions follow semantic
versioning, and each names the API contract it is built from.

## 0.2.1 (2027-01-01)

Built from API contract 1.15.2, as 0.2.0.

- `execute_when_approved` now raises `ApprovalOutcomeUnknownError` for every approved action that may have
  run. In 0.2.0 the first `internal_error`, `provider_failure` or lost answer came through as it was. The
  client now reads the approval after such a failure, in both clients, and never runs the action again:
  - Nobody can say whether it ran: `ApprovalOutcomeUnknownError`, with the first error as `__cause__`.
    Also when the approval cannot be read.
  - It ran, and only the result is missing: the new `ApprovalResultLostError`. It is a kind of
    `ApprovalOutcomeUnknownError`, so code that catches that one needs no change.
  - It was refused: the error of that refusal.
  - The approval was not used, so nothing had run: the first error, as before.
- An approval that is used and has no outcome yet is read again a few times, within `timeout`. Before, a
  `confirmation_invalid` in that state was raised as it was, although the action could have run.
- The examples `reply_with_approval.py` and `async_reply_with_approval.py` end with advice in these cases,
  not with a traceback.
- The README says that a list can change while you walk it, and how to read the older messages of one
  conversation.

## 0.2.0 (2027-01-01)

The first public release, built from API contract 1.15.2. It works with a server of contract 1.11 or a
later 1.x, and needs Python 3.11 or newer.

**The API**

- `CommsClient` and `AsyncCommsClient`: one typed method for each of the 77 API operations, named like
  the operation, and an `iter_` method for each list that has pages.
- Models for every schema of the contract. They keep what a newer server adds and are strict about
  what you send. List filters are typed with the values they accept.
- One error class for each API error code. An error names the failure before the last retry
  (`earlier`) and the idempotency key a send used (`idempotency_key`).
- `OPERATION_SCOPES` and `EVENT_SCOPES`: the scopes each method and each webhook event needs.

**Helpers**

- `wait_for_approval` and `execute_when_approved`: wait for a person's decision, tell every end apart,
  and run an approved action once. When the customer writes before the approval is used, that is a
  `ConflictError` with the code `conversation_version_conflict`, and nothing is sent.
- `wait_for_delivery`: follow one message to its final state, without ever sending again. For a Telegram
  Business reply, pass the reply: under its message's id an unknown end can stay `PENDING`, and the
  error then says so.
- `work_reply_queue`: go through the conversations that wait, hand the doubtful ones to a person, leave
  alone those whose last reply has no known end, and get one result for each.
- `webhooks`: check a webhook's signature and read its event as a typed object. `webhooks.sign` signs a
  test request for your own receiver.
- `idempotency_key`: the same key for the same intended send, also after a restart. Comms keeps a key for
  24 hours. Never wait for one to become free: look at the history, then use a new key.
- The `apexai-comms` command: check a key, list the queue, look at an approval. It only reads.

**Safety**

- Retries honour `Retry-After` and never repeat an action that could run twice. A confirmation is
  presented again only when the connection never opened.
- After a 429 the client waits at least a second, also when `Retry-After` is 0, and never longer than
  `max_retry_wait`.
- One call stops resending its idempotency key 12 hours after it began, whatever `max_retries` allows.
- `media_get` takes a stored item's `url` or its token. Any other address is refused before a request.
- The key, confirmation tokens and signing secrets stay out of errors, `repr`, logs and tracebacks.
- At most `max_response_bytes` of an answer is read (64 MiB by default). An answer that cannot be read
  raises a typed error that quotes none of its values.

**What works today**

- Telegram Business. Messages by SMS, WhatsApp and email, and calls, are not available yet.
- No key can change a contact's time zone, although the API contract's text says so. A member does it in
  the console.
- An integration key acts without a person, and an accepted message is not a delivered one. The README
  says what follows from both.
