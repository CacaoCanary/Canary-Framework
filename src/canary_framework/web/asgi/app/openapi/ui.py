"""Serve an OpenAPI document and its interactive UI."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import ClassVar

from pydantic_core import to_json

from canary_framework.core import init
from canary_framework.web.asgi.app.app import App
from canary_framework.web.asgi.app.http.response import Response
from canary_framework.web.asgi.app.openapi.document import openapi
from canary_framework.web.asgi.app.openapi.operation import _JSON, _JSON_MEDIA, operation
from canary_framework.web.asgi.app.routing.routes import get

_SWAGGER = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5"


class OpenAPI(App):
    """An opt-in application with its own OpenAPI document and two interactive views.

    继承该类即可开启三条文档路由。覆盖 `build_document()` 定制文档，
    或使用独立的 `openapi()` 函数决定文档由谁提供。
    """

    title = "Canary API"
    version = "0.1.0"
    description = ""
    security_schemes: ClassVar[Mapping[str, _JSON]] = {}
    swagger_js = f"{_SWAGGER}/swagger-ui-bundle.js"
    swagger_css = f"{_SWAGGER}/swagger-ui.css"
    redoc_js = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"

    def build_document(self) -> _JSON:
        """Generate the document once after the routes are assembled."""
        document = openapi(
            self.endpoints,
            self.title,
            self.version,
            description=self.description,
            security_schemes=self.security_schemes,
        )
        if self.max_body_size is not None:
            for path in document["paths"].values():
                for operation in path.values():
                    if "requestBody" in operation:
                        operation["responses"].setdefault(
                            "413", {"description": "Request body too large"}
                        )
        return document

    @init
    def _describe_api(self) -> None:
        self._document = to_json(self.build_document())

    @get("/openapi.json")
    @operation(include_in_schema=False)
    async def openapi_json(self) -> Response:
        return Response(self._document, media_type=_JSON_MEDIA)

    @get("/docs")
    @operation(include_in_schema=False)
    async def swagger_ui(self) -> Response:
        return self._page(
            f'<link rel="stylesheet" href="{escape(self.swagger_css)}">'
            '<div id="swagger-ui"></div>'
            f'<script src="{escape(self.swagger_js)}"></script>'
            '<script>SwaggerUIBundle({url:"./openapi.json",dom_id:"#swagger-ui",'
            "validatorUrl:null,queryConfigEnabled:false})</script>"
        )

    @get("/redoc")
    @operation(include_in_schema=False)
    async def redoc(self) -> Response:
        return self._page(
            '<div id="redoc"></div>'
            f'<script src="{escape(self.redoc_js)}"></script>'
            '<script>Redoc.init("./openapi.json",{disableGoogleFont:true},'
            'document.getElementById("redoc"))</script>'
        )

    _relative_routes = (openapi_json, swagger_ui, redoc)

    def _page(self, body: str) -> Response:
        html = (
            '<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{escape(self.title)}</title></head><body>{body}</body></html>"
        )
        return Response(html, media_type="text/html; charset=utf-8")
