#!/usr/bin/env python3
"""Write the README's tables from the code, between ``<!-- generated: NAME -->`` markers.

python tools/docs.py          # rewrite them
python tools/docs.py --check  # fail when one is stale
"""

from __future__ import annotations

import argparse
import inspect
import re
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from apexai_comms import CommsClient, models  # noqa: E402
from apexai_comms.errors import ERROR_CLASSES  # noqa: E402
from apexai_comms.scopes import EVENT_SCOPES, OPERATION_SCOPES, SCOPES  # noqa: E402

README = ROOT / "README.md"
#: The two methods whose scope is the scope of the action they prepare or run.
BY_ACTION = ("confirmations_create", "confirmations_execute")

#: The method reference's areas, in the order of a day's work.
AREAS: dict[str, tuple[str, ...]] = {
    "The credential": ("credential_get",),
    "Conversations: read": (
        "conversations_list", "conversations_search", "conversations_get", "media_get",
        "conversations_reply_queue", "conversations_reply_context", "support_overview_get",
    ),
    "Conversations: answer": (
        "conversations_reply", "conversations_reply_prepare", "conversations_draft_reply",
    ),
    "Conversations: manage": (
        "conversations_handoff", "conversations_handoff_prepare", "conversations_escalate",
        "conversations_escalate_prepare", "conversations_assign", "conversations_unassign",
        "conversations_resolve", "conversations_resolve_prepare", "conversations_bulk_resolve",
        "conversations_reopen", "conversations_stuck_dismiss", "conversation_notes_create",
        "conversation_notes_update", "conversation_notes_delete", "conversation_tags_add",
        "conversation_tags_remove",
    ),
    "Approvals": (
        "confirmations_create", "confirmations_list", "confirmations_get",
        "confirmations_execute", "autonomy_pause",
    ),
    "Messages": (
        "communications_list", "communications_get", "communications_prepare",
        "communications_create",
    ),
    "Contacts": (
        "contacts_list", "contacts_get", "contacts_create", "contacts_update",
        "contacts_controls_update", "contacts_suppressions_add",
    ),
    "Tags, macros and templates": (
        "support_tags_list", "support_tags_create", "support_tags_rename", "support_tags_archive",
        "macros_list", "macros_save", "macros_archive", "templates_list", "templates_create",
        "templates_update", "templates_submit",
    ),
    "Workspace": (
        "workspace_settings_get", "workspace_settings_update", "workspace_plan_get",
        "support_settings_get", "support_settings_update", "members_list", "audit_events_list",
    ),
    "Connections and senders": (
        "telegram_business_connections_list", "inbound_email_get", "voice_settings_get",
        "senders_list", "senders_register", "email_senders_register", "senders_set_default",
        "senders_webhook_configure", "senders_revoke", "providers_recheck",
        "email_provider_recheck",
    ),
    "Webhooks": (
        "webhook_endpoints_list", "webhook_endpoints_create", "webhook_endpoints_rotate",
        "webhook_endpoints_remove", "webhook_endpoints_test", "webhook_deliveries_list",
    ),
}  # fmt: skip

#: What each error code means and what to do about it.
MEANINGS = {
    "authentication_failed": "The key is wrong, expired or revoked. Check `COMMS_API_KEY`.",
    "insufficient_scope": (
        "The key lacks the scope this method needs. With the message `missing_read`, the key or "
        "`read_scopes` lacks the read of an event: see [Webhooks](#webhooks)."
    ),
    "resource_not_found": "Nothing with this id in this workspace.",
    "validation_error": "A value is not valid; `detail` says which.",
    "idempotency_conflict": (
        "This key was used for a different request, or for one that never finished and **may have "
        "been sent**. Look at the history first, then use a new key. Never wait for the old one to "
        "become free."
    ),
    "idempotency_in_progress": (
        "The first request with this key has not finished. The client asks again. If it stays so, "
        "that request **may have been sent**: look at the history first, then use a new key."
    ),
    "confirmation_required": "Prepare the action first: see [Approvals](#approvals).",
    "confirmation_invalid": "The confirmation expired, was used, or may no longer be used.",
    "rate_limited": "Too many requests. The client waits `Retry-After`, at least a second, and "
    "asks again.",
    "trust_safety_denied": (
        "A safety rule refuses it, such as an opt-out, quiet hours, or the end of Telegram's 24 "
        "hours."
    ),
    "insufficient_credits": "The workspace cannot cover the send.",
    "provider_failure": "The channel refused it, or gave no clear answer: **it may have been "
    "sent**. Read its status before you send again.",
    "conversation_version_conflict": (
        "The conversation changed since you read it, or since an approved action was prepared. "
        "Read it again."
    ),
    "note_version_conflict": "The note or macro changed since you read it. Read it again.",
    "note_not_owned": "Only the credential that wrote a note may change it.",
    "conversation_owned_by_human": "A person has this conversation, so an AI reply is refused.",
    "conversation_window_closed": (
        "An agent's granted reply came after the channel's time to answer. Any other late reply "
        "gets `trust_safety_denied`."
    ),
    "sender_not_registered": "The sender is not a verified sender of this workspace.",
    "provider_credentials_invalid": "The connection behind the sender has to be checked again.",
    "account_restricted": "The workspace's status does not allow it; the console says why.",
    "plan_limit_reached": "The plan's allowance is used up, or does not include this. `limit` and "
    "`used` say how much.",
    "temporarily_unavailable": "Nothing ran. The client asks again.",
    "internal_error": "Something failed, perhaps after a change. Read what it would have changed.",
    "approval_pending": "Nobody has decided yet.",
    "approval_declined": "A person said no. Final.",
    "approval_stale": "What was approved has changed since. Prepare it again.",
    "approval_queue_full": "Too many actions wait for a person. They have to decide some first.",
    "agent_provenance_must_be_ai": 'An agent key must say `provenance="ai"`.',
    "action_requires_person": (
        "Only a person may do this, in the console, such as changing a contact's time zone. There "
        "is no approval to ask for."
    ),
    "machine_writes_paused": "A person stopped every program's changes. Reading still works.",
}


