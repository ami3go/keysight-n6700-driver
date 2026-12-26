"""Optional measurement coupling for the virtual N6700 (MEAS/FETC only)."""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from keysight_n6700.sim_coupling import (
    ChannelSnapshot,
    CoupledMeasurement,
    CouplingError,
    MeasurementCoupling,
)
from keysight_n6700.simulator import SimN6700Instrument


@dataclass
class ResistorCoupling:
    """A trivial coupled model: a resistor between the source and an ideal CC/CR sink."""

    source_channel: int = 1
    load_channel: int = 2
    ohms: float = 10.0
    calls: int = 0

    def measure(self, source: ChannelSnapshot, load: ChannelSnapshot) -> CoupledMeasurement:
        self.calls += 1
        if load.enabled and load.load_mode not in ("CURR", "RES"):
            raise CouplingError("only CC and CR loads are supported")
        v = source.voltage_setpoint_v if source.enabled else 0.0
        i = v / self.ohms if source.enabled else 0.0
        vload = v * 0.5
        iload = load.load_current_a if (load.enabled and load.load_mode == "CURR") else 0.0
        return CoupledMeasurement(v, i, vload, iload, vload * iload)


def instrument(models=None):
    return SimN6700Instrument(models or {1: "N6775A", 2: "N6791A"}, mainframe_model="N6700C")


def setup(inst, *, source_on=True, load_on=True):
    inst.execute("VOLT 12,(@1)")
    inst.execute("CURR 3,(@1)")
    inst.execute("CURR 1.5,(@2)")
    if source_on:
        inst.execute("OUTP ON,(@1)")
    if load_on:
        inst.execute("OUTP ON,(@2)")


def drain(inst):
    errors = []
    while True:
        reply = inst.execute("SYST:ERR?")
        if reply.startswith("0,"):
            return errors
        errors.append(reply)


def test_without_a_coupling_measurements_are_unchanged():
    inst = instrument()
    setup(inst)
    assert inst.execute("MEAS:VOLT? (@1)") == "12.0"
    assert inst.execute("MEAS:CURR? (@1)") == "1.2"            # the built-in 10 ohm internal load
    assert inst.execute("MEAS:CURR? (@2)") == "1.5"            # the load echoes its programmed level
    assert inst.execute("MEAS:VOLT? (@2)") == "0.0"
    assert drain(inst) == []


def test_a_coupling_supplies_source_and_load_measurements_for_meas_and_fetch():
    inst = instrument()
    coupling = ResistorCoupling(ohms=8.0)
    inst.set_coupling(coupling)
    setup(inst)
    assert inst.execute("MEAS:VOLT? (@1)") == "12.0" and inst.execute("MEAS:CURR? (@1)") == "1.5"
    assert inst.execute("MEAS:VOLT? (@2)") == "6.0" and inst.execute("MEAS:CURR? (@2)") == "1.5"
    assert inst.execute("MEAS:POW? (@2)") == "9.0"
    assert inst.execute("FETC:CURR? (@1)") == "1.5"
    assert inst.execute("MEAS:VOLT? (@1:2)") == "12.0,6.0"      # one measurement call serves both channels
    assert drain(inst) == []
    assert isinstance(coupling, MeasurementCoupling)


def test_snapshot_carries_programmed_state_and_inactive_channels_read_zero():
    inst = instrument()
    seen: list[tuple[ChannelSnapshot, ChannelSnapshot]] = []

    class Spy(ResistorCoupling):
        def measure(self, source, load):
            seen.append((source, load))
            return super().measure(source, load)

    inst.set_coupling(Spy())
    setup(inst, source_on=False, load_on=False)
    assert inst.execute("MEAS:VOLT? (@1)") == "0.0" and inst.execute("MEAS:CURR? (@2)") == "0.0"
    source, load = seen[0]
    assert (source.channel, source.model, source.enabled) == (1, "N6775A", False)
    assert source.voltage_setpoint_v == 12.0 and source.current_limit_a == 3.0
    assert (load.channel, load.model, load.load_mode, load.load_current_a) == (2, "N6791A", "CURR", 1.5)
    inst.execute("FUNC RES,(@2)")
    inst.execute("RES 9.5,(@2)")
    inst.execute("OUTP ON,(@1)")
    inst.execute("MEAS:VOLT? (@1)")
    assert seen[-1][1].load_mode == "RES" and seen[-1][1].load_resistance_ohm == 9.5 and seen[-1][0].enabled


