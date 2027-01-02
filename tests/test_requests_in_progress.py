"""Tests for noticing that a request's client has gone (`browl.requests_in_progress.while_connected`)."""

import asyncio
import json
from typing import Any

import pytest
from starlette.types import Message

from tests.helpers import TestClient, make_app, until
from tests.test_search_page import search_stage
from tests.test_trees import loaded

pytestmark = pytest.mark.usefixtures("data_dir")

CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "search", "arguments": {"query": "muscle heart", "any_order": True}},
}
TEXT = "q=muscle+heart&match=any-order"


@pytest.mark.parametrize(
    ("path", "query", "body"),
    [
        ("/_browl/search", TEXT, None),
        ("/_browl/search", f"{TEXT}&suggest=1", None),
        ("/_browl/api/v1/search", TEXT, None),
        ("/_browl/mcp", "", CALL),
    ],
    ids=["page", "suggestions", "api", "mcp"],
)
def test_search_cancelled(path: str, query: str, body: object, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a search whose client goes is cancelled, without an error logged, however it was asked for."""
    app = make_app()
    sent: list[Message] = []
    ended: list[str] = []

    async def request() -> None:
        searching = asyncio.Event()

        async def search(*args: object) -> None:
            searching.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise

        app.state.search.search = search
        messages: list[Message] = [
            {"type": "http.request", "body": b"" if body is None else json.dumps(body).encode(), "more_body": False}
        ]

        async def receive() -> Message:
            if messages:
                return messages.pop()
            await searching.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message)

        headers = [(b"host", b"example.org"), (b"accept", b"application/json, text/event-stream")]
        headers += [(b"content-type", b"application/json")] if body else []
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST" if body else "GET",
            "scheme": "http",
            "server": ("example.org", 80),
            "client": ("127.0.0.1", 1),
            "root_path": "",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": headers,
        }
        task = asyncio.create_task(app(scope, receive, send))
        await until(task.done, "the request to end")
        await task

    client: TestClient
    with loaded(app, search_stage()) as client:
        client.call(request)
    assert ended == ["cancelled"]
    assert sent[0]["status"] == (200 if body else 499)
    assert [record for record in caplog.records if record.levelname == "ERROR"] == []
