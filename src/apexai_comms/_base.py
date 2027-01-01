"""What both clients share: configuration, requests, retries, answers and pagination."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError

from ._version import __version__
from .errors import (
    ApiError,
    CommsError,
    NetworkError,
    ResponseTooLargeError,
    ResponseValidationError,
    error_from_body,
)

API_KEY_ENV = "COMMS_API_KEY"
BASE_URL_ENV = "COMMS_API_URL"
API_PREFIX = "/api/v1"

#: Codes whose answer promises that this request ran nothing, so resending it soon is always safe.
ALWAYS_RETRYABLE = frozenset({"rate_limited", "temporarily_unavailable", "idempotency_in_progress"})
#: Server failures after which an action may have run: resent only where the service says a resend
#: cannot repeat it (``Operation.resends_after_server_failure``).
SERVER_FAILURES = frozenset({500, 502, 503, 504})
#: The service's longest idempotency key and confirmation token.
MAX_HEADER_VALUE = 255
#: The largest answer the client reads, unless ``max_response_bytes`` says otherwise.
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
#: The shortest wait between two asks while an approval is pending, whatever ``Retry-After`` says.
MIN_APPROVAL_POLL = 1.0
#: The shortest wait after HTTP 429. The service counts whole seconds, so its ``Retry-After`` can be
#: a moment too short, and then 0: asking again at once would only spend the next retry.
MIN_RATE_LIMIT_WAIT = 1.0
#: How long one call may go on resending its idempotency key. The service forgets a key after 24
#: hours, also one whose send never finished, and would then run the same request as a new one.
MAX_KEY_AGE = 12 * 60 * 60.0


@dataclass(frozen=True)
class Operation:
    """One API operation, as the recorded contract describes it (see ``_operations.py``)."""

    id: str
    method: str
    path: str
    path_params: tuple[str, ...]
    query_params: tuple[str, ...]
    success_status: int
    body: Any
    body_required: bool
    result: Any
    idempotency_key: bool
    confirmation_token: bool
    retry_safe: bool
    pagination: str | None
    keyset: tuple[str, str] | None
    limit_default: int | None
    deprecated: bool

    @property
    def resends_after_server_failure(self) -> bool:
        """Whether a server failure (500, 502, 503, 504) may be answered by sending again.

        A read, and a send carrying an ``Idempotency-Key``: the service releases a send's key only
        when nothing was sent, and answers its identical retry with the first outcome otherwise.
        Never an approved action's execution: a failure there spends the approval with its outcome
        unknown, and executing it again is refused (``confirmation_invalid``).
        """
        return self.method == "GET" or self.idempotency_key


class _IssuedConfirmation(Protocol):
    """A confirmation the server issued: ``CommunicationConfirmation`` or
    ``ConversationReplyConfirmation``."""

    @property
    def action(self) -> str: ...

    @property
    def confirmation_token(self) -> SecretStr: ...


#: What a method's ``confirmation`` argument takes: the confirmation a prepare call returned (best:
#: its token never has to be handled), or the token itself.
ConfirmationLike = str | SecretStr | _IssuedConfirmation


def secret_confirmation(
    confirmation: ConfirmationLike | None,
) -> SecretStr | _IssuedConfirmation | None:
    """A token passed as text, as a ``SecretStr``: no frame of the SDK keeps it as text."""
    return SecretStr(confirmation) if isinstance(confirmation, str) else confirmation


def idempotency_key(purpose: str, *parts: str | int) -> str:
    """A key for one intended send, the same every time it is built from the same facts.

        key = idempotency_key("order-shipped", order_id)
        client.conversations_reply(conversation_id, request, idempotency_key=key)

    Name what the message is for, then what makes it this one message: an order, a conversation and
    its version. A program that stops halfway and starts again then repeats the key instead of the
    message. The parts are hashed, so none of them is readable in the key.

    The service keeps a key for 24 hours. Later the same key counts as new, and the same request
    runs again, even if the first one never finished and may have been sent. So never wait for a
    key to become free: read the conversation's history, then use a new key if nothing was sent.
    """
    if not purpose or not parts:
        raise ValueError("name the send's purpose and at least one fact that identifies it")
    for part in (purpose, *parts):
        if isinstance(part, bool) or not isinstance(part, (str, int)) or part == "":
            raise TypeError("each part of an idempotency key is a non-empty text or a whole number")
    digest = hashlib.sha256(json.dumps([purpose, *parts]).encode()).hexdigest()
    label = "".join(c if c.isascii() and c.isalnum() else "-" for c in purpose)[:40]
    return f"{label}-{digest[:40]}"


# ---------------------------------------------------------------------- configuration


def _is_loopback(host: str) -> bool:
    """``localhost`` or a loopback address. Not ``*.localhost``: some resolvers ask DNS for it."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_plain_http(base_url: str) -> bool:
    """Whether the (checked) address is plain ``http``, which only this machine is allowed."""
    return base_url.startswith("http://")


