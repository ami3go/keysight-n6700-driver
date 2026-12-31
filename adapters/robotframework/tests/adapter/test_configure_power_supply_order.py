"""Issue #67: 'Configure N6700 Power Supply Channel' must verify before it energizes."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from keysight_n6700_robotframework_adapter import KeysightN6700Library

from keysight_n6700.exceptions import (
    DriverCommandRejectedError,
    DriverError,
    DriverMalformedResponseError,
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
    # Nothing is written between the queue check and the enable.
    assert seen[on - 2 : on] == ["SYST:ERR?", "OUTP? (@1)"]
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
    assert "output verified OFF" in str(caught.value)
    if hasattr(caught.value, "add_note"):
        assert any("output verified OFF" in note for note in caught.value.__notes__)


def test_failed_output_off_does_not_hide_the_enable_error(
    library: KeysightN6700Library, intercept: Intercept, caplog: pytest.LogCaptureFixture
) -> None:
    # The output was off. It goes on but reads back off once: enabling looks
    # uncertain, and so does the cleanup because OUTP OFF is ignored. The first
    # two reads, by the keyword and by the driver, come before the enable.
    replies = iter(["0", "0", "0", "1"])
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


# -- a setting is rejected while the output is already ON ----------------------


def _live(library: KeysightN6700Library) -> None:
    library.configure_n6700_power_supply_channel(1, "5V", "1A", output=True, ovp="20V")


def _reject_ovp(command: str) -> bool:
    return command.startswith("VOLT:PROT ")


@pytest.mark.parametrize("options", [{}, {"off_on_error": False}, {"off_on_error": "no"}])
def test_rejection_leaves_a_live_output_on_and_says_so(
    library: KeysightN6700Library, intercept: Intercept, options: dict[str, object]
) -> None:
    _live(library)
    seen = intercept(_reject_ovp, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        library.configure_n6700_power_supply_channel(
            1, "4V", "2A", output=True, ovp="100V", ocp=True, **options
        )
    text = str(caught.value)  # Robot shows str(), not notes
    assert "channel 1 output is STILL ON" in text
    # Lowering the voltage writes OVP after voltage and current.
    assert "applied: voltage 4 V, current limit 2 A" in text
    assert "OVP 100 V (reads 20 V)" in text.split("NOT applied: ")[1]
    if library.strict_errors:  # stopped at the OVP write, so OCP was never sent
        assert "OCP ON (reads OFF)" in text.split("NOT applied: ")[1]
    else:  # the error only surfaces at the final check, after OCP was written
        assert "OCP ON" in text.split("NOT applied: ")[0]
    assert caught.value.scpi_errors[0][0] == -222
    assert not [command for command in seen if command.startswith("OUTP OFF")]
    assert library.get_n6700_output_state(1) is True


def test_off_on_error_switches_a_live_output_off(
    library: KeysightN6700Library, intercept: Intercept, caplog: pytest.LogCaptureFixture
) -> None:
    _live(library)
    seen = intercept(_reject_ovp, -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        library.configure_n6700_power_supply_channel(
            1, "12V", "1A", output=True, ovp="100V", off_on_error=True
        )
    text = str(caught.value)
    assert "channel 1 output verified OFF" in text
    assert "STILL ON" not in text
    assert "OVP 100 V (reads 20 V)" in text.split("NOT applied: ")[1]
    assert "output verified OFF" in caplog.text
    # The output goes off before the settings are read back for the message.
    assert seen.index("OUTP OFF,(@1)") < seen.index("VOLT:PROT? (@1)")
    assert library.get_n6700_output_state(1) is False


def test_off_on_error_reports_a_failed_output_off(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    _live(library)
    intercept(_reject_ovp, -222)
    intercept(lambda command: command.startswith("OUTP OFF"), None)
    with pytest.raises(DriverCommandRejectedError, match="output may still be ON"):
        library.configure_n6700_power_supply_channel(
            1, "12V", "1A", output=True, ovp="100V", off_on_error=True
        )


def test_off_on_error_changes_nothing_when_the_output_was_off(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    seen = intercept(_reject_ovp, -222)
    messages, writes = [], []
    for off_on_error in (False, True):
        seen.clear()
        with pytest.raises(DriverCommandRejectedError) as caught:
            library.configure_n6700_power_supply_channel(
                1, "12V", "1A", output=True, ovp="100V", off_on_error=off_on_error
            )
        messages.append(str(caught.value))
        writes.append(_writes(seen))
    assert messages[0] == messages[1]
    assert writes[0] == writes[1]
    assert not [command for command in writes[1] if command.startswith("OUTP")]
    assert library.get_n6700_output_state(1) is False


def test_off_on_error_does_not_affect_success(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    _live(library)
    seen = _record(intercept)
    library.configure_n6700_power_supply_channel(
        1, "6V", "1A", output=True, ovp="20V", off_on_error=True
    )
    assert "OUTP OFF,(@1)" not in seen
    assert library.get_n6700_output_state(1) is True


@pytest.mark.parametrize("off_on_error", [False, True])
def test_unreadable_state_is_reported_as_unknown(
    library: KeysightN6700Library,
    intercept: Intercept,
    monkeypatch: pytest.MonkeyPatch,
    off_on_error: bool,
) -> None:
    """Without readback the output may be live: say so, and try to switch it off if asked."""
    _live(library)
    seen = intercept(_reject_ovp, -222)
    channel = library._driver.power_supply(1)

    def unreadable() -> float:
        raise DriverOperationUncertainError("no reply")

    monkeypatch.setattr(channel, "get_output", unreadable)
    monkeypatch.setattr(channel, "get_ovp", unreadable)
    monkeypatch.setattr(library._driver, "power_supply", lambda *args, **kwargs: channel)
    with pytest.raises(DriverCommandRejectedError) as caught:
        library.configure_n6700_power_supply_channel(
            1, "12V", "1A", output=True, ovp="100V", ocp=False, off_on_error=off_on_error
        )
    text = str(caught.value)
    assert "OVP 100 V" in text.split("unknown: ")[1]
    assert ("OUTP OFF,(@1)" in seen) is off_on_error
    assert ("output state is UNKNOWN and may still be ON" in text) is not off_on_error


def test_bad_off_on_error_is_refused_before_any_write(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    seen = _record(intercept)
    with pytest.raises(ValueError):
        library.configure_n6700_power_supply_channel(1, "12V", "1A", off_on_error="maybe")
    assert _writes(seen) == []


# -- enabling fails: the policy of the SMU priority methods (#106) -------------


@pytest.fixture
def failing_enable(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[str]]:
    """After ``OUTP ON``, answer ``OUTP?`` with ``replies`` first, then truthfully."""

    def install(*replies: str) -> list[str]:
        original = SimN6700Instrument._execute_one
        seen: list[str] = []
        pending: list[str] = []

        def execute(self: SimN6700Instrument, command: str) -> str | None:
            seen.append(command)
            if command.startswith("OUTP ON"):
                pending[:] = replies
            elif command.startswith("OUTP?") and pending:
                return pending.pop(0)
            return original(self, command)

        monkeypatch.setattr(SimN6700Instrument, "_execute_one", execute)
        return seen

    return install


@pytest.mark.parametrize("options", [{}, {"off_on_error": False}])
def test_failed_enable_leaves_a_live_output_on_and_says_so(
    library: KeysightN6700Library,
    failing_enable: Callable[..., list[str]],
    options: dict[str, object],
) -> None:
    _live(library)
    seen = failing_enable("0")
    with pytest.raises(DriverOperationUncertainError, match="1: False") as caught:
        library.configure_n6700_power_supply_channel(1, "6V", "1A", output=True, **options)
    assert "channel 1 output is STILL ON" in str(caught.value)
    assert "OUTP ON,(@1)" in seen
    assert not [command for command in seen if command.startswith("OUTP OFF")]
    assert library.get_n6700_output_state(1) is True


def test_rejected_enable_leaves_a_live_output_on(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    if not library.strict_errors:
        pytest.skip("OUTP? reads ON and nothing checks the queue, so the enable succeeds")
    _live(library)
    seen = intercept(lambda command: command.startswith("OUTP ON"), -221)
    with pytest.raises(DriverCommandRejectedError, match="channel 1 output is STILL ON"):
        library.configure_n6700_power_supply_channel(1, "6V", "1A", output=True)
    assert not [command for command in seen if command.startswith("OUTP OFF")]
    assert library.get_n6700_output_state(1) is True


def test_failed_enable_of_a_live_output_reports_an_unreadable_state(
    library: KeysightN6700Library, failing_enable: Callable[..., list[str]]
) -> None:
    _live(library)
    seen = failing_enable("garbage", "garbage")
    with pytest.raises(
        DriverMalformedResponseError,
        match="channel 1 output state is UNKNOWN and may still be ON",
    ):
        library.configure_n6700_power_supply_channel(1, "6V", "1A", output=True)
    assert not [command for command in seen if command.startswith("OUTP OFF")]


def test_failed_enable_of_an_off_output_switches_it_off(
    library: KeysightN6700Library, failing_enable: Callable[..., list[str]]
) -> None:
    """``OUTP ON`` did take effect here, so only the cleanup makes the output safe."""
    seen = failing_enable("0")
    with pytest.raises(DriverOperationUncertainError) as caught:
        library.configure_n6700_power_supply_channel(1, "6V", "1A", output=True)
    text = str(caught.value)
    assert "channel 1 output verified OFF after the failed enable" in text
    assert "STILL ON" not in text
    assert _writes(seen)[-1] == "OUTP OFF,(@1)"
    assert library.get_n6700_output_state(1) is False


@pytest.mark.parametrize("live", [False, True], ids=["was_off", "was_on"])
def test_off_on_error_switches_off_after_a_failed_enable(
    library: KeysightN6700Library, failing_enable: Callable[..., list[str]], live: bool
) -> None:
    if live:
        _live(library)
    seen = failing_enable("0")
    with pytest.raises(DriverOperationUncertainError) as caught:
        library.configure_n6700_power_supply_channel(
            1, "6V", "1A", output=True, off_on_error=True
        )
    text = str(caught.value)
    assert "channel 1 output verified OFF after the failed enable" in text
    assert "STILL ON" not in text
    assert _writes(seen)[-1] == "OUTP OFF,(@1)"
    assert library.get_n6700_output_state(1) is False


def test_unreadable_state_before_the_enable_does_not_energize(
    library: KeysightN6700Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether a failed enable may switch off depends on this state, so stop first."""
    original = SimN6700Instrument._execute_one
    seen: list[str] = []

    def execute(self: SimN6700Instrument, command: str) -> str | None:
        seen.append(command)
        return "garbage" if command.startswith("OUTP?") else original(self, command)

    with monkeypatch.context() as patch:
        patch.setattr(SimN6700Instrument, "_execute_one", execute)
        with pytest.raises(DriverError, match="output state is UNKNOWN and may still be ON"):
            library.configure_n6700_power_supply_channel(1, "6V", "1A", output=True)
    assert not [command for command in _writes(seen) if command.startswith("OUTP")]
    assert library.get_n6700_output_state(1) is False


