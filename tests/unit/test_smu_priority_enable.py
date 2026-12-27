"""Issue #100: SMU priority configuration must verify before and after it energizes."""

from __future__ import annotations

from collections.abc import Callable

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


def _voltage(driver: N6700, **kwargs: bool) -> None:
    driver.smu(2).configure_voltage_priority(3.3, 0.2, voltage_limit=5.0, **kwargs)


def _current(driver: N6700, **kwargs: bool) -> None:
    driver.smu(2).configure_current_priority(0.1, 5.0, **kwargs)


BOTH = pytest.mark.parametrize("configure", [_voltage, _current], ids=["voltage", "current"])
VERIFY = pytest.mark.parametrize("verify", [True, False], ids=["verify", "no_verify"])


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


def _output_writes(seen: list[str]) -> list[str]:
    return [command for command in seen if command.startswith("OUTP O")]


@VERIFY
@pytest.mark.parametrize(
    ("configure", "header"),
    [
        (_voltage, "FUNC"),
        (_voltage, "VOLT"),
        (_voltage, "CURR:LIM"),
        (_voltage, "VOLT:PROT:REM"),
        (_current, "FUNC"),
        (_current, "CURR"),
        (_current, "VOLT:LIM"),
    ],
)
def test_rejected_setting_leaves_output_off(
    driver: N6700, intercept: Intercept, configure: Configure, header: str, verify: bool
) -> None:
    seen = intercept(lambda command: command.split()[0] == header, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        configure(driver, output=True, verify=verify)
    assert caught.value.scpi_errors[0][0] == -222
    assert _output_writes(seen) == []
    assert "ON" not in caught.value.message
    assert driver.get_output_state(2) is False


@VERIFY
@BOTH
def test_enable_follows_the_check_and_is_read_back(
    driver: N6700, intercept: Intercept, configure: Configure, verify: bool
) -> None:
    seen = intercept(lambda command: False, None)
    configure(driver, output=True, verify=verify)
    assert _output_writes(seen) == ["OUTP ON,(@2)"]
    on = seen.index("OUTP ON,(@2)")
    settings = [i for i, command in enumerate(seen) if "?" not in command and i != on]
    assert max(settings) < on
    assert "SYST:ERR?" in seen[max(settings) + 1 : on]
    after = [command for command in seen[on + 1 :] if command != "SYST:ERR?"]
    assert after == ["*OPC?", "OUTP? (@2)"]
    assert driver.get_output_state(2) is True


@VERIFY
@BOTH
@pytest.mark.parametrize("code", [None, -221], ids=["ignored", "rejected"])
def test_failed_enable_is_followed_by_output_off(
    driver: N6700, intercept: Intercept, configure: Configure, verify: bool, code: int | None
) -> None:
    seen = intercept(lambda command: command.startswith("OUTP ON"), code)
    with pytest.raises((DriverOperationUncertainError, DriverCommandRejectedError)) as caught:
        configure(driver, output=True, verify=verify)
    assert _output_writes(seen) == ["OUTP ON,(@2)", "OUTP OFF,(@2)"]
    assert "output verified OFF" in str(caught.value)


@BOTH
def test_unreadable_output_state_is_reported_and_never_energizes(
    driver: N6700, intercept: Intercept, configure: Configure
) -> None:
    seen = intercept(lambda command: command.startswith("OUTP? "), None)
    with pytest.raises(DriverError) as caught:
        configure(driver, output=True)
    assert _output_writes(seen) == []
    assert "UNKNOWN and may still be ON" in str(caught.value)


@BOTH
def test_failed_output_off_does_not_hide_the_enable_error(
    driver: N6700, monkeypatch: pytest.MonkeyPatch, configure: Configure
) -> None:
    def fail(channels: list[int], enabled: bool, alias: str | None = None) -> None:
        raise DriverOperationUncertainError("enable failed" if enabled else "off failed")

    monkeypatch.setattr(driver, "set_channel_enabled", fail)
    with pytest.raises(DriverOperationUncertainError, match="enable failed") as caught:
        configure(driver, output=True)
    assert "output may still be ON" in str(caught.value)
    assert "off failed" in str(caught.value)


@VERIFY
@pytest.mark.parametrize(
    ("configure", "header"), [(_voltage, "VOLT:PROT:REM"), (_current, "VOLT:LIM")]
)
def test_rejected_setting_keeps_a_live_output_on_and_says_so(
    driver: N6700, intercept: Intercept, configure: Configure, header: str, verify: bool
) -> None:
    configure(driver, output=True)
    seen = intercept(lambda command: command.split()[0] == header, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        configure(driver, output=True, verify=verify)
    assert _output_writes(seen) == []
    assert "channel 2 output is STILL ON" in str(caught.value)
    assert driver.get_output_state(2) is True


def test_value_refused_by_the_driver_reports_a_live_output(driver: N6700) -> None:
    _voltage(driver, output=True)
    with pytest.raises(DriverRangeError) as caught:
        driver.smu(2).configure_voltage_priority(1e6, 0.2, output=True)
    assert "channel 2 output is STILL ON" in str(caught.value)
    assert driver.get_output_state(2) is True


@BOTH
def test_failed_re_enable_does_not_cut_off_a_live_output(
    driver: N6700, intercept: Intercept, configure: Configure
) -> None:
    configure(driver, output=True)
    seen = intercept(lambda command: command.startswith("OUTP ON"), -221)
    with pytest.raises(DriverCommandRejectedError) as caught:
        configure(driver, output=True)
    assert _output_writes(seen) == ["OUTP ON,(@2)"]
    assert "channel 2 output is STILL ON" in str(caught.value)
    assert driver.get_output_state(2) is True


@BOTH
def test_verify_false_without_output_still_skips_the_check(
    driver: N6700, strict: bool, intercept: Intercept, configure: Configure
) -> None:
    seen = intercept(lambda command: False, None)
    configure(driver, output=False, verify=False)
    assert ("SYST:ERR?" in seen) is strict  # only the driver-wide strict checking reads it
    assert _output_writes(seen) == []


def test_top_level_method_checks_with_verify_false(driver: N6700, intercept: Intercept) -> None:
    seen = intercept(lambda command: command.startswith("CURR:LIM"), -222)
    with pytest.raises(DriverCommandRejectedError):
        driver.configure_smu_voltage_priority(2, 3.3, 0.2, output=True, verify=False)
    assert _output_writes(seen) == []