def _header_value_problem(value: str) -> str | None:
    """Why a value cannot be a header the service reads (``None`` when it can)."""
    if not value:
        return "is empty"
    if len(value) > MAX_HEADER_VALUE:
        return f"is longer than {MAX_HEADER_VALUE} characters"
    if any(not ("\x21" <= c <= "\x7e") for c in value):
        return "must be printable ASCII without spaces"
    return None


def check_base_url(url: str) -> str:
    """The API's origin, refusing any address the key must not be sent to.

    An ``https`` address, or plain ``http`` only to this machine (``localhost``, ``127.0.0.1``,
    ``::1``): the key travels in every request's ``Authorization`` header. A trailing ``/api/v1``
    is accepted and removed.
    """
    try:
        url = url.strip()
        parts = urlsplit(url)
        # What httpx will read must be usable too: an address it refuses fails here, not at the
        # first call.
        usable = (
            url.isprintable() and " " not in url and parts.port != 0 and bool(httpx.URL(url).host)
        )
    except (ValueError, httpx.InvalidURL):
        usable = False
    if not usable:
        raise ValueError("base_url is not a usable address; it looks like https://comms.example")
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError("base_url must be an https:// address, for example https://comms.example")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise ValueError(
            "base_url must use https:// for any host but this machine: the API key is sent with "
            "every request"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not carry a user name or password")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not carry a query or a fragment")
    path = parts.path.rstrip("/")
    if path.endswith(API_PREFIX):
        path = path[: -len(API_PREFIX)]
    return f"{parts.scheme}://{parts.netloc}{path}"


def secret_key(key: str | SecretStr | None) -> SecretStr | None:
    """A key passed as text, or the environment's, as a ``SecretStr``: no frame of the SDK keeps
    it as text, so a refused address or timeout cannot show it in a traceback."""
    found = key if key is not None else os.environ.get(API_KEY_ENV)
    return SecretStr(found) if isinstance(found, str) else found


def check_api_key(key: SecretStr) -> SecretStr:
    """The key, refusing anything that is not a Comms API credential.

    A Comms credential reads ``cb_<key id>_<secret>``. Refusing anything else means a secret
    pasted by mistake (another service's key) is never sent to the API.
    """
    if (
        not key.get_secret_value().startswith("cb_")
        or _header_value_problem(key.get_secret_value()) is not None
    ):
        raise ValueError(
            "api_key must be a Comms API credential (it starts with cb_); create one on the "
            "console's API credentials page"
        )
    return key


@dataclass(frozen=True)
class ClientConfig:
    base_url: str
    api_key: SecretStr
    timeout: float
    max_retries: int
    max_retry_wait: float
    max_response_bytes: int

    @classmethod
    def create(
        cls,
        api_key: SecretStr | None,
        base_url: str | None,
        *,
        timeout: float,
        max_retries: int,
        max_retry_wait: float,
        max_response_bytes: int,
    ) -> ClientConfig:
        url = base_url if base_url is not None else os.environ.get(BASE_URL_ENV)
        if api_key is None:
            raise ValueError(f"pass api_key, or set {API_KEY_ENV}")
        if url is None:
            raise ValueError(f"pass base_url, or set {BASE_URL_ENV}")
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError("timeout must be a positive number of seconds")
        if max_retries < 0:
            raise ValueError("max_retries must be zero or more")
        if not (math.isfinite(max_retry_wait) and max_retry_wait >= 0):
            raise ValueError("max_retry_wait must be zero or more seconds")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be a positive number of bytes")
        return cls(
            check_base_url(url),
            check_api_key(api_key),
            timeout,
            max_retries,
            max_retry_wait,
            max_response_bytes,
        )


