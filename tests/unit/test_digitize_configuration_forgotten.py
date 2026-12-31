"""Issue #135: a capture may not be re-armed on sweep settings the instrument no longer has."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import DriverError, DriverPreconditionError, N6700
from keysight_n6700.acquisition import AcquisitionState

LOAD = 1

_CHANGES: dict[str, Callable[[N6700], Any]] = {
    "restore_defaults": lambda d: d.restore_load_measurement_defaults(LOAD),
    "reset": lambda d: d.reset(),
    "self_test": lambda d: d.self_test(),
}


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={LOAD: "N6791A"})
    try:
        yield instrument
    finally:
        with suppress(DriverError):
            instrument.disconnect()


def _capture(drv: N6700) -> Any:
    # 1024 points is also the default, so the point count cannot reveal the change.
    drv.configure_digitize(LOAD, "voltage", points=1024, interval_s=10.24e-6)
    drv.configure_digitize_trigger(LOAD, "bus")
    return _run(drv)


def _run(drv: N6700) -> Any:
    drv.arm_digitize(LOAD)
    drv.wait_digitize_armed(LOAD, timeout_s=1.0)
    drv.trigger_digitize(LOAD)
    drv.wait_digitize_complete(LOAD, timeout_s=1.0)
    return drv.fetch_digitized_array(LOAD)


@pytest.mark.parametrize("change", list(_CHANGES))
def test_arming_needs_a_new_configuration(drv: N6700, change: str) -> None:
    _capture(drv)
    _CHANGES[change](drv)
    assert drv.load(LOAD).digitize_timing is None
    with pytest.raises(DriverPreconditionError):
        drv.arm_digitize(LOAD)
    with pytest.raises(DriverPreconditionError):
        drv.configure_digitize_trigger(LOAD, "bus")
    assert _capture(drv).interval_s == pytest.approx(10.24e-6)


def test_rearming_without_a_change_still_works(drv: N6700) -> None:
    _capture(drv)
    assert len(_run(drv).values) == 1024


@pytest.mark.parametrize("change", ["reset", "self_test"])
def test_abort_after_a_reset_does_not_write_old_sweep_settings(drv: N6700, change: str) -> None:
    drv._write("SENS:SWE:POIN 7,(@1)", alias="default", operation="test")
    _capture(drv)
    _CHANGES[change](drv)
    drv.abort_digitize(LOAD)
    assert int(drv.query_scpi("SENS:SWE:POIN? (@1)")) == 1024


def test_half_applied_restore_also_blocks_arming(
    drv: N6700, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture(drv)
    sim: Any = drv._session(None).transport.instrument  # type: ignore[attr-defined]
    original = sim.execute
    monkeypatch.setattr(
        sim, "execute", lambda m: None if m.startswith("SENS:SWE:TINT ") else original(m)
    )
    drv._write("SENS:SWE:TINT 1,(@1)", alias="default", operation="test")
    sim.channels[LOAD].sweep_interval_s = 1.0
    with pytest.raises(DriverError):
        drv.restore_load_measurement_defaults(LOAD)
    with pytest.raises(DriverPreconditionError):
        drv.arm_digitize(LOAD)


@pytest.mark.parametrize("change", list(_CHANGES))
def test_a_held_capture_is_left_alone(drv: N6700, change: str) -> None:
    drv.configure_digitize(LOAD, "voltage", points=1024, interval_s=10.24e-6)
    timing = drv.load(LOAD).digitize_timing
    with pytest.raises(DriverError):
        _CHANGES[change](drv)
    assert drv.load(LOAD).digitize_timing == timing
    assert drv.load(LOAD).digitize_status.state is AcquisitionState.CONFIGURED
    drv.configure_digitize_trigger(LOAD, "bus")
    assert len(_run(drv).values) == 1024
