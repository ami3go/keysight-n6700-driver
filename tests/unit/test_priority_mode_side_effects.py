"""Priority-mode switches and ``*RST`` (#77).

N6705C User's Guide: switching the priority mode of an N678xA SMU or an N679xA
load turns the output/input off and reverts its settings to their Power-on or
RST values. The driver must not keep reporting a profile that this erased.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress

import pytest

from keysight_n6700 import (
    N6700,
    DriverCommandRejectedError,
    DriverOperationUncertainError,
    DriverPreconditionError,
)
from keysight_n6700.exceptions import DriverResourceError
from keysight_n6700.simulator import SimN6700Instrument

SMU, LOAD, SUPPLY = 1, 2, 3


@pytest.fixture
def inst() -> SimN6700Instrument:
    return SimN6700Instrument(
        {1: "N6781A", 2: "N6791A", 3: "N6775A"}, mainframe_model="N6700C"
    )


@pytest.fixture
def bench() -> Iterator[N6700]:
    driver = N6700.connect_simulated(
        models={1: "N6781A", 2: "N6791A", 3: "N6775A"}, mainframe_model="N6700C"
    )
    try:
        yield driver
    finally:
        with suppress(Exception):
            driver.disconnect()


def _sim(driver: N6700) -> SimN6700Instrument:
    return driver._session(None).transport.instrument  # type: ignore[attr-defined,no-any-return]


def _send(inst: SimN6700Instrument, *commands: str) -> None:
    for command in commands:
        inst.execute(command)
    assert inst.execute("SYST:ERR?") == '0,"No error"'


# -- simulator: priority-mode switch -------------------------------------------


def test_smu_switch_turns_output_off_and_reverts_settings(inst) -> None:
    _send(
        inst, "VOLT 5,(@1)", "CURR:LIM 0.5,(@1)", "VOLT:PROT:REM 6,(@1)", "VOLT:SLEW 10,(@1)",
        "LIST:VOLT 1,2,3,(@1)", "ARB:VOLT:UDEF:LEV 1,2,(@1)", "ARB:FUNC:SHAP UDEF,(@1)",
        "VOLT:MODE LIST,(@1)", "OUTP ON,(@1)", "FUNC CURR,(@1)",
    )
    assert inst.execute("FUNC? (@1)") == "CURR"
    assert inst.execute("OUTP? (@1)") == "0"
    assert float(inst.execute("VOLT? (@1)")) == 0.0
    assert float(inst.execute("CURR:LIM? (@1)")) == 3.0
    assert float(inst.execute("VOLT:PROT:REM? (@1)")) == 20.0
    assert float(inst.execute("VOLT:SLEW? (@1)")) == 9.9e37
    assert inst.execute("VOLT:MODE? (@1)") == "FIX"
    assert inst.execute("LIST:VOLT:POIN? (@1)") == "1"
    assert inst.execute("ARB:FUNC:SHAP? (@1)") == "NONE"
    assert inst.channels[1].arb_values == {}


def test_load_switch_turns_input_off_and_reverts_settings(inst) -> None:
    _send(
        inst, "FUNC VOLT,(@2)", "CURR:LIM 2,(@2)", "VOLT 5,(@2)", "VOLT:INH:VON 3,(@2)",
        "OUTP ON,(@2)", "FUNC CURR,(@2)",
    )
    assert inst.execute("FUNC? (@2)") == "CURR"
    assert inst.execute("OUTP? (@2)") == "0"
    assert float(inst.execute("CURR:LIM? (@2)")) == 20.0
    assert float(inst.execute("VOLT? (@2)")) == 0.0
    assert float(inst.execute("VOLT:INH:VON? (@2)")) == 0.01


@pytest.mark.parametrize(
    ("channel", "repeat"), [(SMU, "FUNC VOLT,(@1)"), (LOAD, "FUNC CURR,(@2)")]
)
def test_repeating_the_current_mode_changes_nothing(inst, channel, repeat) -> None:
    _send(inst, f"CURR 1.5,(@{channel})", f"OUTP ON,(@{channel})")
    before = dict(vars(inst.channels[channel]))
    _send(inst, repeat)
    assert vars(inst.channels[channel]) == before


def test_switch_keeps_other_channels_protection_and_digitizer_settings(inst) -> None:
    _send(
        inst, "VOLT 5,(@1)", "VOLT 7,(@3)", "OUTP ON,(@1,3)", "SENS:SWE:POIN 500,(@2)",
    )
    inst.channels[LOAD].protection_active = True
    inst.channels[LOAD].questionable_status = 1
    _send(inst, "FUNC RES,(@2)")
    assert inst.execute("OUTP? (@1,3)") == "1,1"
    assert inst.execute("VOLT? (@1,3)") == "5.0,7.0"
    assert inst.execute("SENS:SWE:POIN? (@2)") == "500"
    # Only OUTP:PROT:CLE (or *RST) clears a latched trip.
    assert inst.channels[LOAD].protection_active
    assert inst.execute("STAT:QUES:COND? (@2)") == "1"


def test_switch_ends_an_initiated_transient(inst) -> None:
    _send(inst, "VOLT:MODE LIST,(@1)", "OUTP ON,(@1)", "INIT:CONT:TRAN ON,(@1)")
    assert int(inst.execute("STAT:OPER:COND? (@1)")) & 16
    _send(inst, "FUNC CURR,(@1)")
    assert inst.execute("STAT:OPER:COND? (@1)") == "0"
    assert inst.execute("INIT:CONT:TRAN? (@1)") == "0"


def test_invalid_mode_and_rejected_message_have_no_side_effects(inst) -> None:
    _send(inst, "CURR 1.5,(@2)", "LIST:CURR 1,2,(@2)", "OUTP ON,(@2)")
    inst.execute("FUNC BOGUS,(@2)")
    assert inst.execute("SYST:ERR?").startswith("-222")
    inst.execute("FUNC VOLT,(@2);:VOLT:SLEW nonsense,(@2)")
    assert inst.execute("SYST:ERR?").startswith("-222")
    assert inst.execute("FUNC? (@2)") == "CURR"
    assert inst.execute("OUTP? (@2)") == "1"
    assert inst.execute("CURR? (@2)") == "1.5"
    assert inst.execute("LIST:CURR:POIN? (@2)") == "2"


def test_editing_after_a_reset_does_not_change_the_reset_values(inst) -> None:
    for _ in range(2):
        _send(inst, "*RST")
        assert inst.execute("ARB:SEQ:STEP:FUNC:SHAP? 0,(@1)") == "PULS"
        _send(inst, "ARB:SEQ:STEP:FUNC:SHAP SIN,0,(@1)", "ARB:VOLT:SIN:FREQ 5,(@1)")
        assert inst.execute("ARB:SEQ:STEP:FUNC:SHAP? 0,(@1)") == "SIN"


# -- simulator: +309 and *RST --------------------------------------------------


@pytest.mark.parametrize("command", ["INIT:TRAN (@1)", "INIT:CONT:TRAN ON,(@1)"])
def test_initiate_in_fixed_mode_is_error_309(inst, command) -> None:
    inst.execute(command)
    assert inst.execute("SYST:ERR?") == (
        '309,"Cannot initiate, voltage and current in fixed mode"'
    )
    assert inst.execute("STAT:OPER:COND? (@1)") == "0"


def test_rst_restores_load_modes_and_digitizer_sweep(inst) -> None:
    fresh = SimN6700Instrument({1: "N6781A", 2: "N6791A", 3: "N6775A"}, mainframe_model="N6700C")
    _send(
        inst, "FUNC RES,(@2)", "RES 5,(@2)", "RES:MODE LIST,(@2)", "POW:MODE ARB,(@2)",
        "SENS:SWE:POIN 500,(@2)", "SENS:SWE:TINT:RES RES40,(@2)", "SENS:SWE:TINT 0.001,(@2)",
        "SENS:SWE:OFFS:POIN -10,(@2)", "TRIG:TRAN:SOUR EXT,(@2)", "TRIG:ARB:SOUR EXT", "*RST",
    )
    for query in (
        "FUNC? (@2)", "RES? (@2)", "RES:MODE? (@2)", "POW:MODE? (@2)", "SENS:SWE:POIN? (@2)",
        "SENS:SWE:TINT:RES? (@2)", "SENS:SWE:TINT? (@2)", "SENS:SWE:OFFS:POIN? (@2)",
        "TRIG:TRAN:SOUR? (@2)", "TRIG:ARB:SOUR?",
    ):
        assert inst.execute(query) == fresh.execute(query), query


def test_real_load_ranges_are_max_at_power_on_and_after_a_switch(inst) -> None:
    for _ in range(2):
        assert inst.execute("CURR:RANG? (@2)") == inst.execute("CURR:RANG? MAX,(@2)")
        assert inst.execute("VOLT:RANG? (@2)") == inst.execute("VOLT:RANG? MAX,(@2)")
        _send(inst, "CURR:RANG MIN,(@2)", "VOLT:RANG MIN,(@2)", "FUNC VOLT,(@2)")


# -- driver: cached profiles ---------------------------------------------------


def _configure_smu(driver: N6700) -> None:
    driver.configure_voltage_list(SMU, [1.0, 2.0], 0.01, maximum_voltage_v=3.0)


def _configure_load(driver: N6700) -> None:
    driver.configure_load_list(LOAD, "cc", [0.5, 0.2], 0.01, maximum_level=1.0)


def _assert_smu_forgotten(driver: N6700, generation: int) -> None:
    status = driver.get_voltage_transient_status(SMU)
    assert (status.state, status.mode, status.trigger_source) == ("unknown", "fixed", "bus")
    assert status.generation > generation
    driver.smu(SMU).output_on()
    with pytest.raises(DriverPreconditionError, match="configured first"):
        driver.arm_voltage_transient(SMU)


def _assert_load_forgotten(driver: N6700, generation: int) -> None:
    status = driver.get_load_transient_status(LOAD)
    assert (status.state, status.kind, status.mode) == ("unknown", None, None)
    assert status.generation > generation
    driver.load(LOAD).input_on()
    with pytest.raises(DriverPreconditionError, match="configured first"):
        driver.load(LOAD).arm_load_transient()


@pytest.mark.parametrize("operation", ["reset", "reset_device", "self_test"])
def test_reset_forgets_configured_profiles(bench, operation) -> None:
    _configure_smu(bench)
    _configure_load(bench)
    smu_generation = bench.get_voltage_transient_status(SMU).generation
    load_generation = bench.get_load_transient_status(LOAD).generation
    getattr(bench, operation)()
    _assert_smu_forgotten(bench, smu_generation)
    _assert_load_forgotten(bench, load_generation)


def test_reset_restores_the_cached_trigger_source(bench) -> None:
    _configure_smu(bench)
    bench.configure_voltage_transient_trigger(SMU, "external")
    bench.reset()
    assert bench.get_voltage_transient_status(SMU).trigger_source == "bus"


def test_mode_switch_forgets_the_profile_and_turns_the_output_off(bench) -> None:
    _configure_smu(bench)
    _configure_load(bench)
    smu_generation = bench.get_voltage_transient_status(SMU).generation
    load_generation = bench.get_load_transient_status(LOAD).generation
    bench.smu(SMU).output_on()
    bench.load(LOAD).input_on()
    bench.set_smu_mode(SMU, "current")
    bench.set_load_mode(LOAD, "cv")
    assert not bench.smu(SMU).get_output()
    assert not bench.load(LOAD).get_input()
    _assert_smu_forgotten(bench, smu_generation)
    _assert_load_forgotten(bench, load_generation)


def test_selecting_the_same_mode_keeps_the_profile(bench) -> None:
    _configure_smu(bench)
    _configure_load(bench)
    bench.set_smu_mode(SMU, "voltage")
    bench.set_load_mode(LOAD, "cc")
    assert bench.get_voltage_transient_status(SMU).state == "configured"
    assert bench.get_load_transient_status(LOAD).state == "configured"
    bench.smu(SMU).output_on()
    bench.arm_voltage_transient(SMU)


def test_mode_switch_supersedes_an_armed_token(bench) -> None:
    _configure_smu(bench)
    bench.smu(SMU).output_on()
    token = bench.arm_voltage_transient(SMU)
    bench.wait_voltage_transient_ready(SMU, token)
    bench.set_smu_mode(SMU, "current")
    with pytest.raises((DriverPreconditionError, DriverOperationUncertainError)):
        bench.trigger_voltage_transient(SMU, token)


def test_a_rejection_after_sending_still_forgets_the_profile(bench) -> None:
    # The queued error is older than the command, which did take effect.
    _configure_smu(bench)
    _sim(bench).errors.append((-113, "Undefined header"))
    with pytest.raises(DriverCommandRejectedError):
        bench.set_smu_mode(SMU, "current")
    assert bench.get_voltage_transient_status(SMU).state == "unknown"

    _configure_load(bench)
    _sim(bench).errors.append((-113, "Undefined header"))
    with pytest.raises(DriverCommandRejectedError):
        bench.reset()
    assert bench.get_load_transient_status(LOAD).state == "unknown"


def test_a_reset_refused_before_sending_keeps_the_profile(bench) -> None:
    _configure_smu(bench)
    load = bench.load(LOAD)
    load.configure_digitize("current", points=10, interval_s=0.001)
    load.arm_digitize()
    with pytest.raises(DriverResourceError):
        bench.reset()
    load.abort_digitize()
    assert bench.get_voltage_transient_status(SMU).state == "configured"
