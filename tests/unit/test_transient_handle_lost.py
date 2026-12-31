"""Issue #131: losing the channel handle is not "someone else stopped the run".

Rediscovery and a transport fault revoke the channel handles but stop nothing
on the instrument. Supervision must not end with a normal ``superseded``
result then, and rediscovery is refused while a transient is armed or running.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import (
    N6700,
    DriverError,
    DriverOperationUncertainError,
    DriverPreconditionError,
)

LOAD = 3


@pytest.fixture
def driver() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={1: "N6781A", 2: "N6762A", LOAD: "N6791A"})
    try:
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


def _transport(driver: N6700) -> Any:
    return driver._session(None).transport


def _armed(driver: N6700, *, repeat: Any = "infinite") -> Any:
    driver.configure_voltage_list(1, [12.0, 6.0], 0.01, maximum_voltage_v=18.0, repeat_count=repeat)
    driver.set_dc_voltage(12.0, 1)
    driver.enable_output(1)
    return driver.arm_voltage_transient(1)


def _running(driver: N6700, **kwargs: Any) -> Any:
    token = _armed(driver, **kwargs)
    driver.wait_voltage_transient_ready(1, token)
    driver.trigger_voltage_transient(1, token)
    return token


def _armed_load(driver: N6700) -> Any:
    driver.configure_load_list(LOAD, "cc", [0.5, 2.0], 0.01, maximum_level=3.0)
    driver.set_load_inputs([LOAD], True)
    return driver.arm_load_transient(LOAD)


def _during_poll(channel: Any, action: Callable[[], Any]) -> None:
    """Run ``action`` once, during a supervisor poll, as another thread's call would."""
    original = channel.get_protection_status
    fired = False

    def status() -> Any:
        nonlocal fired
        if not fired:
            fired = True
            action()
        return original()

    channel.get_protection_status = status


def _fault(driver: N6700) -> None:
    """Another caller's query faults the transport."""
    _transport(driver).invalidate()
    with pytest.raises(DriverError):
        driver.get_output_state(2)


def _supervise(driver: N6700, channel: Any, token: Any) -> Any:
    return channel.supervise_voltage_transient(token, maximum_runtime_s=0.5, poll_interval_s=0.001)


# -- rediscovery -----------------------------------------------------------------


def test_discovery_is_refused_while_a_source_transient_is_armed_or_running(driver: N6700) -> None:
    token = _armed(driver)
    channel = driver.power_supply(1)
    for advance in (
        lambda: None,
        lambda: driver.wait_voltage_transient_ready(1, token),
        lambda: driver.trigger_voltage_transient(1, token),
    ):
        advance()
        _transport(driver).clear_history()
        with pytest.raises(DriverPreconditionError, match="channel 1"):
            driver.discover_modules()
        assert _transport(driver).history == []
        assert driver.power_supply(1) is channel  # the handle stays usable
    driver.abort_voltage_transient(1)
    driver.discover_modules()


def test_discovery_is_refused_while_a_load_transient_is_armed(driver: N6700) -> None:
    _armed_load(driver)
    with pytest.raises(DriverPreconditionError, match=f"channel {LOAD}"):
        driver.discover_modules()
    driver.abort_load_transient(LOAD)
    driver.discover_modules()


def test_supervision_continues_after_a_refused_discovery(driver: N6700) -> None:
    token = _running(driver)
    channel = driver.power_supply(1)

    def rediscover() -> None:
        with pytest.raises(DriverPreconditionError):
            driver.discover_modules()

    _during_poll(channel, rediscover)
    result = _supervise(driver, channel, token)
    assert result.reason == "deadline"
    assert result.output_off_verified is True


# -- transport fault -------------------------------------------------------------


