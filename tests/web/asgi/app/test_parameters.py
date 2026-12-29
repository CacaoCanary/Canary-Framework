"""显式 HTTP 来源与注入的统一绑定。"""

from __future__ import annotations

from typing import Annotated, Any, cast

import httpx
import pytest
from pydantic import BaseModel, Field

from canary_framework import DeclarationError
from canary_framework.web.asgi.app import (
    App,
    Body,
    Cookie,
    File,
    Form,
    Header,
    Inject,
    Path,
    Query,
    Response,
    UploadFile,
    WebSocket,
    get,
    head,
    options,
    post,
    websocket,
)

pytestmark = pytest.mark.functional


class Item(BaseModel):
    name: str
    count: int


def account(
    number: Annotated[int, Path("account_id")],
    x_team: Annotated[str, Header()],
) -> str:
    return f"{x_team}/{number}"


class Api(App):
    max_body_size = 4096

    @post("/accounts/{account_id}")
    async def create(
        self,
        who: Annotated[str, Inject(account)],
        data: Annotated[Item, Body()],
        values: Annotated[list[int], Header("X-Score")],
        tags: Annotated[list[str], Query("tag")],
        page: Annotated[int, Query("p"), Field(gt=0)] = 1,
        language: Annotated[str, Cookie("lang")] = "en",
    ) -> dict[str, Any]:
        return {
            "who": who,
            "data": data,
            "scores": values,
            "tags": tags,
            "page": page,
            "language": language,
        }

    @post("/upload")
    async def upload(
        self,
        title: Annotated[str, Form("name")],
        files: Annotated[list[UploadFile], File("attachment")],
        cover: Annotated[UploadFile | None, File()] = None,
    ) -> dict[str, Any]:
        return {
            "title": title,
            "files": [(file.filename, await file.read()) for file in files],
            "cover": await cover.read() if cover else None,
        }

    @post("/form")
    async def form(self, ids: Annotated[list[int], Form()]) -> list[int]:
        return ids

    @post("/echo")
    async def echo(self, content: Annotated[bytes, Body(), Field(min_length=2)]) -> Response:
        return Response(content)

    @head("/echo")
    async def probe(self) -> Response:
        return Response("ready")

    @options("/echo")
    async def methods(self) -> Response:
        return Response(status=204, headers={"allow": "HEAD, POST, OPTIONS"})

    @get("/item", validate_response=True)
    async def typed(self, valid: bool = True) -> Item:
        value: Any = {"name": "test", "count": "3", "internal": "removed"} if valid else {}
        return cast(Item, value)


async def test_sources_apply_to_injected_and_explicit_arguments() -> None:
    async with (
        Api() as api,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client,
    ):
        headers = [("x-team", "A"), ("X-Score", "4"), ("X-Score", "5"), ("cookie", "lang=zh")]
        resp = await client.post(
            "/accounts/7?tag=x&tag=y&p=2", headers=headers, json={"name": "tea", "count": 8}
        )
        assert resp.json() == {
            "who": "A/7",
            "data": {"name": "tea", "count": 8},
            "scores": [4, 5],
            "tags": ["x", "y"],
            "page": 2,
            "language": "zh",
        }

        resp = await client.post("/accounts/no?p=0", json={})
        assert resp.status_code == 422
        assert {tuple(e["loc"]) for e in resp.json()["detail"]} == {
            ("header", "x-team"),
            ("header", "X-Score"),
            ("path", "account_id"),
            ("query", "tag"),
            ("query", "p"),
            ("body", "name"),
            ("body", "count"),
        }


async def test_forms_and_files_are_bound_as_separate_kinds() -> None:
    async with (
        Api() as api,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client,
    ):
        resp = await client.post("/form", data={"ids": ["2", "3"]})
        assert resp.json() == [2, 3]
        resp = await client.post(
            "/upload",
            data={"name": "demo"},
            files=[
                ("attachment", ("a.txt", b"alpha")),
                ("attachment", ("b.txt", b"beta")),
                ("cover", ("cover.txt", b"text")),
            ],
        )
        assert resp.json() == {
            "title": "demo",
            "files": [["a.txt", "alpha"], ["b.txt", "beta"]],
            "cover": "text",
        }
        resp = await client.post("/upload", data={"name": "demo", "attachment": "not a file"})
        assert resp.status_code == 422
        assert resp.json()["detail"][0]["loc"] == ["file", "attachment"]
        assert (await client.post("/upload", files={"name": ("f", b"x")})).status_code == 422


async def test_selected_response_validation_and_body_limit() -> None:
    async with (
        Api() as api,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client,
    ):
        assert (await client.post("/echo", content=b"raw")).content == b"raw"
        assert (await client.post("/echo", content=b"x")).status_code == 422
        assert (await client.post("/echo", content=b"x" * 4097)).status_code == 413
        assert (await client.head("/echo")).headers["content-length"] == "5"
        assert (await client.options("/echo")).headers["allow"] == "HEAD, POST, OPTIONS"
        assert (await client.get("/item")).json() == {"name": "test", "count": 3}
        failed = await client.get("/item?valid=false")
        assert failed.status_code == 500
        assert failed.json() == {"detail": "Internal Server Error"}


class Multiple(App):
    @post
    async def handler(self, arg: Annotated[str, Header(), Query()]) -> None: ...


class Conflict(App):
    @post
    async def handler(self, arg: Annotated[str, Header(), Inject(account)]) -> None: ...


class BadPath(App):
    @post
    async def handler(self, arg: Annotated[str, Path("bad")]) -> None: ...


class BadFile(App):
    @post
    async def handler(self, arg: Annotated[bytes, File()]) -> None: ...


class Mixed(App):
    @post
    async def handler(self, body: bytes, arg: Annotated[str, Form()]) -> None: ...


class Duplicate(App):
    @post
    async def handler(self, body: bytes, arg: Annotated[str, Body()]) -> None: ...


@pytest.mark.parametrize(
    ("app", "reason"),
    [
        (Multiple, "multiple parameter sources"),
        (Conflict, "conflicting sources"),
        (BadPath, "invalid path"),
        (BadFile, "UploadFile"),
        (Mixed, "conflicting request body"),
        (Duplicate, "conflicting request body"),
    ],
)
async def test_invalid_combinations_are_detected_before_serving(
    app: type[App], reason: str
) -> None:
    with pytest.raises(DeclarationError, match=reason):
        await app().init()


async def test_invalid_return_type_and_socket_form_are_rejected() -> None:
    class BadReturn(App):
        @get(validate_response=True)
        async def raw(self) -> Response:
            return Response()

    class BadSocket(App):
        @websocket
        async def upload(self, socket: WebSocket, name: Annotated[str, Form()]) -> None:
            pass

    with pytest.raises(DeclarationError, match="response annotation"):
        await BadReturn().init()
    with pytest.raises(DeclarationError, match="has no form"):
        await BadSocket().init()
    with pytest.raises(DeclarationError, match="non-empty name"):
        Header("")
