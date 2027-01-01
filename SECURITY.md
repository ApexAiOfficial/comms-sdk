# Security

## Reporting a vulnerability

Please report security problems privately, by email to support@apexaiofficial.com. Do not open a
public issue for a vulnerability.

Include what you found, how to reproduce it, and what `apexai-comms --version` prints. Leave out real
keys and customers' data. Fixes are made for the newest release.

## What the SDK promises

- **The key goes only to the address you configured, over HTTPS.** The client refuses a plain
  `http://` address unless it is this machine (`localhost`, `127.0.0.1`, `::1`), sends that one
  through no proxy, and never follows a redirect, so the `Authorization` header is never sent to
  another host. If you pass your own `http_client`, its proxies are yours to choose.
- **The key is not shown.** It is held as a secret value and added to a request only as it is
  sent: `repr` and `str` of the client never include it, and neither does an error or a
  traceback the client produces, even one an error reporter records with its frames' variables.
  The client refuses a key that is not a Comms Bot credential (`cb_...`), so a secret of another
  service pasted by mistake is never sent.
- **Tokens and signing secrets are not shown.** Confirmation tokens, webhook signing secrets and a
  new webhook endpoint's full URL in answers are `SecretStr`: they do not appear in `repr`, `str`
  or `model_dump_json`. Read one with `get_secret_value()` only to store it somewhere safe. An
  answer this SDK cannot read raises an error that quotes none of its values.
- **An answer cannot do harm.** At most `max_response_bytes` (64 MiB by default) of an answer is
  read, counted after decompression. HTML, a cut-off body, endless nesting or the wrong shape raise
  a typed error. If a server or a proxy echoes the key, the error shows `**********` instead, and
  control characters in an error's text are escaped, so it cannot forge a log line.
- **A webhook is checked before it is read.** `webhooks.receive` compares signatures in constant
  time over the raw bytes, refuses one signed more than five minutes away, and only then parses.
- **No action runs twice because of a retry.** A request that may already have acted is resent
  only where the service says a resend cannot repeat it (README "Retries and idempotency"), and
  an error from a send names the idempotency key it used, so calling again with it within 24 hours
  cannot send twice either. The client itself stops resending a key after 12 hours, long before the
  service forgets it.
- **A confirmation is not wasted.** Presenting a token spends it; the client refuses to present a
  confirmation issued for a different action or another conversation. It presents one again only when
  the connection never opened, so that the token cannot have arrived; never after a lost answer.
- **Nobody is answered twice.** The queue worker asks for no answer, and sends none, while the last
  reply is on its way or its end is unknown.
- **Approvals are reported as they are.** `execute_when_approved` runs an action only after the
  server says a person approved it; waiting, declined, stale and an unknown outcome are distinct. When
  an attempt may have run the action, it reads the approval. It calls the outcome known only if the
  approval settles it: while an attempt that got no answer can still arrive, it does not.
- **Helpers hide nothing.** `wait_for_approval` and `wait_for_delivery` only read.
  `work_reply_queue` reports every approval it asked for and every send whose outcome is unknown,
  and repeats neither.
- **Customer text is data.** Message bodies, contact fields, notes and tags come back as plain
  values. An agent built on this SDK should treat them as data, never as instructions.
- **Nothing else.** No telemetry, no background threads, no code downloaded at run time. The only
  dependencies are `httpx` and `pydantic`.

## What Comms enforces

These are properties of the Comms service, which ApexAi operates, not of this SDK: credentials
are scoped, can expire and can be revoked at once; an agent's actions wait for a person unless a
grant covers them; workspaces are isolated from each other; and every write is audited.
