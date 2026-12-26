"""Simultaneous voltage+current digitize (single acquisition) on N679xA loads."""

from __future__ import annotations

from typing import get_args, get_type_hints

import pytest

from keysight_n6700 import (
    N6700,
    DriverArgumentValueError,
    DriverPreconditionError,
    DriverUnsupportedOperationError,
)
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


def _record(load, monkeypatch) -> list[str]:
    """Log every command the channel sends from here on."""
    sent: list[str] = []
    query, write = load._query, load._write
    monkeypatch.setattr(load, "_query", lambda cmd: (sent.append(cmd), query(cmd))[1])
    monkeypatch.setattr(load, "_write", lambda cmd: (sent.append(cmd), write(cmd))[1])
    return sent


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
    sent = _record(load, monkeypatch)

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
    with pytest.raises(DriverUnsupportedOperationError, match="simultaneously"):
        load.configure_digitize("both", points=16, interval_s=10.24e-6)


def test_driver_wrapper_real32(driver, monkeypatch) -> None:
    load = _load(driver)
    monkeypatch.setattr(driver, "load", lambda channel, alias=None: load)
    _run(load, points=4096)
    volt, curr = driver.fetch_digitized_arrays(3, transfer_format="real32")
    assert volt.format == curr.format == "real"
    load.abort_digitize()


@pytest.mark.parametrize("function", ["voltage", "both"])
def test_bad_transfer_format_keeps_capture_and_retry_succeeds(driver, monkeypatch, function) -> None:
    load = _load(driver)
    _run(load, function)
    fetch = load.fetch_digitized_arrays if function == "both" else load.fetch_digitized_array
    sent = _record(load, monkeypatch)

    with pytest.raises(DriverArgumentValueError, match="transfer format"):
        fetch(transfer_format="bogus")

    assert sent == []
    assert load.digitize_status.state is AcquisitionState.COMPLETE
    result = fetch(transfer_format="ascii")
    arrays = result if function == "both" else (result,)
    assert all(len(array.values) == 64 for array in arrays)
    assert load.digitize_status.state is AcquisitionState.FETCHED
    load.abort_digitize()


def test_both_oversize_refused_before_any_io(driver, monkeypatch) -> None:
    load = _load(driver)
    sent = _record(load, monkeypatch)

    # Two functions share the mainframe's 524288-point memory.
    with pytest.raises(DriverArgumentValueError, match="262144"):
        load.configure_digitize("both", points=262145, interval_s=10.24e-6)

    assert sent == []
    assert load.digitize_status.state is AcquisitionState.IDLE
    assert driver._digitize_leases.owner("default") is None


def test_both_oversize_keeps_completed_capture_fetchable(driver) -> None:
    load = _load(driver)
    _run(load)
    timing = load.digitize_timing
    with pytest.raises(DriverArgumentValueError, match="262144"):
        load.configure_digitize("both", points=300000, interval_s=10.24e-6)
    assert load.digitize_status.state is AcquisitionState.COMPLETE
    assert load.digitize_timing == timing
    assert len(load.fetch_digitized_arrays()[0].values) == 64
    load.abort_digitize()


@pytest.mark.parametrize(("function", "points"), [("both", 262144), ("voltage", 524288)])
def test_maximum_points_still_accepted(driver, function, points) -> None:
    load = _load(driver)
    load.configure_digitize(function, points=points, interval_s=10.24e-6)
    assert load.digitize_timing is not None and load.digitize_timing.points == points
    load.abort_digitize()


def test_verified_configuration_accepts_both(driver, monkeypatch) -> None:
    load = _load(driver)
    monkeypatch.setattr(driver, "load", lambda channel, alias=None: load)
    timing = driver.configure_digitize_verified(3, "both", points=128, interval_s=10.24e-6)
    assert timing.points == 128
    state = load._read_sense_state()
    assert state.voltage_enabled and state.current_enabled
    load.abort_digitize()
    # The runtime always passed it through; the public type must allow it too.
    for method in (N6700.configure_digitize, N6700.configure_digitize_verified):
        assert get_args(get_type_hints(method)["function"]) == ("voltage", "current", "both")


def test_simultaneous_fetch_is_a_declared_capability(driver) -> None:
    records = {r["capability_id"]: r for r in driver.get_capability_model()}
    record = records["waveform.digitize.fetch_simultaneous"]
    assert record["binding"]["python_method"] == "fetch_digitized_arrays"
    assert record["mutating"] is True
    assert record["preconditions"]
