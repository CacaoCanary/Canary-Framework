"""单元中间件、拦截与挂载路径隔离。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, MutableMapping
from typing import Any

import httpx
import pytest

from canary_framework import Canary, DeclarationError, LifecycleError, dep, init, start, stop
from canary_framework.test import running
from canary_framework.web.asgi.app import (
    App,
    CallNext,
    Connection,
    Guard,
    HTTPError,
    Middleware,
    Request,
    Response,
    Router,
    SocketNext,
    WebSocket,
    error,
    get,
    post,
    use,
    websocket,
)

pytestmark = pytest.mark.functional


def client(app: App) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")


async def test_declared_layers_are_bound_per_mount_and_use_normal_units() -> None:
    events: list[str] = []

    class Audit(Canary):
        @start
        def open(self) -> None:
            events.append("audit+")

        @stop
        def close(self) -> None:
            events.append("audit-")

    class Trace(Middleware):
        audit = dep(Audit)

        @start
        def open(self) -> None:
            events.append("trace+")

        @stop
        def close(self) -> None:
            events.append("trace-")

        async def handle(self, request: Request, call_next: CallNext) -> Response:
            events.append(type(self).__name__ + "+")
            try:
                return await call_next(request)
            finally:
                events.append(type(self).__name__ + "-")

    class Outer(Trace): ...

    class Inner(Trace): ...

    class LeftOnly(Trace): ...

    class Handler(Trace): ...

    class First(Trace): ...

    class Last(Trace): ...

    @use(Inner)
    class Shared(Router, prefix="/devices"):
        inner = dep(Inner)
        handler = dep(Handler)
        first = dep(First)
        last = dep(Last)

        @use(First, Handler)
        @get("/{name}")
        @use(Last)
        async def one(self, request: Request, name: str) -> str:
            events.append(name)
            return str(request.scope["canary.route"])

    @use(LeftOnly)
    class Left(Router, prefix="/left"):
        left = dep(LeftOnly)
        shared = dep(Shared)

    class Right(Router, prefix="/right"):
        shared = dep(Shared)

    @use(Outer)
    class Base(App):
        outer = dep(Outer)

    @use(Trace)
    class Api(Base):
        trace = dep(Trace)
        left = dep(Left)
        right = dep(Right)

    async with running(Api) as api, client(api) as http:
        assert api.left.shared is api.right.shared
        assert api.left.shared.inner.audit is api.trace.audit
        assert events == ["audit+", *(["trace+"] * 7)]
        for side in ("left", "right"):
            events.clear()
            response = await http.get(f"/{side}/devices/abc")
            assert response.json() == f"/{side}/devices/{{name}}"
            layers = ["Outer", "Trace"]
            if side == "left":
                layers.append("LeftOnly")
            layers.extend(["Inner", "First", "Handler", "Last"])
            assert events == [
                *(name + "+" for name in layers),
                "abc",
                *(name + "-" for name in reversed(layers)),
            ]
        events.clear()
    assert events == [*(["trace-"] * 7), "audit-"]


class Auth(Guard):
    async def check(self, connection: Connection) -> bool:
        return connection.headers.get("x-user") == "admin"


@use(Auth)
class Secured(Router, prefix="/protected"):
    auth = dep(Auth)

    @post("/{code}")
    async def submit(self, code: int, body: dict[str, int]) -> int:
        return code + body["amount"]

    @get
    async def other(self) -> str:
        return "welcome"

    @websocket("/{code}")
    async def watch(self, socket: WebSocket, code: int) -> None:
        await socket.send(str(code))


class SecuredApp(App):
    protected = dep(Secured)

    @error(HTTPError)
    def denied(self, request: Request, exc: HTTPError) -> Response:
        return Response.json(
            {"path": request.path_params, "reason": exc.detail},
            status=exc.status,
            headers=exc.headers,
        )


async def test_guard_runs_before_binding_uses_error_handlers_and_respects_replacements() -> None:
    class Allow(Auth):
        async def check(self, connection: Connection) -> bool:
            return True

    async with running(SecuredApp) as app, client(app) as http:
        response = await http.post("/protected/bad", content=b"bad")
        assert response.status_code == 403
        assert response.json() == {"path": {"code": "bad"}, "reason": "Forbidden"}
        assert (await http.head("/protected")).status_code == 403
        assert (await http.get("/protected/missing")).status_code == 405
        assert (await http.get("/wrong")).status_code == 404
        response = await http.post("/protected/bad", headers={"x-user": "admin"})
        assert response.status_code == 422
    async with running(SecuredApp, {Auth: Allow()}) as api, client(api) as http:
        assert (await http.post("/protected/4", json={"amount": 6})).json() == 10


async def test_short_circuit_and_native_asgi_wrapper_apply_to_fallbacks() -> None:
    class Cache(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            if request.headers.get("x-cache"):
                return Response("hit")
            response = await call_next(request)
            response.headers["x-fresh"] = "1"
            return response

    @use(Cache)
    class Api(App):
        cache = dep(Cache)

        @init
        def wrap(self) -> None:
            original = self.app

            async def wrapper(scope: Any, receive: Any, send: Any) -> None:
                scope["wrapped"] = True
                await original(scope, receive, send)

            self.app = wrapper

        @get("/test")
        async def get_test(self, request: Request) -> bool:
            return bool(request.scope["wrapped"])

    async with running(Api) as api, client(api) as http:
        fresh = await http.get("/test")
        assert fresh.json() is True and fresh.headers["x-fresh"] == "1"
        for uri in ("/test", "/not-found"):
            assert (await http.post(uri, headers={"x-cache": "yes"})).text == "hit"
        assert (await http.get("/not-found")).status_code == 404
        assert (await http.post("/test")).headers["allow"] == "GET, HEAD"


async def test_websocket_guards_and_middleware_wrap_handshake_and_endpoint() -> None:
    events: list[str] = []

    class Audit(Middleware):
        async def handle_websocket(self, socket: WebSocket, call_next: SocketNext) -> None:
            events.append(socket.scope.get("canary.route", "missing"))
            try:
                await call_next(socket)
            finally:
                events.append("exit")

    class HttpOnly(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            return Response("http only")

    @use(Audit, HttpOnly)
    class Web(SecuredApp):
        audit = dep(Audit)
        http_only = dep(HttpOnly)

    async def talk(app: App, path: str, user: bytes) -> list[MutableMapping[str, Any]]:
        sent: list[MutableMapping[str, Any]] = []
        scope: dict[str, Any] = {
            "type": "websocket",
            "path": path,
            "headers": [(b"x-user", user)],
            "query_string": b"",
            "extensions": {"websocket.http.response": {}},
        }

        async def receive() -> dict[str, str]:
            return {"type": "websocket.connect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            sent.append(message)

        await app(scope, receive, send)
        return sent

    async with running(Web) as web, client(web) as http:
        assert (await http.get("/protected")).text == "http only"
        assert (await talk(web, "/bad", b"admin"))[0]["status"] == 404
        denied = await talk(web, "/protected/1", b"guest")
        assert denied[0]["type"] == "websocket.http.response.start"
        assert denied[0]["status"] == 403
        passed = await talk(web, "/protected/2", b"admin")
        assert passed[0]["type"] == "websocket.accept"
        assert passed[1]["text"] == "2"
        assert passed[2]["code"] == 1000
    assert events == ["missing", "exit", "/protected/{code}", "exit", "/protected/{code}", "exit"]


async def test_next_and_request_state_are_isolated_and_next_cannot_be_replayed() -> None:
    gate = asyncio.Barrier(2)

    class Track(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            async def receive() -> dict[str, Any]:
                return {"type": "http.disconnect"}

            with pytest.raises(RuntimeError, match="original"):
                await call_next(Request(request.scope, receive))
            request.scope["name"] = request.path_params["name"]
            await gate.wait()
            response = await call_next(request)
            with pytest.raises(RuntimeError, match="already"):
                await call_next(request)
            return response

    class Api(App):
        track = dep(Track)

        @get("/{name}")
        @use(Track)
        async def show(self, name: str, request: Request) -> str:
            return str(request.scope["name"])

    async with running(Api) as api, client(api) as http:
        a, b = await asyncio.wait_for(asyncio.gather(http.get("/a"), http.get("/b")), 3)
        assert (a.json(), b.json()) == ("a", "b")


async def test_guard_raises_or_returns_none_and_invalid_return_values_fail_closed() -> None:
    class Rule(Guard):
        async def check(self, connection: Connection) -> bool | None:
            if connection.path == "/reject":
                raise HTTPError(401, "login")
            if connection.path == "/invalid":
                return "false"  # type: ignore[return-value]
            return None

    class Bad(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            return None  # type: ignore[return-value]

    @use(Rule)
    class Api(App):
        rule = dep(Rule)
        bad = dep(Bad)

        @get("/bad")
        @use(Bad)
        async def never(self) -> None:
            pytest.fail("unexpected call")

        @get
        async def root(self) -> str:
            return "ok"

    async with running(Api) as api, client(api) as http:
        assert (await http.get("/reject")).status_code == 401
        assert (await http.get("/invalid")).status_code == 500
        assert (await http.get("/bad")).status_code == 500
        assert (await http.get("/")).json() == "ok"


async def test_bad_declarations_fail_before_requests() -> None:
    with pytest.raises(DeclarationError, match="classes"):
        use()
    with pytest.raises(DeclarationError, match="classes"):
        use(Canary)  # type: ignore[arg-type]

    class Missing(App):
        @get
        @use(Auth)
        async def root(self) -> None: ...

    class NoRoute(App):
        auth = dep(Auth)

        @use(Auth)
        async def method(self) -> None: ...

    class Incomplete(Guard): ...

    class Bad(Middleware):
        def handle(self, request: Request, call_next: CallNext) -> Response:  # type: ignore[override]
            return Response()

    class BadGuard(Guard):
        async def check(self) -> bool:  # type: ignore[override]
            return False

    with pytest.raises(DeclarationError, match=r"requires dep\(Auth\)"):
        await Missing().init()
    with pytest.raises(DeclarationError, match="requires a route"):
        await NoRoute().init()
    for kind, match in [(Incomplete, "implement check"), (Bad, "async def"), (BadGuard, "check")]:
        root = use(kind)(type("Root", (App,), {"layer": dep(kind)}))
        with pytest.raises(DeclarationError, match=match):
            await root().init()


async def test_task_cancellation_unwinds_middleware_without_calling_error_handlers() -> None:
    entered = asyncio.Event()
    events: list[str] = []

    class Audit(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            try:
                return await call_next(request)
            finally:
                events.append("exit")

    @use(Audit)
    class Api(App):
        audit = dep(Audit)

        @get
        async def slow(self) -> None:
            entered.set()
            await asyncio.Event().wait()

        @error(Exception)
        async def fail(self, request: Request, exc: Exception) -> None:
            pytest.fail("cancellation was routed to an exception handler")

    async with running(Api) as api, client(api) as http:
        task = asyncio.create_task(http.get("/"))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert events == ["exit"]


async def test_recovery_cannot_reuse_an_upload_from_a_failed_call() -> None:
    readers: list[AsyncIterator[bytes]] = []

    class Api(App):
        @post("/")
        async def delayed(self, request: Request) -> Response:
            source = request.stream(scope="request")
            readers.append(source)
            return Response(source)

        @error(LifecycleError)
        async def recover(self, request: Request, exc: LifecycleError) -> Response:
            assert "budget" in str(exc)
            with pytest.raises(LifecycleError):
                await anext(readers[0])
            return Response("recovered", status=409)

    async with Api() as app, client(app) as http:
        response = await http.post("/", content=b"data")
        assert response.status_code == 409 and response.text == "recovered"


async def test_replacing_a_stream_with_a_short_response_revokes_the_upload() -> None:
    readers: list[AsyncIterator[bytes]] = []

    class Replace(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            await call_next(request)
            return Response("replaced")

    @use(Replace)
    class Api(App):
        replace = dep(Replace)

        @post("/")
        async def delayed(self, request: Request) -> Response:
            source = request.stream(scope="request")
            readers.append(source)
            return Response(source)

    async with Api() as app, client(app) as http:
        assert (await http.post("/", content=b"data")).text == "replaced"
        with pytest.raises(LifecycleError):
            await anext(readers[0])


async def test_short_circuit_expires_even_an_unused_continuation() -> None:
    saved: list[tuple[Request, CallNext]] = []
    sockets: list[tuple[WebSocket, SocketNext]] = []

    class Block(Middleware):
        async def handle(self, request: Request, call_next: CallNext) -> Response:
            saved.append((request, call_next))
            with pytest.raises(RuntimeError, match="middleware task"):
                await asyncio.ensure_future(call_next(request))
            return Response(status=403)

        async def handle_websocket(self, socket: WebSocket, call_next: SocketNext) -> None:
            sockets.append((socket, call_next))
            raise HTTPError(403)

    @use(Block)
    class Api(App):
        block = dep(Block)

        @get
        async def home(self) -> None:
            pytest.fail("late HTTP handler")

        @websocket("/socket")
        async def echo(self, socket: WebSocket) -> None:
            pytest.fail("late socket handler")

    async def receive() -> dict[str, str]:
        return {"type": "websocket.connect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        assert message["type"] == "websocket.close"

    async with Api() as app, client(app) as http:
        assert (await http.get("/")).status_code == 403
        await app({"type": "websocket", "path": "/socket"}, receive, send)
    request, next_http = saved[0]
    socket, next_socket = sockets[0]
    with pytest.raises(RuntimeError, match="exited"):
        await next_http(request)
    with pytest.raises(RuntimeError, match="exited"):
        await next_socket(socket)
