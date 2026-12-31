"""Issue #134: after ``reconnect()`` nothing cached from the old connection is trusted."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import (
    N6700,
    DriverError,
    DriverOperationUncertainError,
    DriverPreconditionError,
)
from keysight_n6700.exceptions import DriverResourceBusyError

SOURCE, LOAD = 1, 3


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(
        models={SOURCE: "N6781A", 2: "N6762A", LOAD: "N6791A", 4: "N6762A"}
    )
    try:
        yield instrument
    finally:
        with suppress(DriverError):
            instrument.disconnect()


def _transport(drv: N6700) -> Any:
    return drv._session(None).transport


def _arm(drv: N6700) -> Any:
    drv.configure_voltage_list(
        SOURCE, [2.0, 1.0], 0.01, maximum_voltage_v=5.0, repeat_count="infinite"
    )
    drv.enable_output(SOURCE)
    return drv.arm_voltage_transient(SOURCE)


def test_channel_groups_are_read_again() -> None:
    drv = N6700.connect_simulated(
        models={1: "N6762A", 2: "N6762A", 3: "N6762A", 4: "N6762A"}, channel_groups=[(1, 2)]
    )
    try:
        assert drv.list_channels() == [1, 3, 4]
        sim = _transport(drv).instrument
        sim.execute("SYST:GRO:DEL:ALL")
        sim.execute("SYST:REB")
        drv.reconnect()
        assert drv.list_channels() == [1, 2, 3, 4]
        drv.enable_output(2)
        drv.disable_output(2)
    finally:
        drv.disconnect()


@pytest.mark.parametrize("faulted", [False, True], ids=["healthy", "faulted"])
def test_channel_handles_and_profiles_are_dropped(drv: N6700, faulted: bool) -> None:
    drv.configure_voltage_list(SOURCE, [2.0, 1.0], 0.01, maximum_voltage_v=5.0)
    old = drv.power_supply(SOURCE)
    if faulted:
        _transport(drv).invalidate()
    info = drv.reconnect()
    assert info["connected"] is True
    with pytest.raises(DriverPreconditionError, match="stale"):
        old.get_output()
    assert drv.power_supply(SOURCE) is not old
    drv.enable_output(SOURCE)
    with pytest.raises(DriverPreconditionError, match="must be configured first"):
        drv.arm_voltage_transient(SOURCE)


def test_failed_reconnect_drops_them_too(drv: N6700, monkeypatch: pytest.MonkeyPatch) -> None:
    drv.power_supply(SOURCE)

    def refuse(*_: Any, **__: Any) -> None:
        raise DriverPreconditionError("no answer")

    monkeypatch.setattr(drv._session(None), "open", refuse)
    with pytest.raises(DriverError):
        drv.reconnect()
    assert not drv._discovery.get("default")


def test_a_running_transient_is_reported_as_lost(drv: N6700) -> None:
    token = _arm(drv)
    channel = drv.power_supply(SOURCE)
    drv.reconnect()
    with pytest.raises(DriverOperationUncertainError, match="may still be running"):
        channel._token_status(token)
    assert drv.get_output_state(SOURCE) is True  # reconnect switches nothing


@pytest.mark.parametrize("other_thread", [False, True])
def test_reconnect_is_refused_while_a_capture_is_held(drv: N6700, other_thread: bool) -> None:
    drv.configure_digitize(LOAD, "voltage", points=16, interval_s=20.48e-6)
    channel = drv.load(LOAD)
    _transport(drv).clear_history()
    errors: list[BaseException] = []

    def reconnect() -> None:
        try:
            drv.reconnect()
        except BaseException as exc:
            errors.append(exc)

    if other_thread:
        thread = threading.Thread(target=reconnect, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
    else:
        reconnect()
    assert [type(error) for error in errors] == [DriverResourceBusyError]
    assert _transport(drv).history == []
    channel.abort_digitize()  # the owner still has its handle
    drv.reconnect()


def test_capture_on_a_faulted_session_does_not_block_reconnect(drv: N6700) -> None:
    drv.configure_digitize(LOAD, "voltage", points=16, interval_s=20.48e-6)
    _transport(drv).invalidate()
    drv.reconnect()
    drv.configure_digitize(LOAD, "voltage", points=16, interval_s=20.48e-6)
    drv.abort_digitize(LOAD)


def test_reconnect_sends_no_output_or_reset_command(drv: N6700) -> None:
    drv.enable_output(SOURCE)
    _transport(drv).clear_history()
    drv.reconnect()
    assert not [c for c in _transport(drv).history if c.startswith(("OUTP", "*RST"))]
