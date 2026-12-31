"""A failed ``connect(replace=True)`` leaves the old session alone (issue #101).

The new transport is opened and its identity checked before the old session is
touched. Only then is the old one shut down and closed and the new one
published. A new transport that is not published is always closed.
Every worker is a daemon thread joined with a timeout and every event wait is
bounded, so a regression fails the test instead of hanging CI.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

import keysight_n6700.driver as driver_module
import scpi_driver_core.transport.visa as visa_module
from keysight_n6700 import N6700, DriverError, DriverOperationUncertainError
from keysight_n6700.exceptions import DriverResourceBusyError
from keysight_n6700.simulator import build_simulated_transport
from scpi_driver_core.transport.models import TransportState

_JOIN_S = 5.0
_MODELS = {1: "N6762A", 2: "N6791A"}


class _Worker(threading.Thread):
    def __init__(self, target: Callable[[], Any]) -> None:
        super().__init__(daemon=True)
        self._work = target
        self.result: Any = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self._work()
        except BaseException as exc:
            self.error = exc


def _run(work: Callable[[], Any]) -> Any:
    worker = _Worker(work)
    worker.start()
    worker.join(_JOIN_S)
    assert not worker.is_alive(), "deadlock"
    if worker.error is not None:
        raise worker.error
    return worker.result


class _NewTransports:
    """Record every transport ``connect()`` builds after ``install``.

    ``on_open`` runs in place of, or before, the real ``open()``.
    """

    def __init__(self) -> None:
        self.built: list[Any] = []
        self.opened: list[Any] = []
        self.on_open: Callable[[Any], None] | None = None

    def wrap(self, transport: Any) -> Any:
        original_open = transport.open

        def open_() -> Any:
            self.opened.append(transport)
            if self.on_open is not None:
                self.on_open(transport)
            return original_open()

        transport.open = open_
        self.built.append(transport)
        return transport

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _NewTransports:
        def simulated(**kwargs: Any) -> Any:
            return self.wrap(build_simulated_transport(**kwargs))

        def tcp(*args: Any) -> Any:
            return self.wrap(driver_module_tcp(*args))

        def visa(*args: Any) -> Any:
            return self.wrap(driver_module_visa(*args))

        driver_module_tcp = driver_module.TcpTransport
        driver_module_visa = driver_module.VisaTransport
        monkeypatch.setattr(driver_module, "build_simulated_transport", simulated)
        monkeypatch.setattr(driver_module, "TcpTransport", tcp)
        monkeypatch.setattr(driver_module, "VisaTransport", visa)
        return self

    def assert_all_closed(self) -> None:
        assert self.built, "no new transport was built"
        for transport in self.built:
            assert transport.state is not TransportState.OPEN
            assert not transport.is_open


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def drv() -> Iterator[N6700]:
    driver = N6700()
    driver.connect(connection_type="simulated", models=_MODELS)
    driver.set_dc_voltage(5.0, 1)
    driver.enable_output(1)
    yield driver
    driver.disconnect_all()


def _snapshot(drv: N6700) -> dict[str, Any]:
    return {
        "session": drv._session(None),
        "discovery": drv._discovery["default"],
        "channel": drv.channel(1),
        "aliases": drv.list_connected_aliases(),
        "active": drv.get_current_alias(),
    }


def _assert_old_session_untouched(drv: N6700, before: dict[str, Any]) -> None:
    old = before["session"]
    assert drv._session(None) is old
    assert old.is_connected
    assert old.transport.state is TransportState.OPEN
    assert drv.list_connected_aliases() == before["aliases"]
    assert drv.get_current_alias() == before["active"]
    assert drv._discovery["default"] is before["discovery"]
    assert drv.channel(1) is before["channel"]
    assert not [c for c in old.transport.history if c.startswith("OUTP OFF")]
    assert drv.get_last_shutdown_result() is None
    # Still fully usable, through the old handle too.
    assert before["channel"].get_output() is True
    assert drv.get_output_state(1) is True
    assert drv.get_dc_voltage_setpoint(1) == 5.0
    drv.set_dc_voltage(4.0, 1)
    assert drv.get_dc_voltage_setpoint(1) == 4.0


def _fail_open(error: BaseException) -> Callable[[Any], None]:
    def fail(_transport: Any) -> None:
        raise error

    return fail


def test_unreachable_host_keeps_the_old_session(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    new = _NewTransports().install(monkeypatch)
    before = _snapshot(drv)
    old_history = len(before["session"].transport.history)

    with pytest.raises(DriverError):
        drv.connect(
            "127.0.0.1",
            connection_type="ethernet",
            port=_closed_port(),
            timeout_s=1.0,
            replace=True,
        )

    assert len(new.opened) == 1
    new.assert_all_closed()
    assert before["session"].transport.history[old_history:] == []  # nothing sent to it
    _assert_old_session_untouched(drv, before)


def test_missing_pyvisa_keeps_the_old_session(monkeypatch: pytest.MonkeyPatch, drv: N6700) -> None:
    new = _NewTransports().install(monkeypatch)

    def no_pyvisa() -> Any:
        raise ImportError("No module named 'pyvisa'")

    monkeypatch.setattr(visa_module.importlib, "import_module", lambda name: no_pyvisa())
    before = _snapshot(drv)

    with pytest.raises(DriverError, match="PyVISA"):
        drv.connect("USB0::0x0957::0x0F07::MY1::INSTR", connection_type="visa", replace=True)

    new.assert_all_closed()
    _assert_old_session_untouched(drv, before)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ConnectionRefusedError("refused"), id="refused"),
        pytest.param(TimeoutError("no answer"), id="timeout"),
        pytest.param(OSError("VI_ERROR_RSRC_LOCKED: resource busy/locked"), id="resource-busy"),
    ],
)
def test_failed_new_open_keeps_the_old_session(
    monkeypatch: pytest.MonkeyPatch, drv: N6700, error: BaseException
) -> None:
    """Also for an exclusive resource: there is no fallback to close-then-open."""
    new = _NewTransports().install(monkeypatch)
    new.on_open = _fail_open(error)
    before = _snapshot(drv)

    with pytest.raises((DriverError, OSError)):
        drv.connect(connection_type="simulated", models=_MODELS, replace=True)

    assert len(new.opened) == 1  # tried once, not again after closing the old one
    new.assert_all_closed()
    _assert_old_session_untouched(drv, before)


def test_rejected_identity_of_the_new_session_keeps_the_old_session(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    new = _NewTransports().install(monkeypatch)

    def impostor(transport: Any) -> None:
        instrument = transport.instrument
        execute = instrument.execute
        instrument.execute = lambda command: (
            "ACME,FAKE,1,1" if command.strip().upper() == "*IDN?" else execute(command)
        )

    new.on_open = impostor
    before = _snapshot(drv)

    with pytest.raises(DriverError, match="manufacturer"):
        drv.connect(connection_type="simulated", models=_MODELS, replace=True)

    new.assert_all_closed()
    _assert_old_session_untouched(drv, before)


def test_old_session_stays_usable_while_the_new_one_opens(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    """A slow open does not hold the alias."""
    new = _NewTransports().install(monkeypatch)
    seen: list[Any] = []

    def meanwhile(_transport: Any) -> None:
        seen.append(_run(lambda: drv.get_output_state(1)))

    new.on_open = meanwhile
    drv.connect(connection_type="simulated", models=_MODELS, replace=True)
    assert seen == [True]


def test_successful_replace_opens_the_new_session_before_shutting_down_the_old(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    new = _NewTransports().install(monkeypatch)
    old = drv._session(None)
    old_channel = drv.channel(1)
    offs_at_open: list[int] = []
    new.on_open = lambda _t: offs_at_open.append(
        len([c for c in old.transport.history if c.startswith("OUTP OFF")])
    )

    drv.connect(connection_type="simulated", models=_MODELS, replace=True)

    assert offs_at_open == [0]
    assert [c for c in old.transport.history if c.startswith("OUTP OFF")] == ["OUTP OFF,(@1:2)"]
    assert not old.is_connected
    assert old.transport.instrument.channels[1].enabled is False
    shutdown = drv.get_last_shutdown_result()
    assert shutdown is not None and shutdown.success
    session = drv._session(None)
    assert session is not old and session.transport is new.built[0]
    assert drv.list_connected_aliases() == ["default"]
    assert drv.channel(1) is not old_channel
    with pytest.raises(DriverError):
        old_channel.get_output()  # the old handle is invalidated
    assert drv.get_output_state(1) is False
    drv.enable_output(1)
    assert drv.get_output_state(1) is True


def test_replace_refused_by_a_capture_sends_nothing_to_either_session(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    new = _NewTransports().install(monkeypatch)
    drv._begin_digitize(1)
    before = _snapshot(drv)
    old_history = len(before["session"].transport.history)
    try:
        with pytest.raises(DriverResourceBusyError):
            drv.connect(connection_type="simulated", models=_MODELS, replace=True)
    finally:
        drv._end_digitize(1)

    assert new.opened == []  # refused before the new open
    new.assert_all_closed()
    assert before["session"].transport.history[old_history:] == []
    _assert_old_session_untouched(drv, before)


def test_capture_started_during_the_new_open_still_refuses_the_replace(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    """The check before the open is repeated under the alias lock."""
    new = _NewTransports().install(monkeypatch)
    started, finish = threading.Event(), threading.Event()

    def own_a_capture() -> None:
        drv._begin_digitize(1)
        started.set()
        finish.wait(2 * _JOIN_S)
        drv._end_digitize(1)

    owner = _Worker(own_a_capture)

    def race(_transport: Any) -> None:
        owner.start()
        assert started.wait(_JOIN_S)

    new.on_open = race
    before = _snapshot(drv)
    try:
        with pytest.raises(DriverResourceBusyError):
            drv.connect(connection_type="simulated", models=_MODELS, replace=True)
    finally:
        finish.set()
        owner.join(_JOIN_S)
    assert owner.error is None

    new.assert_all_closed()
    _assert_old_session_untouched(drv, before)


def test_unverified_old_shutdown_still_publishes_the_new_session(
    monkeypatch: pytest.MonkeyPatch, drv: N6700, caplog: pytest.LogCaptureFixture
) -> None:
    """As before: a replacement logs the failed safe state and goes on."""
    new = _NewTransports().install(monkeypatch)
    old = drv._session(None)

    def unverified(**_kwargs: Any) -> Any:
        raise DriverOperationUncertainError("OUTP? did not answer", code="LPDS-SAF-011")

    monkeypatch.setattr(drv, "shutdown_all", unverified)
    drv.connect(connection_type="simulated", models=_MODELS, replace=True)
    monkeypatch.undo()

    assert "safe state NOT confirmed" in caplog.text
    assert not old.is_connected
    session = drv._session(None)
    assert session.transport is new.built[0] and session.is_connected
    assert drv.list_connected_aliases() == ["default"]
    assert drv.channel_count() == 2


def test_interrupted_old_teardown_closes_the_new_session(
    monkeypatch: pytest.MonkeyPatch, drv: N6700
) -> None:
    """The new session is either fully published or closed, never half."""
    new = _NewTransports().install(monkeypatch)
    original = drv._disconnect_session

    def interrupted(*args: Any, **kwargs: Any) -> None:
        original(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(drv, "_disconnect_session", interrupted)
    with pytest.raises(KeyboardInterrupt):
        drv.connect(connection_type="simulated", models=_MODELS, replace=True)

    assert len(new.opened) == 1
    new.assert_all_closed()
    assert drv.list_connected_aliases() == []
    assert "default" not in drv._registry
