"""The iter_ methods walk every page, in each of the API's three pagination styles."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import UUID, FakeApi, answer, make_async_client, make_client, run, sample
from strict_server import Answer, StrictServer, call, example, model

from apexai_comms import CommsError, errors


def _conversation(n: int) -> dict[str, Any]:
    item = sample({"$ref": "#/components/schemas/ConversationResource"})
    item["id"] = f"00000000-0000-4000-8000-{n:012d}"
    return item


def _contact(n: int) -> dict[str, Any]:
    item = sample({"$ref": "#/components/schemas/ContactSummaryResource"})
    item["id"] = f"00000000-0000-4000-8000-{n:012d}"
    return item


def _delivery(n: int) -> dict[str, Any]:
    item = sample({"$ref": "#/components/schemas/WebhookDeliveryResource"})
    item["delivery_id"] = f"00000000-0000-4000-8000-{n:012d}"
    item["created_at"] = f"2026-12-01T12:00:{60 - n:02d}Z"
    return item


def test_cursor_pages_follow_next_cursor_until_the_last() -> None:
    api = FakeApi(
        answer(
            200,
            {"items": [_conversation(1), _conversation(2)], "has_more": True, "next_cursor": "c2"},
        ),
        answer(200, {"items": [_conversation(3)], "has_more": False, "next_cursor": None}),
    )
    client, _ = make_client(api)
    ids = [c.id for c in client.iter_conversations_list(status="open", limit=2)]
    assert ids == [_conversation(n)["id"] for n in (1, 2, 3)]
    assert dict(api.requests[0].url.params) == {"status": "open", "limit": "2"}
    assert dict(api.requests[1].url.params) == {"status": "open", "limit": "2", "cursor": "c2"}


def test_cursor_pages_stop_when_there_is_no_next_cursor() -> None:
    api = FakeApi(answer(200, {"items": [_conversation(1)], "has_more": True, "next_cursor": None}))
    client, _ = make_client(api)
    assert len(list(client.iter_conversations_list())) == 1
    assert len(api.requests) == 1


def test_a_repeated_cursor_stops_instead_of_looping() -> None:
    page = {"items": [_conversation(1)], "has_more": True, "next_cursor": "same"}
    api = FakeApi(answer(200, page), answer(200, page))
    client, _ = make_client(api)
    with pytest.raises(CommsError, match="same page twice"):
        list(client.iter_conversations_list())
    assert len(api.requests) == 2


def test_numbered_pages_count_up_until_has_more_is_false() -> None:
    api = FakeApi(
        answer(200, {"items": [_contact(1)], "page": 1, "limit": 1, "has_more": True}),
        answer(200, {"items": [_contact(2)], "page": 2, "limit": 1, "has_more": True}),
        answer(200, {"items": [], "page": 3, "limit": 1, "has_more": False}),
    )
    client, _ = make_client(api)
    assert len(list(client.iter_contacts_list(q="smith", limit=1))) == 2
    assert [r.url.params.get("page") for r in api.requests] == [None, "2", "3"]
    assert all(r.url.params["q"] == "smith" for r in api.requests)


def test_keyset_pages_continue_from_the_last_entry() -> None:
    first = [_delivery(n) for n in range(1, 3)]
    api = FakeApi(
        answer(200, {"items": first}),
        answer(200, {"items": [_delivery(3)]}),
    )
    client, _ = make_client(api)
    got = list(client.iter_webhook_deliveries_list(endpoint_id=UUID, limit=2))
    assert [d.delivery_id for d in got] == [
        first[0]["delivery_id"],
        first[1]["delivery_id"],
        _delivery(3)["delivery_id"],
    ]
    second = dict(api.requests[1].url.params)
    assert second["before_id"] == first[1]["delivery_id"]
    assert second["before"].startswith("2026-12-01T12:00:58")
    assert len(api.requests) == 2  # a short page is the last


def test_keyset_pages_use_the_contracts_default_page_size() -> None:
    full = [_delivery(n % 59 + 1) for n in range(50)]
    for i, item in enumerate(full):
        item["delivery_id"] = f"00000000-0000-4000-8000-{i:012d}"
    api = FakeApi(answer(200, {"items": full}), answer(200, {"items": []}))
    client, _ = make_client(api)
    assert len(list(client.iter_webhook_deliveries_list())) == 50
    assert len(api.requests) == 2
    # The size compared against is always sent: a server that changes its default cannot make
    # a full page look like the last one.
    assert [r.url.params.get("limit") for r in api.requests] == ["50", "50"]


def test_the_async_iterators_walk_the_same_pages() -> None:
    api = FakeApi(
        answer(200, {"items": [_conversation(1)], "has_more": True, "next_cursor": "c2"}),
        answer(200, {"items": [_conversation(2)], "has_more": False}),
    )
    client, _ = make_async_client(api)

    async def collect() -> list[str]:
        return [c.id async for c in client.iter_conversations_list()]

    assert run(collect()) == [_conversation(1)["id"], _conversation(2)["id"]]


def test_a_server_that_always_names_one_more_empty_page_ends_the_walk(
    server: StrictServer, flavour: str
) -> None:
    def empty(_call: Any) -> Answer:
        cursor = f"c{len(server.calls)}"
        listed = {"items": [], "has_more": True, "next_cursor": cursor}
        return Answer(200, example("conversations_list", **listed))

    server.on("conversations_list", empty)
    with pytest.raises(errors.CommsError, match="50 empty pages"):
        call(server, flavour, "iter_conversations_list")
    assert len(server.calls) == 50
    # A few empty pages on the way to a full one are no reason to stop.
    server.calls.clear()
    full = example("conversations_list", items=[model("ConversationResource")], has_more=False)
    server.on("conversations_list", *[empty] * 9, Answer(200, full))
    assert len(call(server, flavour, "iter_conversations_list")) == 1
