"""Issue #119: switching a load input must go through the verified path.

``input_on()``, ``input_off()`` and ``set_input()`` sent a bare enable or
disable and never read the input back, so an ignored or rejected switch went
unnoticed. They now use ``set_channel_enabled`` (``*OPC?`` and ``OUTP?``) plus
the ``SIM:LOAD:INP?`` readback for SIM_LOAD, and enabling follows the #106
policy used by ``configure_*(input_on=True)`` since #116.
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
    DriverOperationUncertainError,
    DriverPreconditionError,
)
from keysight_n6700.simulator import SimN6700Instrument

Intercept = Callable[[Callable[[str], bool], int | None], list[str]]
REAL, SIM = 2, 3
ON = {REAL: "OUTP ON,(@2)", SIM: "SIM:LOAD:INP ON,(@3)"}
OFF = {REAL: "OUTP OFF,(@2)", SIM: "SIM:LOAD:INP OFF,(@3)"}
READ = {REAL: "OUTP? (@2)", SIM: "SIM:LOAD:INP? (@3)"}
VERIFIED = {REAL: ["*OPC?", READ[REAL]], SIM: [READ[SIM]]}
CHANNEL = pytest.mark.parametrize("channel", [REAL, SIM], ids=["N6791A", "SIM_LOAD"])
ENABLE = pytest.mark.parametrize(
    "enable",
    [lambda load: load.input_on(), lambda load: load.set_input(True)],
    ids=["input_on", "set_input"],
)
DISABLE = pytest.mark.parametrize(
    "disable",
    [lambda load: load.input_off(), lambda load: load.set_input(False)],
    ids=["input_off", "set_input"],
)


@pytest.fixture
def driver() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models={1: "N6762A", REAL: "N6791A", SIM: "SIM_LOAD"})
    try:
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


@pytest.fixture(params=[True, False], ids=["strict", "not_strict"], autouse=True)
def strict(request: pytest.FixtureRequest, driver: N6700) -> bool:
    driver.set_strict_error_checking(request.param)
    return bool(request.param)


@pytest.fixture
def intercept(monkeypatch: pytest.MonkeyPatch) -> Intercept:
    """Record simulator commands; matching ones are ignored, pushing ``code`` if given."""

    def install(match: Callable[[str], bool], code: int | None) -> list[str]:
        original = SimN6700Instrument._execute_one
        seen: list[str] = []

        def execute(self: SimN6700Instrument, command: str) -> str | None:
            seen.append(command)
            if match(command):
                if code is not None:
                    self._push_error(code, "Data out of range")
                return None
            return original(self, command)

        monkeypatch.setattr(SimN6700Instrument, "_execute_one", execute)
        return seen

    return install


def _input_writes(seen: list[str]) -> list[str]:
    return [command for command in seen if command.startswith(("OUTP O", "SIM:LOAD:INP O"))]


def _raw_state(driver: N6700, channel: int) -> bool:
    sim: Any = driver._session(None).transport
    return bool(sim.instrument.channels[channel].enabled)


# -- enabling ------------------------------------------------------------------


@CHANNEL
@ENABLE
def test_enable_checks_first_and_is_read_back(
    driver: N6700, intercept: Intercept, channel: int, enable: Callable[[Any], None]
) -> None:
    seen = intercept(lambda command: False, None)
    enable(driver.load(channel))
    assert _input_writes(seen) == [ON[channel]]
    on = seen.index(ON[channel])
    assert "SYST:ERR?" in seen[:on]  # no stale error may be energized over
    after = [command for command in seen[on + 1 :] if command != "SYST:ERR?"]
    assert after == VERIFIED[channel]
    assert seen[-1] == "SYST:ERR?"
    assert driver.load(channel).get_input() is True


@CHANNEL
@ENABLE
@pytest.mark.parametrize("code", [None, -221], ids=["ignored", "rejected"])
def test_failed_enable_of_an_off_input_is_followed_by_verified_input_off(
    driver: N6700, intercept: Intercept, channel: int, enable: Callable[[Any], None], code: int | None
) -> None:
    seen = intercept(lambda command: command == ON[channel], code)
    with pytest.raises((DriverOperationUncertainError, DriverCommandRejectedError)) as caught:
        enable(driver.load(channel))
    assert _input_writes(seen) == [ON[channel], OFF[channel]]
    assert READ[channel] in seen[seen.index(OFF[channel]) :]
    assert f"channel {channel} output verified OFF after the failed enable" in str(caught.value)
    assert driver.load(channel).get_input() is False


@CHANNEL
def test_ignored_enable_raises_operation_uncertain(
    driver: N6700, intercept: Intercept, channel: int
) -> None:
    intercept(lambda command: command == ON[channel], None)
    with pytest.raises(DriverOperationUncertainError) as caught:
        driver.load(channel).input_on()
    assert caught.value.code == "LPDS-STA-020"


@CHANNEL
@ENABLE
def test_failed_re_enable_leaves_a_live_input_on_and_says_so(
    driver: N6700, intercept: Intercept, channel: int, enable: Callable[[Any], None]
) -> None:
    driver.load(channel).input_on()
    seen = intercept(lambda command: command == ON[channel], -221)
    with pytest.raises(DriverCommandRejectedError) as caught:
        enable(driver.load(channel))
    assert _input_writes(seen) == [ON[channel]]
    assert f"channel {channel} output is STILL ON" in str(caught.value)
    assert driver.load(channel).get_input() is True


@CHANNEL
def test_stale_error_never_energizes_an_off_input(
    driver: N6700, intercept: Intercept, channel: int
) -> None:
    sim: Any = driver._session(None).transport
    sim.instrument._push_error(-222, "Data out of range")
    seen = intercept(lambda command: False, None)
    with pytest.raises(DriverCommandRejectedError):
        driver.load(channel).input_on()
    assert _input_writes(seen) == []
    assert driver.load(channel).get_input() is False


@CHANNEL
def test_unreadable_live_input_is_reported_as_unknown(
    driver: N6700, intercept: Intercept, monkeypatch: pytest.MonkeyPatch, channel: int
) -> None:
    load = driver.load(channel)
    load.input_on()
    intercept(lambda command: command == ON[channel], -221)
    reads = iter([True])

    def state() -> bool:
        try:
            return next(reads)
        except StopIteration:
            raise DriverOperationUncertainError("no answer", code="LPDS-STA-020") from None

    monkeypatch.setattr(load, "_get_enable_state", state)
    with pytest.raises(DriverError) as caught:
        load.input_on()
    assert f"channel {channel} output state is UNKNOWN and may still be ON" in str(caught.value)
    assert _raw_state(driver, channel) is True


# -- disabling -----------------------------------------------------------------


@CHANNEL
@DISABLE
def test_disable_is_sent_first_and_read_back(
    driver: N6700, intercept: Intercept, channel: int, disable: Callable[[Any], None]
) -> None:
    driver.load(channel).input_on()
    seen = intercept(lambda command: False, None)
    disable(driver.load(channel))
    assert seen[0] == OFF[channel]  # nothing, not even the error queue, before the OFF
    assert _input_writes(seen) == [OFF[channel]]
    after = [command for command in seen[1:] if command != "SYST:ERR?"]
    assert after == VERIFIED[channel]
    assert driver.load(channel).get_input() is False


@CHANNEL
@DISABLE
def test_ignored_disable_raises_operation_uncertain(
    driver: N6700, intercept: Intercept, channel: int, disable: Callable[[Any], None]
) -> None:
    driver.load(channel).input_on()
    intercept(lambda command: command == OFF[channel], None)
    with pytest.raises(DriverOperationUncertainError) as caught:
        disable(driver.load(channel))
    assert caught.value.code == "LPDS-STA-020"


@CHANNEL
def test_stale_error_does_not_delay_the_input_off(
    driver: N6700, strict: bool, intercept: Intercept, channel: int
) -> None:
    driver.load(channel).input_on()
    sim: Any = driver._session(None).transport
    sim.instrument._push_error(-222, "Data out of range")
    seen = intercept(lambda command: False, None)
    if strict:
        with pytest.raises(DriverCommandRejectedError):
            driver.load(channel).input_off()
    else:
        driver.load(channel).input_off()
    assert seen[0] == OFF[channel]
    assert _raw_state(driver, channel) is False


def test_input_off_does_not_wait_for_a_busy_alias(driver: N6700) -> None:
    """As for a typed output-off (#112/#114): OFF goes out at once, then again under the lock."""
    load = driver.load(REAL)
    load.input_on()
    result: dict[str, BaseException | None] = {}

    def switch_off() -> None:
        try:
            load.input_off()
            result["error"] = None
        except BaseException as exc:
            result["error"] = exc

    with driver._alias_lock("default"):
        worker = threading.Thread(target=switch_off, daemon=True)
        worker.start()
        deadline = time.monotonic() + 3.0
        while _raw_state(driver, REAL) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _raw_state(driver, REAL) is False
        assert worker.is_alive()  # the verification waits for the alias
    worker.join(3.0)
    assert not worker.is_alive()
    assert result["error"] is None
    assert load.get_input() is False


@CHANNEL
def test_stale_handle_is_still_refused(driver: N6700, channel: int) -> None:
    load = driver.load(channel)
    driver.discover_modules()
    with pytest.raises(DriverPreconditionError):
        load.input_off()
    with pytest.raises(DriverPreconditionError):
        load.input_on()


def test_set_load_inputs_reads_back_sim_load(driver: N6700, intercept: Intercept) -> None:
    intercept(lambda command: command == ON[SIM], None)
    with pytest.raises(DriverOperationUncertainError):
        driver.set_load_inputs([SIM], True)
