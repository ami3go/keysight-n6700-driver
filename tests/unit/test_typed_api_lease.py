"""Issue #63: the digitizer lease covers the typed API, through production-bound channels.

Channels come from ``driver.load(n)`` / ``driver.power_supply(n)``, so their I/O
takes the private ``_AliasFacade`` path that used to skip the lease.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.acquisition import AcquisitionState
from keysight_n6700.exceptions import (
    DriverConnectionError,
    DriverResourceBusyError,
    DriverResourceConflictError,
)

MODELS = {1: "N6751A", 2: "N6781A", 3: "N6791A", 4: "N6731B"}
CAPTURE = 3


@pytest.fixture(params=[True, False], ids=["strict", "not-strict"])
def bench(request: pytest.FixtureRequest) -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models=MODELS)
    instrument.set_strict_error_checking(request.param)
    try:
        yield instrument
    finally:
        if instrument._digitize_leases.owner("default") is not None:
            with suppress(Exception):
                instrument.abort_digitize(CAPTURE)
        with suppress(Exception):
            instrument.disconnect()


def _other_thread(call: Callable[[], Any]) -> Any:
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(call).result(timeout=5)


def _hold(driver: N6700, points: int = 10) -> None:
    driver.load(CAPTURE).configure_digitize("voltage", points=points, interval_s=20.48e-6)


def _complete(driver: N6700, points: int = 10) -> None:
    _hold(driver, points)
    driver.arm_digitize(CAPTURE)
    driver.wait_digitize_armed(CAPTURE)
    driver.trigger_digitize(CAPTURE)
    driver.wait_digitize_complete(CAPTURE, 1.0)


def _sent(driver: N6700, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    transport = driver._session(None).transport
    sent: list[str] = []
    original = transport.write

    def spy(data: bytes, *args: object, **kwargs: object) -> object:
        sent.append(bytes(data).decode().strip())
        return original(data, *args, **kwargs)

    monkeypatch.setattr(transport, "write", spy)
    return sent


REFUSED: dict[str, Callable[[N6700], Any]] = {
    "measure_dc_voltage": lambda d: d.measure_dc_voltage(CAPTURE),
    "measure_dc_current_other_channel": lambda d: d.measure_dc_current(1),
    "measure_power": lambda d: d.measure_power(2),
    "measure_all": lambda d: d.measure_all(),
    "load_measure": lambda d: d.load(CAPTURE).measure(),
    "load_fetch": lambda d: d.load(CAPTURE).fetch(),
    "fetch_voltage": lambda d: d.power_supply(1).fetch_voltage(),
    "fetch_power": lambda d: d.power_supply(2).fetch_power(),
    "get_setpoint": lambda d: d.get_dc_voltage_setpoint(1),
    "set_dc_voltage": lambda d: d.set_dc_voltage(1.0, 1),
    "enable_output": lambda d: d.enable_output(1),
    "clear_status": lambda d: d.clear_status(),
    "wait": lambda d: d.wait(),
    "self_test": lambda d: d.self_test(),
    "operation_complete": lambda d: d.operation_complete(),
    "reset": lambda d: d.reset(),
}


@pytest.mark.parametrize("name", REFUSED)
def test_other_thread_typed_call_is_refused_before_any_io(
    bench: N6700, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _hold(bench)
    sent = _sent(bench, monkeypatch)
    with pytest.raises(DriverResourceBusyError):
        _other_thread(lambda: REFUSED[name](bench))
    assert sent == []


def test_owner_thread_keeps_its_typed_access(bench: N6700) -> None:
    _hold(bench)
    bench.set_dc_voltage(1.5, 1)
    assert bench.get_dc_voltage_setpoint(1) == pytest.approx(1.5)
    assert bench.get_output_state(1) is False
    assert bench.load(CAPTURE).get_input() is False
    assert bench.load(CAPTURE).get_protection_status().active is False
    assert bench.operation_complete() is True
    bench.enable_output(1)
    bench.disable_output(1)
    bench.abort_voltage_transient(1)
    assert bench.drain_errors() == []
    bench.abort_digitize(CAPTURE)


# MEASure starts a new acquisition over the buffer; *TST? forces an *RST.
OWNER_REFUSED: dict[str, Callable[[N6700], Any]] = {
    "measure_dc_voltage": lambda d: d.measure_dc_voltage(CAPTURE),
    "measure_dc_current": lambda d: d.measure_dc_current(CAPTURE),
    "measure_dc_power": lambda d: d.measure_dc_power(CAPTURE),
    "measure_power": lambda d: d.measure_power(CAPTURE),
    "measure_other_channel": lambda d: d.measure_dc_voltage(1),
    "measure_all": lambda d: d.measure_all(),
    "channel_measure_voltage": lambda d: d.load(CAPTURE).measure_voltage(),
    "channel_measure_current": lambda d: d.load(CAPTURE).measure_current(),
    "channel_measure_power": lambda d: d.load(CAPTURE).measure_power(),
    "channel_measure": lambda d: d.load(CAPTURE).measure(),
    "wait_for_voltage_in_range": lambda d: d.wait_for_voltage_in_range(1, -1, 1, timeout_s=0.1),
    "wait_for_current_in_range": lambda d: d.wait_for_current_in_range(1, -1, 1, timeout_s=0.1),
    "self_test": lambda d: d.self_test(),
}


@pytest.mark.parametrize("name", OWNER_REFUSED)
def test_owner_cannot_overwrite_its_own_capture(
    bench: N6700, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _complete(bench)
    sent = _sent(bench, monkeypatch)
    with pytest.raises(DriverResourceConflictError) as typed:
        OWNER_REFUSED[name](bench)
    assert sent == []
    with pytest.raises(DriverResourceConflictError) as raw:
        bench.query_scpi("MEAS:VOLT? (@3)")
    assert typed.value.code == raw.value.code
    assert bench.load(CAPTURE).digitize_status.state is AcquisitionState.COMPLETE
    assert len(bench.fetch_digitized_array(CAPTURE).values) == 10
    OWNER_REFUSED[name](bench)  # released by the fetch


def test_owner_can_measure_again_after_abort(bench: N6700) -> None:
    _hold(bench)
    with pytest.raises(DriverResourceConflictError):
        bench.measure_dc_voltage(CAPTURE)
    bench.abort_digitize(CAPTURE)
    assert isinstance(bench.measure_dc_voltage(CAPTURE), float)
    assert isinstance(bench.load(CAPTURE).measure().power_W, float)


def test_owner_scalar_fetch_of_its_capture_still_works(bench: N6700) -> None:
    """FETCh starts no acquisition and does not alter the buffer (N6705C guide)."""
    _complete(bench)
    assert isinstance(bench.load(CAPTURE).fetch_voltage(), float)
    assert len(bench.fetch_digitized_array(CAPTURE).values) == 10


@pytest.mark.parametrize("command", ["OUTP? (@1);:MEAS:VOLT? (@3)", "MEASURE:VOLTAGE? (@3)", "*tst?"])
def test_owner_refusal_covers_other_spellings(bench: N6700, command: str) -> None:
    _hold(bench)
    with pytest.raises(DriverResourceConflictError):
        bench._query(command, alias=None, operation="t")


def test_other_thread_works_again_once_the_capture_is_released(bench: N6700) -> None:
    _complete(bench)
    with pytest.raises(DriverResourceBusyError):
        _other_thread(lambda: bench.measure_dc_voltage(CAPTURE))
    assert len(bench.fetch_digitized_array(CAPTURE).values) == 10
    assert isinstance(_other_thread(lambda: bench.measure_dc_voltage(CAPTURE)), float)


def test_other_alias_is_not_blocked(bench: N6700) -> None:
    bench.connect(alias="other", connection_type="simulated", models=MODELS)
    bench.select("default")
    _hold(bench)
    assert isinstance(_other_thread(lambda: bench.measure_dc_voltage(1, alias="other")), float)
    bench.abort_digitize(CAPTURE)
    bench.disconnect(alias="other")


def test_other_thread_output_off_is_sent_and_read_back(bench: N6700) -> None:
    bench.enable_output(1)
    bench.load(CAPTURE).input_on()
    _hold(bench)

    def off() -> tuple[bool, bool]:
        bench.disable_output(1)
        bench.set_load_inputs([CAPTURE], False)
        return bench.get_output_state(1), bench.load(CAPTURE).get_input()

    assert _other_thread(off) == (False, False)
    bench.abort_digitize(CAPTURE)


def test_other_thread_transient_abort_and_shutdown_still_work(bench: N6700) -> None:
    bench.configure_voltage_list(1, [2.0, 1.0], 0.01, maximum_voltage_v=3.0)
    bench.enable_output(1)
    bench.arm_voltage_transient(1)
    _hold(bench)
    _other_thread(lambda: bench.abort_voltage_transient(1))
    _other_thread(lambda: bench.abort_load_transient(CAPTURE))
    assert bench.get_voltage_transient_status(1).state == "aborted"
    result = _other_thread(bench.safe_shutdown)
    assert result["success"] is True, result
    bench.abort_digitize(CAPTURE)


def test_capture_does_not_blind_a_running_transient_supervisor(bench: N6700) -> None:
    """Refusing its status polls would emergency-stop a healthy source run."""
    bench.set_dc_voltage(1.0, 1)
    bench.configure_voltage_list(1, [2.0, 1.0], 0.01, maximum_voltage_v=3.0, repeat_count="infinite")
    bench.enable_output(1)
    token = bench.arm_voltage_transient(1)
    bench.wait_voltage_transient_ready(1, token)
    bench.trigger_voltage_transient(1, token)
    _hold(bench)
    result = _other_thread(
        lambda: bench.supervise_voltage_transient(
            1, token, maximum_runtime_s=0.1, poll_interval_s=0.01
        )
    )
    assert result.reason == "deadline"
    assert result.output_off_verified is True
    bench.abort_digitize(CAPTURE)


@pytest.mark.parametrize("points", [10, 4096], ids=["ascii", "real32"])
def test_refused_fetch_does_not_lose_the_owners_capture(bench: N6700, points: int) -> None:
    _complete(bench, points)
    with pytest.raises(DriverResourceBusyError):
        _other_thread(lambda: bench.fetch_digitized_array(CAPTURE))
    assert bench.load(CAPTURE).digitize_status.state is AcquisitionState.COMPLETE
    assert bench.query_scpi("FORM?").startswith("ASC")
    assert bench.query_scpi("FORM:BORD?").startswith("NORM")
    assert len(bench.fetch_digitized_array(CAPTURE).values) == points


def test_refused_digitizer_control_does_not_lose_the_owners_capture(bench: N6700) -> None:
    _complete(bench)
    for call in (
        lambda: bench.configure_digitize_trigger(CAPTURE, "bus"),
        lambda: bench.abort_digitize(CAPTURE),
    ):
        with pytest.raises(DriverResourceBusyError):
            _other_thread(call)
        assert bench.load(CAPTURE).digitize_status.state is AcquisitionState.COMPLETE
    assert len(bench.fetch_digitized_array(CAPTURE).values) == 10


def test_refused_trigger_leaves_the_capture_waiting(bench: N6700) -> None:
    _hold(bench)
    bench.arm_digitize(CAPTURE)
    bench.wait_digitize_armed(CAPTURE)
    with pytest.raises(DriverResourceBusyError):
        _other_thread(lambda: bench.trigger_digitize(CAPTURE))
    bench.trigger_digitize(CAPTURE)
    bench.wait_digitize_complete(CAPTURE, 1.0)
    assert len(bench.fetch_digitized_array(CAPTURE).values) == 10


@pytest.mark.parametrize(
    "command",
    [
        "OUTP? (@1)",
        "STAT:QUES:COND? (@1)",
        "STAT:OPER:EVEN? (@1)",
        "SYST:ERR?",
        "*OPC?",
    ],
)
def test_raw_queries_are_not_loosened(bench: N6700, command: str) -> None:
    _hold(bench)
    with pytest.raises(DriverResourceBusyError):
        _other_thread(lambda: bench.query_scpi(command))


def test_typed_status_exemption_rejects_compound_messages(bench: N6700) -> None:
    _hold(bench)
    for command in ("OUTP? (@1);:MEAS:VOLT? (@3)", "STAT:OPER:COND? (@1);:MEAS:VOLT? (@3)"):
        with pytest.raises(DriverResourceBusyError):
            _other_thread(lambda command=command: bench._query(command, alias=None, operation="t"))


@pytest.mark.parametrize("operation", ["fetch_digitized_array", "abort_digitize"])
def test_dead_transport_still_marks_the_capture_unknown(bench: N6700, operation: str) -> None:
    _complete(bench)
    capture = bench.load(CAPTURE)
    bench._session(None).transport.close()
    with pytest.raises(DriverConnectionError):
        getattr(capture, operation)()
    assert capture.digitize_status.state is AcquisitionState.UNKNOWN
