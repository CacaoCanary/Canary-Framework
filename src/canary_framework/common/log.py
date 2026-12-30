"""Small, inheritable adapters for standard Python loggers."""

from __future__ import annotations

import logging
from collections.abc import MutableMapping
from contextlib import suppress
from typing import Any


class CanaryLog(logging.LoggerAdapter[logging.Logger]):
    """Keep logger configuration with the application and merge per-call fields.

    继承后可覆写 process 或添加业务方法。调用时的 extra 优先，不修改共享字段。
    """

    def process(
        self, msg: Any, kwargs: MutableMapping[str, Any]
    ) -> tuple[Any, MutableMapping[str, Any]]:
        if self.extra:
            kwargs["extra"] = {**self.extra, **(kwargs.get("extra") or {})}
        return msg, kwargs

    def log(self, level: int, msg: object, *args: object, **kwargs: Any) -> None:
        # 日志输出失败不能中断回收、替换业务异常，或在响应发出后再次报错。
        with suppress(Exception):
            kwargs["stacklevel"] = kwargs.get("stacklevel", 1) + 1
            super().log(level, msg, *args, **kwargs)
