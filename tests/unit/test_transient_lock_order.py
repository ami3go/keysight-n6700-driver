"""Lock order: alias lock, then a channel's transient/profile lock (issue #108).

Each race is forced: a gate stops the channel operation right after it took the
channel lock, the teardown is stopped once it holds the alias lock, then the
operation runs on into the alias lock and the teardown on into the channel lock.
With the right order the teardown cannot get that far before the operation ends.
Every thread is a daemon joined with a timeout and every event wait is bounded,
so a deadlock fails the test instead of hanging CI.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest

from keysight_n6700 import (
    N6700,
    DriverError,
    DriverOperationUncertainError,
    DriverPreconditionError,
)
from keysight_n6700.acquisition_lease import AcquisitionCoordinator
from keysight_n6700.exceptions import DriverResourceBusyError

_JOIN_S = 3.0
_BLOCKED_S = 0.2
SOURCE, LOAD = 1, 2


class _Worker(threading.Thread):
    """Daemon thread that keeps the result or exception of its target."""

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


def _join(*workers: _Worker) -> None:
    for worker in workers:
        worker.join(_JOIN_S)
    assert not any(worker.is_alive() for worker in workers), "deadlock"


class _GatedLock:
    """Pause ``owner`` at its ``entry``-th acquisition, with the lock held."""

    def __init__(self, entry: int = 1) -> None:
        self._lock = threading.RLock()
        self._entries_left = entry
        self.owner: threading.Thread | None = None
        self.held, self.go = threading.Event(), threading.Event()

    def __enter__(self) -> None:
        self._lock.acquire()
        if threading.current_thread() is self.owner:
            self._entries_left -= 1
            if self._entries_left == 0:
                self.held.set()
                self.go.wait(2 * _JOIN_S)

    def __exit__(self, *_: object) -> None:
        self._lock.release()


def _bench() -> N6700:
    drv = N6700.connect_simulated(models={SOURCE: "N6762A", LOAD: "N6791A"}, mainframe_model="N6705C")
    sim_load = drv._session(None).transport.instrument.channels[LOAD]  # type: ignore[attr-defined]
    sim_load.current_range, sim_load.voltage_range = 20.4, 61.2
    return drv


def _configure(drv: N6700, channel: int) -> Any:
    if channel == SOURCE:
        return drv.configure_voltage_list(SOURCE, [2.0, 1.0], 0.001, maximum_voltage_v=5.0)
    return drv.configure_load_list(LOAD, "cc", [0.5, 1.0], 0.001, maximum_level=3.0)


def _prepare(drv: N6700, channel: int, until: str) -> Any:
    """Bring ``channel`` to the state that ``until`` needs; return its token."""
    if channel == LOAD:
        drv.load(LOAD).set_load_mode("cc")
    if until == "configure":
        return None
    _configure(drv, channel)
    if channel == SOURCE:
        drv.set_dc_voltage(2.0, SOURCE)
        drv.enable_output(SOURCE)
    else:
        drv.load(LOAD).input_on()
    if until == "arm":
        return None
    kind = "voltage" if channel == SOURCE else "load"
    token = getattr(drv, f"arm_{kind}_transient")(channel)
    if until == "wait_ready":
        return token
    getattr(drv, f"wait_{kind}_transient_ready")(channel, token)
    if until == "wait_complete":
        getattr(drv, f"trigger_{kind}_transient")(channel, token)
    return token


def _operation(drv: N6700, channel: int, name: str, token: Any) -> Callable[[], Any]:
    ch: Any = drv.channel(channel)
    kind = "voltage" if channel == SOURCE else "load"
    operations: dict[str, Callable[[], Any]] = {
        "configure": lambda: _configure(drv, channel),
        "trigger_source": lambda: getattr(ch, f"configure_{kind}_transient_trigger")("bus"),
        "arm": lambda: getattr(ch, f"arm_{kind}_transient")(),
        "wait_ready": lambda: getattr(ch, f"wait_{kind}_transient_ready")(token),
        "trigger": lambda: getattr(ch, f"trigger_{kind}_transient")(token),
        "wait_complete": lambda: getattr(ch, f"wait_{kind}_transient_complete")(token),
        "abort": lambda: getattr(ch, f"abort_{kind}_transient")(),
        "supervise": lambda: ch.supervise_voltage_transient(
            token, maximum_runtime_s=1.0, abort_requested=lambda: True
        ),
        "clear": lambda: ch.clear_load_profile(),
        "set_mode": lambda: ch.set_load_mode("cv"),
    }
    return operations[name]


# (channel, operation, state to prepare, which acquisition of the lock to stop at)
_OPERATIONS = [
    pytest.param(channel, name, until, entry, id=f"{'source' if channel == SOURCE else 'load'}-{name}")
    for channel, name, until, entry in [
        (SOURCE, "configure", "configure", 1),
        (SOURCE, "trigger_source", "arm", 1),
        (SOURCE, "arm", "arm", 1),
        (SOURCE, "trigger", "trigger", 1),
        (SOURCE, "wait_complete", "wait_complete", 2),
        (SOURCE, "abort", "trigger", 1),
        (SOURCE, "supervise", "trigger", 2),
        (LOAD, "configure", "configure", 1),
        (LOAD, "trigger_source", "arm", 1),
        (LOAD, "arm", "arm", 1),
        (LOAD, "trigger", "trigger", 1),
        (LOAD, "wait_complete", "wait_complete", 2),
        (LOAD, "abort", "trigger", 1),
        (LOAD, "clear", "arm", 1),
        (LOAD, "set_mode", "arm", 1),
    ]
]


class _Paused:
    """Run one channel operation up to the point where it holds the channel lock."""

    def __init__(self, drv: N6700, channel: int, name: str, until: str, entry: int = 1) -> None:
        token = _prepare(drv, channel, until)
        self.gate = _GatedLock(entry)
        lock_name = "_transient_lock" if channel == SOURCE else "_profile_lock"
        setattr(drv.channel(channel), lock_name, self.gate)
        self.worker = _Worker(_operation(drv, channel, name, token))
        self.gate.owner = self.worker
        self.worker.start()
        assert self.gate.held.wait(_JOIN_S), self.worker.error

    def race(self, action: Callable[[], Any], target: Any = None, step: str = "") -> _Worker:
        """Run ``action`` against the paused operation, stopping it at ``target.step``.

        ``step`` is a method ``action`` calls with the alias lock held and
        before it wants the channel lock.
        """
        other = _Worker(action)
        reached, go = threading.Event(), threading.Event()
        if target is not None:
            original = getattr(target, step)

            def stopped(*args: Any, **kwargs: Any) -> Any:
                if threading.current_thread() is other:
                    reached.set()
                    go.wait(2 * _JOIN_S)
                return original(*args, **kwargs)

            setattr(target, step, stopped)
        other.start()
        reached.wait(_BLOCKED_S)  # not reached if the operation holds the alias lock
        self.gate.go.set()
        if reached.is_set():
            self.worker.join(_BLOCKED_S)  # let it block on the alias lock
        go.set()
        _join(self.worker, other)
        return other


@pytest.mark.parametrize("teardown", ["disconnect", "disconnect_all", "replace"])
@pytest.mark.parametrize(("channel", "name", "until", "entry"), _OPERATIONS)
def test_transient_call_and_teardown_do_not_deadlock(
    channel: int, name: str, until: str, entry: int, teardown: str
) -> None:
    drv = _bench()
    old = drv.channel(channel)
    paused = _Paused(drv, channel, name, until, entry)
    action: Callable[[], Any]
    if teardown == "replace":
        action = partial(drv.connect, connection_type="simulated", replace=True)
    else:
        action = getattr(drv, teardown)
    other = paused.race(action, drv, "_apply_safe_state")

    # The teardown switches the output off early. Only the calls that need it ON may
    # fail for that; a completion wait may also find the session closed at its last
    # status read, which is outside the locked check.
    if paused.worker.error is not None:
        assert name in {"arm", "wait_complete"}
        assert isinstance(
            paused.worker.error, (DriverPreconditionError, DriverOperationUncertainError)
        )
    assert other.error is None
    shutdown = drv.get_last_shutdown_result("default")
    assert shutdown is not None and shutdown.success
    assert drv.list_connected_aliases() == (["default"] if teardown == "replace" else [])
    with pytest.raises(DriverPreconditionError, match="stale"):
        old.measure_voltage()
    drv.disconnect_all()


@pytest.mark.parametrize(("name", "until"), [("abort", "trigger"), ("arm", "arm")])
@pytest.mark.parametrize("channel", [SOURCE, LOAD])
def test_transient_call_and_rediscovery_do_not_deadlock(
    channel: int, name: str, until: str
) -> None:
    drv = _bench()
    paused = _Paused(drv, channel, name, until)
    other = paused.race(drv.discover_modules, drv.channel(channel), "_invalidate_discovery")
    assert paused.worker.error is None
    if name == "arm":  # an armed transient refuses the rediscovery (#131)
        assert isinstance(other.error, DriverPreconditionError)
    else:
        assert other.error is None
    drv.disconnect()


@pytest.mark.parametrize("channel", [SOURCE, LOAD])
def test_transient_call_and_fault_seen_on_another_channel_do_not_deadlock(channel: int) -> None:
    """A terminal fault revokes every channel handle, so it takes their locks too."""
    drv = _bench()
    neighbour = drv.channel(LOAD if channel == SOURCE else SOURCE)
    paused = _Paused(drv, channel, "arm", "arm")
    drv._session(None).transport.invalidate()  # type: ignore[attr-defined]
    other = paused.race(
        neighbour.measure_voltage, drv.channel(channel), "_invalidate_discovery"
    )
    assert isinstance(paused.worker.error, DriverError)
    assert isinstance(other.error, DriverError)
    with pytest.raises(DriverOperationUncertainError, match="LPDS-SAF-010"):
        drv.disconnect()  # the dead session cannot confirm the outputs OFF (#132)


# -- emergency output-off -------------------------------------------------------


@pytest.mark.parametrize("channel", [SOURCE, LOAD])
def test_shutdown_all_never_waits_for_the_channel_lock(channel: int) -> None:
    """Even a channel lock that is never released must not keep an output ON."""
    drv = _bench()
    _prepare(drv, channel, "trigger")
    gate = _GatedLock()
    setattr(drv.channel(channel), "_transient_lock" if channel == SOURCE else "_profile_lock", gate)

    def hold() -> None:
        with gate:
            pass

    holder = _Worker(hold)
    gate.owner = holder
    holder.start()
    assert gate.held.wait(_JOIN_S)
    try:
        shutdown = _Worker(drv.shutdown_all)
        shutdown.start()
        _join(shutdown)
        assert shutdown.error is None
        assert shutdown.result.success
        assert holder.is_alive()
        assert drv.channel(channel)._get_enable_state() is False
    finally:
        gate.go.set()
    _join(holder)
    drv.disconnect()


@pytest.mark.parametrize("channel", [SOURCE, LOAD])
@pytest.mark.parametrize("name", ["arm", "abort"])
@pytest.mark.parametrize("off", ["shutdown_all", "channel_off"])
def test_output_off_does_not_wait_for_the_transient_call_in_flight(
    channel: int, name: str, off: str
) -> None:
    """The output goes OFF while the call still holds its locks; the verified OFF follows."""
    drv = _bench()
    paused = _Paused(drv, channel, name, "arm")
    ch = drv.channel(channel)
    switch_off = drv.shutdown_all if off == "shutdown_all" else partial(ch._set_enable_state, False)
    other = _Worker(switch_off)
    other.start()
    sim: Any = drv._session(None).transport
    deadline = time.monotonic() + _JOIN_S
    while sim.instrument.channels[channel].enabled and time.monotonic() < deadline:
        time.sleep(0.005)
    try:
        assert paused.worker.is_alive()  # still paused inside the locked block
        assert sim.instrument.channels[channel].enabled is False
    finally:
        paused.gate.go.set()
    _join(paused.worker, other)
    assert other.error is None
    if off == "shutdown_all":
        assert other.result.success
    if name == "arm":  # it checks the output first, so it never arms a dead one
        assert isinstance(paused.worker.error, DriverPreconditionError)
    assert ch._get_enable_state() is False
    drv.disconnect()


def test_early_output_off_is_repeated_after_the_other_call_switched_it_on() -> None:
    """The early OFF is only a head start: the last word is the OFF under the alias lock."""
    drv = _bench()
    ch: Any = drv.channel(SOURCE)
    ch.output_on()
    sim: Any = drv._session(None).transport
    with drv._alias_lock("default"):
        other = _Worker(drv.shutdown_all)
        other.start()
        deadline = time.monotonic() + _JOIN_S
        while sim.instrument.channels[SOURCE].enabled and time.monotonic() < deadline:
            time.sleep(0.005)
        assert ch.get_output() is False
        # Bare: a typed enable is refused while the output-off waits (#130).
        drv._write("OUTP ON,(@1)", alias="default", operation="test")
        assert ch.get_output() is True
    _join(other)
    assert other.error is None and other.result.success
    assert ch.get_output() is False
    drv.disconnect()


def test_uncontended_output_off_is_sent_once() -> None:
    drv = _bench()
    transport: Any = drv._session(None).transport
    transport.clear_history()
    drv.disable_output(SOURCE)
    drv.shutdown_all()
    assert [c for c in transport.history if c.startswith("OUTP OFF")] == [
        "OUTP OFF,(@1)",
        "OUTP OFF,(@1:2)",
    ]
    drv.disconnect()


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("OUTP OFF,(@1)", True),
        ("OUTP OFF,(@1);:OUTP OFF,(@2)", True),
        ("OUTP ON,(@1)", False),
        ("OUTP OFF,(@1);:OUTP ON,(@2)", False),
        ("ABOR:TRAN (@1)", False),
        ("*RST", False),
        ("", False),
    ],
)
def test_only_a_pure_output_off_may_go_ahead(command: str, expected: bool) -> None:
    assert AcquisitionCoordinator.is_only_output_off(command) is expected


@pytest.mark.parametrize("channel", [SOURCE, LOAD])
def test_waiting_for_a_transient_does_not_hold_up_shutdown(channel: int) -> None:
    """The waits poll without any lock, so output-off gets in between two polls."""
    drv = _bench()
    ch: Any = drv.channel(channel)
    kind = "voltage" if channel == SOURCE else "load"
    token = _prepare(drv, channel, "trigger")  # ready, never triggered: waits until aborted
    polling = threading.Event()
    status = getattr(ch, f"get_{kind}_transient_status")

    def observed() -> Any:
        polling.set()
        return status()

    setattr(ch, f"get_{kind}_transient_status", observed)
    wait = getattr(ch, f"wait_{kind}_transient_complete")
    waiter = _Worker(lambda: wait(token, timeout_s=10 * _JOIN_S))
    waiter.start()
    assert polling.wait(_JOIN_S)
    shutdown = _Worker(drv.shutdown_all)
    shutdown.start()
    _join(shutdown, waiter)
    assert shutdown.error is None and shutdown.result.success
    assert isinstance(waiter.error, DriverError)  # superseded by the shutdown's abort
    assert drv.channel(channel)._get_enable_state() is False
    drv.disconnect()


# -- early output-off for a teardown --------------------------------------------

_TEARDOWNS = ["disconnect", "disconnect_all", "replace"]


def _teardown(drv: N6700, name: str, **options: Any) -> Callable[[], Any]:
    if name == "replace":
        return partial(drv.connect, connection_type="simulated", replace=True, **options)
    action: Callable[[], Any] = getattr(drv, name)
    return action


def _wait_until(condition: Callable[[], bool], timeout_s: float = _JOIN_S) -> bool:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    return True


def _offs(transport: Any) -> list[str]:
    return [command for command in transport.history if command.startswith("OUTP OFF")]


@pytest.mark.parametrize("teardown", _TEARDOWNS)
@pytest.mark.parametrize("channel", [SOURCE, LOAD])
def test_teardown_does_not_wait_for_an_arm_with_the_output_on(channel: int, teardown: str) -> None:
    drv = _bench()
    transport: Any = drv._session(None).transport
    paused = _Paused(drv, channel, "arm", "arm")
    transport.clear_history()
    other = _Worker(_teardown(drv, teardown))
    other.start()
    try:
        assert _wait_until(lambda: not transport.instrument.channels[channel].enabled)
        assert paused.worker.is_alive()  # still paused inside the locked block
        assert drv._session(None).transport is transport  # only the output-off went ahead
    finally:
        paused.gate.go.set()
    _join(paused.worker, other)
    assert isinstance(paused.worker.error, DriverPreconditionError)  # its output is OFF
    assert other.error is None
    assert _offs(transport) == ["OUTP OFF,(@1:2)"] * 2  # early, then verified
    shutdown = drv.get_last_shutdown_result("default")
    assert shutdown is not None and shutdown.success and len(shutdown.results) == 2
    drv.disconnect_all()


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_teardown_sends_one_output_off_when_the_alias_is_free(teardown: str) -> None:
    drv = _bench()
    transport: Any = drv._session(None).transport
    transport.clear_history()
    _teardown(drv, teardown)()
    assert _offs(transport) == ["OUTP OFF,(@1:2)"]
    drv.disconnect_all()


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_teardown_without_auto_shutdown_sends_no_output_off(teardown: str) -> None:
    drv = _bench()
    drv.set_auto_shutdown_on_disconnect(False)
    transport: Any = drv._session(None).transport
    paused = _Paused(drv, SOURCE, "arm", "arm")
    transport.clear_history()
    other = _Worker(_teardown(drv, teardown))
    other.start()
    other.join(_BLOCKED_S)
    paused.gate.go.set()
    _join(paused.worker, other)
    assert paused.worker.error is None and other.error is None
    assert _offs(transport) == []
    assert transport.instrument.channels[SOURCE].enabled is True
    drv.disconnect_all()


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_teardown_refused_by_a_live_capture_sends_no_output_off(teardown: str) -> None:
    drv = _bench()
    transport: Any = drv._session(None).transport
    drv.enable_output(SOURCE)
    load = drv.load(LOAD)
    load.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    transport.clear_history()
    other = _Worker(_teardown(drv, teardown))
    with drv._alias_lock("default"):
        other.start()
        other.join(_BLOCKED_S)
    _join(other)
    expected = DriverOperationUncertainError if teardown == "disconnect_all" else DriverResourceBusyError
    assert isinstance(other.error, expected)
    assert _offs(transport) == []
    assert transport.instrument.channels[SOURCE].enabled is True
    load.abort_digitize()
    drv.disconnect()


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_no_capture_can_start_between_the_early_output_off_and_the_teardown(teardown: str) -> None:
    """It would get the teardown refused after its outputs were switched off."""
    drv = _bench()
    transport: Any = drv._session(None).transport
    drv.enable_output(SOURCE)
    other = _Worker(_teardown(drv, teardown))
    with drv._alias_lock("default"):
        other.start()
        assert _wait_until(lambda: not transport.instrument.channels[SOURCE].enabled)
        with pytest.raises(DriverResourceBusyError, match="closing"):
            drv.load(LOAD).configure_digitize("voltage", points=10, interval_s=20.48e-6)
    _join(other)
    assert other.error is None
    # The hold ends with the wait: a later session can capture again.
    drv.connect(
        connection_type="simulated",
        replace=True,
        models={SOURCE: "N6762A", LOAD: "N6791A"},
        mainframe_model="N6705C",
    )
    drv.load(LOAD).configure_digitize("voltage", points=10, interval_s=20.48e-6)
    drv.load(LOAD).abort_digitize()
    drv.disconnect()


@pytest.mark.parametrize("options", [{"timeout_s": -1.0}, {"models": {3: "N6762A"}}])
def test_replace_with_invalid_arguments_sends_no_early_output_off(options: dict[str, Any]) -> None:
    drv = _bench()
    transport: Any = drv._session(None).transport
    drv.enable_output(SOURCE)
    transport.clear_history()
    other = _Worker(_teardown(drv, "replace", **options))
    with drv._alias_lock("default"):
        other.start()
        other.join(_BLOCKED_S)
    _join(other)
    assert other.error is not None
    assert _offs(transport) == []
    assert drv.get_output_state(SOURCE) is True
    drv.disconnect()


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_early_output_off_is_not_the_confirmation(teardown: str) -> None:
    """An output switched on again after the early OFF is switched off and verified."""
    drv = _bench()
    transport: Any = drv._session(None).transport
    drv.enable_output(SOURCE)
    other = _Worker(_teardown(drv, teardown))
    with drv._alias_lock("default"):
        other.start()
        assert _wait_until(lambda: not transport.instrument.channels[SOURCE].enabled)
        # Bare: a typed enable is refused while the output-off waits (#130).
        drv._write("OUTP ON,(@1)", alias="default", operation="test")
        assert transport.instrument.channels[SOURCE].enabled is True
    _join(other)
    assert other.error is None
    assert transport.instrument.channels[SOURCE].enabled is False
    drv.disconnect_all()


@pytest.mark.parametrize("dead", [False, True], ids=["session-usable", "session-dead"])
@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_failed_early_output_off_never_looks_like_a_safe_state(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, teardown: str, dead: bool
) -> None:
    drv = _bench()
    transport: Any = drv._session(None).transport
    assert drv.shutdown_all().success  # an older success must not be reported again
    drv.enable_output(SOURCE)
    original = drv._write_all_outputs_off
    failed = threading.Event()

    def flaky(*args: Any) -> Any:
        if failed.is_set():
            return original(*args)
        if dead:
            transport.invalidate()
        failed.set()
        raise TimeoutError("no answer to the early output-off")

    monkeypatch.setattr(drv, "_write_all_outputs_off", flaky)
    other = _Worker(_teardown(drv, teardown))
    with drv._alias_lock("default"):
        other.start()
        assert failed.wait(_JOIN_S)
    _join(other)

    assert "early output-off on busy alias 'default' failed" in caplog.text
    shutdown = drv.get_last_shutdown_result("default")
    assert shutdown is not None and shutdown.success is not dead
    if dead:
        assert "safe state NOT confirmed" in caplog.text
    if dead and teardown != "replace":  # a replacement logs it and goes on, as before
        assert isinstance(other.error, DriverOperationUncertainError)
    else:
        assert other.error is None
    assert drv.list_connected_aliases() == (["default"] if teardown == "replace" else [])
    drv.disconnect_all()
