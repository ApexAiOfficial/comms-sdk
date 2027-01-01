"""``apexai-comms``: check a key, look at the reply queue, follow an approval. It changes nothing.

The key and the address come from ``COMMS_API_KEY`` and ``COMMS_API_URL`` only: a key typed on a
command line stays in the shell's history and shows in the process list.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from ._following import ApprovalDecision
from ._operations import CONTRACT_VERSION
from ._version import __version__
from .client import CommsClient
from .errors import ApprovalTimeoutError, CommsError
from .scopes import OPERATION_SCOPES

OK, FAILED, USAGE, NOT_APPROVED, STILL_WAITING = 0, 1, 2, 3, 4


def _check(client: CommsClient) -> int:
    key = client.credential_get()
    print(f"address     {client.base_url}")
    print(f"credential  {key.display_name} ({key.kind})")
    print(f"scopes      {', '.join(sorted(key.scopes)) or 'none'}")
    if key.approval_required:
        print("actions     wait for a person's approval, except where a grant covers them")
        if not key.mcp_entitled:
            print(
                "plan        does not include agent access: other calls answer plan_limit_reached"
            )
    elif key.requires_confirmation:
        print("actions     run at once; sends and replies need this key's own confirmation")
    else:
        print("actions     run at once, without any approval")
    for grant in key.grants or []:
        used = f"{grant.used_today} of {grant.daily_action_limit} used today"
        print(f"grant       {grant.action_class}: {used}")
    if key.brake is not None:
        print(f"brake       on, level {key.brake.level}: a person releases it in the console")
    held = set(key.scopes)
    usable = sum(1 for needs in OPERATION_SCOPES.values() if held.issuperset(needs))
    print(f"methods     {usable} of {len(OPERATION_SCOPES)} are within these scopes")
    print("            (confirmations_create and confirmations_execute need their action's)")
    return OK


def _queue(client: CommsClient, limit: int) -> int:
    items = client.conversations_reply_queue(limit=limit).items
    for item in items:
        verdict = "may reply" if item.may_reply else f"not now: {item.reason}"
        print(f"{item.conversation_id}  {item.channel:17}  version {item.version:<5}  {verdict}")
    print(f"{len(items)} waiting" + (" or more" if len(items) == limit else ""))
    return OK


def _approval(client: CommsClient, confirmation_id: str, wait: float) -> int:
    try:
        decision: ApprovalDecision = client.wait_for_approval(confirmation_id, timeout=wait)
    except ApprovalTimeoutError:
        current = client.confirmations_get(confirmation_id)
        print(f"pending   {current.action}; decide at {current.approval_url}")
        print(f"          until {current.expires_at.isoformat()}")
        return STILL_WAITING
    approval = decision.approval
    outcome = f", outcome {approval.outcome}" if approval.outcome else ""
    print(f"{decision.state:9} {approval.action}{outcome}")
    if approval.outcome_code:
        print(f"          {approval.outcome_code}")
    if decision.state == "executed":  # refused, or nobody knows: a script must not carry on
        return OK if approval.outcome == "executed" else FAILED
    return OK if decision.state == "approved" else NOT_APPROVED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apexai-comms",
        description="Look at a Comms Bot workspace through its API. Nothing here changes anything.",
        epilog="The key and the address are read from COMMS_API_KEY and COMMS_API_URL.",
    )
    parser.add_argument(
        "--version", action="version", version=f"{__version__} (API contract {CONTRACT_VERSION})"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="check the key and say what it may do")
    queue = commands.add_parser("queue", help="list the conversations waiting for an answer")
    queue.add_argument("--limit", type=int, default=20, help="1 to 50 (default 20)")
    approval = commands.add_parser("approval", help="say how an approval stands, or wait for it")
    approval.add_argument("confirmation_id")
    approval.add_argument(
        "--wait", type=float, default=0.0, metavar="SECONDS", help="wait this long for a decision"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        with CommsClient() as client:
            if args.command == "check":
                return _check(client)
            if args.command == "queue":
                return _queue(client, args.limit)
            return _approval(client, args.confirmation_id, args.wait)
    except ValueError as error:  # the address, the key or a number is not usable
        print(error, file=sys.stderr)
        return USAGE
    except CommsError as error:
        print(error, file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    raise SystemExit(main())