def test_transport_fault_from_another_call_raises(driver: N6700) -> None:
    token = _running(driver)
    channel = driver.power_supply(1)
    original = channel._token_status

    def status(tok: Any) -> Any:
        channel._token_status = original
        reply = original(tok)
        _fault(driver)
        return reply

    channel._token_status = status
    channel.get_protection_status = lambda: type("P", (), {"active": False})()
    channel.get_output = lambda: True
    with pytest.raises(DriverOperationUncertainError, match="may still be running") as caught:
        _supervise(driver, channel, token)
    assert "supervised_transient_cleanup" in caught.value.details


def test_transport_fault_in_the_own_poll_reports_the_cleanup(driver: N6700) -> None:
    token = _running(driver)
    channel = driver.power_supply(1)
    _during_poll(channel, lambda: _transport(driver).invalidate())
    with pytest.raises(DriverError) as caught:
        _supervise(driver, channel, token)
    assert "cleanup failures" in caught.value.details["supervised_transient_cleanup"]


def test_fault_between_the_last_poll_and_the_stop_raises(driver: N6700) -> None:
    token = _running(driver)
    channel = driver.power_supply(1)
    finish = channel._finish_supervised_run

    def fault_first(*args: Any) -> Any:
        _fault(driver)
        return finish(*args)

    channel._finish_supervised_run = fault_first
    with pytest.raises(DriverOperationUncertainError, match="may still be running"):
        _supervise(driver, channel, token)


def test_another_callers_failed_abort_is_not_reported_as_superseded(driver: N6700) -> None:
    token = _running(driver)
    channel = driver.power_supply(1)

    def failed_abort() -> None:
        _transport(driver).invalidate()
        with pytest.raises(DriverError):
            channel.abort_voltage_transient()

    channel.get_output = lambda: True
    original = channel._token_status

    def status(tok: Any) -> Any:
        channel._token_status = original
        reply = original(tok)
        failed_abort()
        return reply

    channel._token_status = status
    channel.get_protection_status = lambda: type("P", (), {"active": False})()
    with pytest.raises(DriverOperationUncertainError, match="may still be running"):
        _supervise(driver, channel, token)


@pytest.mark.parametrize("kind", ["source", "load"])
def test_ordinary_wait_names_the_lost_handle(driver: N6700, kind: str) -> None:
    channel: Any
    if kind == "source":
        token = _armed(driver)
        channel = driver.power_supply(1)
        wait = channel.wait_voltage_transient_ready
        status_name = "get_voltage_transient_status"
    else:
        token = _armed_load(driver)
        channel = driver.load(LOAD)
        wait = channel.wait_load_transient_ready
        status_name = "get_load_transient_status"
    original = getattr(channel, status_name)

    def status() -> Any:
        reply = original()
        _fault(driver)
        return reply

    setattr(channel, status_name, status)
    with pytest.raises(DriverOperationUncertainError, match="may still be running"):
        wait(token, timeout_s=1.0)


# -- a real stop is still "superseded" ---------------------------------------------


def test_disconnect_with_shutdown_is_still_superseded(driver: N6700) -> None:
    token = _running(driver)
    channel = driver.power_supply(1)
    original = channel._token_status

    def status(tok: Any) -> Any:
        channel._token_status = original
        reply = original(tok)
        driver.disconnect()
        return reply

    channel._token_status = status
    channel.get_protection_status = lambda: type("P", (), {"active": False})()
    channel.get_output = lambda: True
    assert _supervise(driver, channel, token).reason == "superseded"


def test_disconnect_without_shutdown_raises(driver: N6700) -> None:
    driver.set_auto_shutdown_on_disconnect(False)
    token = _running(driver)
    channel = driver.power_supply(1)
    original = channel._token_status

    def status(tok: Any) -> Any:
        channel._token_status = original
        reply = original(tok)
        driver.disconnect()
        return reply

    channel._token_status = status
    channel.get_protection_status = lambda: type("P", (), {"active": False})()
    channel.get_output = lambda: True
    with pytest.raises(DriverOperationUncertainError, match="may still be running"):
        _supervise(driver, channel, token)
