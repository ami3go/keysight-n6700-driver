"""Issue #67: 'Configure N6700 Power Supply Channel' must verify before it energizes."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from keysight_n6700_robotframework_adapter import KeysightN6700Library

from keysight_n6700.exceptions import (
    DriverCommandRejectedError,
    DriverOperationUncertainError,
)
from keysight_n6700.simulator import SimN6700Instrument

Intercept = Callable[[Callable[[str], bool], int | None], list[str]]


@pytest.fixture(params=[True, False], ids=["strict", "not_strict"])
def library(request: pytest.FixtureRequest) -> Iterator[KeysightN6700Library]:
    """Both strict; or neither the adapter nor the driver checking typed writes."""
    lib = KeysightN6700Library(strict_errors=request.param)
    lib.connect_to_simulated_n6700()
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


def _record(intercept: Intercept) -> list[str]:
    return intercept(lambda command: False, None)


def _writes(seen: list[str]) -> list[str]:
    return [command for command in seen if "?" not in command]


@pytest.mark.parametrize("header", ["VOLT", "CURR", "VOLT:PROT", "CURR:PROT:STAT"])
def test_rejected_setting_never_energizes(
    library: KeysightN6700Library, intercept: Intercept, header: str
) -> None:
    seen = intercept(lambda command: command.split()[0] == header, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        library.configure_n6700_power_supply_channel(
            1, "12V", "1A", output=True, ovp="15V", ocp=True
        )
    assert caught.value.scpi_errors[0][0] == -222
    assert not [command for command in seen if command.startswith("OUTP ON")]
    assert library.get_n6700_output_state(1) is False


def test_enable_is_last_and_state_is_read_back(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    seen = _record(intercept)
    result = library.configure_n6700_power_supply_channel(
        1, "12V", "1A", output=True, ovp="15V", ocp=True
    )
    assert _writes(seen) == [
        "VOLT:PROT 15,(@1)",
        "VOLT 12,(@1)",
        "CURR 1,(@1)",
        "CURR:PROT:STAT ON,(@1)",
        "OUTP ON,(@1)",
    ]
    on = seen.index("OUTP ON,(@1)")
    assert seen[on - 1] == "SYST:ERR?"
    assert "OUTP? (@1)" in seen[on:]
    assert result["output_enabled"] is True
    assert library.get_n6700_output_state(1) is True


def test_lowering_voltage_precedes_lowering_ovp(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    """On a live output, an OVP below the present voltage would trip."""
    library.configure_n6700_power_supply_channel(1, "12V", "1A", output=True, ovp="15V")
    seen = _record(intercept)
    library.configure_n6700_power_supply_channel(1, "5V", "1A", output=True, ovp="6V")
    writes = _writes(seen)
    assert writes.index("VOLT 5,(@1)") < writes.index("VOLT:PROT 6,(@1)")
    assert library.get_n6700_output_state(1) is True


@pytest.mark.parametrize("code", [None, -221], ids=["ignored", "rejected"])
def test_failed_enable_is_followed_by_output_off(
    library: KeysightN6700Library, intercept: Intercept, code: int | None
) -> None:
    seen = intercept(lambda command: command.startswith("OUTP ON"), code)
    with pytest.raises((DriverOperationUncertainError, DriverCommandRejectedError)) as caught:
        library.configure_n6700_power_supply_channel(1, "12V", "1A", output=True)
    assert _writes(seen)[-1] == "OUTP OFF,(@1)"
    if hasattr(caught.value, "add_note"):
        assert any("output verified OFF" in note for note in caught.value.__notes__)


def test_failed_output_off_does_not_hide_the_enable_error(
    library: KeysightN6700Library, intercept: Intercept, caplog: pytest.LogCaptureFixture
) -> None:
    library.turn_on_n6700_output(1)
    # The output stays on, but reads back off once: enabling looks uncertain, and
    # so does the cleanup because OUTP OFF is ignored.
    replies = iter(["0", "1"])
    original = library._driver._query

    def query(command: str, **kwargs: object) -> str:
        if command.startswith("OUTP?"):
            return next(replies)
        return original(command, **kwargs)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(library._driver, "_query", query)
        intercept(lambda command: command.startswith("OUTP OFF"), None)
        with pytest.raises(DriverOperationUncertainError, match="1: False"):
            library.configure_n6700_power_supply_channel(1, "12V", "1A", output=True)
    assert "output may still be ON" in caplog.text


def test_requested_output_off_happens_before_a_rejected_setting(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    library.configure_n6700_power_supply_channel(1, "5V", "1A", output=True)
    intercept(lambda command: command.startswith("VOLT:PROT "), -222)
    if library.strict_errors:
        with pytest.raises(DriverCommandRejectedError):
            library.configure_n6700_power_supply_channel(1, "12V", "1A", output=False, ovp="100V")
    else:
        library.configure_n6700_power_supply_channel(1, "12V", "1A", output=False, ovp="100V")
    assert library.get_n6700_output_state(1) is False


@pytest.mark.parametrize("bad", [{"ovp": "abc"}, {"ocp": "maybe"}, {"output": "maybe"}])
def test_bad_argument_is_refused_before_any_write(
    library: KeysightN6700Library, intercept: Intercept, bad: dict[str, str]
) -> None:
    seen = _record(intercept)
    with pytest.raises(ValueError):
        library.configure_n6700_power_supply_channel(1, "12V", "1A", **bad)
    assert _writes(seen) == []
