"""Issue #136: another thread cannot enable the output between the range guard and the write."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverError

PSU, SMU = 1, 2
_JOIN_S = 5.0

_CALLS: dict[str, tuple[int, Callable[[Any], None]]] = {
    "psu_voltage_range": (PSU, lambda ch: ch.set_voltage_range("MIN")),
    "psu_current_range": (PSU, lambda ch: ch.set_current_range("MIN")),
    "psu_voltage_setpoint": (PSU, lambda ch: ch.set_voltage_setpoint(1.0, voltage_range="MIN")),
    "psu_current_limit": (PSU, lambda ch: ch.set_current_limit(0.1, current_range="MIN")),
    "smu_current_limit": (SMU, lambda ch: ch.set_current_limit(0.1, current_range="MIN")),
    "smu_current_setpoint": (SMU, lambda ch: ch.set_current_setpoint(0.1, current_range="MIN")),
}


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={PSU: "N6775A", SMU: "N6781A"})
    try:
        yield instrument
    finally:
        with suppress(DriverError):
            instrument.disconnect()


@pytest.mark.parametrize("name", list(_CALLS))
def test_enable_waits_for_the_range_write(drv: N6700, name: str) -> None:
    number, change = _CALLS[name]
    channel: Any = drv.power_supply(number)
    transport: Any = drv._session(None).transport
    original = channel.get_output
    enabling = threading.Thread(target=lambda: drv.enable_output(number), daemon=True)
    fired = False

    def output() -> bool:
        nonlocal fired
        state = bool(original())
        if not fired:
            fired = True
            enabling.start()  # right after the guard has read OFF
            enabling.join(0.2)
        return state

    channel.get_output = output
    transport.clear_history()
    change(channel)
    enabling.join(_JOIN_S)
    assert not enabling.is_alive()
    history = list(transport.history)
    range_write = next(i for i, c in enumerate(history) if ":RANG MIN," in c)
    assert range_write < history.index(f"OUTP ON,(@{number})")
