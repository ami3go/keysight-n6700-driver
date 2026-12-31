"""Issue #128: a failed or skipped shutdown must not leave an old success behind."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress

import pytest

from keysight_n6700 import N6700, DriverError


@pytest.fixture
def drv() -> Iterator[N6700]:
    driver = N6700()
    driver.connect(connection_type="simulated")
    try:
        yield driver
    finally:
        with suppress(DriverError):
            driver.disconnect(alias="all")


def test_failed_shutdown_replaces_an_earlier_success(drv: N6700) -> None:
    assert drv.shutdown_all().success
    drv.enable_output(1)
    drv._session(None).transport.invalidate()

    with pytest.raises(DriverError):
        drv.shutdown_all()

    result = drv.get_last_shutdown_result()
    assert result is not None
    assert result.success is False


def test_disconnect_without_shutdown_drops_an_earlier_success(drv: N6700) -> None:
    assert drv.shutdown_all().success
    drv._auto_shutdown_on_disconnect = False
    drv.enable_output(1)

    drv.disconnect()

    assert drv.get_last_shutdown_result() is None


def test_successful_shutdown_is_still_reported(drv: N6700) -> None:
    result = drv.shutdown_all()
    assert drv.get_last_shutdown_result() == result
    drv.disconnect()
    after = drv.get_last_shutdown_result()
    assert after is not None and after.success