#: The one operation that also needs the read behind each event it asks for.
WITH_EVENTS = "webhook_endpoints_create"


def _scope(name: str) -> str:
    if name in BY_ACTION:
        return "the action's"
    own = ", ".join(f"`{scope}`" for scope in OPERATION_SCOPES[name]) or "any credential"
    return f"{own}, and [each event's read](#webhooks)" if name == WITH_EVENTS else own


def _table(head: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    lines = [head, tuple("---" for _ in head), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def _summary(name: str) -> str:
    text = inspect.getdoc(getattr(CommsClient, name)) or ""
    return text.split("\n\n")[0].replace("\n", " ")


def scopes_table() -> str:
    rows: list[tuple[str, ...]] = []
    for scope, allows in SCOPES.items():
        names = [name for name, needs in OPERATION_SCOPES.items() if scope in needs]
        rows.append((f"`{scope}`", allows, ", ".join(f"`{n}`" for n in sorted(names))))
        events = [f"`{event}`" for event, read in EVENT_SCOPES.items() if read == scope]
        if events:
            rows[-1] = (*rows[-1][:2], f"{rows[-1][2]}; webhooks for {', '.join(events)}")
    free = [f"`{name}`" for name, needs in OPERATION_SCOPES.items() if not needs]
    rows.append(("any credential", "Look at itself and its approvals", ", ".join(sorted(free))))
    both = ", ".join(f"`{name}`" for name in BY_ACTION)
    rows.append(("the action's scope", "Prepare or run an action that needs approval", both))
    return _table(("Scope", "Allows", "Methods"), rows)


def methods_table() -> str:
    parts = []
    for area, names in AREAS.items():
        rows = []
        for name in names:
            pages = "; `iter_` too" if hasattr(CommsClient, f"iter_{name}") else ""
            rows.append((f"`{name}`", _summary(name) + pages, _scope(name)))
        parts.append(f"**{area}**\n\n" + _table(("Method", "What it does", "Scope"), rows))
    return "\n\n".join(parts)


def errors_table() -> str:
    rows = [
        (f"`{code}`", f"`{cls.__name__}`", MEANINGS[code]) for code, cls in ERROR_CLASSES.items()
    ]
    return _table(("Code", "Class", "What it means"), rows)


def counts() -> str:
    return (
        f"{sum(map(len, AREAS.values()))} API operations, each with one typed method on both "
        f"clients; {len(models.__all__)} typed models; {len(ERROR_CLASSES)} error codes."
    )


GENERATED = {
    "counts": counts,
    "scopes": scopes_table,
    "methods": methods_table,
    "errors": errors_table,
}


def fill(text: str) -> str:
    """``text`` with every marked part written anew."""
    for name, make in GENERATED.items():
        start, end = f"<!-- generated: {name} -->", f"<!-- end: {name} -->"
        pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.S)
        if len(pattern.findall(text)) != 1:
            raise SystemExit(f"README.md needs the markers {start} and {end} once")
        filled = f"{start}\n{make()}\n{end}"
        text = pattern.sub(lambda _match, filled=filled: filled, text)  # type: ignore[misc]
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="change nothing; fail when stale")
    args = parser.parse_args(argv)
    text = README.read_text(encoding="utf-8")
    filled = fill(text)
    if args.check:
        if filled != text:
            print("README.md's tables are stale: run python tools/docs.py", file=sys.stderr)
        return int(filled != text)
    README.write_text(filled, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
