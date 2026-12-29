"""OpenAPI 从接口表生成，文档路由按需加入应用。"""

from __future__ import annotations

from typing import Any, ClassVar

import httpx
import pytest
from pydantic import BaseModel, Field, computed_field

from canary_framework import DeclarationError, dep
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
from canary_framework.web.asgi.app.openapi import OpenAPI, openapi, operation

pytestmark = pytest.mark.functional


class Record(BaseModel):
    name: str = Field(alias="readerName")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def length(self) -> int:
        return len(self.name)


class Legacy:
    class Record(BaseModel):
        legacy_id: int


class Problem(BaseModel):
    detail: str


class Records(Router, prefix="/records"):
    @get("/{identifier}")
    async def show(self, identifier: int, q: str | None = None, limit: int = 5) -> list[Record]:
        """Look up a record.

        Search in the current catalog.
        """
        return []

    @operation(
        operation_id="createRecord",
        tags=["records"],
        summary="Save record",
        description="Custom description",
        security=[{"key": []}],
        responses={
            400: Problem,
            401: "Sign in",
            422: {"description": "Bad data"},
            "default": Problem,
        },
        deprecated=True,
    )
    @post(status=201)
    async def create(self, body: Record) -> Record:
        return body

    @post("/legacy")
    async def old(self, body: Legacy.Record) -> Legacy.Record:
        return body

    @post("/bytes")
    async def echo(self, request: Request, body: bytes | None = None) -> Response:
        return Response(body or b"")

    @delete("/{identifier}")
    async def delete_one(self, identifier: int) -> None:
        pass

    @get("/hidden")
    @operation(include_in_schema=False)
    async def hidden(self) -> int:
        return 42

    @websocket("/stream")
    async def subscribe(self, socket: WebSocket) -> None:
        pass


class Library(OpenAPI):
    records = dep(Records)
    title = "Library <Catalog>"
    description = "Books and loans"
    version = "1.2.3"
    security_schemes: ClassVar[dict[str, dict[str, Any]]] = {
        "key": {"type": "apiKey", "in": "header", "name": "X-Key"}
    }