# ---------------------------------------------------------------------- retries


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """``Retry-After`` in seconds, from delay-seconds or an HTTP date.

    ``None`` when the header is absent or unreadable.
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):  # the last: a year without end
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    remaining: float = (when - current).total_seconds()
    return max(0.0, remaining)


def should_retry(
    *,
    attempt: int,
    max_retries: int,
    retry_safe: bool,
    resends_after_server_failure: bool = False,
    token_presented: bool = False,
    status: int | None = None,
    code: str | None = None,
    network: str | None = None,
) -> bool:
    """Whether the failed attempt number ``attempt`` (0 for the first) may be sent again.

    * Never past ``max_retries``.
    * A connection that never opened, or never came free: always (the request did not leave).
    * A lost answer to a request that presented a confirmation token: never.
    * Any other lost answer: only when resending cannot repeat the action (``retry_safe``: a read, a
      send carrying an ``Idempotency-Key``, an approved action's execution, whose confirmation id
      is its key). A completed one is answered with its first result.
    * Any answer to a request that presented a confirmation token: never. The server spent the
      token when it read it, so a resend would only be refused.
    * ``rate_limited``, ``temporarily_unavailable`` and ``idempotency_in_progress``: always, since
      the server says this request ran nothing. ``_Attempts.key_is_old`` ends that long before the
      service forgets the key.
    * ``validation_error`` with HTTP 408: always. The server gave up waiting for the request's body,
      and says nothing was done.
    * A server failure (500, 502, 503, 504) with no code or ``internal_error``: only where the
      service says a resend cannot repeat the action (``resends_after_server_failure``).
    * Anything else (a refusal, ``provider_failure``, which the key keeps, a conflict,
      ``approval_pending``, ``approval_queue_full``): never.
    """
    if attempt >= max_retries:
        return False
    if network is not None:
        return network == "connect" or (retry_safe and not token_presented)
    if token_presented:
        return False
    if code in ALWAYS_RETRYABLE or (status == 408 and code == "validation_error"):
        return True
    if status in SERVER_FAILURES and code in (None, "internal_error"):
        return resends_after_server_failure
    return False


def retry_delay(
    attempt: int, retry_after: float | None, max_retry_wait: float, *, at_least: float = 0.0
) -> float | None:
    """How long to wait before resending, or ``None`` when the server asks for longer than allowed.

    ``at_least`` lengthens a shorter wait, but never past ``max_retry_wait``.
    """
    if retry_after is not None and retry_after > max_retry_wait:
        return None
    wait = retry_after if retry_after is not None else 0.5 * float(2**attempt)
    return min(max(wait, at_least), max_retry_wait)


# ---------------------------------------------------------------------- requests and answers


class _Credentials(httpx.Auth):
    """Adds the key and a confirmation token to a request only as it is sent.

    Neither is ever in a plain dict or a local variable on the way, so a traceback that records
    its frames' locals (an error reporter's default) carries neither. httpx also masks
    ``Authorization`` wherever it prints headers.
    """

    def __init__(self, key: SecretStr, token: SecretStr | None) -> None:
        self._key = key
        self._token = token

    @property
    def presents_token(self) -> bool:
        return self._token is not None

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = "Bearer " + self._key.get_secret_value()
        if self._token is not None:
            request.headers["Confirmation-Token"] = self._token.get_secret_value()
        yield request

    def scrub(self, body: bytes) -> bytes:
        """``body`` without the key and the token, should a server or a proxy echo them: an error
        quotes the answer it stands for."""
        for secret in (self._key, self._token):
            if secret is not None and secret.get_secret_value():
                body = body.replace(secret.get_secret_value().encode(), b"**********")
        return body

    def __repr__(self) -> str:
        return "<credentials>"


@dataclass(frozen=True)
class _Prepared:
    method: str
    url: str
    params: list[tuple[str, str | int | float | bool | None]]
    #: The body: it can carry a customer's words, so it is left out of the repr.
    json: Any = field(repr=False)
    #: Never a secret: those are ``auth``'s.
    headers: dict[str, str]
    auth: _Credentials
    idempotency_key: str | None


_ADAPTERS: dict[str, TypeAdapter[Any]] = {}


def _adapter(key: str, annotation: Any) -> TypeAdapter[Any]:
    adapter = _ADAPTERS.get(key)
    if adapter is None:
        adapter = _ADAPTERS[key] = TypeAdapter(annotation)
    return adapter


def _path_value(op: Operation, name: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{op.id}: {name} must be a non-empty string")
    if value in (".", ".."):
        raise ValueError(f"{op.id}: {name} must not be {value!r}")
    return quote(value, safe="")


#: What no media token holds: a space, a control character, or what divides or escapes a URL.
_NOT_IN_A_TOKEN = re.compile(r"[\s\x00-\x1f\x7f/?#%\\]")


def media_token(op: Operation, value: object) -> object:
    """The token ``media_get`` sends, from the token itself or a stored item's whole ``url``.

    Only the API's own media path is taken off. Any other address, or text that is not one plain
    token, is refused before a request, without being quoted: a token opens the file.
    """
    if not isinstance(value, str):
        return value  # refused with the other path values
    token = value.removeprefix(op.path.partition("{")[0])
    if _NOT_IN_A_TOKEN.search(token):
        raise ValueError(
            f"{op.id}: pass the url of a stored item exactly as conversations_get gave it, or the "
            "token, which is the last part of that url"
        )
    return token


def _query_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _token(op: Operation, confirmation: ConfirmationLike, path: Mapping[str, object]) -> SecretStr:
    if isinstance(confirmation, SecretStr):
        token = confirmation
    elif isinstance(confirmation, str):
        token = SecretStr(confirmation)
    else:
        if not hasattr(confirmation, "confirmation_token"):
            raise TypeError(
                f"{op.id}: this is not a confirmation token. An agent key's prepared action waits "
                "for a person: pass its confirmation_id to execute_when_approved instead"
            )
        # Presenting a token spends it, so refuse before sending rather than waste it.
        if confirmation.action != op.id:
            raise ValueError(
                f"{op.id}: this confirmation was issued for {confirmation.action}, not {op.id}"
            )
        preview = getattr(confirmation, "preview", None)
        issued_for = getattr(preview, "conversation_id", None)
        if issued_for is not None and "conversation_id" in path:
            if str(issued_for) != str(path["conversation_id"]):
                raise ValueError(f"{op.id}: this confirmation was issued for another conversation")
        token = confirmation.confirmation_token
    problem = _header_value_problem(token.get_secret_value())
    if problem is not None:
        raise ValueError(f"{op.id}: the confirmation token {problem}")
    return token


def prepare_request(
    config: ClientConfig,
    op: Operation,
    *,
    path: Mapping[str, object],
    query: Mapping[str, object],
    body: Any,
    idempotency_key: str | None = None,
    confirmation: ConfirmationLike | None = None,
) -> _Prepared:
    route = op.path
    if op.id == "media_get":
        path = {"token": media_token(op, path.get("token"))}
    for name in op.path_params:
        route = route.replace("{" + name + "}", _path_value(op, name, path.get(name)))
    params: list[tuple[str, str | int | float | bool | None]] = [
        (k, _query_value(v)) for k, v in query.items() if v is not None
    ]
    payload: Any = None
    if body is None:
        if op.body_required:
            raise TypeError(f"{op.id}: a request body is required")
    else:
        adapter = _adapter(f"body:{op.id}", op.body)
        value = adapter.validate_python(body)
        payload = adapter.dump_python(value, mode="json", exclude_unset=True, by_alias=True)
    headers = {
        "Accept": "application/json",
        "User-Agent": f"apexai-comms-python/{__version__}",
    }
    key: str | None = None
    if op.idempotency_key:
        key = idempotency_key if idempotency_key is not None else uuid.uuid4().hex
        problem = _header_value_problem(key)
        if problem is not None:
            raise ValueError(f"{op.id}: idempotency_key {problem}")
        headers["Idempotency-Key"] = key
    token = None if confirmation is None else _token(op, confirmation, path)
    auth = _Credentials(config.api_key, token)
    return _Prepared(op.method, config.base_url + route, params, payload, headers, auth, key)


#: Keys whose values an unreadable answer's ``raw`` copy leaves out.
_REDACTED_KEYS = frozenset({"confirmation_token", "secret", "url"})


def _redacted(data: Any) -> Any:
    if isinstance(data, dict):
        return {
            k: "**********" if k in _REDACTED_KEYS and v is not None else _redacted(v)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_redacted(v) for v in data]
    return data


@dataclass(frozen=True)
class _Answer:
    """One HTTP answer. ``body`` is ``None`` when it was larger than the client reads."""

    status: int
    headers: httpx.Headers = field(repr=False)
    body: bytes | None = field(repr=False)

    @property
    def is_success(self) -> bool:
        return 200 <= self.status < 300


class _Body:
    """Collects an answer's body, decompressed, and gives up once it is larger than ``limit``:
    a server cannot make the client hold more than that."""

    def __init__(self, limit: int, headers: httpx.Headers) -> None:
        declared = headers.get("Content-Length", "")
        self._left = limit
        self._chunks: list[bytes] = []
        self.too_large = declared.isascii() and declared.isdigit() and int(declared) > limit

    def add(self, chunk: bytes) -> bool:
        """Whether to read on."""
        self._left -= len(chunk)
        self.too_large = self.too_large or self._left < 0
        if not self.too_large:
            self._chunks.append(chunk)
        return not self.too_large

    def value(self) -> bytes | None:
        return None if self.too_large else b"".join(self._chunks)


def _load(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (ValueError, RecursionError):  # not JSON, cut short, or nested without end
        return _NOT_JSON


def read_answer(op: Operation, answer: _Answer, auth: _Credentials, limit: int) -> Any:
    """The answer as its model, or the ``ResponseValidationError`` that says why it is not
    (returned, for the caller to raise).

    The error carries where the answer and the contract disagree, never the values (a secret, a
    customer's words), and is built outside the validation's ``except`` so that pydantic's error,
    which quotes the input, is not chained to it.
    """
    if answer.body is None:
        return ResponseTooLargeError(
            f"{op.id}: the answer is larger than max_response_bytes ({limit}) and was not read",
            operation=op.id,
        )
    if op.result is None:
        return answer.body
    data = _load(answer.body)
    if data is _NOT_JSON:
        return ResponseValidationError(
            f"{op.id}: the answer is not JSON, or was cut short", operation=op.id
        )
    try:
        return _adapter(f"result:{op.id}", op.result).validate_python(data)
    except ValidationError as exc:
        problems = exc.errors(include_url=False, include_context=False, include_input=False)
    except RecursionError:
        problems = []
    try:
        raw = _redacted(_load(auth.scrub(answer.body)))
    except RecursionError:
        raw = None
    del data
    return ResponseValidationError(
        f"{op.id}: the answer does not match this SDK's contract ({len(problems)} problems); the "
        "server may be newer than this SDK: upgrade apexai-comms",
        operation=op.id,
        raw=raw,
        problems=problems,
    )


_NOT_JSON = object()


#: Empty pages in a row that end a walk: a server that always names one more would never let it end.
MAX_EMPTY_PAGES = 50


class _PageWalker:
    """Works out the next page's query from the page just read, and refuses a page that repeats or
    a run of empty ones."""

    def __init__(
        self, op: Operation, query: Mapping[str, object], max_items: int | None = None
    ) -> None:
        if max_items is not None and max_items < 0:
            raise ValueError("max_items must be zero or more")
        self.op = op
        #: How many more items the caller wants (``None``: all of them).
        self.wanted = max_items
        self.query: dict[str, object] = dict(query)
        self.seen: set[object] = set()
        self._empty = 0
        if op.pagination == "keyset" and self.query.get("limit") is None:
            # A page shorter than the page size is the last: always send the size compared
            # against, so a server that changes its default cannot end the walk early.
            self.query["limit"] = op.limit_default

    def take(self, items: list[Any]) -> list[Any]:
        """The page's items the caller still wants."""
        if self.wanted is None:
            return items
        taken = items[: self.wanted]
        self.wanted -= len(taken)
        return taken

    def advance(self, page: Any) -> bool:
        op = self.op
        self._empty = 0 if page.items else self._empty + 1
        if op.pagination == "cursor":
            cursor = page.next_cursor
            if not page.has_more or not cursor:
                return False
            marker: object = cursor
            self.query["cursor"] = cursor
        elif op.pagination == "page":
            if not page.has_more:
                return False
            marker = page.page + 1
            self.query["page"] = marker
        elif op.pagination == "keyset" and op.keyset is not None:
            items = page.items
            limit = self.query.get("limit")
            if not items or (isinstance(limit, int) and len(items) < limit):
                return False
            when_field, id_field = op.keyset
            last = items[-1]
            marker = (getattr(last, when_field), getattr(last, id_field))
            self.query["before"], self.query["before_id"] = marker
        else:
            raise CommsError(f"{op.id} is not paginated")
        if marker in self.seen:
            raise CommsError(f"{op.id}: the server returned the same page twice; stopping")
        if self._empty >= MAX_EMPTY_PAGES:
            raise CommsError(f"{op.id}: the server returned {self._empty} empty pages; stopping")
        self.seen.add(marker)
        return True


# ---------------------------------------------------------------------- one call's attempts


@dataclass(frozen=True)
class Until:
    """When a helper's call has to be over, on the client's clock: no retry begins at or after
    ``when``. A request under way is cut off then only with ``cuts``: never one that acts, because
    nobody would know what it did."""

    when: float
    cuts: bool

    def leaves_time_for(self, delay: float, now: float) -> bool:
        return now + delay < self.when

    def time_left(self, now: float) -> float:
        return max(self.when - now, _SHORTEST_TIMEOUT)

    def request_timeout(self, usual: float, now: float) -> float:
        """The HTTP timeout of a request sent now."""
        return min(usual, self.time_left(now)) if self.cuts else usual

    def limits_each_step(self, usual: float, clock: Callable[[], float]) -> dict[str, Any]:
        """The ``extensions`` of an httpx request whose every step (connecting, sending, the
        headers, the body) gets the time left when it begins, not when the request began.

        httpx's own timeout is one number for all of them. It reads this dict anew at each step, and
        calls ``trace`` before.
        """
        steps = ("connect", "read", "write", "pool")
        limits = dict.fromkeys(steps, self.request_timeout(usual, clock()))

        def trace(_event: str, _info: Mapping[str, Any]) -> None:
            limits.update(dict.fromkeys(steps, self.request_timeout(usual, clock())))

        return {"timeout": limits, "trace": trace}

    def check(self, now: float) -> None:
        """Between two pieces of an answer: one that trickles in would outlast any HTTP timeout."""
        if self.cuts and now >= self.when:
            raise httpx.ReadTimeout("the time given for this call is over")


#: The clock moves on while a request is prepared: none gets zero seconds or less.
_SHORTEST_TIMEOUT = 0.1


#: Failures of a request that never left this machine.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class _Attempts:
    """One call's attempts, the same for both clients: what each failure is, whether to send the
    request again, and how long to wait first."""

    def __init__(
        self,
        config: ClientConfig,
        op: Operation,
        request: _Prepared,
        wall_clock: Callable[[], float],
    ) -> None:
        self.config = config
        self.op = op
        self.request = request
        self._wall_clock = wall_clock
        self._began = wall_clock()
        self.attempt = 0
        self.earlier: CommsError | None = None

    def network_failure(self, exc: httpx.RequestError) -> NetworkError:
        """What a request that did not complete raises. The transport's exception is not chained:
        its frames hold the request on its way out."""
        kind = "connect" if isinstance(exc, _NEVER_SENT) else "other"
        return NetworkError(
            f"{self.op.id}: {type(exc).__name__}"
            + ("" if kind == "connect" else "; the request may have reached the server"),
            operation=self.op.id,
            kind=kind,
        )

    def error_answer(self, answer: _Answer) -> ApiError:
        return error_from_body(
            answer.status,
            None if answer.body is None else self.request.auth.scrub(answer.body),
            operation=self.op.id,
            retry_after=parse_retry_after(answer.headers.get("Retry-After")),
        )

    def result(self, answer: _Answer) -> Any:
        """A successful answer's value. The action ran: an answer that cannot be read is raised,
        never asked for again, and says which idempotency key the request carried."""
        value = read_answer(self.op, answer, self.request.auth, self.config.max_response_bytes)
        if isinstance(value, CommsError):
            value.earlier = self.earlier
            value.idempotency_key = self.request.idempotency_key
            raise value
        return value

    def resend_after(self, failure: CommsError) -> float | None:
        """Seconds to wait before sending again, or ``None``: then ``failure`` is the answer."""
        failure.earlier = self.earlier
        failure.idempotency_key = self.request.idempotency_key
        config, op = self.config, self.op
        if isinstance(failure, NetworkError):
            resend = should_retry(
                attempt=self.attempt,
                max_retries=config.max_retries,
                retry_safe=op.retry_safe,
                token_presented=self.request.auth.presents_token,
                network=failure.kind,
            )
            delay = retry_delay(self.attempt, None, config.max_retry_wait) if resend else None
        elif isinstance(failure, ApiError):
            delay = retry_delay(
                self.attempt,
                failure.retry_after,
                config.max_retry_wait,
                at_least=MIN_RATE_LIMIT_WAIT if failure.status == 429 else 0.0,
            )
            resend = delay is not None and should_retry(
                attempt=self.attempt,
                max_retries=config.max_retries,
                retry_safe=op.retry_safe,
                resends_after_server_failure=op.resends_after_server_failure,
                token_presented=self.request.auth.presents_token,
                status=failure.status,
                code=failure.code,
            )
        else:  # pragma: no cover - the callers pass only these two
            resend, delay = False, None
        if not resend or delay is None:
            return None
        self.earlier = failure
        self.attempt += 1
        return delay

    def key_is_old(self) -> bool:
        """Whether this call began so long ago that the service may soon forget its idempotency
        key: asked after each wait, since a computer that sleeps makes a short wait long."""
        age = self._wall_clock() - self._began
        return self.request.idempotency_key is not None and age > MAX_KEY_AGE


# ---------------------------------------------------------------------- the two callers


class SyncCaller:
    """The synchronous transport: one request, its retries, and its answer."""

    _config: ClientConfig
    _http: httpx.Client
    _sleep: Callable[[float], None] = staticmethod(time.sleep)
    _clock: Callable[[], float] = staticmethod(time.monotonic)
    _wall_clock: Callable[[], float] = staticmethod(time.time)

    def _send(self, request: _Prepared, until: Until | None) -> _Answer:
        """One attempt: at most ``max_response_bytes`` of the answer is kept.

        httpx limits each read, not all of them together: headers that come a few bytes at a time
        can outlast ``until``.
        """
        timeout = self._config.timeout
        extensions: dict[str, Any] = {}
        if until is not None and until.cuts:
            extensions = until.limits_each_step(timeout, self._clock)
        with self._http.stream(
            request.method,
            request.url,
            params=request.params,
            json=request.json,
            headers=request.headers,
            auth=request.auth,
            timeout=timeout,
            extensions=extensions,
            follow_redirects=False,
        ) as response:
            body = _Body(self._config.max_response_bytes, response.headers)
            if not body.too_large:
                for chunk in response.iter_bytes():
                    if not body.add(chunk):
                        break
                    if until is not None:
                        until.check(self._clock())
            return _Answer(response.status_code, response.headers, body.value())

    def _call(
        self,
        op: Operation,
        *,
        path: Mapping[str, object],
        query: Mapping[str, object],
        body: Any,
        idempotency_key: str | None = None,
        confirmation: ConfirmationLike | None = None,
        until: Until | None = None,
    ) -> Any:
        request = prepare_request(
            self._config,
            op,
            path=path,
            query=query,
            body=body,
            idempotency_key=idempotency_key,
            confirmation=confirmation,
        )
        attempts = _Attempts(self._config, op, request, self._wall_clock)
        while True:
            failure: CommsError
            try:
                answer = self._send(request, until)
            except httpx.RequestError as exc:
                failure = attempts.network_failure(exc)
            else:
                if answer.is_success:
                    return attempts.result(answer)
                failure = attempts.error_answer(answer)
            delay = attempts.resend_after(failure)
            if delay is None:
                raise failure
            if until is not None and not until.leaves_time_for(delay, self._clock()):
                raise failure
            self._sleep(delay)
            if attempts.key_is_old():
                raise failure
            if until is not None and not until.leaves_time_for(0.0, self._clock()):
                raise failure  # the wait ended late, as when the computer slept

    def _iterate(
        self,
        op: Operation,
        *,
        path: Mapping[str, object],
        query: Mapping[str, object],
        max_items: int | None = None,
    ) -> Iterator[Any]:
        walker = _PageWalker(op, query, max_items)
        while walker.wanted != 0:
            page = self._call(op, path=path, query=walker.query, body=None)
            yield from walker.take(page.items)
            if not walker.advance(page):
                return


class AsyncCaller:
    """The asynchronous transport: ``SyncCaller``'s loop, awaited; the rules are ``_Attempts``'."""

    _config: ClientConfig
    _http: httpx.AsyncClient
    _clock: Callable[[], float] = staticmethod(time.monotonic)
    _wall_clock: Callable[[], float] = staticmethod(time.time)

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def _send(self, request: _Prepared, until: Until | None) -> _Answer:
        """One attempt, cut off when its time is over if ``until`` says so."""
        timeout = self._config.timeout
        if until is None or not until.cuts:
            return await self._exchange(request, timeout)
        left = until.time_left(self._clock())
        try:
            async with asyncio.timeout(left):
                return await self._exchange(request, min(timeout, left))
        except TimeoutError:
            raise httpx.ReadTimeout("the time given for this call is over") from None

    async def _exchange(self, request: _Prepared, timeout: float) -> _Answer:
        """One request and its answer: at most ``max_response_bytes`` of that is kept."""
        async with self._http.stream(
            request.method,
            request.url,
            params=request.params,
            json=request.json,
            headers=request.headers,
            auth=request.auth,
            timeout=timeout,
            follow_redirects=False,
        ) as response:
            body = _Body(self._config.max_response_bytes, response.headers)
            if not body.too_large:
                async for chunk in response.aiter_bytes():
                    if not body.add(chunk):
                        break
            return _Answer(response.status_code, response.headers, body.value())

    async def _call(
        self,
        op: Operation,
        *,
        path: Mapping[str, object],
        query: Mapping[str, object],
        body: Any,
        idempotency_key: str | None = None,
        confirmation: ConfirmationLike | None = None,
        until: Until | None = None,
    ) -> Any:
        request = prepare_request(
            self._config,
            op,
            path=path,
            query=query,
            body=body,
            idempotency_key=idempotency_key,
            confirmation=confirmation,
        )
        attempts = _Attempts(self._config, op, request, self._wall_clock)
        while True:
            failure: CommsError
            try:
                answer = await self._send(request, until)
            except httpx.RequestError as exc:
                failure = attempts.network_failure(exc)
            else:
                if answer.is_success:
                    return attempts.result(answer)
                failure = attempts.error_answer(answer)
            delay = attempts.resend_after(failure)
            if delay is None:
                raise failure
            if until is not None and not until.leaves_time_for(delay, self._clock()):
                raise failure
            await self._sleep(delay)
            if attempts.key_is_old():
                raise failure
            if until is not None and not until.leaves_time_for(0.0, self._clock()):
                raise failure  # the wait ended late, as when the computer slept

    async def _iterate(
        self,
        op: Operation,
        *,
        path: Mapping[str, object],
        query: Mapping[str, object],
        max_items: int | None = None,
    ) -> AsyncIterator[Any]:
        walker = _PageWalker(op, query, max_items)
        while walker.wanted != 0:
            page = await self._call(op, path=path, query=walker.query, body=None)
            for item in walker.take(page.items):
                yield item
            if not walker.advance(page):
                return


def confirmation_id_of(confirmation: object) -> str:
    """The confirmation id from a ``PendingApproval``, an ``ApprovalResource`` or the id itself."""
    if isinstance(confirmation, str):
        value = confirmation
    elif isinstance(confirmation, BaseModel) and hasattr(confirmation, "approval"):
        value = confirmation.approval.confirmation_id
    elif isinstance(confirmation, BaseModel) and hasattr(confirmation, "confirmation_id"):
        value = confirmation.confirmation_id
    else:
        raise TypeError("pass a PendingApproval, an ApprovalResource, or a confirmation id")
    if not value:
        raise ValueError("the confirmation id is empty")
    return str(value)