def test_a_coupling_error_is_a_scpi_error_and_never_an_invented_value():
    inst = instrument()
    inst.set_coupling(ResistorCoupling())
    setup(inst)
    inst.execute("FUNC POW,(@2)")
    inst.execute("OUTP ON,(@2)")                                 # the mode switch turned the input off
    assert inst.execute("MEAS:VOLT? (@1)") == ""
    assert inst.execute("MEAS:CURR? (@2)") == ""
    errors = drain(inst)
    assert len(errors) == 2 and all(e.startswith("-221") and "only CC and CR" in e for e in errors)


def test_only_the_coupled_channels_are_affected():
    inst = instrument({1: "N6775A", 2: "N6791A", 3: "N6775A"})
    inst.set_coupling(ResistorCoupling(ohms=8.0))
    inst.execute("VOLT 6,(@3)")
    inst.execute("CURR 2,(@3)")
    inst.execute("OUTP ON,(@3)")
    assert inst.execute("MEAS:CURR? (@3)") == "0.6"              # channel 3: built-in 6 V / 10 ohm
    assert inst.execute("MEAS:VOLT? (@3)") == "6.0"
    assert inst.execute("MEAS:CURR? (@3)") == "0.6"
    # a failing coupling does not break measurements that do not involve it
    inst2 = instrument({1: "N6775A", 2: "N6791A", 3: "N6775A"})
    inst2.set_coupling(ResistorCoupling())
    setup(inst2)
    inst2.execute("FUNC VOLT,(@2)")
    inst2.execute("VOLT 5,(@3)")
    inst2.execute("OUTP ON,(@3)")
    assert inst2.execute("MEAS:VOLT? (@3)") == "5.0" and drain(inst2) == []


def test_coupling_is_called_per_measurement_and_can_be_removed():
    inst = instrument()
    coupling = ResistorCoupling()
    inst.set_coupling(coupling)
    setup(inst)
    inst.execute("MEAS:VOLT? (@1)")
    inst.execute("MEAS:CURR? (@2)")
    inst.execute("VOLT? (@1)")                                  # setpoint queries never call the model
    assert coupling.calls == 2
    inst.set_coupling(None)
    assert inst.execute("MEAS:CURR? (@1)") == "1.2"


@pytest.mark.parametrize("kwargs", [
    {"source_channel": 1, "load_channel": 1}, {"source_channel": 9, "load_channel": 2},
    {"source_channel": 2, "load_channel": 1}, {"source_channel": 1, "load_channel": 3},
])
def test_set_coupling_validates_the_channels(kwargs):
    inst = instrument({1: "N6775A", 2: "N6791A", 3: "N6775A"})
    with pytest.raises(ValueError):
        inst.set_coupling(ResistorCoupling(**kwargs))


def test_set_coupling_rejects_objects_that_are_not_couplings():
    with pytest.raises(TypeError):
        instrument().set_coupling(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SimN6700Instrument({1: "N6781A", 2: "N6791A"}, mainframe_model="N6700C").set_coupling(ResistorCoupling())


def test_a_load_with_its_input_off_still_reads_the_coupled_terminal_voltage_but_no_current():
    inst = instrument()
    inst.set_coupling(ResistorCoupling())
    setup(inst, source_on=True, load_on=False)
    assert inst.execute("MEAS:VOLT? (@2)") == "6.0"          # open-circuit DUT output
    assert inst.execute("MEAS:CURR? (@2)") == "0.0"
    assert inst.execute("MEAS:POW? (@2)") == "0.0"
    inst.execute("OUTP OFF,(@1)")
    assert inst.execute("MEAS:VOLT? (@2)") == "0.0"          # an unpowered DUT shows nothing
    assert drain(inst) == []
