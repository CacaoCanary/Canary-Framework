"""标准日志的扩展点和生命周期记录。"""

from __future__ import annotations

import logging

import pytest

from canary_framework import Canary, CanaryError, CanaryLog, Phase, start, stop
from canary_framework.common import CanaryError as CommonError
from canary_framework.common import CanaryLog as CommonLog
from canary_framework.core import CanaryLog as CoreLog

pytestmark = pytest.mark.unit
_LIFECYCLE = "canary_framework.core.lifecycle"


def test_canary_log_is_a_standard_adapter(caplog: pytest.LogCaptureFixture) -> None:
    assert CanaryLog is CommonLog is CoreLog
    assert CanaryError is CommonError

    class OrderLog(CanaryLog):
        def paid(self, order: int) -> None:
            self.info("paid %d", order, extra={"order": order, "region": "sg"})

    logger = logging.getLogger("shop")
    fields = {"service": "orders", "region": "default"}
    log = OrderLog(logger, fields)
    with caplog.at_level(logging.INFO, logger.name):
        log.paid(42)
        log.info("done")
        logger.info("ordinary Python log")
    paid, done, plain = caplog.records
    assert (paid.name, paid.getMessage(), vars(paid)["order"]) == ("shop", "paid 42", 42)
    assert (vars(paid)["service"], vars(paid)["region"], vars(done)["region"]) == (
        "orders",
        "sg",
        "default",
    )
    assert not hasattr(done, "order")
    assert not hasattr(plain, "service")
    assert fields == {"service": "orders", "region": "default"}


async def test_logs_real_stages_and_reverse_cleanup(caplog: pytest.LogCaptureFixture) -> None:
    publish = Phase("publish", after=start, leave=Phase("withdraw"))

    class Cache(Canary, target=publish):
        @publish
        def announce(self) -> None:
            raise RuntimeError("private details")

    with caplog.at_level(logging.INFO, _LIFECYCLE), pytest.raises(RuntimeError, match="private"):
        async with Cache():
            pytest.fail("published")

    records = [r for r in caplog.records if r.name == _LIFECYCLE]
    assert [(vars(r)["phase"], vars(r)["outcome"]) for r in records] == [
        ("init", "ok"),
        ("start", "ok"),
        ("publish", "failed"),
        ("withdraw", "ok"),
        ("stop", "ok"),
    ]
    assert records[2].levelno == logging.ERROR
    assert all(vars(r)["duration_seconds"] >= 0 and vars(r)["unit"] == "Cache" for r in records)
    assert "private details" not in caplog.text


async def test_broken_handler_cannot_interrupt_rollback() -> None:
    closed = []

    class Broken(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise OSError("log destination unavailable")

    class Database(Canary):
        @start
        def connect(self) -> None:
            raise ValueError("connection failed")

        @stop
        def close(self) -> None:
            closed.append(True)

    logger = logging.getLogger(_LIFECYCLE)
    handler = Broken()
    logger.addHandler(handler)
    try:
        with pytest.raises(ValueError, match="connection failed"):
            async with Database():
                pytest.fail("started")
        assert closed == [True]
    finally:
        logger.removeHandler(handler)
        handler.close()
