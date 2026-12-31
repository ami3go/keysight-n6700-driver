"""Issue #129: clear_protection() is one sequence and never undoes an output-off.

It switches off, clears the latch and may switch on again. Another thread's
shutdown must win over that last step, and the latch may be cleared only after
the output has been read back as OFF.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverError
from keysight_n6700.exceptions import DriverInterlockError

_JOIN_S = 5.0
_CLEAR = "OUTP:PROT:CLE (@1)"


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={1: "N6762A", 2: "N6791A", 3: "SIM_LOAD"})
    try:
        yield instrument
    finally:
        with suppress(DriverError):
            instrument.disconnect()


@pytest.fixture(params=[True, False], ids=["strict", "not_strict"])
def strict(request: pytest.FixtureRequest, drv: N6700) -> bool:
    drv.set_strict_error_checking(request.param)
    return bool(request.param)


def _transport(drv: N6700) -> Any:
    return drv._session(None).transport


def _enabled(drv: N6700, channel: int) -> bool:
    return bool(_transport(drv).instrument.channels[channel].enabled)


def _trip(drv: N6700, channel: int) -> None:
    state = _transport(drv).instrument.channels[channel]
    state.protection_active = True
    state.questionable_status = 1


def _on_command(
    drv: N6700, monkeypatch: pytest.MonkeyPatch, command: str, hook: Callable[[], Any]
) -> None:
    """Run ``hook`` once, right after the instrument executed ``command``."""
    sim = _transport(drv).instrument
    original = sim.execute
    done = False

    def execute(message: str) -> Any:
        nonlocal done
        reply = original(message)
        if message == command and not done:
            done = True
            hook()
        return reply

    monkeypatch.setattr(sim, "execute", execute)


def test_shutdown_during_the_call_wins(drv: N6700, strict: bool) -> None:
    channel: Any = drv.power_supply(1)
    channel.output_on()
    _trip(drv, 1)
    held, go = threading.Event(), threading.Event()
    original = channel.get_protection_status
    calls = 0

    def status() -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:  # the poll that follows the clear
            held.set()
            assert go.wait(_JOIN_S)
        return original()

    channel.get_protection_status = status
    errors: list[BaseException | None] = []

    def clear() -> None:
        try:
            channel.clear_protection(restore_output=True)
            errors.append(None)
        except BaseException as exc:
            errors.append(exc)

    results: list[Any] = []
    clearing = threading.Thread(target=clear, daemon=True)
    clearing.start()
    assert held.wait(_JOIN_S)
    _transport(drv).clear_history()
    shutdown = threading.Thread(target=lambda: results.append(drv.shutdown_all()), daemon=True)
    shutdown.start()
    for _ in range(1000):
        if any(command.startswith("OUTP OFF") for command in _transport(drv).history):
            break
        shutdown.join(0.005)
    else:
        pytest.fail("the shutdown did not send its output-off")
    # Either way the shutdown has been given its chance before the restore.
    shutdown.join(0.1)
    go.set()
    clearing.join(_JOIN_S)
    shutdown.join(_JOIN_S)
    assert not clearing.is_alive() and not shutdown.is_alive()

    assert results[0].success
    assert _enabled(drv, 1) is False
    assert isinstance(errors[0], DriverInterlockError)
    assert errors[0].code == "LPDS-SAF-030"


def test_latch_is_not_cleared_while_the_output_is_still_on(
    drv: N6700, strict: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv.enable_output(1)
    _trip(drv, 1)
    sim = _transport(drv).instrument
    original = sim.execute
    seen: list[str] = []

    def execute(message: str) -> Any:
        seen.append(message)
        return None if message == "OUTP OFF,(@1)" else original(message)

    monkeypatch.setattr(sim, "execute", execute)
    with pytest.raises(DriverError):
        drv.clear_protection(1, restore_output=True)
    assert _CLEAR not in seen


def test_failed_restore_switches_the_output_off_again(
    drv: N6700, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv.enable_output(1)
    _trip(drv, 1)
    sim = _transport(drv).instrument
    _on_command(drv, monkeypatch, "OUTP ON,(@1)", lambda: sim._push_error(-221, "test"))
    with pytest.raises(DriverError):
        drv.clear_protection(1, restore_output=True)
    assert _enabled(drv, 1) is False


@pytest.mark.parametrize("channel", [1, 2, 3])
def test_restore_still_works(drv: N6700, strict: bool, channel: int) -> None:
    drv.set_channel_enabled([channel], True)
    _trip(drv, channel)
    result = drv.clear_protection(channel, restore_output=True)
    assert result.restored_output is True
    assert result.output_state_before is True
    assert result.output_state_after is True
    assert result.protection_after.tripped is False


@pytest.mark.parametrize("channel", [1, 2, 3])
def test_without_restore_the_output_stays_off(drv: N6700, strict: bool, channel: int) -> None:
    drv.set_channel_enabled([channel], True)
    _trip(drv, channel)
    result = drv.clear_protection(channel)
    assert result.restored_output is False
    assert result.output_state_after is False
