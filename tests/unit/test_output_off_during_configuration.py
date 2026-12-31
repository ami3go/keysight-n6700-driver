"""Issue #133: a long configuration must not keep an emergency output-off waiting."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.exceptions import DriverResourceBusyError

SOURCE, LIVE, LOAD = 1, 2, 3
_JOIN_S = 5.0

_CONFIGURATIONS: dict[str, tuple[int, Callable[[N6700], Any]]] = {
    "source_list": (
        SOURCE,
        lambda d: d.configure_voltage_list(SOURCE, [2.0, 1.0], 0.01, maximum_voltage_v=5.0),
    ),
    "load_list": (
        LOAD,
        lambda d: d.configure_load_list(LOAD, "cc", [0.5, 1.0], 0.01, maximum_level=3.0),
    ),
    "digitize_verified": (
        LOAD,
        lambda d: d.configure_digitize_verified(LOAD, "voltage", points=16, interval_s=20.48e-6),
    ),
}


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={SOURCE: "N6781A", LIVE: "N6762A", LOAD: "N6791A"})
    try:
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


@pytest.mark.parametrize("name", list(_CONFIGURATIONS))
def test_output_off_goes_out_between_two_commands(drv: N6700, name: str) -> None:
    number, configure = _CONFIGURATIONS[name]
    drv.enable_output(LIVE)
    transport: Any = drv._session(None).transport
    channel: Any = drv.channel(number)
    held, go = threading.Event(), threading.Event()
    original = channel._write

    def write(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        if threading.current_thread() is worker and not held.is_set():
            held.set()
            go.wait(2 * _JOIN_S)

    channel._write = write
    errors: list[BaseException] = []

    def work() -> None:
        try:
            configure(drv)
        except BaseException as exc:
            errors.append(exc)

    results: list[Any] = []
    worker = threading.Thread(target=work, daemon=True)
    shutdown = threading.Thread(target=lambda: results.append(drv.shutdown_all()), daemon=True)
    worker.start()
    assert held.wait(_JOIN_S)
    shutdown.start()
    try:
        deadline = time.monotonic() + 1.0
        while transport.instrument.channels[LIVE].enabled and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not transport.instrument.channels[LIVE].enabled, "OUTP OFF waited"
        assert worker.is_alive()
    finally:
        go.set()
        worker.join(_JOIN_S)
        shutdown.join(_JOIN_S)
    assert not worker.is_alive() and not shutdown.is_alive()
    assert errors == []
    assert results[0].success


@pytest.mark.parametrize("name", list(_CONFIGURATIONS))
def test_other_threads_typed_call_still_waits(drv: N6700, name: str) -> None:
    number, configure = _CONFIGURATIONS[name]
    transport: Any = drv._session(None).transport
    channel: Any = drv.channel(number)
    held, go = threading.Event(), threading.Event()
    original = channel._write

    def write(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        if threading.current_thread() is worker and not held.is_set():
            held.set()
            go.wait(2 * _JOIN_S)

    channel._write = write
    worker = threading.Thread(target=lambda: configure(drv), daemon=True)

    def read() -> None:
        with suppress(DriverResourceBusyError):  # refused while the capture is held
            drv.power_supply(LIVE).get_ovp()

    other = threading.Thread(target=read, daemon=True)
    worker.start()
    assert held.wait(_JOIN_S)
    transport.clear_history()
    other.start()
    other.join(0.1)
    try:
        assert transport.history == []
    finally:
        go.set()
        worker.join(_JOIN_S)
        other.join(_JOIN_S)
    assert not worker.is_alive() and not other.is_alive()
