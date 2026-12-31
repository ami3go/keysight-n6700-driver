"""Exact commands and errors of the source and load transient lifecycles (#140).

Both share one implementation; this pins what each of them sends and reports.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import pytest

from keysight_n6700 import (
    N6700,
    DriverOperationUncertainError,
    DriverPreconditionError,
    DriverTimeoutError,
    DriverUnsupportedOperationError,
)


@dataclass(frozen=True)
class _Kind:
    name: str  # as used in method names, messages and error details
    channel: int
    source_queries: tuple[str, ...]
    output: str

    @property
    def at(self) -> str:
        return f"(@{self.channel})"


SOURCE = _Kind("voltage", 1, ("TRIG:TRAN:SOUR? (@1)",), "output")
LOAD = _Kind("load", 2, ("TRIG:TRAN:SOUR? (@2)",), "load input")
both = pytest.mark.parametrize("kind", [SOURCE, LOAD], ids=["source", "load"])


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={1: "N6762A", 2: "N6791A"})
    try:
        instrument.configure_voltage_list(1, [2.0, 1.0], 0.001, maximum_voltage_v=5.0)
        instrument.configure_load_list(2, "cc", [0.5, 1.0], 0.001, maximum_level=3.0)
        instrument.set_channel_enabled([1, 2], True)
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


def _transport(drv: N6700) -> Any:
    return drv._session(None).transport


def _call(drv: N6700, kind: _Kind, name: str, *args: Any, **kwargs: Any) -> Any:
    """``name`` is the method name with ``*`` for the kind."""
    return getattr(drv.channel(kind.channel), name.replace("*", kind.name))(*args, **kwargs)


def _sent(drv: N6700, action: Any) -> list[str]:
    """Commands of ``action``, without repeated polls."""
    _transport(drv).clear_history()
    action()
    history = list(_transport(drv).history)
    return [c for i, c in enumerate(history) if i == 0 or c != history[i - 1]]


ERR = "SYST:ERR?"


@both
def test_commands_of_a_bus_triggered_run(drv: N6700, kind: _Kind) -> None:
    at = kind.at
    tokens: list[Any] = []
    output, cond = f"OUTP? {at}", f"STAT:OPER:COND? {at}"
    assert _sent(drv, lambda: tokens.append(_call(drv, kind, "arm_*_transient"))) == [
        output, *kind.source_queries, f"INIT:TRAN {at}", ERR,
    ]
    token = tokens[0]
    assert _sent(drv, lambda: _call(drv, kind, "wait_*_transient_ready", token)) == [cond]
    assert _sent(drv, lambda: _call(drv, kind, "trigger_*_transient", token)) == [
        f"TRIG:TRAN {at}", ERR,
    ]
    assert _sent(drv, lambda: _call(drv, kind, "wait_*_transient_complete", token)) == [
        cond, ERR, f"STAT:QUES:COND? {at}", output, cond,
    ]


@both
def test_commands_of_an_externally_triggered_arm(drv: N6700, kind: _Kind) -> None:
    _call(drv, kind, "configure_*_transient_trigger", "external")
    _transport(drv).instrument.execute(f"STAT:OPER:PTR 0,{kind.at}")
    sent = _sent(drv, lambda: _call(drv, kind, "arm_*_transient"))
    assert sent == [
        f"OUTP? {kind.at}", *kind.source_queries,
        f"STAT:OPER:PTR? {kind.at}", f"STAT:OPER:PTR 64,{kind.at}", ERR,
        f"STAT:OPER:EVEN? {kind.at}", f"INIT:TRAN {kind.at}", ERR,
    ]


@both
def test_commands_and_details_of_a_timed_out_wait(
    drv: N6700, kind: _Kind, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _call(drv, kind, "arm_*_transient")
    sim = _transport(drv).instrument
    original = sim.execute
    waiting = True

    def execute(message: str) -> Any:
        nonlocal waiting
        if message.startswith("ABOR:TRAN"):
            waiting = False
        if waiting and message.startswith("STAT:OPER:COND?"):
            return "0"
        return original(message)

    monkeypatch.setattr(sim, "execute", execute)
    caught: list[pytest.ExceptionInfo[DriverTimeoutError]] = []

    def wait() -> None:
        with pytest.raises(DriverTimeoutError) as info:
            _call(drv, kind, "wait_*_transient_ready", token, timeout_s=0.03)
        caught.append(info)

    sent = _sent(drv, wait)
    assert sent[0] == f"STAT:OPER:COND? {kind.at}"
    assert f"ABOR:TRAN {kind.at}" in sent
    details = caught[0].value.details
    assert details[f"{kind.name}_transient_cleanup"] == "aborted"
    assert details[f"{kind.name}_transient_generation"] == token.generation + 1
    status = _call(drv, kind, "get_*_transient_status")
    assert (status.state, status.generation) == ("aborted", token.generation + 1)


@both
def test_failed_cleanup_is_reported(
    drv: N6700, kind: _Kind, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _call(drv, kind, "arm_*_transient")
    channel = drv.channel(kind.channel)

    def refuse() -> None:
        raise DriverPreconditionError("no abort")

    def unreadable() -> None:
        raise DriverOperationUncertainError("no status")

    monkeypatch.setattr(channel, f"get_{kind.name}_transient_status", unreadable)
    monkeypatch.setattr(channel, f"abort_{kind.name}_transient", refuse)
    with pytest.raises(DriverOperationUncertainError, match="no status") as caught:
        _call(drv, kind, "wait_*_transient_ready", token)
    outcome = caught.value.details[f"{kind.name}_transient_cleanup"]
    assert outcome.startswith("abort_failed: DriverPreconditionError: ")


@both
def test_stale_token_and_wrong_state_messages(drv: N6700, kind: _Kind) -> None:
    token = _call(drv, kind, "arm_*_transient")
    with pytest.raises(
        DriverPreconditionError,
        match=rf"wait_{kind.name}_transient_ready\(\) must succeed before triggering",
    ):
        _call(drv, kind, "trigger_*_transient", token)
    _call(drv, kind, "abort_*_transient")
    for name in ("wait_*_transient_ready", "trigger_*_transient", "wait_*_transient_complete"):
        with pytest.raises(
            DriverPreconditionError, match=f"stale or foreign {kind.name}-transient token"
        ):
            _call(drv, kind, name, token)


@both
def test_software_trigger_needs_the_bus_source(drv: N6700, kind: _Kind) -> None:
    _call(drv, kind, "configure_*_transient_trigger", "external")
    token = _call(drv, kind, "arm_*_transient")
    _call(drv, kind, "wait_*_transient_ready", token)
    with pytest.raises(DriverPreconditionError, match="requires trigger source 'bus'"):
        _call(drv, kind, "trigger_*_transient", token)


@both
@pytest.mark.parametrize("lost", [False, True], ids=["superseded", "lost"])
def test_wait_ended_by_someone_else(
    drv: N6700, kind: _Kind, lost: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _call(drv, kind, "arm_*_transient")
    channel = drv.channel(kind.channel)
    status = getattr(channel, f"get_{kind.name}_transient_status")

    def end() -> Any:
        reply = status()
        if lost:
            channel._invalidate_discovery()
        else:
            _call(drv, kind, "abort_*_transient")
        return reply

    monkeypatch.setattr(channel, f"get_{kind.name}_transient_status", end)
    with pytest.raises(DriverOperationUncertainError) as caught:
        _call(drv, kind, "wait_*_transient_ready", token)
    if lost:
        assert f"with the {kind.output} ON" in str(caught.value)
        assert caught.value.details["channel"] == kind.channel
    else:
        assert f"{kind.name} transient was aborted or reconfigured" in str(caught.value)
        assert caught.value.details[f"{kind.name}_transient_generation"] == token.generation
        assert caught.value.details["current_generation"] == token.generation + 1


@both
def test_unsupported_commands_are_mapped(
    drv: N6700, kind: _Kind, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv.set_strict_error_checking(False)
    drv.set_channel_enabled([kind.channel], False)
    sim = _transport(drv).instrument
    original = sim.execute

    def execute(message: str) -> Any:
        if message.startswith("LIST:DWEL "):
            sim._push_error(-113, "Undefined header")
            return None
        return original(message)

    monkeypatch.setattr(sim, "execute", execute)
    with pytest.raises(DriverUnsupportedOperationError, match="commands as unsupported"):
        if kind is SOURCE:
            drv.configure_voltage_list(1, [2.0, 1.0], 0.001, maximum_voltage_v=5.0)
        else:
            drv.configure_load_list(2, "cc", [0.5, 1.0], 0.001, maximum_level=3.0)
