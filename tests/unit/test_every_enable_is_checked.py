"""Issue #130: every typed enable follows the policy of the configure-then-enable calls.

Check the SCPI error queue first, enable with readback, switch an output that
was OFF off again if that fails, and leave one that was already ON as it is.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverError
from keysight_n6700.exceptions import (
    DriverCommandRejectedError,
    DriverInterlockError,
    DriverOperationUncertainError,
)

SOURCE, SOURCE_2, LOAD, SIM = 1, 2, 3, 4

_ENABLES: dict[str, tuple[int, Callable[[N6700], Any]]] = {
    "enable_output": (SOURCE, lambda d: d.enable_output(SOURCE)),
    "set_power_outputs": (SOURCE, lambda d: d.set_power_outputs([SOURCE], True)),
    "set_channel_enabled": (SOURCE, lambda d: d.set_channel_enabled([SOURCE], True)),
    "output_on": (SOURCE, lambda d: d.power_supply(SOURCE).output_on()),
    "set_output": (SOURCE, lambda d: d.power_supply(SOURCE).set_output(True)),
    "set_load_inputs": (LOAD, lambda d: d.set_load_inputs([LOAD], True)),
    "load_set_channel_enabled": (LOAD, lambda d: d.set_channel_enabled([LOAD], True)),
    "sim_set_load_inputs": (SIM, lambda d: d.set_load_inputs([SIM], True)),
    "sim_set_channel_enabled": (SIM, lambda d: d.set_channel_enabled([SIM], True)),
}


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(
        models={SOURCE: "N6762A", SOURCE_2: "N6762A", LOAD: "N6791A", SIM: "SIM_LOAD"}
    )
    try:
        yield instrument
    finally:
        with suppress(DriverError):
            instrument.disconnect()


@pytest.fixture(params=[True, False], ids=["strict", "not_strict"])
def strict(request: pytest.FixtureRequest, drv: N6700) -> bool:
    drv.set_strict_error_checking(request.param)
    return bool(request.param)


@pytest.fixture(params=list(_ENABLES))
def case(request: pytest.FixtureRequest) -> tuple[int, Callable[[N6700], Any]]:
    return _ENABLES[request.param]


def _transport(drv: N6700) -> Any:
    return drv._session(None).transport


def _sim(drv: N6700) -> Any:
    return _transport(drv).instrument


def _enabled(drv: N6700, channel: int) -> bool:
    return bool(_sim(drv).channels[channel].enabled)


def _switches(drv: N6700) -> list[str]:
    return [
        command
        for command in _transport(drv).history
        if command.startswith(("OUTP ON", "OUTP OFF", "SIM:LOAD:INP O"))
    ]


def _on(channel: int) -> str:
    return "SIM:LOAD:INP ON,(@4)" if channel == SIM else f"OUTP ON,(@{channel})"


def _off(channel: int) -> str:
    return _on(channel).replace(" ON,", " OFF,")


def _error_after_enable(drv: N6700, monkeypatch: pytest.MonkeyPatch) -> None:
    sim = _sim(drv)
    original = sim.execute

    def execute(message: str) -> Any:
        reply = original(message)
        if message.startswith(("OUTP ON", "SIM:LOAD:INP ON")):
            sim._push_error(-221, "test")
        return reply

    monkeypatch.setattr(sim, "execute", execute)


def test_queued_error_prevents_the_enable(
    drv: N6700, strict: bool, case: tuple[int, Callable[[N6700], Any]]
) -> None:
    channel, enable = case
    _sim(drv)._push_error(-222, "stale")
    _transport(drv).clear_history()
    with pytest.raises(DriverCommandRejectedError):
        enable(drv)
    assert _switches(drv) == []
    assert _enabled(drv, channel) is False


def test_successful_enable_checks_first_and_reads_back(
    drv: N6700, strict: bool, case: tuple[int, Callable[[N6700], Any]]
) -> None:
    channel, enable = case
    drv.channel(channel)  # discovery goes before the recording
    _transport(drv).clear_history()
    enable(drv)
    history = list(_transport(drv).history)
    on = history.index(_on(channel))
    readback = "SIM:LOAD:INP? (@4)" if channel == SIM else f"OUTP? (@{channel})"
    assert "SYST:ERR?" in history[:on]
    assert readback in history[on:]
    assert _switches(drv) == [_on(channel)]
    assert _enabled(drv, channel) is True


def test_failed_enable_of_an_off_output_is_switched_off(
    drv: N6700,
    strict: bool,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[int, Callable[[N6700], Any]],
) -> None:
    channel, enable = case
    _error_after_enable(drv, monkeypatch)
    with pytest.raises(DriverCommandRejectedError, match="output verified OFF"):
        enable(drv)
    assert _switches(drv)[-1] == _off(channel)
    assert _enabled(drv, channel) is False


def test_failed_enable_leaves_a_live_output_on_and_says_so(
    drv: N6700,
    strict: bool,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[int, Callable[[N6700], Any]],
) -> None:
    channel, enable = case
    enable(drv)
    _error_after_enable(drv, monkeypatch)
    _transport(drv).clear_history()
    with pytest.raises(DriverCommandRejectedError, match="STILL ON"):
        enable(drv)
    assert _off(channel) not in _switches(drv)
    assert _enabled(drv, channel) is True


def test_ignored_enable_is_reported(
    drv: N6700,
    strict: bool,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[int, Callable[[N6700], Any]],
) -> None:
    channel, enable = case
    sim = _sim(drv)
    original = sim.execute
    monkeypatch.setattr(
        sim, "execute", lambda message: None if message == _on(channel) else original(message)
    )
    with pytest.raises(DriverOperationUncertainError) as caught:
        enable(drv)
    assert caught.value.code == "LPDS-STA-020"


@pytest.mark.parametrize("method", ["set_power_outputs", "set_channel_enabled"])
def test_only_the_channels_that_were_off_are_switched_off_again(
    drv: N6700, strict: bool, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    drv.enable_output(SOURCE)
    _error_after_enable(drv, monkeypatch)
    _transport(drv).clear_history()
    with pytest.raises(DriverCommandRejectedError) as caught:
        getattr(drv, method)([SOURCE_2, SOURCE], True)
    assert _switches(drv) == ["OUTP ON,(@1,2)", "OUTP OFF,(@2)"]
    assert _enabled(drv, SOURCE) is True
    assert _enabled(drv, SOURCE_2) is False
    assert "channel 1 output is STILL ON" in str(caught.value)
    assert "channel 2 output verified OFF" in str(caught.value)


def test_enable_is_refused_after_an_early_output_off(
    drv: N6700, strict: bool, case: tuple[int, Callable[[N6700], Any]]
) -> None:
    channel, enable = case
    drv.channel(channel)
    holding, waiting = threading.Event(), threading.Event()
    outcome: list[BaseException | None] = []

    def hold_then_enable() -> None:
        with drv._alias_lock("default"):
            holding.set()
            assert waiting.wait(5)
            try:
                enable(drv)
                outcome.append(None)
            except BaseException as exc:
                outcome.append(exc)

    holder = threading.Thread(target=hold_then_enable, daemon=True)
    holder.start()
    assert holding.wait(5)
    shutdown = threading.Thread(target=drv.shutdown_all, daemon=True)
    shutdown.start()
    deadline = time.monotonic() + 5
    while not drv._output_off_waiting("default") and time.monotonic() < deadline:
        time.sleep(0.005)
    waiting.set()
    holder.join(5)
    shutdown.join(5)
    assert not holder.is_alive() and not shutdown.is_alive()
    assert isinstance(outcome[0], DriverInterlockError)
    assert outcome[0].code == "LPDS-SAF-030"
    assert _on(channel) not in _transport(drv).history
    assert _enabled(drv, channel) is False


@pytest.mark.parametrize(
    ("disable", "expected"),
    [
        (lambda d: d.disable_output(SOURCE), "OUTP OFF,(@1)"),
        (lambda d: d.set_power_outputs([SOURCE], False), "OUTP OFF,(@1)"),
        (lambda d: d.power_supply(SOURCE).output_off(), "OUTP OFF,(@1)"),
        (lambda d: d.set_load_inputs([LOAD], False), "OUTP OFF,(@3)"),
        (lambda d: d.set_channel_enabled([SIM], False), "SIM:LOAD:INP OFF,(@4)"),
    ],
)
def test_output_off_is_still_the_first_command(
    drv: N6700, strict: bool, disable: Callable[[N6700], Any], expected: str
) -> None:
    for channel in (SOURCE, LOAD, SIM):
        drv.set_channel_enabled([channel], True)
    _transport(drv).clear_history()
    disable(drv)
    assert _transport(drv).history[0] == expected
