"""Shared HTTP metadata. Importing this layer needs only the core."""

from canary_framework.core import Context, Key

#: 进程内按键读取，跨服务只发送显式选择的请求头。
REQUEST_ID = Key[str]()
BUDGET_HEADER = "X-Canary-Budget-Ms"
# 线上只接受有限长度的无符号十进制毫秒数，发送方对更大的预算向下截断。
MAX_BUDGET_MS = 999_999_999_999_999


def request_id() -> str | None:
    """Return the current request ID, or None outside an identified execution."""
    ctx = Context.current()
    return ctx.get(REQUEST_ID) if ctx is not None else None


__all__ = ["BUDGET_HEADER", "MAX_BUDGET_MS", "REQUEST_ID", "request_id"]
