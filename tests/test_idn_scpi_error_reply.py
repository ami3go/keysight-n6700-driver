"""An ``*IDN?`` answered with a SCPI error tuple is reported as that error, never parsed as an identity.

Real loopback SCPI socket tests; no physical instrument or HIL.
"""
from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from keysight_n6700.driver import N6700, _refuse_scpi_error_identity
from keysight_n6700.exceptions import (
    OPERATOR_ACTION_REQUIRED,
    RETRY_ALLOWED,
    DriverDeviceBusyError,
    DriverIdentityError,
)
from keysight_n6700.sim_server import SimulatorServerConfig, SimulatorTCPServer


@contextmanager
def running_server() -> Iterator[SimulatorTCPServer]:
    server = SimulatorTCPServer(SimulatorServerConfig(port=0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _connect_driver(port: int) -> N6700:
    driver = N6700()
    driver.connect("127.0.0.1", connection_type="ethernet", port=port, discover=False, timeout_s=2)
    return driver


def test_a_busy_virtual_instrument_is_a_retryable_busy_error() -> None:
    with running_server() as server:
        port = server.server_address[1]
        owner = socket.create_connection(("127.0.0.1", port), timeout=2)
        try:
            owner.sendall(b"*IDN?\n")
            assert b"N6700C" in owner.makefile("rb").readline()        # the first client owns the instrument

            with pytest.raises(DriverDeviceBusyError) as refused:
                _connect_driver(port)
        finally:
            owner.close()

        error = refused.value
        assert (error.code, error.retryable, error.recovery_action) == ("LPDS-DEV-007", True, RETRY_ALLOWED)
        assert error.details["scpi_error"] == [-380, "Simulator busy"]
        assert "unsupported manufacturer" not in str(error)
        assert "Retryable=yes" in str(error)

        deadline = time.monotonic() + 5                                 # transient: free once the owner leaves
        while True:
            try:
                driver = _connect_driver(port)
                break
            except DriverDeviceBusyError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        driver.disconnect()


@pytest.mark.parametrize("model", ['"Undefined header"', "Undefined header"])
def test_another_scpi_error_is_an_identity_failure_that_names_it(model: str) -> None:
    with pytest.raises(DriverIdentityError) as refused:
        _refuse_scpi_error_identity({"manufacturer": "-113", "model": model, "serial_number": "",
                                     "firmware_version": ""})
    error = refused.value
    assert (error.code, error.retryable, error.recovery_action) == ("LPDS-DEV-003", False, OPERATOR_ACTION_REQUIRED)
    assert error.details["scpi_error"] == [-113, "Undefined header"]
    assert "instead of an identity" in str(error)


@pytest.mark.parametrize("manufacturer", ["Keysight Technologies", "Agilent Technologies", "Unknown Corp", "3M"])
def test_a_real_identity_is_left_to_the_manufacturer_check(manufacturer: str) -> None:
    _refuse_scpi_error_identity({"manufacturer": manufacturer, "model": "N6700C", "serial_number": "MY1",
                                 "firmware_version": "D.01"})
