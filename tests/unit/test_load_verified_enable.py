"""Issue #109: load configure_* must verify before and after it switches the input on."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import suppress

import pytest

from keysight_n6700 import N6700, DriverError
from keysight_n6700.exceptions import (
    DriverCommandRejectedError,
    DriverOperationUncertainError,
    DriverRangeError,
)
from keysight_n6700.simulator import SimN6700Instrument

Intercept = Callable[[Callable[[str], bool], int | None], list[str]]
Configure = Callable[..., None]
REAL, SIM = 2, 3
ON = {REAL: "OUTP ON,(@2)", SIM: "SIM:LOAD:INP ON,(@3)"}
OFF = {REAL: "OUTP OFF,(@2)", SIM: "SIM:LOAD:INP OFF,(@3)"}
READ = {REAL: "OUTP? (@2)", SIM: "SIM:LOAD:INP? (@3)"}


def _cc(driver: N6700, channel: int = REAL, **kwargs: bool) -> None:
    driver.load(channel).configure_cc(0.5, **kwargs)


def _cv(driver: N6700, channel: int = REAL, **kwargs: bool) -> None:
    limit = 2.0 if channel == REAL else None  # SIM_LOAD has no current limit
    driver.load(channel).configure_cv(10.0, current_limit=limit, **kwargs)


def _cr(driver: N6700, channel: int = REAL, **kwargs: bool) -> None:
    driver.load(channel).configure_cr(100.0, **kwargs)


def _cp(driver: N6700, channel: int = REAL, **kwargs: bool) -> None:
    driver.load(channel).configure_cp(5.0, **kwargs)


ALL = pytest.mark.parametrize("configure", [_cc, _cv, _cr, _cp], ids=["cc", "cv", "cr", "cp"])
VERIFY = pytest.mark.parametrize("verify", [True, False], ids=["verify", "no_verify"])
CHANNEL = pytest.mark.parametrize("channel", [REAL, SIM], ids=["N6791A", "SIM_LOAD"])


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


@VERIFY
@pytest.mark.parametrize(
    ("configure", "channel", "header"),
    [
        (_cc, REAL, "FUNC"),
        (_cc, REAL, "CURR"),
        (_cv, REAL, "FUNC"),
        (_cv, REAL, "VOLT"),
        (_cv, REAL, "CURR:LIM"),
        (_cr, REAL, "FUNC"),
        (_cr, REAL, "RES"),
        (_cp, REAL, "FUNC"),
        (_cp, REAL, "POW"),
        (_cc, SIM, "SIM:LOAD:MODE"),
        (_cc, SIM, "SIM:LOAD:CURR"),
    ],
)
def test_rejected_setting_leaves_input_off(
    driver: N6700, intercept: Intercept, configure: Configure, channel: int, header: str, verify: bool
) -> None:
    seen = intercept(lambda command: command.split()[0] == header, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        configure(driver, channel, input_on=True, verify=verify)
    assert caught.value.scpi_errors[0][0] == -222
    assert _input_writes(seen) == []
    assert "ON" not in caught.value.message
    assert driver.load(channel).get_input() is False


@VERIFY
@CHANNEL
@ALL
def test_enable_follows_the_check_and_is_read_back(
    driver: N6700, intercept: Intercept, configure: Configure, channel: int, verify: bool
) -> None:
    seen = intercept(lambda command: False, None)
    configure(driver, channel, input_on=True, verify=verify)
    assert _input_writes(seen) == [ON[channel]]
    on = seen.index(ON[channel])
    settings = [i for i, command in enumerate(seen) if "?" not in command and i != on]
    assert max(settings) < on
    assert "SYST:ERR?" in seen[max(settings) + 1 : on]
    after = [command for command in seen[on + 1 :] if command != "SYST:ERR?"]
    assert after == (["*OPC?", READ[REAL]] if channel == REAL else [READ[SIM]])
    assert seen[-1] == "SYST:ERR?"
    assert driver.load(channel).get_input() is True


@pytest.mark.parametrize(
    ("configure", "settings"),
    [
        (_cc, ["FUNC CURR,(@2)", "CURR 0.5,(@2)"]),
        (_cv, ["FUNC VOLT,(@2)", "VOLT 10,(@2)", "CURR:LIM 2,(@2)"]),
        (_cr, ["FUNC RES,(@2)", "RES 100,(@2)"]),
        (_cp, ["FUNC POW,(@2)", "POW 5,(@2)"]),
    ],
    ids=["cc", "cv", "cr", "cp"],
)
@pytest.mark.parametrize("input_on", [True, False], ids=["on", "off"])
def test_successful_call_writes_the_same_commands_as_before(
    driver: N6700, intercept: Intercept, configure: Configure, settings: list[str], input_on: bool
) -> None:
    seen = intercept(lambda command: False, None)
    configure(driver, input_on=input_on)
    assert [c for c in seen if "?" not in c] == settings + ([ON[REAL]] if input_on else [])
    if not input_on:
        assert {c for c in seen if "?" in c} == {"SYST:ERR?"}


@VERIFY
@CHANNEL
@pytest.mark.parametrize("code", [None, -221], ids=["ignored", "rejected"])
def test_failed_enable_is_followed_by_verified_input_off(
    driver: N6700, intercept: Intercept, channel: int, verify: bool, code: int | None
) -> None:
    seen = intercept(lambda command: command == ON[channel], code)
    with pytest.raises((DriverOperationUncertainError, DriverCommandRejectedError)) as caught:
        _cc(driver, channel, input_on=True, verify=verify)
    assert _input_writes(seen) == [ON[channel], OFF[channel]]
    assert READ[channel] in seen[seen.index(OFF[channel]) :]
    assert f"channel {channel} output verified OFF" in str(caught.value)


@CHANNEL
def test_input_off_that_does_not_take_effect_is_reported(
    driver: N6700, intercept: Intercept, monkeypatch: pytest.MonkeyPatch, channel: int
) -> None:
    """The enable works but is followed by an error, and the input-off is ignored."""
    seen = intercept(lambda command: command == OFF[channel], None)
    execute = SimN6700Instrument._execute_one

    def enable_with_error(self: SimN6700Instrument, command: str) -> str | None:
        reply = execute(self, command)
        if command == ON[channel]:
            self._push_error(-221, "Settings conflict")
        return reply

    monkeypatch.setattr(SimN6700Instrument, "_execute_one", enable_with_error)
    with pytest.raises(DriverCommandRejectedError) as caught:
        _cc(driver, channel, input_on=True)
    assert _input_writes(seen) == [ON[channel], OFF[channel]]
    assert f"channel {channel} output may still be ON" in str(caught.value)
    assert "verified OFF" not in str(caught.value)


@CHANNEL
def test_unreadable_input_state_is_reported_and_never_energizes(
    driver: N6700, intercept: Intercept, channel: int
) -> None:
    seen = intercept(lambda command: command == READ[channel], None)
    with pytest.raises(DriverError) as caught:
        _cc(driver, channel, input_on=True)
    assert _input_writes(seen) == []
    assert "UNKNOWN and may still be ON" in str(caught.value)


@VERIFY
@pytest.mark.parametrize("input_on", [True, False], ids=["on", "off"])
@pytest.mark.parametrize(
    ("configure", "channel", "header"),
    [
        (_cc, REAL, "CURR"),
        (_cv, REAL, "CURR:LIM"),
        (_cr, REAL, "RES"),
        (_cp, REAL, "POW"),
        (_cc, SIM, "SIM:LOAD:CURR"),
    ],
)
def test_rejected_setting_keeps_a_live_input_on_and_says_so(
    driver: N6700,
    strict: bool,
    intercept: Intercept,
    configure: Configure,
    channel: int,
    header: str,
    input_on: bool,
    verify: bool,
) -> None:
    if not (strict or verify or input_on):
        pytest.skip("nothing reads the error queue in this combination")
    configure(driver, channel, input_on=True)
    seen = intercept(lambda command: command.split()[0] == header, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        configure(driver, channel, input_on=input_on, verify=verify)
    assert _input_writes(seen) == []
    assert f"channel {channel} output is STILL ON" in str(caught.value)
    assert driver.load(channel).get_input() is True


def test_value_refused_by_the_driver_reports_a_live_input(driver: N6700) -> None:
    _cc(driver, input_on=True)
    with pytest.raises(DriverRangeError) as caught:
        driver.load(REAL).configure_cc(-1.0, input_on=True)
    assert "channel 2 output is STILL ON" in str(caught.value)
    assert driver.load(REAL).get_input() is True


@CHANNEL
def test_failed_re_enable_does_not_cut_off_a_live_input(
    driver: N6700, intercept: Intercept, channel: int
) -> None:
    _cc(driver, channel, input_on=True)
    seen = intercept(lambda command: command == ON[channel], -221)
    with pytest.raises(DriverCommandRejectedError) as caught:
        _cc(driver, channel, input_on=True)
    assert _input_writes(seen) == [ON[channel]]
    assert f"channel {channel} output is STILL ON" in str(caught.value)
    assert driver.load(channel).get_input() is True


@ALL
def test_verify_false_without_input_on_still_skips_the_check(
    driver: N6700, strict: bool, intercept: Intercept, configure: Configure
) -> None:
    seen = intercept(lambda command: False, None)
    configure(driver, input_on=False, verify=False)
    assert ("SYST:ERR?" in seen) is strict  # only the driver-wide strict checking reads it
    assert _input_writes(seen) == []


def test_top_level_methods_check_with_verify_false(driver: N6700, intercept: Intercept) -> None:
    seen = intercept(lambda command: command.split()[0] in {"CURR", "VOLT", "RES", "POW"}, -222)
    for call in (
        driver.configure_load_cc,
        driver.configure_load_cv,
        driver.configure_load_cr,
        driver.configure_load_cp,
    ):
        with pytest.raises(DriverCommandRejectedError):
            call(REAL, 1.0, input_on=True, verify=False)
    assert _input_writes(seen) == []
