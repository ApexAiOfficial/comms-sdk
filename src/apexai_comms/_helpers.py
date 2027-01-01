"""The helpers both clients add to the API's own methods."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Literal

from ._following import (
    ApprovalDecision,
    ApprovalRef,
    DeliveryReport,
    DeliveryTarget,
    follow_approval,
    follow_delivery,
)
from ._methods import AsyncMethods, SyncMethods
from ._steps import adrive, drive
from .worker import AsyncDecide, Decide, Pass, WorkResult, work_one

#: The reply queue's own most.
MAX_QUEUE_LIMIT = 50
MIN_QUEUE_POLL = 1.0


def _check_queue(limit: int, poll_interval: float | None) -> None:
    if not 1 <= limit <= MAX_QUEUE_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_QUEUE_LIMIT}")
    if poll_interval is not None and not poll_interval >= MIN_QUEUE_POLL:
        raise ValueError(f"poll_interval must be at least {MIN_QUEUE_POLL:g} second")


class SyncHelpers(SyncMethods):
    """Helpers built from the API's methods: none sends twice, and none decides for a person."""

    def wait_for_approval(
        self,
        approval: ApprovalRef,
        *,
        timeout: float = 900.0,
        poll_interval: float = 2.0,
        max_poll_interval: float = 30.0,
    ) -> ApprovalDecision:
        """Wait until a person has decided, and say how: nothing is executed.

        It asks after ``poll_interval`` seconds, then less and less often, at most
        ``max_poll_interval`` apart. After ``timeout`` seconds without a decision it raises
        ``ApprovalTimeoutError``; the approval still waits. To run the action too, call
        ``execute_when_approved``.
        """
        return drive(
            self,
            follow_approval(
                approval,
                timeout=timeout,
                poll_interval=poll_interval,
                max_poll_interval=max_poll_interval,
            ),
        )

    def wait_for_delivery(
        self,
        target: DeliveryTarget,
        *,
        timeout: float = 120.0,
        poll_interval: float = 1.0,
        max_poll_interval: float = 15.0,
    ) -> DeliveryReport:
        """Follow one message until its fate is known: it only reads, and never sends again.

        ``target`` is what ``conversations_reply``, ``communications_create`` or
        ``execute_when_approved`` returned, or a message's id. A Telegram Business reply is followed
        in its conversation (``conversations:read``), anything else by its id
        (``communications:read``). ``unknown`` is an answer, not a failure: the message may have
        reached the customer. Without a final state after ``timeout`` seconds it raises
        ``DeliveryTimeoutError``.

        For a Telegram Business reply, pass the reply, not its message's id. When nobody knows its
        end, the reply says ``unknown`` at once, but the id can stay ``PENDING`` until the time is
        up. With only the id, read the reply's ``delivery`` in its conversation
        (``conversations_get``).
        """
        return drive(
            self,
            follow_delivery(
                target,
                timeout=timeout,
                poll_interval=poll_interval,
                max_poll_interval=max_poll_interval,
            ),
        )

    def work_reply_queue(
        self,
        decide: Decide,
        *,
        limit: int = 20,
        provenance: Literal["ai", "human"] = "ai",
        poll_interval: float | None = None,
        stop: threading.Event | None = None,
    ) -> Iterator[WorkResult]:
        """Work through the conversations whose customer is waiting, one ``WorkResult`` each.

        ``decide`` gets a ``QueueTask`` and returns a ``Reply``, a ``HandOver`` or a ``Skip`` (see
        ``apexai_comms.worker`` for the rules kept around it). One pass looks at everything the
        queue shows, which is at most 50, and works at most ``limit`` of them; one that no program
        may answer now (``not_now``) does not count. With ``poll_interval`` it looks again that many
        seconds after each pass, and works a conversation again only once it has changed. Set
        ``stop``, or leave the loop, to end it between two conversations. ``provenance`` is ``"ai"``
        unless a person writes the texts; an agent key may only say ``"ai"``.

        It needs ``conversations:read``, ``conversations:reply`` and ``conversations:manage``.
        """
        _check_queue(limit, poll_interval)
        look = Pass(limit)
        while True:
            queue = self.conversations_reply_queue(limit=MAX_QUEUE_LIMIT)
            for item in look.begin(queue.items):
                if look.full:
                    break
                if stop is not None and stop.is_set():
                    return
                result = look.unchanged(item)
                if result is None:
                    result = drive(self, work_one(item, decide, provenance))
                look.add(result)
                yield result
            if poll_interval is None:
                return
            if stop is None:
                self._sleep(poll_interval)
            elif stop.wait(poll_interval):
                return


class AsyncHelpers(AsyncMethods):
    """``SyncHelpers``, awaited: the same steps, run by the asynchronous client."""

    async def wait_for_approval(
        self,
        approval: ApprovalRef,
        *,
        timeout: float = 900.0,
        poll_interval: float = 2.0,
        max_poll_interval: float = 30.0,
    ) -> ApprovalDecision:
        """As ``CommsClient.wait_for_approval``."""
        return await adrive(
            self,
            follow_approval(
                approval,
                timeout=timeout,
                poll_interval=poll_interval,
                max_poll_interval=max_poll_interval,
            ),
        )

    async def wait_for_delivery(
        self,
        target: DeliveryTarget,
        *,
        timeout: float = 120.0,
        poll_interval: float = 1.0,
        max_poll_interval: float = 15.0,
    ) -> DeliveryReport:
        """As ``CommsClient.wait_for_delivery``."""
        return await adrive(
            self,
            follow_delivery(
                target,
                timeout=timeout,
                poll_interval=poll_interval,
                max_poll_interval=max_poll_interval,
            ),
        )

    async def work_reply_queue(
        self,
        decide: AsyncDecide,
        *,
        limit: int = 20,
        provenance: Literal["ai", "human"] = "ai",
        poll_interval: float | None = None,
        stop: asyncio.Event | None = None,
    ) -> AsyncIterator[WorkResult]:
        """As ``CommsClient.work_reply_queue``; ``decide`` may be a coroutine function."""
        _check_queue(limit, poll_interval)
        look = Pass(limit)
        while True:
            queue = await self.conversations_reply_queue(limit=MAX_QUEUE_LIMIT)
            for item in look.begin(queue.items):
                if look.full:
                    break
                if stop is not None and stop.is_set():
                    return
                result = look.unchanged(item)
                if result is None:
                    result = await adrive(self, work_one(item, decide, provenance))
                look.add(result)
                yield result
            if poll_interval is None:
                return
            if stop is None:
                await self._sleep(poll_interval)
                continue
            try:
                await asyncio.wait_for(stop.wait(), poll_interval)
            except TimeoutError:
                continue
            return
