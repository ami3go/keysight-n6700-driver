"""Issue #132: a disconnect that cannot confirm the outputs OFF says so."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverError, DriverOperationUncertainError


@pytest.fixture
def drv() -> Iterator[N6700]:
    driver = N6700()
    driver.connect(connection_type="simulated")
    try:
        yield driver
    finally:
        with suppress(DriverError):
            driver.disconnect_all()


def _transport(drv: N6700, alias: str | None = None) -> Any:
    return drv._session(alias).transport


def test_disconnect_after_a_fault_raises_and_still_closes(drv: N6700) -> None:
    assert drv.shutdown_all().success
    drv.enable_output(1)
    _transport(drv).invalidate()
    with pytest.raises(DriverOperationUncertainError) as caught:
        drv.disconnect()
    assert caught.value.code == "LPDS-SAF-010"
    assert drv.list_connected_aliases() == []
    result = drv.get_last_shutdown_result()
    assert result is not None and not result.success
    drv.connect(connection_type="simulated")
    drv.disconnect()


def test_disconnect_all_closes_every_session_and_raises(drv: N6700) -> None:
    drv.connect(alias="second", connection_type="simulated")
    drv.enable_output(1, alias="second")
    second = _transport(drv, "second").instrument
    _transport(drv, "default").invalidate()
    with pytest.raises(DriverOperationUncertainError, match="1 session"):
        drv.disconnect_all()
    assert drv.list_connected_aliases() == []
    assert second.channels[1].enabled is False


def test_nothing_is_reported_with_the_automatic_shutdown_off(
    drv: N6700, caplog: pytest.LogCaptureFixture
) -> None:
    assert drv.shutdown_all().success
    drv.set_auto_shutdown_on_disconnect(False)
    _transport(drv).invalidate()
    drv.disconnect()
    assert "safe state NOT confirmed" not in caplog.text
    assert drv.get_last_shutdown_result() is None


def test_replacing_a_faulted_session_logs_it_and_goes_on(
    drv: N6700, caplog: pytest.LogCaptureFixture
) -> None:
    drv.enable_output(1)
    _transport(drv).invalidate()
    with caplog.at_level(logging.ERROR):
        drv.connect(connection_type="simulated", replace=True)
    assert "safe state NOT confirmed" in caplog.text
    assert drv.get_connection_state()["connected"] is True


def test_context_manager_keeps_the_original_error() -> None:
    with pytest.raises(ValueError, match="test failed"), N6700.connect_simulated() as drv:
        _transport(drv).invalidate()
        raise ValueError("test failed")
