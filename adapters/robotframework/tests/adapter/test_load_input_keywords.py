"""Issue #119: 'Set N6700 Load Input' / 'Turn On|Off N6700 Load Input' must verify the switch."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from keysight_n6700_robotframework_adapter import KeysightN6700Library

from keysight_n6700.exceptions import DriverCommandRejectedError, DriverOperationUncertainError
from keysight_n6700.simulator import SimN6700Instrument

Intercept = Callable[[Callable[[str], bool], int | None], list[str]]
REAL, SIM = 2, 3
ON = {REAL: "OUTP ON,(@2)", SIM: "SIM:LOAD:INP ON,(@3)"}
OFF = {REAL: "OUTP OFF,(@2)", SIM: "SIM:LOAD:INP OFF,(@3)"}
READ = {REAL: "OUTP? (@2)", SIM: "SIM:LOAD:INP? (@3)"}
VERIFIED = {REAL: ["*OPC?", READ[REAL]], SIM: [READ[SIM]]}
CHANNEL = pytest.mark.parametrize("channel", [REAL, SIM], ids=["N6791A", "SIM_LOAD"])


def _set_on(library: KeysightN6700Library, channel: int) -> Any:
    return library.set_n6700_load_input(channel, "ON")


def _turn_on(library: KeysightN6700Library, channel: int) -> Any:
    return library.turn_on_n6700_load_input(channel)


def _set_off(library: KeysightN6700Library, channel: int) -> Any:
    return library.set_n6700_load_input(channel, "OFF")


def _turn_off(library: KeysightN6700Library, channel: int) -> Any:
    return library.turn_off_n6700_load_input(channel)


ENABLE = pytest.mark.parametrize("enable", [_set_on, _turn_on], ids=["set", "turn_on"])
DISABLE = pytest.mark.parametrize("disable", [_set_off, _turn_off], ids=["set", "turn_off"])


@pytest.fixture(params=[True, False], ids=["strict", "not_strict"])
def library(request: pytest.FixtureRequest) -> Iterator[KeysightN6700Library]:
    """Both strict; or neither the adapter nor the driver checking typed writes."""
    lib = KeysightN6700Library(strict_errors=request.param)
    lib._driver.connect(
        connection_type="simulated", models={1: "N6762A", REAL: "N6791A", SIM: "SIM_LOAD"}
    )
    lib._driver.set_strict_error_checking(request.param)
    try:
        yield lib
    finally:
        lib._driver.drain_errors()
        lib.disconnect_all_n6700()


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


@CHANNEL
@ENABLE
def test_enable_is_checked_first_and_read_back(
    library: KeysightN6700Library, intercept: Intercept, channel: int, enable: Callable[..., Any]
) -> None:
    seen = intercept(lambda command: False, None)
    enable(library, channel)
    on = seen.index(ON[channel])
    assert "SYST:ERR?" in seen[:on]  # whatever strict_errors says
    assert [command for command in seen[on + 1 :] if command != "SYST:ERR?"] == VERIFIED[channel]
    assert library.get_n6700_load_input_state(channel) is True


@CHANNEL
@ENABLE
@pytest.mark.parametrize("code", [None, -221], ids=["ignored", "rejected"])
def test_failed_enable_switches_the_input_off_again_and_says_so(
    library: KeysightN6700Library,
    intercept: Intercept,
    channel: int,
    enable: Callable[..., Any],
    code: int | None,
) -> None:
    seen = intercept(lambda command: command == ON[channel], code)
    with pytest.raises((DriverOperationUncertainError, DriverCommandRejectedError)) as caught:
        enable(library, channel)
    assert _input_writes(seen) == [ON[channel], OFF[channel]]
    assert f"channel {channel} output verified OFF after the failed enable" in str(caught.value)
    assert library.get_n6700_load_input_state(channel) is False


@CHANNEL
@ENABLE
def test_failed_re_enable_leaves_a_live_input_on_and_says_so(
    library: KeysightN6700Library, intercept: Intercept, channel: int, enable: Callable[..., Any]
) -> None:
    _turn_on(library, channel)
    seen = intercept(lambda command: command == ON[channel], -221)
    with pytest.raises(DriverCommandRejectedError) as caught:
        enable(library, channel)
    assert _input_writes(seen) == [ON[channel]]
    assert f"channel {channel} output is STILL ON" in str(caught.value)
    assert library.get_n6700_load_input_state(channel) is True


@CHANNEL
@DISABLE
def test_disable_is_sent_first_and_read_back(
    library: KeysightN6700Library, intercept: Intercept, channel: int, disable: Callable[..., Any]
) -> None:
    _turn_on(library, channel)
    seen = intercept(lambda command: False, None)
    disable(library, channel)
    assert seen[0] == OFF[channel]
    assert [command for command in seen[1:] if command != "SYST:ERR?"] == VERIFIED[channel]
    assert library.get_n6700_load_input_state(channel) is False


@CHANNEL
@DISABLE
def test_ignored_disable_fails_the_keyword(
    library: KeysightN6700Library, intercept: Intercept, channel: int, disable: Callable[..., Any]
) -> None:
    _turn_on(library, channel)
    intercept(lambda command: command == OFF[channel], None)
    with pytest.raises(DriverOperationUncertainError):
        disable(library, channel)


@CHANNEL
def test_error_after_disable_follows_strict_errors(
    library: KeysightN6700Library, intercept: Intercept, channel: int
) -> None:
    """Disabling reads the queue only after the OFF, and only with ``strict_errors``."""
    _turn_on(library, channel)
    seen = intercept(lambda command: False, None)
    sim: Any = library._driver._session(None).transport
    sim.instrument._push_error(-222, "Data out of range")
    if library.strict_errors:
        with pytest.raises(DriverCommandRejectedError):
            _turn_off(library, channel)
    else:
        _turn_off(library, channel)
        assert "SYST:ERR?" not in seen
    assert seen[0] == OFF[channel]
    assert library.get_n6700_load_input_state(channel) is False
