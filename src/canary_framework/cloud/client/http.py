"""One HTTPX connection pool per unit, with per-request execution metadata.

单元拥有连接池，调用者拥有本次请求。流式响应直接交给 async with 或 Context.enter()。
"""

from __future__ import annotations

import logging
from http.cookiejar import Cookie, DefaultCookiePolicy
from urllib.request import Request

import httpx

from canary_framework.core import (
    REQUEST_ID,
    Canary,
    CanaryLog,
    Context,
    DeclarationError,
    LifecycleError,
    start,
    stop,
)

__all__ = ["Client"]

_log = CanaryLog(logging.getLogger("canary_framework.cloud.client"))

# 出站协议只发送最多 15 位的十进制毫秒数。与接收方的约定由跨服务测试验证。
_MAX_BUDGET_MS = 10**15 - 1


class _NoPersistence(DefaultCookiePolicy):
    """An upstream Set-Cookie belongs to its response, never to the next caller."""

    def set_ok(self, cookie: Cookie, request: Request) -> bool:
        return False


class Client(Canary):
    """A managed HTTPX client. Declare a subclass for each upstream service.

    用 base_url 指定服务地址。只有在显式启用传播时才把当前请求标识或剩余预算
    写入出站请求，且限制在声明的源内。调用方可在 prepare 中按需添加业务请求头。
    """

    base_url: str | httpx.URL = ""
    timeout: float | httpx.Timeout | None = 5.0
    limits: httpx.Limits | None = None
    forward_request_id = False
    forward_budget = False

    _http: httpx.AsyncClient | None = None
    _origin: tuple[str, bytes] | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        """Borrow the running client. Only the unit should close it."""
        if self._http is None or self._http.is_closed:
            raise LifecycleError(f"{type(self).__name__} is not running")
        return self._http

    def build(self) -> httpx.AsyncClient:
        """Build the client for this unit's lifetime. Override for custom transports or TLS."""
        if self.limits is not None:
            return httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout, limits=self.limits
            )
        return httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)

    async def prepare(self, request: httpx.Request, ctx: Context | None) -> None:
        """Customize this outgoing request without changing shared client state."""

    @start
    async def _open(self) -> None:
        http = self.build()
        try:
            target = http.base_url
            if self.forward_request_id or self.forward_budget:
                if target.scheme not in ("http", "https") or not target.host:
                    raise DeclarationError(
                        "forwarding context requires an absolute HTTP(S) base_url"
                    )
                self._origin = (target.scheme, target.netloc)
            http.cookies.jar.set_policy(_NoPersistence())
            http.event_hooks["request"].append(self._on_request)
            await http.__aenter__()
        except BaseException as error:
            try:
                await http.aclose()
            except BaseException as exc:
                error.add_note(f"during client startup cleanup: {exc!r}")
            raise
        self._http = http

    @stop
    async def _close(self) -> None:
        http, self._http = self._http, None
        self._origin = None
        if http is not None and not http.is_closed:
            await http.__aexit__(None, None, None)

    async def _on_request(self, request: httpx.Request) -> None:
        ctx = Context.current()
        await self.prepare(request, ctx)

        # HTTPX 在每次重定向时再次运行请求钩子。检查最终地址，避免沿用上一跳的标识。
        if (self.forward_request_id or self.forward_budget) and self._origin != (
            request.url.scheme,
            request.url.netloc,
        ):
            raise httpx.RequestError("cannot forward context across origins", request=request)
        if _log.isEnabledFor(logging.DEBUG):
            _log.debug(
                "%s sending %s",
                type(self).__name__,
                request.method,
                extra={"request_id": ctx.get(REQUEST_ID) if ctx is not None else None},
            )
        if ctx is None:
            return
        if (
            self.forward_request_id
            and "X-Request-ID" not in request.headers
            and (identifier := ctx.get(REQUEST_ID)) is not None
        ):
            request.headers["X-Request-ID"] = identifier

        remaining = ctx.remaining()
        if remaining is None:
            return
        if remaining == 0:
            raise httpx.TimeoutException("execution budget exhausted", request=request)
        # 网络阶段各自有独立上限。只收紧本次请求，不能修改共享的 Timeout 或取消宿主。
        request.extensions["timeout"] = {
            name: remaining if limit is None else min(limit, remaining)
            for name, limit in request.extensions["timeout"].items()
        }
        if self.forward_budget:
            request.headers["X-Canary-Budget-Ms"] = str(int(min(remaining * 1000, _MAX_BUDGET_MS)))
