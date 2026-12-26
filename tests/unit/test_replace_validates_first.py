"""connect(replace=True) must validate its arguments before touching the old session (#71)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import keysight_n6700.driver as driver_module
from keysight_n6700 import N6700, DriverError
from keysight_n6700.exceptions import DriverResourceBusyError


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"resource": "192.0.2.1", "connection_type": "ethernet", "port": 0}, id="port"),
        pytest.param({"resource": "", "connection_type": "ethernet"}, id="empty-host"),
        pytest.param({"resource": "", "connection_type": "visa"}, id="empty-visa-resource"),
        pytest.param({"resource": "x", "connection_type": "carrier-pigeon"}, id="connection-type"),
        pytest.param({"connection_type": "simulated", "timeout_s": -1.0}, id="timeout"),
        pytest.param({"connection_type": "simulated", "sequence_step_base": 7}, id="simulator"),
        pytest.param(
            {"connection_type": "simulated", "protocol_trace": "/nonexistent-dir/trace.jsonl"},
            id="trace-path",
        ),
    ],
)
def test_invalid_replace_arguments_leave_the_session_and_outputs_alone(
    arguments: dict[str, Any],
) -> None:
    drv = N6700.connect_simulated()
    drv.set_dc_voltage(5.0, 1)
    drv.enable_output(1)
    session = drv._session(None)

    with pytest.raises((DriverError, OSError, ValueError)):
        drv.connect(replace=True, **arguments)

    assert drv.list_connected_aliases() == ["default"]
    assert drv._session(None) is session
    assert drv.get_last_shutdown_result() is None
    assert drv.get_output_state(1) is True
    assert drv.get_dc_voltage_setpoint(1) == 5.0
    drv.disconnect()


def test_failed_replace_keeps_the_old_trace_and_successful_replace_switches_it(
    tmp_path: Path,
) -> None:
    old_trace, new_trace = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    drv = N6700()
    drv.connect(connection_type="simulated", protocol_trace=old_trace)

    with pytest.raises(DriverError):
        drv.connect("x", connection_type="bogus", protocol_trace=new_trace, replace=True)
    size = old_trace.stat().st_size
    drv.query_scpi("*IDN?")
    assert old_trace.stat().st_size > size

    drv.connect(connection_type="simulated", protocol_trace=new_trace, replace=True)
    old_size, new_size = old_trace.stat().st_size, new_trace.stat().st_size
    assert "OUTP OFF" in old_trace.read_text()  # the teardown belongs to the old trace
    assert "OUTP OFF" not in new_trace.read_text()
    drv.query_scpi("*IDN?")
    assert old_trace.stat().st_size == old_size
    assert new_trace.stat().st_size > new_size
    drv.disconnect()


@pytest.mark.parametrize("cause", ["active-acquisition", "bad-timeout"])
def test_rejected_replace_closes_the_new_trace_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str
) -> None:
    sinks: list[Any] = []

    class RecordingSink(driver_module.JsonlTraceSink):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            sinks.append(self)

    drv = N6700.connect_simulated()
    drv.enable_output(1)
    monkeypatch.setattr(driver_module, "JsonlTraceSink", RecordingSink)
    if cause == "active-acquisition":
        drv._begin_digitize(1)
    with pytest.raises(DriverResourceBusyError if cause == "active-acquisition" else DriverError):
        drv.connect(
            connection_type="simulated",
            replace=True,
            protocol_trace=tmp_path / "trace.jsonl",
            timeout_s=-1.0 if cause == "bad-timeout" else None,
        )
    assert [sink._closed for sink in sinks] == [True]
    if cause == "active-acquisition":
        drv._end_digitize(1)
    assert drv.get_output_state(1) is True
    drv.disconnect()