@pytest.mark.parametrize("mode", ["voltage", "current"])
def test_smu_keywords_never_energize_after_a_rejected_setting(
    library: KeysightN6700Library, intercept: Intercept, mode: str
) -> None:
    """Issue #100: ``strict_errors=False`` used to skip the check before ``OUTP ON``."""
    header = "VOLT:PROT:REM" if mode == "voltage" else "VOLT:LIM"
    seen = intercept(lambda command: command.split()[0] == header, -222)
    with pytest.raises(DriverCommandRejectedError):
        if mode == "voltage":
            library.configure_n6700_smu_voltage_priority(2, "3.3V", "0.2A", "5V", output=True)
        else:
            library.configure_n6700_smu_current_priority(2, "0.1A", "5V", output=True)
    assert not [command for command in seen if command.startswith("OUTP ON")]
    assert library.get_n6700_output_state(2) is False


def test_load_keyword_never_energizes_after_a_rejected_setting(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    """Issue #109: ``strict_errors=False`` used to skip the check before the input-on."""
    seen = intercept(lambda command: command.startswith("SIM:LOAD:CURR "), -222)
    with pytest.raises(DriverCommandRejectedError):
        library.configure_n6700_load_cc(3, "500mA", input_on=True)
    assert not [command for command in seen if command.startswith("SIM:LOAD:INP O")]
    assert library.get_n6700_load_input_state(3) is False


def test_load_keyword_leaves_a_live_input_on_and_says_so(
    library: KeysightN6700Library, intercept: Intercept
) -> None:
    library.configure_n6700_load_cc(3, "500mA", input_on=True)
    seen = intercept(lambda command: command.startswith("SIM:LOAD:CURR "), -222)
    with pytest.raises(DriverCommandRejectedError) as caught:
        library.configure_n6700_load_cc(3, "1A", input_on=True)
    assert "channel 3 output is STILL ON" in str(caught.value)
    assert not [command for command in seen if command.startswith("SIM:LOAD:INP O")]
    assert library.get_n6700_load_input_state(3) is True
