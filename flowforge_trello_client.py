"""Bounded Trello REST transport using dedicated operator credentials."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import Any, BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORIGIN = "https://api.trello.com/1"
CARD_FIELDS = "id,idBoard,idList,name,desc,closed,shortLink,labels,due"
MAX_RESPONSE = 8 * 1024 * 1024


class RemoteError(ValueError):
    def __init__(self, code: str, message: str, *, ambiguous: bool = False):
        super().__init__(message)
        self.code = code
        self.ambiguous = ambiguous


def trello_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{24}", value):
        raise ValueError("Expected a full Trello ID")
    return value


def board_locator(value: str) -> str:
    """Extract a board reference, never an address to send credentials to."""
    if len(value) > 1024:
        raise RemoteError(
            "invalid_board",
            "Expected a Trello board ID, short link or https://trello.com/b/... URL",
        )
    ref = r"(?:[a-f0-9]{24}|[A-Za-z0-9]{8})"
    match = re.fullmatch(rf"(?:https://trello[.]com/b/({ref})(?:/[\w%~-]+)?/?|({ref}))", value)
    if not match:
        raise RemoteError(
            "invalid_board",
            "Expected a Trello board ID, short link or https://trello.com/b/... URL",
        )
    return match.group(1) or match.group(2)


@dataclass(frozen=True)
class BoardInfo:
    board_id: str
    workspace_id: str
    name: str
    lists: tuple[tuple[str, str], ...]


def _remote_name(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or not value.isprintable():
        raise ValueError("Invalid resource name")
    return value


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


@dataclass(frozen=True)
class RemoteCard:
    id: str
    board_id: str
    list_id: str
    title: str
    description: str
    closed: bool
    short_link: str
    labels: tuple[tuple[str, str], ...] = ()
    due: str | None = None

    @property
    def url(self) -> str:
        return f"https://trello.com/c/{self.short_link}"

    @classmethod
    def parse(cls, raw: Any) -> RemoteCard:
        title, description, closed, short_link = (
            raw["name"],
            raw["desc"],
            raw["closed"],
            raw["shortLink"],
        )
        if (
            not isinstance(title, str)
            or not isinstance(description, str)
            or type(closed) is not bool
            or not isinstance(short_link, str)
            or not re.fullmatch(r"[a-zA-Z0-9]+", short_link)
        ):
            raise ValueError("Invalid card fields")
        labels = []
        for label in raw["labels"]:
            if not isinstance(label["name"], str):
                raise ValueError("Invalid card label")
            labels.append((trello_id(label["id"]), label["name"]))
        due = raw.get("due")
        if due is not None and not isinstance(due, str):
            raise ValueError("Invalid card due date")
        return cls(
            trello_id(raw["id"]),
            trello_id(raw["idBoard"]),
            trello_id(raw["idList"]),
            title,
            description,
            closed,
            short_link,
            tuple(sorted(set(labels))),
            due,
        )


@dataclass(frozen=True)
class RemoteAction:
    id: str
    kind: str
    writer: str
    data: dict[str, Any]

    @classmethod
    def parse(cls, raw: Any) -> RemoteAction:
        if not isinstance(raw["type"], str) or not isinstance(raw["data"], dict):
            raise ValueError("Invalid action fields")
        return cls(
            trello_id(raw["id"]), raw["type"], trello_id(raw["idMemberCreator"]), raw["data"]
        )


class TrelloClient:
    def __init__(
        self,
        key: str,
        token: str,
        *,
        transport: Callable[..., BinaryIO] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        page_size: int = 1000,
    ):
        if not all(re.fullmatch(r"[a-zA-Z0-9._~-]+", value) for value in (key, token)):
            raise RemoteError(
                "auth_required", "Set FLOWFORGE_TRELLO_API_KEY and FLOWFORGE_TRELLO_API_TOKEN"
            )
        self._authorization = f'OAuth oauth_consumer_key="{key}", oauth_token="{token}"'
        self._open = transport or build_opener(_NoRedirect()).open
        self._sleep = sleep
        self._page_size = page_size

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> TrelloClient:
        values = os.environ if env is None else env
        return cls(
            values.get("FLOWFORGE_TRELLO_API_KEY", ""), values.get("FLOWFORGE_TRELLO_API_TOKEN", "")
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
    ) -> Any:
        url = f"{ORIGIN}/{path}"
        if query:
            url += "?" + urlencode(query)
        request = Request(
            url,
            headers={"Authorization": self._authorization, "Accept": "application/json"},
            method=method,
        )
        write = method != "GET"
        for attempt in range(3):
            delay = float(2**attempt)
            try:
                with self._open(request, timeout=15) as response:
                    body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE:
                    raise ValueError("Response too large")
                return json.loads(body)
            except HTTPError as exc:
                status = exc.code
                retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                exc.close()
                if status in {401, 403}:
                    raise RemoteError(
                        "auth_required", "Check the Trello credentials and board access"
                    ) from None
                if status == 404:
                    raise RemoteError("inaccessible", "Trello resource is inaccessible") from None
                transient = status in {408, 429, 500, 502, 503, 504}
                if write or not transient or attempt == 2:
                    raise RemoteError(
                        "remote_error",
                        f"Trello returned HTTP {status}",
                        ambiguous=write and transient,
                    ) from None
                if status == 429:
                    delay = _retry_delay(retry_after, delay)
            except (OSError, HTTPException, URLError):
                if write or attempt == 2:
                    raise RemoteError(
                        "remote_error", "Trello connection failed", ambiguous=write
                    ) from None
            except (ValueError, RecursionError):
                raise RemoteError(
                    "remote_error", "Invalid Trello response", ambiguous=write
                ) from None
            self._sleep(delay)
        raise AssertionError("unreachable")

    def _pages(self, path: str, query: dict[str, str]) -> Iterator[Any]:
        query = {"limit": str(self._page_size), **query}
        seen: set[str] = set()
        for _ in range(1000):
            page = self._request("GET", path, query=query)
            if not isinstance(page, list):
                raise RemoteError("remote_error", "Invalid Trello collection")
            if not page:
                return
            fresh = False
            for item in page:
                remote_id = _decode(lambda raw: trello_id(raw["id"]), item)
                if remote_id not in seen:
                    seen.add(remote_id)
                    fresh = True
                    yield item
            if len(page) < self._page_size:
                return
            if not fresh or query.get("before") == remote_id:
                break
            query["before"] = remote_id
        raise RemoteError("remote_error", "Trello pagination made insufficient progress")

    def discover_board(self, locator: str) -> BoardInfo:
        ref = board_locator(locator)
        raw = self._request(
            "GET", f"boards/{ref}", query={"fields": "id,idOrganization,shortLink,name,closed"}
        )

        def parse_board(data: dict[str, Any]) -> tuple[str, str, str]:
            board = trello_id(data["id"])
            expected = board if len(ref) == 24 else data["shortLink"]
            if ref != expected or data["closed"] is not False:
                raise ValueError("Closed or mismatched board")
            return board, trello_id(data["idOrganization"]), _remote_name(data["name"])

        board, workspace, name = _decode(parse_board, raw)
        raw = self._request(
            "GET",
            f"boards/{board}/lists",
            query={"filter": "open", "fields": "id,idBoard,name,closed"},
        )

        def parse_lists(data: Any) -> tuple[tuple[str, str], ...]:
            if not isinstance(data, list):
                raise ValueError("Invalid list collection")
            result = []
            seen = set()
            for item in data:
                key = trello_id(item["id"])
                if key in seen or item["idBoard"] != board or item["closed"] is not False:
                    raise ValueError("Invalid Ready list")
                seen.add(key)
                result.append((key, _remote_name(item["name"])))
            return tuple(result)

        return BoardInfo(board, workspace, name, _decode(parse_lists, raw))

    def cards(self, board_id: str) -> Iterator[RemoteCard]:
        for raw in self._pages(
            f"boards/{trello_id(board_id)}/cards", {"fields": CARD_FIELDS, "filter": "open"}
        ):
            yield _decode(RemoteCard.parse, raw)

    def card(self, card_id: str) -> RemoteCard:
        raw = self._request("GET", f"cards/{trello_id(card_id)}", query={"fields": CARD_FIELDS})
        card = _decode(RemoteCard.parse, raw)
        if card.id != card_id:
            raise RemoteError("remote_error", "Trello returned a different card ID")
        return card

    def actions(self, card_id: str) -> Iterator[RemoteAction]:
        for raw in self._pages(f"cards/{trello_id(card_id)}/actions", {"filter": "all"}):
            yield _decode(RemoteAction.parse, raw)

    def board_workspace(self, board_id: str) -> str:
        raw = self._request(
            "GET", f"boards/{trello_id(board_id)}", query={"fields": "id,idOrganization"}
        )
        if _decode(lambda value: trello_id(value["id"]), raw) != board_id:
            raise RemoteError("remote_error", "Trello returned a different board ID")
        return _decode(lambda value: trello_id(value["idOrganization"]), raw)

    def list_board(self, list_id: str) -> str:
        raw = self._request(
            "GET", f"lists/{trello_id(list_id)}", query={"fields": "id,idBoard,closed"}
        )
        if _decode(lambda value: trello_id(value["id"]), raw) != list_id:
            raise RemoteError("remote_error", "Trello returned a different list ID")
        closed = _decode(lambda value: value["closed"], raw)
        if closed is not False:
            raise RemoteError("conflict", "Trello list is closed or its state is unknown")
        return _decode(lambda value: trello_id(value["idBoard"]), raw)

    def writer(self) -> str:
        return _decode(
            lambda raw: trello_id(raw["id"]),
            self._request("GET", "members/me", query={"fields": "id"}),
        )

    def move(self, card_id: str, list_id: str) -> None:
        self._request("PUT", f"cards/{trello_id(card_id)}", query={"idList": trello_id(list_id)})

    def comment(self, card_id: str, text: str) -> str:
        raw = self._request(
            "POST", f"cards/{trello_id(card_id)}/actions/comments", query={"text": text}
        )
        return _decode(lambda value: trello_id(value["id"]), raw, ambiguous=True)


def _decode(parser: Callable[[Any], Any], raw: Any, *, ambiguous: bool = False) -> Any:
    try:
        return parser(raw)
    except (KeyError, TypeError, ValueError):
        raise RemoteError(
            "remote_error", "Invalid Trello response fields", ambiguous=ambiguous
        ) from None


def _retry_delay(value: str, fallback: float) -> float:
    if value.isascii() and value.isdecimal():
        return min(5, int(value[:10]))
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return min(5, max(0, (retry_at - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return fallback
