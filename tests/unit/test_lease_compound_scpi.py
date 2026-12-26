"""Issue #70: every unit of a compound SCPI message is checked against the lease."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from keysight_n6700 import N6700
from keysight_n6700.acquisition_lease import AcquisitionCoordinator
from keysight_n6700.exceptions import (
    DriverError,
    DriverResourceBusyError,
    DriverResourceConflictError,
)

_BLOCK = "TRIG:ACQ:DATA #16;*RST;"

# (message, allowed for a non-owner thread, allowed for the owner thread)
_CASES = [
    # The issue's table.
    ("ABOR:ACQ (@3)", False, True),
    ("ABOR:TRAN (@1);:ABOR:ACQ (@3)", False, True),
    ("*RST", False, False),
    ("OUTP OFF,(@1);*RST", False, False),
    ("OUTP? (@1);*RST", False, False),
    # The position of the refused unit does not matter.
    ("*RST;OUTP OFF,(@1)", False, False),
    ("OUTP OFF,(@1);OUTP OFF,(@2);:OUTP ON,(@1)", False, True),
    ("STAT:OPER:COND? (@3);*RST", False, False),
    # Compounds made only of exempt units still pass.
    ("OUTP OFF,(@1);:ABOR:TRAN (@1)", True, True),
    ("ABOR:TRAN (@1);:INIT:CONT:TRAN OFF,(@1);:OUTP OFF,(@1)", True, True),
    ("STAT:OPER:COND? (@3);:OUTP OFF,(@1)", True, True),
    # Header path: a unit without a leading colon continues the previous path.
    ("ABOR:TRAN (@1);ACQ (@3)", False, True),
    ("ABOR:TRAN (@1);TRAN (@2)", True, True),
    ("OUTP:STAT OFF,(@1);STAT ON,(@1)", False, True),
    ("OUTP:STAT OFF,(@1);STAT OFF,(@2)", True, True),
    ("SENS:SWE:POIN 10,(@3);TINT 1e-3,(@3)", False, True),
    # A common command leaves the path alone.
    ("ABOR:TRAN (@1);*WAI;ACQ (@3)", False, False),
    # A leading colon on the first unit is only a path reset.
    (":OUTP OFF,(@1)", True, True),
    (":ABOR:ACQ (@3)", False, True),
    (":*RST", False, False),
    # Case, long forms and white space.
    ("outp off,(@1);*rst", False, False),
    ("abor:tran (@1) ; :abor:acq (@3)", False, True),
    ("  output:state off,(@1) ;\t:abort:transient (@1)\r\n", True, True),
    # Trailing separators and empty units.
    ("OUTP OFF,(@1);", True, True),
    ("OUTP OFF,(@1);;", True, True),
    (";OUTP OFF,(@1)", True, True),
    ("OUTP OFF,(@1);;*RST", False, False),
    ("OUTP OFF,(@1); ;*RST;", False, False),
    ("", False, False),
    (" ; ;", False, False),
    (":", False, False),
    # Quoted ';' is data, not a separator; a doubled quote stays inside.
    ('LIST:NAME "a;*RST"', False, True),
    ("LIST:NAME 'a;*RST'", False, True),
    ('LIST:NAME "a"";*RST"', False, True),
    ('LIST:NAME "it\'s;*RST"', False, True),
    ('LIST:NAME "a;b";*RST', False, False),
    ('OUTP OFF,(@1);DISP:TEXT "a;b"', False, False),
    # No exempt command takes a string, so a quote may not hide anything there.
    ('OUTP OFF,(@1),";*RST;"', False, True),
    # Unparseable: refused for everyone.
    ('OUTP OFF,(@1),"', False, False),
    ('LIST:NAME "a;*RST', False, False),
    ("OUTP OFF,(@1)\n*RST", False, False),
    ("OUTP OFF,(@1)\r*RST", False, False),
    ("OUTP OFF,(@1)\x00;*RST", False, False),
    ("OUTP OFF,(@1)\u2028", False, False),
    (_BLOCK, False, False),
    ("OUTP OFF,(@1),#0;*RST", False, False),
]


def _allowed(coordinator: AcquisitionCoordinator, message: str) -> bool:
    try:
        with coordinator.command("default", message):
            return True
    except (DriverResourceBusyError, DriverResourceConflictError):
        return False


@pytest.mark.parametrize(("message", "non_owner", "owner"), _CASES)
def test_every_unit_must_be_permitted(message: str, non_owner: bool, owner: bool) -> None:
    coordinator = AcquisitionCoordinator()
    coordinator.begin("default", 3)
    assert _allowed(coordinator, message) is owner
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(_allowed, coordinator, message).result(timeout=4) is non_owner


@pytest.mark.parametrize("message", [case[0] for case in _CASES])
def test_nothing_is_checked_without_a_lease(message: str) -> None:
    assert _allowed(AcquisitionCoordinator(), message)


def test_rejection_names_the_refused_unit() -> None:
    coordinator = AcquisitionCoordinator()
    coordinator.begin("default", 3)
    with (
        pytest.raises(DriverResourceConflictError, match=r"'\*RST'"),
        coordinator.command("default", "OUTP OFF,(@1);*RST"),
    ):
        pytest.fail("compound reset was permitted")


@pytest.mark.parametrize("message", ["ABOR:TRAN (@1);:ABOR:ACQ (@3)", "OUTP OFF,(@1);*RST"])
def test_compound_from_another_thread_does_not_reach_the_instrument(
    message: str,
) -> None:
    driver = N6700.connect_simulated(models={1: "N6751A", 2: "N6781A", 3: "N6791A"})
    load = driver.load(3)
    load.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    load.arm_digitize()
    before = driver.query_scpi("STAT:OPER:COND? (@3)")
    assert int(before) & 8, "capture is not waiting for a trigger"
    errors: list[DriverError] = []

    def intrude() -> None:
        try:
            driver.write_scpi(message)
        except DriverError as exc:
            errors.append(exc)

    thread = threading.Thread(target=intrude, daemon=True)
    thread.start()
    thread.join(4)
    assert not thread.is_alive()
    assert [type(exc) for exc in errors] == [DriverResourceBusyError]
    assert driver.query_scpi("STAT:OPER:COND? (@3)") == before
    load.abort_digitize()
    driver.disconnect()
