"""Issue #118: configure, check and enable run as one sequence on the alias.

A configure call with ``output=True``/``input_on=True`` (and ``set_input(True)``)
programs its settings, reads the SCPI error queue and only then switches the
output or input on. Another thread must not get in between: its setting or
output switch is ordered after the enable. Emergency output-off must still go
ahead early, and an enable must never follow it.

Every race is forced: the sequence is paused at a fixed point with events,
then the other thread is started. All threads are daemons joined with a
timeout and every wait is bounded, so a deadlock fails instead of hanging CI.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverError
from keysight_n6700.exceptions import DriverInterlockError

_JOIN_S = 5.0
_BLOCKED_S = 0.2
SMU, LOAD, SIM = 2, 3, 4
_ALL_OFF = "OUTP OFF,(@1:4)"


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


def _wait_until(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + _JOIN_S
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    return True


@dataclass(frozen=True)
class _Sequence:
    """One configure-then-enable call and the commands that identify it."""

    channel: int
    call: Callable[[N6700], None]
    on: str
    readback: str
    mid_program: str | None  # channel method called inside program()


_SEQUENCES = {
    "smu_voltage": _Sequence(
        SMU,
        lambda d: d.smu(SMU).configure_voltage_priority(3.3, 0.2, voltage_limit=5.0, output=True),
        "OUTP ON,(@2)",
        "*OPC?",
        "set_current_limit",
    ),
    "smu_current": _Sequence(
        SMU,
        lambda d: d.smu(SMU).configure_current_priority(0.1, 5.0, output=True),
        "OUTP ON,(@2)",
        "*OPC?",
        "set_voltage_limit",
    ),
    "load_cc": _Sequence(
        LOAD,
        lambda d: d.load(LOAD).configure_cc(0.5, input_on=True),
        "OUTP ON,(@3)",
        "*OPC?",
        "set_load_current",
    ),
    "sim_load_cc": _Sequence(
        SIM,
        lambda d: d.load(SIM).configure_cc(0.5, input_on=True),
        "SIM:LOAD:INP ON,(@4)",
        "SIM:LOAD:INP? (@4)",
        "set_load_current",
    ),
    "load_set_input": _Sequence(
        LOAD, lambda d: d.load(LOAD).set_input(True), "OUTP ON,(@3)", "*OPC?", None
    ),
    "sim_load_set_input": _Sequence(
        SIM,
        lambda d: d.load(SIM).set_input(True),
        "SIM:LOAD:INP ON,(@4)",
        "SIM:LOAD:INP? (@4)",
        None,
    ),
}
SEQUENCE = pytest.mark.parametrize("name", list(_SEQUENCES))
# set_input() programs nothing, so it has no point inside program().
_PAUSES = [
    pytest.param(name, where, id=f"{where}-{name}")
    for name, sequence in _SEQUENCES.items()
    for where in ("mid_program", "before_enable")
    if where == "before_enable" or sequence.mid_program is not None
]


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(
        models={1: "N6762A", SMU: "N6781A", LOAD: "N6791A", SIM: "SIM_LOAD"}
    )
    try:
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


@pytest.fixture(params=[True, False], ids=["strict", "not_strict"])
def strict(request: pytest.FixtureRequest, drv: N6700) -> bool:
    drv.set_strict_error_checking(request.param)
    return bool(request.param)


class _Paused:
    """Run a sequence in a worker that stops at ``where`` until ``go`` is set.

    ``before_enable`` stops after the error-queue check, at the read of the
    output state that precedes the enable; ``mid_program`` stops between two
    settings; ``after_enable`` stops after the enable command, before its
    readback.
    """

    def __init__(self, drv: N6700, sequence: _Sequence, where: str) -> None:
        self.held, self.go = threading.Event(), threading.Event()
        self.worker = _Worker(lambda: sequence.call(drv))
        channel: Any = drv.channel(sequence.channel)
        transport: Any = drv._session(None).transport
        start = len(transport.history)
        paused = False

        def pause() -> None:
            nonlocal paused
            if threading.current_thread() is self.worker and not paused:
                paused = True
                self.held.set()
                self.go.wait(2 * _JOIN_S)

        if where == "before_enable":
            original_state = channel._get_enable_state

            def state() -> Any:
                pause()
                return original_state()

            channel._get_enable_state = state
        elif where == "mid_program":
            assert sequence.mid_program is not None
            original_setter = getattr(channel, sequence.mid_program)

            def setter(*args: Any, **kwargs: Any) -> Any:
                pause()
                return original_setter(*args, **kwargs)

            setattr(channel, sequence.mid_program, setter)
        else:
            original_query = drv._query

            def query(command: str, *args: Any, **kwargs: Any) -> Any:
                if command == sequence.readback and sequence.on in transport.history[start:]:
                    pause()
                return original_query(command, *args, **kwargs)

            drv._query = query  # type: ignore[method-assign]
        self.worker.start()
        assert self.held.wait(_JOIN_S), "the sequence never reached its pause point"


def _history(drv: N6700) -> list[str]:
    transport: Any = drv._session(None).transport
    return list(transport.history)


def _clear(drv: N6700) -> None:
    transport: Any = drv._session(None).transport
    transport.clear_history()


def _enabled(drv: N6700, channel: int) -> bool:
    transport: Any = drv._session(None).transport
    return bool(transport.instrument.channels[channel].enabled)


# -- another thread's setting or output switch ----------------------------------

_OTHER_CALLS: dict[str, tuple[Callable[[N6700, int], None], Callable[[int], str]]] = {
    "setpoint": (
        lambda d, ch: d.smu(ch).set_voltage_setpoint(1.0)
        if ch == SMU
        else d.load(ch).set_load_current(0.25),
        lambda ch: "VOLT 1,(@2)" if ch == SMU else (
            "CURR 0.25,(@3)" if ch == LOAD else "SIM:LOAD:CURR 0.25,(@4)"
        ),
    ),
    "output_on": (
        lambda d, ch: d.set_channel_enabled([ch], True),
        lambda ch: "SIM:LOAD:INP ON,(@4)" if ch == SIM else f"OUTP ON,(@{ch})",
    ),
}


@pytest.mark.parametrize(("name", "where"), _PAUSES)
@pytest.mark.parametrize("other", list(_OTHER_CALLS))
def test_other_threads_call_is_ordered_after_the_enable(
    drv: N6700, strict: bool, name: str, other: str, where: str
) -> None:
    sequence = _SEQUENCES[name]
    _clear(drv)
    paused = _Paused(drv, sequence, where)
    call, command = _OTHER_CALLS[other]
    intruder = _Worker(lambda: call(drv, sequence.channel))
    intruder.start()
    try:
        intruder.join(_BLOCKED_S)
        # It waits for the whole sequence, not just for the command in flight.
        assert intruder.is_alive(), "another thread's call ran inside configure-then-enable"
        assert command(sequence.channel) not in _history(drv)
    finally:
        paused.go.set()
    _join(paused.worker, intruder)
    assert paused.worker.error is None
    assert intruder.error is None
    history = _history(drv)
    on = history.index(sequence.on)
    readback = history.index(sequence.readback, on)
    intruding = history.index(command(sequence.channel), on + 1 if other == "output_on" else 0)
    assert intruding > readback  # after the enable and its readback, never between
    assert _enabled(drv, sequence.channel) is True


# -- emergency output-off during the sequence ------------------------------------

_OFFS: dict[str, Callable[[N6700, int], Any]] = {
    "shutdown_all": lambda d, ch: d.shutdown_all(),
    "set_channel_enabled_off": lambda d, ch: d.set_channel_enabled([ch], False),
    "channel_off": lambda d, ch: d.channel(ch)._set_enable_state(False),
}


def _early_off(off: str, channel: int) -> str | None:
    """The command that goes out early, or None if ``off`` waits for the alias.

    ``SIM:LOAD:INP OFF`` is not a pure ``OUTP OFF``, so it is not sent early.
    """
    if off == "shutdown_all":
        return _ALL_OFF
    if channel == SIM:
        return None
    return f"OUTP OFF,(@{channel})"


_EARLY_OFFS = [
    pytest.param(name, where, off, id=f"{off}-{param.id}")
    for param in _PAUSES
    for name, where in [param.values]
    for off in _OFFS
    if _early_off(off, _SEQUENCES[name].channel) is not None
]


@pytest.mark.parametrize(("name", "where", "off"), _EARLY_OFFS)
@pytest.mark.parametrize("initially_on", [False, True], ids=["was_off", "was_on"])
def test_output_off_during_the_sequence_goes_out_early_and_is_never_undone(
    drv: N6700, strict: bool, name: str, off: str, where: str, initially_on: bool
) -> None:
    sequence = _SEQUENCES[name]
    early = _early_off(off, sequence.channel)
    assert early is not None
    if initially_on:
        sequence.call(drv)
        assert _enabled(drv, sequence.channel) is True
    _clear(drv)
    paused = _Paused(drv, sequence, where)
    switch_off = _Worker(lambda: _OFFS[off](drv, sequence.channel))
    switch_off.start()
    try:
        # The output-off does not wait for the sequence holding the alias.
        assert _wait_until(lambda: early in _history(drv)), "output-off waited for the sequence"
        assert paused.worker.is_alive()
        assert _enabled(drv, sequence.channel) is False
    finally:
        paused.go.set()
    _join(paused.worker, switch_off)

    assert switch_off.error is None
    if off == "shutdown_all":
        assert switch_off.result.success
    history = _history(drv)
    first_off = history.index(early)
    assert sequence.on not in history[first_off:], "the enable undid the output-off"
    error = paused.worker.error
    assert isinstance(error, DriverInterlockError)
    assert error.code == "LPDS-SAF-030"
    assert f"channel {sequence.channel}" in str(error)
    assert "output-off" in str(error)
    assert _enabled(drv, sequence.channel) is False
    assert drv.channel(sequence.channel)._get_enable_state() is False


@SEQUENCE
def test_shutdown_right_after_the_enable_leaves_the_output_off(
    drv: N6700, strict: bool, name: str
) -> None:
    """The enable went out first; the output-off follows it and the call fails."""
    sequence = _SEQUENCES[name]
    _clear(drv)
    paused = _Paused(drv, sequence, "after_enable")
    shutdown = _Worker(drv.shutdown_all)
    shutdown.start()
    try:
        assert _wait_until(lambda: _ALL_OFF in _history(drv)), "shutdown waited for the sequence"
        assert paused.worker.is_alive()
    finally:
        paused.go.set()
    _join(paused.worker, shutdown)

    assert shutdown.error is None and shutdown.result.success
    history = _history(drv)
    assert history.index(sequence.on) < history.index(_ALL_OFF)
    assert sequence.on not in history[history.index(_ALL_OFF) :]
    assert isinstance(paused.worker.error, DriverError)
    assert _enabled(drv, sequence.channel) is False


@SEQUENCE
def test_uncontended_sequence_is_unchanged(drv: N6700, strict: bool, name: str) -> None:
    sequence = _SEQUENCES[name]
    _clear(drv)
    sequence.call(drv)
    history = _history(drv)
    assert history.count(sequence.on) == 1
    assert _enabled(drv, sequence.channel) is True
    # A later sequence after the shutdown is not refused: nothing is pending.
    drv.shutdown_all()
    sequence.call(drv)
    assert _enabled(drv, sequence.channel) is True


@pytest.mark.parametrize("off", ["set_channel_enabled_off", "channel_off"])
def test_sim_load_input_off_is_ordered_after_the_sequence(drv: N6700, off: str) -> None:
    sequence = _SEQUENCES["sim_load_cc"]
    _clear(drv)
    paused = _Paused(drv, sequence, "before_enable")
    switch_off = _Worker(lambda: _OFFS[off](drv, SIM))
    switch_off.start()
    try:
        switch_off.join(_BLOCKED_S)
        assert switch_off.is_alive()
        assert "SIM:LOAD:INP OFF,(@4)" not in _history(drv)
    finally:
        paused.go.set()
    _join(paused.worker, switch_off)
    assert paused.worker.error is None and switch_off.error is None
    history = _history(drv)
    assert history.index("SIM:LOAD:INP OFF,(@4)") > history.index(sequence.on)
    assert _enabled(drv, SIM) is False


@pytest.mark.parametrize("name", ["smu_voltage", "load_cc", "sim_load_cc", "load_set_input"])
def test_sequence_started_while_an_early_output_off_waits_is_refused(
    drv: N6700, name: str
) -> None:
    """Between the early output-off and the verified one, nothing is switched on."""
    sequence = _SEQUENCES[name]
    outcome: list[BaseException | None] = []
    holding, shutdown_waits = threading.Event(), threading.Event()

    def hold_then_configure() -> None:
        with drv._alias_lock("default"):
            holding.set()
            assert shutdown_waits.wait(_JOIN_S)
            try:
                sequence.call(drv)
                outcome.append(None)
            except BaseException as exc:
                outcome.append(exc)

    _clear(drv)
    holder = _Worker(hold_then_configure)
    holder.start()
    assert holding.wait(_JOIN_S)
    shutdown = _Worker(drv.shutdown_all)
    shutdown.start()  # the alias is busy, so its output-off goes out early
    try:
        assert _wait_until(lambda: _ALL_OFF in _history(drv))
    finally:
        shutdown_waits.set()
    _join(holder, shutdown)
    assert shutdown.error is None and shutdown.result.success
    assert len(outcome) == 1
    assert isinstance(outcome[0], DriverInterlockError)
    assert sequence.on not in _history(drv)
    assert _enabled(drv, sequence.channel) is False
