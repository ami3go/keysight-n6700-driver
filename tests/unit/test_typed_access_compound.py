"""Typed-access lease check must inspect every unit of a compound message (#63 x #70)."""

from __future__ import annotations

import threading

import pytest

from keysight_n6700.acquisition_lease import AcquisitionCoordinator
from keysight_n6700.exceptions import DriverResourceBusyError


@pytest.fixture
def held_capture():
    coordinator = AcquisitionCoordinator()
    held, release = threading.Event(), threading.Event()

    def owner() -> None:
        coordinator.begin("a", 1)
        held.set()
        release.wait(10)

    thread = threading.Thread(target=owner, daemon=True)
    thread.start()
    assert held.wait(5)
    yield coordinator
    release.set()
    thread.join(5)


@pytest.mark.parametrize(
    "command",
    ["OUTP OFF,(@1)", "OUTP? (@1)", "OUTP OFF,(@1);OUTP? (@1)"],
)
def test_exempt_commands_allowed_for_other_thread(held_capture, command) -> None:
    held_capture.require_typed_access("a", command)


@pytest.mark.parametrize(
    "command",
    [
        "OUTP OFF,(@1);:ABOR:ACQ (@3)",
        "ABOR:TRAN (@1);:MEAS:VOLT? (@3)",
        "MEAS:VOLT? (@1)",
        'OUTP OFF,(@1);SYST:ERR? ";',
    ],
)
def test_any_refused_unit_refuses_the_message(held_capture, command) -> None:
    with pytest.raises(DriverResourceBusyError):
        held_capture.require_typed_access("a", command)
