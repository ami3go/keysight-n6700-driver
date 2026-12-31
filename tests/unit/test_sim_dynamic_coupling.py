"""Time-aware measurement coupling: state-change notices and digitizer routing."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

import pytest

from keysight_n6700.sim_coupling import (
    AcquisitionConfig,
    CoupledMeasurement,
    CouplingError,
    DynamicMeasurementCoupling,
    MeasurementCoupling,
)
from keysight_n6700.simulator import SimN6700Instrument


@dataclass
class FakeDynamic:
    source_channel: int = 1
    load_channel: int = 2
    changes: list = field(default_factory=list)
    armed: list = field(default_factory=list)
    triggers: list = field(default_factory=list)
    aborts: list = field(default_factory=list)
    progress: str = "waiting"
    arrays: dict = field(default_factory=lambda: {"VOLT": (1.0, 2.0, 3.0), "CURR": (0.1, 0.2, 0.3)})
    fail_arm: bool = False
    fail_fetch: bool = False
    fail_changed: bool = False
    fail_state: bool = False

    def measure(self, source, load):
        return CoupledMeasurement(source.voltage_setpoint_v, 0.5, 3.0, 1.0, 3.0)

    def state_changed(self, source, load):
        self.changes.append((source, load))
        if self.fail_changed and len(self.changes) > 1:
            raise CouplingError("model cannot follow this change")

    def acquisition_arm(self, config):
        if self.fail_arm:
            raise CouplingError("unsupported trigger source")
        self.armed.append(config)

    def acquisition_trigger(self, channel):
        self.triggers.append(channel)
        self.progress = "complete"

    def acquisition_abort(self, channel):
        self.aborts.append(channel)

    def acquisition_state(self, channel):
        if self.fail_state:
            raise CouplingError("history full")
        return self.progress

    def acquisition_fetch(self, channel, quantity):
        if self.fail_fetch:
            raise CouplingError("no waveform")
        return self.arrays[quantity]


def instrument(models=None, coupling=None):
    inst = SimN6700Instrument(models or {1: "N6775A", 2: "N6791A"}, mainframe_model="N6700C")
    inst.set_coupling(coupling if coupling is not None else FakeDynamic())
    return inst


def drain(inst):
    errors = []
    while not (reply := inst.execute("SYST:ERR?")).startswith("0,"):
        errors.append(reply)
    return errors


def test_the_protocol_is_recognised_and_static_couplings_are_not_dynamic():
    assert isinstance(FakeDynamic(), DynamicMeasurementCoupling)

    class Static:
        source_channel, load_channel = 1, 2
        def measure(self, source, load):
            return CoupledMeasurement(0, 0, 0, 0, 0)

    assert isinstance(Static(), MeasurementCoupling) and not isinstance(Static(), DynamicMeasurementCoupling)
    inst = SimN6700Instrument({1: "N6775A", 2: "N6791A"}, mainframe_model="N6700C")
    inst.set_coupling(Static())
    inst.execute("INIT:ACQ (@2)")
    inst.execute("TRIG:ACQ (@2)")
    assert inst.execute("STAT:OPER:COND? (@2)") == "0"           # legacy bus trigger: complete at once
    assert inst.execute("FETC:ARR:VOLT? (@2)") == ",".join(["0.0"] * 1024)


def test_state_changes_are_reported_in_order_and_unchanged_commands_are_not():
    coupling = FakeDynamic()
    inst = instrument(coupling=coupling)
    assert len(coupling.changes) == 1                              # baseline when attached
    inst.execute("VOLT 12,(@1)")
    inst.execute("VOLT 12,(@1)")                                    # same value: no change
    inst.execute("VOLT? (@1)")
    inst.execute("*IDN?")
    assert len(coupling.changes) == 2
    inst.execute("CURR 3,(@1)")
    inst.execute("OUTP ON,(@1)")
    inst.execute("CURR 1.5,(@2)")
    inst.execute("OUTP ON,(@2)")
    source, load = coupling.changes[-1]
    assert (source.enabled, source.voltage_setpoint_v, source.current_limit_a) == (True, 12.0, 3.0)
    assert (load.enabled, load.load_mode, load.load_current_a) == (True, "CURR", 1.5)
    assert [c[0].enabled for c in coupling.changes] == [False, False, False, True, True, True]
    inst.execute("OUTP OFF,(@1)")
    assert coupling.changes[-1][0].enabled is False and len(coupling.changes) == 7


def test_a_channel_not_in_the_coupling_does_not_notify():
    coupling = FakeDynamic()
    inst = instrument({1: "N6775A", 2: "N6791A", 3: "N6775A"}, coupling)
    inst.execute("VOLT 5,(@3)")
    inst.execute("OUTP ON,(@3)")
    assert len(coupling.changes) == 1
    assert inst.execute("MEAS:VOLT? (@3)") == "5.0"


def test_a_failing_state_change_is_a_scpi_error_but_the_command_still_applies():
    coupling = FakeDynamic(fail_changed=True)
    inst = instrument(coupling=coupling)
    inst.execute("VOLT 7,(@1)")
    assert inst.execute("VOLT? (@1)") == "7.0"
    assert any("-221" in e and "cannot follow" in e for e in drain(inst))


def test_trigger_settings_are_stored_and_passed_to_the_coupling_at_arm_time():
    coupling = FakeDynamic()
    inst = instrument(coupling=coupling)
    for command in ("SENS:SWE:POIN 120,(@2)", "SENS:SWE:TINT 20.48e-6,(@2)", "SENS:SWE:OFFS:POIN 10,(@2)",
                    "TRIG:ACQ:SOUR VOLT2,(@2)", "TRIG:ACQ:VOLT 1.65,(@2)", "TRIG:ACQ:VOLT:SLOP NEG,(@2)"):
        inst.execute(command)
    inst.execute("INIT:ACQ (@2)")
    assert coupling.armed == [AcquisitionConfig(
        channel=2, points=120, interval_s=pytest.approx(20.48e-6), offset_points=10,
        trigger_source="VOLT", trigger_channel=2, level=1.65, slope="NEG")]
    # a level trigger on the other channel's current
    for command in ("TRIG:ACQ:SOUR CURR1,(@2)", "TRIG:ACQ:CURR 0.25,(@1)", "TRIG:ACQ:CURR:SLOP POS,(@1)"):
        inst.execute(command)
    inst.execute("INIT:ACQ (@2)")
    last = coupling.armed[-1]
    assert (last.trigger_source, last.trigger_channel, last.level, last.slope) == ("CURR", 1, 0.25, "POS")
    inst.execute("TRIG:ACQ:SOUR BUS,(@2)")
    inst.execute("INIT:ACQ (@2)")
    last = coupling.armed[-1]
    assert (last.trigger_source, last.trigger_channel) == ("BUS", None)
    assert drain(inst) == []


def test_status_bits_follow_the_couplings_progress_and_completion_enables_fetch():
    coupling = FakeDynamic()
    inst = instrument(coupling=coupling)
    inst.execute("SENS:SWE:POIN 3,(@2)")
    assert inst.execute("FETC:ARR:VOLT? (@2)") == "" and "-230" in drain(inst)[0]      # nothing acquired yet
    inst.execute("INIT:ACQ (@2)")
    assert inst.execute("STAT:OPER:COND? (@2)") == "40"            # WTG_meas | MEAS_active
    coupling.progress = "active"
    assert inst.execute("STAT:OPER:COND? (@2)") == "32"            # triggered, still capturing
    assert inst.execute("FETC:ARR:VOLT? (@2)") == "" and "-230" in drain(inst)[0]
    coupling.progress = "complete"
    assert inst.execute("STAT:OPER:COND? (@2)") == "0"
    assert inst.execute("FETC:ARR:VOLT? (@2)") == "1.0,2.0,3.0"
    assert inst.execute("FETC:ARR:CURR? (@2)") == "0.1,0.2,0.3"
    inst.execute("FORM REAL")
    block = inst.execute("FETC:ARR:VOLT? (@2)")
    assert isinstance(block, bytes) and block[:1] == b"#"
    digits = int(chr(block[1]))
    length = int(block[2:2 + digits])
    assert length == 12
    assert struct.unpack(">3f", block[2 + digits:2 + digits + length]) == (1.0, 2.0, 3.0)


def test_bus_trigger_goes_to_the_coupling_which_decides_completion():
    coupling = FakeDynamic(progress="waiting")
    inst = instrument(coupling=coupling)
    inst.execute("INIT:ACQ (@2)")
    inst.execute("TRIG:ACQ (@2)")
    assert coupling.triggers == [2] and inst.execute("STAT:OPER:COND? (@2)") == "0"
    inst.execute("TRIG:ACQ (@2)")                                 # no longer armed
    assert any(e.startswith("-230") for e in drain(inst))


def test_abort_and_a_measurement_cancel_the_capture():
    coupling = FakeDynamic()
    inst = instrument(coupling=coupling)
    inst.execute("INIT:ACQ (@2)")
    inst.execute("ABOR:ACQ (@2)")
    assert coupling.aborts == [2] and inst.execute("STAT:OPER:COND? (@2)") == "0"
    inst.execute("INIT:ACQ (@2)")
    inst.execute("MEAS:VOLT? (@2)")
    assert coupling.aborts == [2, 2] and inst.execute("STAT:OPER:COND? (@2)") == "0"


def test_coupling_errors_become_scpi_errors_and_never_data():
    coupling = FakeDynamic(fail_arm=True)
    inst = instrument(coupling=coupling)
    inst.execute("INIT:ACQ (@2)")
    assert inst.execute("STAT:OPER:COND? (@2)") == "0" and any("unsupported trigger" in e for e in drain(inst))
    coupling.fail_arm = False
    inst.execute("INIT:ACQ (@2)")
    coupling.fail_state = True
    assert inst.execute("STAT:OPER:COND? (@2)") == "0"              # the capture is aborted, bits cleared
    assert any("history full" in e for e in drain(inst))
    coupling.fail_state = False
    coupling.progress = "complete"
    inst.execute("INIT:ACQ (@2)")
    coupling.fail_fetch = True
    inst.execute("STAT:OPER:COND? (@2)")
    assert inst.execute("FETC:ARR:CURR? (@2)") == "" and any("no waveform" in e for e in drain(inst))


def test_uncoupled_channels_keep_the_legacy_digitizer():
    coupling = FakeDynamic()
    inst = instrument({1: "N6775A", 2: "N6791A", 3: "N6791A"}, coupling)
    inst.execute("SENS:SWE:POIN 2,(@3)")
    inst.execute("INIT:ACQ (@3)")
    inst.execute("TRIG:ACQ (@3)")
    assert coupling.armed == [] and coupling.triggers == []
    assert inst.execute("FETC:ARR:VOLT? (@3)") == "0.0,0.0"


def test_removing_the_coupling_restores_everything():
    coupling = FakeDynamic()
    inst = instrument(coupling=coupling)
    inst.set_coupling(None)
    inst.execute("VOLT 4,(@1)")
    assert len(coupling.changes) == 1
    inst.execute("INIT:ACQ (@2)")
    inst.execute("TRIG:ACQ (@2)")
    assert inst.execute("STAT:OPER:COND? (@2)") == "0" and coupling.armed == []
