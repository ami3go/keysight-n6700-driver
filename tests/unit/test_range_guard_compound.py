"""Issue #68: setters that also take a range honour the LPDS-SAF-020 guard."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from scpi_driver_core.tracing.observer import RecordingTraceObserver

from keysight_n6700 import N6700, DriverUnsafeOperationError, DriverUnsupportedValueError

PSU, SMU = 1, 2

# channel, setter, range keyword, range subsystem, setpoint header
CASES = [
    pytest.param(PSU, "set_voltage_setpoint", "voltage_range", "VOLT", "VOLT", id="psu-voltage"),
    pytest.param(PSU, "set_current_limit", "current_range", "CURR", "CURR", id="psu-current-limit"),
    pytest.param(SMU, "set_voltage_setpoint", "voltage_range", "VOLT", "VOLT", id="smu-voltage"),
    pytest.param(SMU, "set_current_limit", "current_range", "CURR", "CURR:LIM", id="smu-current-limit"),
    pytest.param(SMU, "set_current_setpoint", "current_range", "CURR", "CURR", id="smu-current"),
]
each_setter = pytest.mark.parametrize(("channel", "setter", "keyword", "subsystem", "header"), CASES)


@pytest.fixture
def observer() -> RecordingTraceObserver:
    return RecordingTraceObserver()


@pytest.fixture
def driver(observer: RecordingTraceObserver) -> Iterator[N6700]:
    instance = N6700.connect_simulated(
        models={PSU: "N6775A", SMU: "N6781A"}, protocol_trace=observer
    )
    yield instance
    instance.disconnect()


def _channel(driver: N6700, channel: int):
    return driver.smu(channel) if channel == SMU else driver.power_supply(channel)


def _range(driver: N6700, channel: int, subsystem: str) -> float:
    ch = _channel(driver, channel)
    return ch.get_voltage_range() if subsystem == "VOLT" else ch.get_current_range()


def _writes(observer: RecordingTraceObserver) -> list[str]:
    sent = [e.data.decode().strip() for e in observer.events if e.direction.value == "tx"]
    return [command for command in sent if "?" not in command]


@each_setter
@pytest.mark.parametrize("target", ["MIN", "DEF", 1.0])
def test_range_change_on_energized_output_is_refused(
    driver, observer, channel, setter, keyword, subsystem, header, target
) -> None:
    driver.enable_output(channel)
    before_range = _range(driver, channel, subsystem)
    before = _writes(observer)
    with pytest.raises(DriverUnsafeOperationError) as caught:
        getattr(_channel(driver, channel), setter)(0.5, **{keyword: target})
    assert caught.value.code == "LPDS-SAF-020"
    # Refused as a whole: neither the range nor the setpoint was sent.
    assert _writes(observer) == before
    assert _range(driver, channel, subsystem) == before_range


@each_setter
def test_range_change_on_energized_output_with_explicit_consent(
    driver, observer, channel, setter, keyword, subsystem, header
) -> None:
    driver.enable_output(channel)
    getattr(_channel(driver, channel), setter)(0.5, **{keyword: 1.0}, allow_output_glitch=True)
    assert _writes(observer)[-1] == (
        f"{subsystem}:RANG 1,(@{channel});:{header} 0.5,(@{channel})"
    )
    assert _range(driver, channel, subsystem) == pytest.approx(1.0)


@each_setter
def test_range_change_with_output_off_is_allowed(
    driver, observer, channel, setter, keyword, subsystem, header
) -> None:
    getattr(_channel(driver, channel), setter)(0.5, **{keyword: 1.0})
    assert _writes(observer)[-1] == (
        f"{subsystem}:RANG 1,(@{channel});:{header} 0.5,(@{channel})"
    )
    assert _range(driver, channel, subsystem) == pytest.approx(1.0)


@each_setter
def test_unchanged_range_or_no_range_on_energized_output_is_allowed(
    driver, observer, channel, setter, keyword, subsystem, header
) -> None:
    driver.enable_output(channel)
    present = _range(driver, channel, subsystem)
    method = getattr(_channel(driver, channel), setter)
    method(0.5, **{keyword: present})
    assert _writes(observer)[-1].endswith(f";:{header} 0.5,(@{channel})")
    method(0.25)
    assert _writes(observer)[-1] == f"{header} 0.25,(@{channel})"


@each_setter
def test_invalid_range_is_rejected_before_any_io(
    driver, observer, channel, setter, keyword, subsystem, header
) -> None:
    before = len(observer.events)
    with pytest.raises(DriverUnsupportedValueError):
        getattr(_channel(driver, channel), setter)(0.5, **{keyword: "MAX;*RST"})
    assert len(observer.events) == before
