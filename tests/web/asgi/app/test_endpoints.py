"""接口表：应用单元拍平之后的全部接口，以及只靠它生成一份 OpenAPI 文档。"""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError

import pytest
from pydantic import BaseModel

from canary_framework import dep
from canary_framework.web.asgi.app import (
    App,
    Request,
    Response,
    Router,
    WebSocket,
    delete,
    get,
    post,
    websocket,
)
from canary_framework.web.asgi.app.openapi import openapi

pytestmark = pytest.mark.functional


class Reader(BaseModel):
    id: int
    name: str


class NewReader(BaseModel):
    name: str


class ReaderApi(Router, prefix="/readers"):
    @get
    async def search(self, keyword: str | None = None, tag: tuple[str, ...] = ()) -> list[Reader]:
        """按关键字找读者。

        第二段不进摘要。
        """
        return []

    @get("/{reader_id}")
    async def show(self, reader_id: int) -> Reader:
        return Reader(id=reader_id, name="七")

    @post(status=201)
    async def create(self, body: NewReader) -> Reader:
        return Reader(id=1, name=body.name)

    @delete("/{reader_id}")
    async def remove(self, reader_id: int) -> None:
        return None

    @websocket("/{reader_id}/live")
    async def live(self, socket: WebSocket, reader_id: int) -> None:
        """OpenAPI 不描述 WebSocket：生成文档时跳过它。"""


class Api(Router, prefix="/api"):
    readers = dep(ReaderApi)

    @post("/echo")
    async def echo(self, request: Request, body: bytes = b"") -> Response:
        return Response(body)


class Library(App):
    api = dep(Api)

    @get("/health")
    async def health(self) -> None:
        pass


# ---------------------------------------------------------------- the table


async def test_endpoints_are_the_flattened_table_own_first_then_by_declaration() -> None:
    async with Library() as app:
        assert [(e.method, e.path) for e in app.endpoints] == [
            ("GET", "/health"),
            ("POST", "/api/echo"),
            ("GET", "/api/readers"),
            ("GET", "/api/readers/{reader_id}"),
            ("POST", "/api/readers"),
            ("DELETE", "/api/readers/{reader_id}"),
            ("WEBSOCKET", "/api/readers/{reader_id}/live"),
        ]
        assert isinstance(app.endpoints, tuple)


async def test_an_endpoint_describes_its_method() -> None:
    async with Library() as app:
        create = next(e for e in app.endpoints if e.name == "ReaderApi.create")
        assert (create.method, create.path, create.status) == ("POST", "/api/readers", 201)
        assert create.returns is Reader
        assert getattr(create.call, "__self__", None) is app.api.readers
        assert repr(create) == "<Endpoint POST /api/readers -> ReaderApi.create>"

        remove = next(e for e in app.endpoints if e.name == "ReaderApi.remove")
        assert remove.returns is type(None)

        echo = next(e for e in app.endpoints if e.name == "Api.echo")
        assert echo.returns is Response


async def test_params_say_where_each_value_comes_from() -> None:
    async with Library() as app:
        by_name = {e.name: e for e in app.endpoints}

        described = [
            (p.name, p.source, p.annotation, p.required) for p in by_name["ReaderApi.search"].params
        ]
        assert described == [
            ("keyword", "query", str | None, False),
            ("tag", "query", tuple[str, ...], False),
        ]
        assert by_name["ReaderApi.search"].params[0].default is None

        (reader_id,) = by_name["ReaderApi.show"].params
        assert (reader_id.name, reader_id.source, reader_id.annotation) == (
            "reader_id",
            "path",
            int,
        )
        assert reader_id.required
        assert reader_id.default is inspect.Parameter.empty
        assert repr(reader_id) == "<Param reader_id from path>"

        (body,) = by_name["ReaderApi.create"].params
        assert (body.source, body.annotation, body.required) == ("body", NewReader, True)

        request, raw = by_name["Api.echo"].params
        assert (request.source, request.annotation) == ("request", Request)
        assert (raw.source, raw.annotation, raw.default) == ("body", bytes, b"")


async def test_a_router_mounted_twice_is_listed_under_both_prefixes() -> None:
    class Twice(App):
        api = dep(Api)
        readers = dep(ReaderApi)

    async with Twice() as app:
        paths = [e.path for e in app.endpoints if e.name == "ReaderApi.show"]
        assert paths == ["/api/readers/{reader_id}", "/readers/{reader_id}"]


def test_endpoints_are_not_there_before_init() -> None:
    with pytest.raises(AttributeError):
        _ = Library().endpoints


async def test_openapi_preserves_nested_routes_and_query_defaults() -> None:
    async with Library() as app:
        paths = openapi(app.endpoints, "Library")["paths"]

    assert set(paths) == {"/health", "/api/echo", "/api/readers", "/api/readers/{reader_id}"}
    search = paths["/api/readers"]["get"]
    assert search["summary"] == "按关键字找读者。"
    assert search["description"] == "第二段不进摘要。"
    keyword, tag = search["parameters"]
    assert keyword["schema"] == {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}
    assert tag["schema"] == {"type": "array", "items": {"type": "string"}, "default": []}
    assert search["responses"]["200"]["content"]["application/json"]["schema"] == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/Reader"},
    }
    assert set(paths["/api/readers"]["post"]["responses"]) == {"201", "415", "422"}
    assert set(paths["/api/readers/{reader_id}"]["delete"]["responses"]) == {"204", "422"}


async def test_documentation_cannot_rewrite_the_dispatch_plan() -> None:
    async with Library() as app:
        create = next(e for e in app.endpoints if e.name == "ReaderApi.create")
        with pytest.raises(FrozenInstanceError):
            create.status = 500  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            create.params[0].source = "query"  # type: ignore[misc]
        assert create.status == 201 and create.params[0].source == "body"
