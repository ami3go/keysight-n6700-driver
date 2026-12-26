"""Simultaneous voltage+current digitize (single acquisition) on N679xA loads."""

from __future__ import annotations

import pytest

from keysight_n6700 import DriverArgumentValueError, DriverPreconditionError
from keysight_n6700.acquisition import AcquisitionState
from keysight_n6700.channel import ElectronicLoadChannel
from keysight_n6700.module_capabilities import classify_module


def _load(driver) -> ElectronicLoadChannel:
    return ElectronicLoadChannel(driver, 3, classify_module("N6791A"))


def _run(load, function="both", points=64) -> None:
    load.configure_digitize(function, points=points, interval_s=10.24e-6)
    load.configure_digitize_trigger("bus")
    load.arm_digitize()
    load.wait_digitize_armed(timeout_s=1.0)
    load.trigger_digitize()
    load.wait_digitize_complete(timeout_s=1.0)


def test_both_enables_both_functions_and_fetches_shared_timing(driver) -> None:
    load = _load(driver)
    _run(load)
    state = load._read_sense_state()
    assert state.voltage_enabled and state.current_enabled
    volt, curr = load.fetch_digitized_arrays()
    assert (volt.unit, curr.unit) == ("V", "A")
    assert len(volt.values) == len(curr.values) == 64
    assert volt.interval_s == curr.interval_s
    assert volt.offset_points == curr.offset_points
    assert load.digitize_status.state is AcquisitionState.FETCHED
    load.abort_digitize()
    assert load.measurement_restore_status in {"restored", "not_needed"}


def test_fetch_arrays_reads_both_buffers_without_reacquiring(driver, monkeypatch) -> None:
    load = _load(driver)
    _run(load)
    sent: list[str] = []
    query, write = load._query, load._write
    monkeypatch.setattr(load, "_query", lambda cmd: (sent.append(cmd), query(cmd))[1])
    monkeypatch.setattr(load, "_write", lambda cmd: (sent.append(cmd), write(cmd))[1])

    load.fetch_digitized_arrays(transfer_format="ascii")

    # Only format checks and the two buffer reads: an INIT, trigger or MEASure
    # here would overwrite the buffer and break the shared acquisition.
    assert [cmd for cmd in sent if cmd != "FORM?"] == [
        "FETC:ARR:VOLT? (@3)",
        "FETC:ARR:CURR? (@3)",
    ]
    load.abort_digitize()


def test_single_fetch_refused_after_both(driver) -> None:
    load = _load(driver)
    _run(load)
    with pytest.raises(DriverArgumentValueError):
        load.fetch_digitized_array("voltage")
    load.abort_digitize()


def test_fetch_arrays_requires_both(driver) -> None:
    load = _load(driver)
    _run(load, "voltage")
    with pytest.raises(DriverPreconditionError):
        load.fetch_digitized_arrays()
    load.abort_digitize()


def test_both_gated_by_capability(driver) -> None:
    load = ElectronicLoadChannel(driver, 3, classify_module("N6791A"))
    caps = load.capabilities
    from dataclasses import replace

    load.capabilities = replace(caps, supports_simultaneous_vi=False)
    with pytest.raises(Exception, match="simultaneously"):
        load.configure_digitize("both", points=16, interval_s=10.24e-6)


def test_driver_wrapper_real32(driver, monkeypatch) -> None:
    load = _load(driver)
    monkeypatch.setattr(driver, "load", lambda channel, alias=None: load)
    _run(load, points=4096)
    volt, curr = driver.fetch_digitized_arrays(3, transfer_format="real32")
    assert volt.format == curr.format == "real"
    load.abort_digitize()
