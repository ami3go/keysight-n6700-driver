"""Runs the protection trip HIL checks against a simulated instrument that can trip.

The simulator itself does not model trips, so this adds them as the manuals
describe. It proves that the checks pass on a well-behaved instrument and that
they catch one whose output comes back after the clear. It proves nothing about
a real N6700.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.types import QuesBit
from tests.hardware import test_hardware_protection_trip as hil

PS, LOAD = 1, 2


class _Trips:
    """OVP, OCP and coupled trips on top of ``SimN6700Instrument``."""

    def __init__(self, sim: Any, *, enabled: bool = True, clear_switches_on: bool = False) -> None:
        self.sim = sim
        self.enabled = enabled
        self.clear_switches_on = clear_switches_on
        self.coupled = False
        self.sent: list[str] = []
        self._execute = sim.execute
        sim.execute = self.execute

    def _faults(self, channel: int) -> int:
        supply, load = self.sim.channels[PS], self.sim.channels[LOAD]
        if not self.enabled or channel != PS or not supply.enabled or supply.protection_active:
            return 0
        fault = QuesBit.OV if supply.voltage > supply.ovp else QuesBit(0)
        if supply.ocp and load.enabled and load.load_current > supply.current_limit:
            fault |= QuesBit.OC
        return int(fault)

    def _trip(self, channel: int, bits: int) -> None:
        state = self.sim.channels[channel]
        state.protection_active = True
        state.questionable_status |= bits

    def execute(self, command: str) -> Any:
        self.sent.append(command)
        if command == "OUTP:PROT:COUP?":
            return "1" if self.coupled else "0"
        if command.startswith("OUTP:PROT:COUP "):
            self.coupled = command.endswith("ON")
            return None
        reply = self._execute(command)
        if command.startswith("OUTP:PROT:CLE") and self.clear_switches_on:
            self.sim.channels[int(command[-2])].enabled = True
        fault = self._faults(PS)
        if fault:
            self._trip(PS, fault)
            if self.coupled and self.sim.channels[LOAD].enabled:
                self._trip(LOAD, int(QuesBit.PROT))
        return reply


@pytest.fixture(autouse=True)
def _short_times(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hil, "TRIP_TIMEOUT_S", 0.1)
    monkeypatch.setattr(hil, "WATCH_S", 0.05)


@pytest.fixture
def drv() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(
        models={PS: "N6775A", LOAD: "N6791A"}, mainframe_model="N6700C"
    )
    try:
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


def _sim(drv: N6700) -> Any:
    return drv._session(None).transport.instrument  # type: ignore[attr-defined]


@pytest.mark.parametrize("check", ["check_ovp", "check_coupled_load_trip", "check_ocp"])
def test_checks_pass_and_leave_a_safe_bench(drv: N6700, check: str) -> None:
    sim = _sim(drv)
    sim.channels[PS].ovp = 22.0
    trips = _Trips(sim)
    bench = hil.ProtectionBench(drv, PS, LOAD)
    bench.prepare()
    getattr(bench, check)()
    clear = next(i for i, c in enumerate(trips.sent) if c == f"OUTP:PROT:CLE (@{PS})")
    assert bench.close() == []

    tripped = next(e for e in bench.log if e["step"] == "tripped")
    assert tripped["channel"] == PS and tripped["outp_while_tripped"] is True
    last_switch = [c for c in trips.sent[:clear] if c.startswith("OUTP O") and f"(@{PS})" in c][-1]
    assert last_switch == f"OUTP OFF,(@{PS})"
    supply = sim.channels[PS]
    assert supply.ovp == 22.0 and supply.ocp is False and trips.coupled is False
    assert supply.voltage == supply.min_voltage
    assert not any(state.enabled or state.protection_active for state in sim.channels.values())


@pytest.mark.parametrize("check", ["check_ovp", "check_coupled_load_trip", "check_ocp"])
def test_an_output_that_comes_back_is_caught_and_switched_off(drv: N6700, check: str) -> None:
    sim = _sim(drv)
    _Trips(sim, clear_switches_on=True)
    bench = hil.ProtectionBench(drv, PS, LOAD)
    bench.prepare()
    with pytest.raises(AssertionError, match="CAME BACK ON"):
        getattr(bench, check)()
    assert not any(state.enabled for state in sim.channels.values())
    bench.close()


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ("check_ovp", "channel 1 OV trip did not happen"),
        ("check_coupled_load_trip", "channel 1 OV trip did not happen"),
        ("check_ocp", "channel 1 OC trip did not happen"),
    ],
)
def test_a_missing_trip_fails_and_ends_off(drv: N6700, check: str, message: str) -> None:
    sim = _sim(drv)
    _Trips(sim, enabled=False)
    bench = hil.ProtectionBench(drv, PS, LOAD)
    bench.prepare()
    with pytest.raises(pytest.fail.Exception, match=message):
        getattr(bench, check)()
    assert bench.close() == []
    assert not any(state.enabled for state in sim.channels.values())


@pytest.mark.parametrize("live", [PS, LOAD])
def test_a_live_channel_is_refused_without_a_write(drv: N6700, live: int) -> None:
    sim = _sim(drv)
    sim.channels[live].enabled = True
    trips = _Trips(sim)
    bench = hil.ProtectionBench(drv, PS, LOAD)
    with pytest.raises(pytest.fail.Exception, match=f"channel {live} is not OFF"):
        bench.prepare()
    assert bench.close() == []
    assert all("?" in command for command in trips.sent)
    assert sim.channels[live].enabled


def test_a_trip_left_by_a_failure_is_reported_and_not_cleared(drv: N6700) -> None:
    sim = _sim(drv)
    trips = _Trips(sim)
    bench = hil.ProtectionBench(drv, PS)
    bench.prepare()
    bench.supply_on()
    drv.power_supply(PS).set_ovp(hil.OVP_TRIP_V)
    problems = bench.close()
    assert len(problems) == 1 and "still tripped" in problems[0]
    assert not any(c.startswith("OUTP:PROT:CLE") for c in trips.sent)
    assert sim.channels[PS].enabled is False


def test_environment_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENABLED", "PS_CHANNEL", "LOAD_CHANNEL", "CONFIRM"):
        monkeypatch.delenv(f"N6700_HIL_PROTECTION_{name}", raising=False)
    with pytest.raises(pytest.skip.Exception):
        hil._channels_from_environment()
    monkeypatch.setenv("N6700_HIL_PROTECTION_ENABLED", "true")
    with pytest.raises(pytest.fail.Exception, match="PS_CHANNEL"):
        hil._channels_from_environment()
    monkeypatch.setenv("N6700_HIL_PROTECTION_PS_CHANNEL", "1")
    monkeypatch.setenv("N6700_HIL_PROTECTION_CONFIRM", "yes")
    with pytest.raises(pytest.fail.Exception, match=hil.CONFIRM_PHRASE):
        hil._channels_from_environment()
    monkeypatch.setenv("N6700_HIL_PROTECTION_CONFIRM", hil.CONFIRM_PHRASE)
    assert hil._channels_from_environment() == (1, None)