def model(document: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    schema = data["content"]["application/json"]["schema"]
    key = schema["$ref"].removeprefix("#/components/schemas/")
    return dict(document["components"]["schemas"][key])


async def test_document_matches_http_and_wire_models_even_with_name_collisions() -> None:
    async with (
        Library() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        result = await client.get("/openapi.json")
        assert result.status_code == 200 and result.headers["content-type"] == "application/json"
        document = result.json()
        assert (await client.get("/records/hidden")).json() == 42
        response = await client.post("/records", json={"readerName": "Eva"})
        assert response.status_code == 201
        assert response.json() == {"name": "Eva", "length": 3}

    assert document["openapi"] == "3.1.0"
    assert document["info"] == {
        "title": Library.title,
        "version": "1.2.3",
        "description": "Books and loans",
    }
    assert document["components"]["securitySchemes"] == Library.security_schemes
    paths = document["paths"]
    assert set(paths) == {"/records", "/records/{identifier}", "/records/legacy", "/records/bytes"}

    create = paths["/records"]["post"]
    assert create["summary"] == "Save record"
    assert create["description"] == "Custom description"
    assert create["operationId"] == "createRecord" and create["deprecated"] is True
    assert create["tags"] == ["records"]
    assert create["security"] == [{"key": []}]
    assert create["requestBody"]["required"] is True
    assert set(model(document, create["requestBody"])["properties"]) == {"readerName"}
    responses = create["responses"]
    assert set(model(document, responses["201"])["properties"]) == {"name", "length"}
    assert set(model(document, responses["400"])["properties"]) == {"detail"}
    assert set(model(document, responses["default"])["properties"]) == {"detail"}
    assert responses["401"]["description"] == "Sign in"
    assert responses["422"]["description"] == "Bad data"
    old = paths["/records/legacy"]["post"]
    assert set(model(document, old["responses"]["200"])["properties"]) == {"legacy_id"}

    detail = paths["/records/{identifier}"]
    show = detail["get"]
    assert show["summary"] == "Look up a record."
    assert show["description"] == "Search in the current catalog."
    identifier, q, limit = show["parameters"]
    assert identifier == {
        "name": "identifier",
        "in": "path",
        "required": True,
        "schema": {"type": "integer"},
    }
    assert q["in"] == "query" and q["required"] is False and q["schema"]["default"] is None
    assert limit["schema"]["default"] == 5
    assert "422" in show["responses"]
    assert detail["delete"]["responses"]["204"] == {"description": "No Content"}

    binary = paths["/records/bytes"]["post"]
    assert "parameters" not in binary
    assert binary["requestBody"] == {
        "required": False,
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }
    assert binary["responses"]["200"] == {"description": "OK"}


async def test_docs_are_ordinary_routes_with_replaceable_assets_and_no_remote_validation() -> None:
    class Local(Library):
        swagger_js = "/assets/swagger.js"
        swagger_css = "/assets/swagger.css"
        redoc_js = "/assets/redoc.js?v=2&lang=zh"
        generated = 0

        def build_document(self) -> dict[str, Any]:
            self.generated += 1
            return {**super().build_document(), "x-build": 42}

    async with (
        Local() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        swagger = await client.get("/docs")
        redoc = await client.get("/redoc")
        assert "/assets/swagger.js" in swagger.text and "/assets/swagger.css" in swagger.text
        assert "validatorUrl:null" in swagger.text
        assert "/assets/redoc.js?v=2&amp;lang=zh" in redoc.text
        for response in (swagger, redoc):
            assert response.headers["content-type"] == "text/html; charset=utf-8"
            assert "./openapi.json" in response.text and "cdn.jsdelivr.net" not in response.text
            assert "Library &lt;Catalog&gt;" in response.text
        for _ in range(2):
            assert (await client.get("/openapi.json")).json()["x-build"] == 42
        assert app.generated == 1


async def test_plain_app_is_unchanged_and_can_export_an_independent_document() -> None:
    class Plain(App):
        @get("/a")
        @get("/b")
        async def ping(self) -> str:
            return "pong"

    async with (
        Plain() as app,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get("/openapi.json")).status_code == 404
        document = openapi(iter(app.endpoints), "Docs")
        ids = {item["get"]["operationId"] for item in document["paths"].values()}
        assert ids == {Plain.ping.__qualname__, f"{Plain.ping.__qualname__}_2"}
        assert document["components"] == {"schemas": {}}
        with pytest.raises(DeclarationError, match="duplicate GET"):
            openapi(app.endpoints * 2, "Twice")


async def test_nested_models_and_document_metadata_are_not_shared_between_instances() -> None:
    async with Library() as app:

        def export() -> dict[str, Any]:
            return openapi(app.endpoints, app.title, security_schemes=app.security_schemes)

        first = export()
        first["components"]["securitySchemes"]["key"]["name"] = "another"
        first["paths"]["/records"]["post"]["responses"]["422"]["description"] = "New"
        second = export()
        assert second["components"]["securitySchemes"]["key"]["name"] == "X-Key"
        assert second["paths"]["/records"]["post"]["responses"]["422"]["description"] == "Bad data"


async def test_explicit_operation_ids_must_be_unique() -> None:
    class Duplicate(OpenAPI):
        @get("/first")
        @get("/second")
        @operation(operation_id="same")
        async def same(self) -> str:
            return ""

    with pytest.raises(DeclarationError, match="duplicate operationId"):
        await Duplicate().init()


async def test_a_security_scheme_must_be_declared() -> None:
    class Unknown(OpenAPI):
        records = dep(Records)

    with pytest.raises(DeclarationError, match="unknown security scheme"):
        await Unknown().init()


async def test_one_openapi_template_cannot_use_two_parameter_names() -> None:
    class Templates(OpenAPI):
        @get("/{id}")
        async def read(self, id: str) -> str:
            return id

        @delete("/{name}")
        async def remove(self, name: str) -> None:
            pass

    with pytest.raises(DeclarationError, match="conflicting path templates"):
        await Templates().init()


async def test_invalid_error_responses_are_rejected() -> None:
    class BadCode(OpenAPI):
        @get
        @operation(responses={"error": "oops"})
        async def read(self) -> None:
            pass

    class BadShape(OpenAPI):
        @get
        @operation(responses={400: {"content": {}}})
        async def read(self) -> None:
            pass

    with pytest.raises(DeclarationError, match="invalid response code"):
        await BadCode().init()
    with pytest.raises(DeclarationError, match="needs a description"):
        await BadShape().init()


def test_wire_inputs_are_flattened_and_form_files_share_one_body() -> None:
    """只读取接口表，独立验证提供者树、别名与多文件的文档形状。"""
    from types import SimpleNamespace
    from typing import Annotated, cast

    from canary_framework.web.asgi.app import Endpoint

    def field(source: str, name: str, annotation: Any = str, **options: Any) -> SimpleNamespace:
        return SimpleNamespace(
            source=source, name=name, annotation=annotation, required=True, **options
        )

    def describe(*params: SimpleNamespace) -> dict[str, Any]:
        endpoint = SimpleNamespace(
            name="test",
            call=describe,
            path="/save",
            method="POST",
            status=200,
            returns=Response,
            params=params,
        )
        spec = openapi([cast(Endpoint, endpoint)], "Test")
        return dict(spec["paths"]["/save"]["post"])

    name = field("form", "title", alias="name")
    urlencoded = describe(name)["requestBody"]
    assert urlencoded["required"] is True
    assert urlencoded["content"]["application/x-www-form-urlencoded"]["schema"]["required"] == [
        "name"
    ]

    key = field("header", "token", alias="X-Key")
    nested = field("inject", "current", inputs=[field("inject", "session", inputs=[key])])
    operation = describe(
        key,
        nested,
        field("cookie", "language", alias="lang"),
        name,
        field("file", "image", object),
        field("file", "photos", Annotated[list[object], "array"]),
    )
    assert [(p["in"], p["name"]) for p in operation["parameters"]] == [
        ("header", "x-key"),
        ("cookie", "lang"),
    ]
    form = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert form["required"] == ["name", "image", "photos"]
    assert form["properties"]["image"] == {"type": "string", "format": "binary"}
    assert form["properties"]["photos"] == {"type": "array", "items": form["properties"]["image"]}
