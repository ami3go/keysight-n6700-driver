"""PR04: acquisition lease protects buffers across SCPI transactions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from keysight_n6700 import N6700
from keysight_n6700.channel import ElectronicLoadChannel
from keysight_n6700.exceptions import DriverResourceBusyError, DriverResourceConflictError
from keysight_n6700.module_capabilities import classify_module


def load(driver: N6700, channel: int = 3) -> ElectronicLoadChannel:
    return ElectronicLoadChannel(driver, channel, classify_module("N6791A"))


def test_measure_and_reset_are_blocked_until_fetch(driver: N6700) -> None:
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    with pytest.raises(DriverResourceConflictError):
        driver.query_scpi("MEAS:VOLT? (@3)")
    with pytest.raises(DriverResourceConflictError):
        driver.write_scpi("*RST")
    with pytest.raises(DriverResourceBusyError):
        driver.discover_modules()
    ch.arm_digitize()
    ch.wait_digitize_armed()
    ch.trigger_digitize()
    ch.wait_digitize_complete(1.0)
    assert len(ch.fetch_digitized_array().values) == 10
    assert driver.query_scpi("MEAS:VOLT? (@3)") != ""


def test_cross_thread_measurement_denied_emergency_off_allowed(driver: N6700) -> None:
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)

    def contend() -> tuple[bool, bool]:
        with pytest.raises(DriverResourceBusyError):
            driver.query_scpi("MEAS:CURR? (@1)")
        blocked = True
        driver.write_scpi("OUTP OFF,(@3)")
        return blocked, driver.query_scpi("STAT:OPER:COND? (@3)") == "0"

    with ThreadPoolExecutor(max_workers=1) as pool:
        blocked, idle = pool.submit(contend).result(timeout=4)
    assert blocked and idle
    ch.abort_digitize()


def test_cross_thread_transient_abort_allowed_acquisition_abort_denied(driver: N6700) -> None:
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)

    def contend() -> None:
        driver.write_scpi("ABOR:TRAN (@1)")
        driver.write_scpi("ABORT:TRANSIENT (@1)")
        with pytest.raises(DriverResourceBusyError):
            driver.write_scpi("ABOR:ACQ (@3)")

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(contend).result(timeout=4)
    # The lease lets the long form through, but the simulator only knows ABOR:TRAN.
    assert [error.code for error in driver.drain_errors()] == [-113]
    ch.abort_digitize()


def test_cross_thread_shutdown_aborts_source_transient_under_lease(driver: N6700) -> None:
    driver.configure_voltage_list(1, [12.0, 6.0], 0.01, maximum_voltage_v=18.0)
    driver.set_dc_voltage(12.0, 1)
    driver.enable_output(1)
    driver.arm_voltage_transient(1)
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(driver.safe_shutdown).result(timeout=4)
    ch.abort_digitize()
    source = next(item for item in result["channels"] if item["channel"] == 1)
    assert source["success"] is True, source
    assert driver.get_output_state(1) is False
    assert driver.get_voltage_transient_status(1).state == "aborted"


def test_cross_thread_shutdown_stops_continuous_transient_under_lease(driver: N6700) -> None:
    driver.configure_voltage_list(1, [12.0, 6.0], 0.01, maximum_voltage_v=18.0)
    driver.set_dc_voltage(12.0, 1)
    driver.enable_output(1)
    driver.arm_voltage_transient(1, continuous=True)
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)

    def contend() -> dict:
        with pytest.raises(DriverResourceBusyError):
            driver.write_scpi("INIT:CONT:TRAN ON,(@1)")
        return driver.safe_shutdown()

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(contend).result(timeout=4)
    ch.abort_digitize()
    source = next(item for item in result["channels"] if item["channel"] == 1)
    assert source["success"] is True, source
    sim_channel = driver._session(None).transport.instrument.channels[1]
    assert sim_channel.transient_continuous is False
    assert driver.get_voltage_transient_status(1).operation_status & (16 | 64) == 0


def test_second_channel_cannot_steal_ownership(driver: N6700) -> None:
    first = load(driver, 3)
    other = load(driver, 2)
    first.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    with pytest.raises(DriverResourceBusyError):
        other.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    first.abort_digitize()
    other.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    other.abort_digitize()


def test_different_mainframe_alias_is_not_blocked(driver: N6700) -> None:
    driver.connect(alias="other", connection_type="simulated")
    driver.select("default")
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    assert driver.query_scpi("MEAS:VOLT? (@3)", alias="other") != ""
    ch.abort_digitize()


def test_discovery_and_disconnect_cannot_invalidate_acquisition(driver: N6700) -> None:
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    with pytest.raises(DriverResourceBusyError):
        driver.disconnect()
    with pytest.raises(DriverResourceBusyError):
        driver.discover_modules()
    ch.abort_digitize()
    driver.discover_modules()


def test_lease_is_released_after_verified_abort(driver: N6700) -> None:
    ch = load(driver)
    ch.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    ch.abort_digitize()
    assert driver._digitize_leases.owner("default") is None
    assert driver.query_scpi("MEAS:VOLT? (@3)") != ""
