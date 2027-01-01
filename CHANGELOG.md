# Changelog

All notable changes to `apexai-comms`, the Python client for Comms Bot. Versions follow semantic
versioning, and each names the API contract it is built from.

## 0.2.1 (2027-01-01)

Built from API contract 1.15.2, as 0.2.0.

**Upgrading from 0.2.0.** `execute_when_approved` now raises `ApprovalOutcomeUnknownError` whenever the
action may have run or may still run. Before, it raised the error of the last attempt: `NetworkError`,
`ProviderError`, `InternalServerError`, `ServiceUnavailableError`, `RateLimitError` or `ConflictError`. That
error is now the `__cause__`. An approval whose action an earlier call has run already, and that the server
therefore calls invalid, is now an `ApprovalResultLostError`, which is a kind of
`ApprovalOutcomeUnknownError`, and no longer a `ConfirmationInvalidError`. Catch
`ApprovalOutcomeUnknownError`, and read the conversation before you prepare the action again.

- `execute_when_approved` no longer lets a failure pass for "nothing ran" when the action may have run or
  may still run. If any attempt of the call got no answer, was still running, or ended with
  `internal_error` or `provider_failure`, and no later one brings the result, it reads the approval. An
  earlier attempt counts as much as the last one:
  - Nobody can say whether it ran: `ApprovalOutcomeUnknownError`. Also when the approval is not used yet
    but an attempt that got no answer can still arrive, and when the time is up after such an attempt,
    where 0.2.0 raised `ApprovalTimeoutError`. `__cause__` is the error of the last execution, and its
    `earlier` the one before. When the approval could not be read, the new `lookup_error` says why.
  - It ran, and only the result is missing: the new `ApprovalResultLostError`. It is a kind of
    `ApprovalOutcomeUnknownError`, so code that catches that one needs no change.
  - It was refused: the error of that refusal. A person declined it: `ApprovalDeclinedError`. It expired
    before it was used: `ConfirmationInvalidError`. The new `approval` of an `ApiError` is then the
    approval that told it, and `status` is 0, because no answer of its own carried it.
  - Nothing ran and no attempt can run it any more: the error of the execution, as before.
- An approval that does not say yet what happened is read again a few times, within `timeout`. Before, it
  was read once, and then the `confirmation_invalid` was raised although the action could have run.
- `execute_when_approved` keeps to its `timeout`. A retry inside the client no longer waits past it.
  Reading the approval gets only the time that is left, or 5 seconds if less is left. `AsyncCommsClient`
  ends it then. In `CommsClient` that holds for each step of the request, from when it begins, so a
  server that answers only a few bytes at a time can hold it longer. An execution that is under way is not
  cut off: the client's own `timeout` applies to it.
- A `Retry-After` date with a year that no date can hold is ignored. Some versions of Python
  raised an `OverflowError` for it.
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
