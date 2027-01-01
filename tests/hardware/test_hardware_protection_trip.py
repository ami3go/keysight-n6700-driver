"""Guarded protection trip/clear HIL: does an output stay OFF after the clear?

``OUTP:PROT:CLE`` restores the output "to the state it was in before the fault
condition occurred" (N6705 Programmer's Reference, ``OUTPut:PROTection:CLEar``).
``clear_protection()`` relies on an ``OUTP OFF`` sent while the channel is
tripped to change that state. The manuals do not confirm it, so every check
here ends by watching the output for ``WATCH_S`` after the clear and switches
everything off at once if it comes back.

Checks:

1. OVP trip on the supply, by lowering the OVP level below the output voltage.
2. Coupled trip on the load (``OUTP:PROT:COUP ON``): the supply trip must
   disable the load input and set its PROT bit. An N679xA's own over-voltage
   and over-power trips are fixed at 110 % of its rating, and its fixed
   over-current trip lies above the programmable range, so none of them can be
   provoked at a harmless level.
3. OCP trip on the supply, by sinking more than its current limit. This one
   needs the supply output wired to the load input.

Levels are fixed here and reviewed, not supplied by the caller: 5 V and a 0.2 A
limit. Nothing but the load channel may be connected to the supply.

Side effects: the supply is left at its minimum voltage with a 0.2 A limit, the
load in CC mode at 0.05 A. OVP, OCP and protection coupling are restored. A trip
that is still latched after a failure is left latched, because clearing it is
what this test does not trust yet.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.types import QuesBit

RESULTS_DIR = Path(__file__).resolve().parent.parent.parent / "results" / "hardware_protection_trip"
CONFIRM_PHRASE = "TRIP_REVIEWED_PROTECTION"
LOAD_MODELS = {"N6791A", "N6792A"}

VOLTAGE_V = 5.0
CURRENT_LIMIT_A = 0.2
OVP_NORMAL_V = 10.0
OVP_TRIP_V = 3.0
LOAD_IDLE_A = 0.05
LOAD_TRIP_A = 0.4
# Terminals below this count as off; the supply has no other source connected.
OFF_V = 0.5

TRIP_TIMEOUT_S = 2.0
SETTLE_TIMEOUT_S = 5.0
WATCH_S = 1.0


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


class ProtectionBench:
    """One supply and optionally one load, with a recorded log of every reading."""

    def __init__(self, drv: N6700, ps_channel: int, load_channel: int | None = None) -> None:
        self.drv = drv
        self.ps_channel = ps_channel
        self.load_channel = load_channel
        self.log: list[dict[str, Any]] = []
        self._restore: list[tuple[str, Callable[[], None]]] = []
        self._touched = False

    # -- helpers --------------------------------------------------------------

    def note(self, step: str, **values: Any) -> None:
        self.log.append({"t": round(time.monotonic(), 3), "step": step, **values})

    def _wait(self, what: str, condition: Callable[[], bool], timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while not condition():
            if time.monotonic() >= deadline:
                pytest.fail(f"{what} did not happen within {timeout_s:g} s")
            time.sleep(0.02)

    def _enabled(self, channel: int) -> bool | None:
        return self.drv.channel(channel).get_status_snapshot().output_or_input_enabled

    def _coupling(self) -> bool:
        return float(self.drv.query_scpi("OUTP:PROT:COUP?")) != 0

    def _set_coupling(self, enabled: bool) -> None:
        self.drv.write_scpi(f"OUTP:PROT:COUP {'ON' if enabled else 'OFF'}")
        self.drv.check_errors()
        assert self._coupling() is enabled, "protection coupling did not read back"

    # -- setup and teardown ---------------------------------------------------

    def prepare(self) -> None:
        """Refuse an unexpected bench before the first write, then set safe levels."""
        drv = self.drv
        modules = drv.discover_modules()
        supply_caps = modules.get(self.ps_channel)
        if supply_caps is None or supply_caps.module_type != "power_supply":
            pytest.fail(f"channel {self.ps_channel} is not a power supply: {supply_caps}")
        if self.load_channel is not None:
            load_caps = modules.get(self.load_channel)
            if load_caps is None or load_caps.model not in LOAD_MODELS:
                pytest.fail(f"channel {self.load_channel} is not an N679xA load: {load_caps}")
        if any(len(members) > 1 for members in drv.channel_groups().values()):
            pytest.fail("paralleled output groups are defined; this check is for single channels")
        for channel in modules:
            if self._enabled(channel) is not False:
                pytest.fail(f"channel {channel} is not OFF; refusing to touch anything")
            status = drv.channel(channel).get_protection_status()
            if status.tripped:
                pytest.fail(f"channel {channel} is already tripped ({status.raw!r})")
        errors = drv.drain_errors()
        if errors:
            pytest.fail(f"the SCPI error queue was not empty: {errors}")
        terminal_v = drv.measure_dc_voltage(self.ps_channel)
        if abs(terminal_v) > OFF_V:
            pytest.fail(f"supply terminals read {terminal_v:g} V while OFF; is a source connected?")

        supply = drv.power_supply(self.ps_channel)
        ovp, ocp, coupling = supply.get_ovp(), supply.get_ocp(), self._coupling()
        self.note("before", ovp_v=ovp, ocp=ocp, coupling=coupling)
        self._restore = [
            ("OVP", lambda: supply.set_ovp(ovp)),
            ("OCP", lambda: supply.set_ocp(ocp)),
            ("protection coupling", lambda: self._set_coupling(coupling)),
        ]
        self._touched = True
        if coupling:
            self._set_coupling(False)
        supply.set_ocp(False)
        supply.set_ovp(OVP_NORMAL_V)
        supply.set_current_limit(CURRENT_LIMIT_A)
        supply.set_voltage_setpoint(VOLTAGE_V)
        if self.load_channel is not None:
            load = drv.load(self.load_channel)
            load.set_load_mode("cc")
            load.set_load_current(LOAD_IDLE_A)

    def close(self) -> list[str]:
        """Switch everything off first, then tidy up; returns what went wrong."""
        if not self._touched:
            return []
        drv = self.drv
        problems: list[str] = []

        def attempt(name: str, action: Callable[[], Any]) -> None:
            try:
                action()
            except Exception as exc:
                problems.append(f"{name}: {type(exc).__name__}: {exc}")

        def all_off() -> None:
            result = drv.shutdown_all()
            assert result.success, result

        def minimum_voltage() -> None:
            lowest = float(drv.query_scpi(f"VOLT? MIN,(@{self.ps_channel})"))
            drv.power_supply(self.ps_channel).set_voltage_setpoint(lowest)

        def no_trip_left() -> None:
            for channel in drv.list_channels():
                status = drv.channel(channel).get_protection_status()
                self.note("final", channel=channel, status=status.raw_status, on=self._enabled(channel))
                assert self._enabled(channel) is False, f"channel {channel} is not OFF"
                assert not status.tripped, (
                    f"channel {channel} is still tripped ({status.raw!r}) and was left latched; "
                    "disconnect the DUT before clearing it"
                )

        attempt("shutdown", all_off)
        attempt("error queue", lambda: self.note("errors", drained=[str(e) for e in drv.drain_errors()]))
        attempt("minimum voltage", minimum_voltage)
        for name, action in self._restore:
            attempt(name, action)
        attempt("final state", no_trip_left)
        return problems

    # -- steps ----------------------------------------------------------------

    def supply_on(self) -> None:
        self.drv.power_supply(self.ps_channel).output_on()
        measured = self.drv.wait_for_voltage_in_range(
            self.ps_channel, VOLTAGE_V * 0.95, VOLTAGE_V * 1.05, timeout_s=SETTLE_TIMEOUT_S
        )
        status = self.drv.channel(self.ps_channel).get_protection_status()
        self.note("supply on", measured_v=float(measured), status=status.raw_status)
        assert not status.tripped, f"the supply tripped before the test did it: {status.raw!r}"

    def expect_trip(self, channel: int, bit: QuesBit) -> None:
        """The bit appears, the output is really off, and ``OUTP?`` is recorded."""
        item = self.drv.channel(channel)
        self._wait(
            f"channel {channel} {bit.name} trip",
            lambda: bool(item.get_protection_status().raw & bit),
            TRIP_TIMEOUT_S,
        )
        # Not asserted: the manuals do not say what OUTP? reads while tripped.
        # If it is 0, clear_protection(restore_output=True) never restores.
        self.note(
            "tripped", channel=channel, bit=bit.name,
            status=item.get_protection_status().raw_status, outp_while_tripped=self._enabled(channel),
        )
        if channel == self.ps_channel:
            self._wait(
                f"channel {channel} voltage below {OFF_V:g} V",
                lambda: self.drv.measure_dc_voltage(channel) < OFF_V,
                SETTLE_TIMEOUT_S,
            )

    def clear_and_watch(self, channel: int, bit: QuesBit) -> None:
        """The trip is latched, the clear removes it, and the output stays OFF."""
        item = self.drv.channel(channel)
        assert item.get_protection_status().raw & bit, "the trip did not stay latched"
        result = item.clear_protection()
        try:
            assert not result.protection_after.tripped
            assert result.restored_output is False
            highest_v = 0.0
            deadline = time.monotonic() + WATCH_S
            while True:
                assert self._enabled(channel) is False, (
                    f"channel {channel} CAME BACK ON after OUTP OFF and OUTP:PROT:CLE"
                )
                if channel == self.ps_channel:
                    measured = self.drv.measure_dc_voltage(channel)
                    highest_v = max(highest_v, measured)
                    assert measured < OFF_V, (
                        f"channel {channel} reads OFF but its output is at {measured:g} V after the clear"
                    )
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            assert not item.get_protection_status().tripped
        except BaseException:
            self.drv.shutdown_all()
            raise
        self.note("cleared", channel=channel, stayed_off_s=WATCH_S, highest_v=highest_v)

    # -- checks ---------------------------------------------------------------

    def check_ovp(self) -> None:
        supply = self.drv.power_supply(self.ps_channel)
        self.supply_on()
        supply.set_ovp(OVP_TRIP_V)
        self.expect_trip(self.ps_channel, QuesBit.OV)
        supply.set_ovp(OVP_NORMAL_V)
        self.clear_and_watch(self.ps_channel, QuesBit.OV)
        self.drv.check_errors()

    def check_coupled_load_trip(self) -> None:
        assert self.load_channel is not None
        supply, load = self.drv.power_supply(self.ps_channel), self.drv.load(self.load_channel)
        self._set_coupling(True)
        load.input_on()
        self.supply_on()
        assert not load.get_protection_status().tripped
        supply.set_ovp(OVP_TRIP_V)
        self.expect_trip(self.ps_channel, QuesBit.OV)
        self.expect_trip(self.load_channel, QuesBit.PROT)
        # Remove both causes: the level and the coupled signal.
        supply.set_ovp(OVP_NORMAL_V)
        self._set_coupling(False)
        self.clear_and_watch(self.ps_channel, QuesBit.OV)
        self.clear_and_watch(self.load_channel, QuesBit.PROT)
        self.drv.check_errors()

    def check_ocp(self) -> None:
        assert self.load_channel is not None
        supply, load = self.drv.power_supply(self.ps_channel), self.drv.load(self.load_channel)
        supply.set_ocp(True)
        self.supply_on()
        load.input_on()
        time.sleep(0.2)
        sunk = self.drv.measure_dc_current(self.load_channel)
        self.note("load on", sunk_a=sunk)
        assert sunk == pytest.approx(LOAD_IDLE_A, abs=0.02), (
            f"the load sinks {sunk:g} A, not {LOAD_IDLE_A:g} A; is the supply wired to it?"
        )
        load.set_load_current(LOAD_TRIP_A)
        self.expect_trip(self.ps_channel, QuesBit.OC)
        load.input_off()
        load.set_load_current(LOAD_IDLE_A)
        self.clear_and_watch(self.ps_channel, QuesBit.OC)
        self.drv.check_errors()


def _channels_from_environment() -> tuple[int, int | None]:
    if not _truthy(os.environ.get("N6700_HIL_PROTECTION_ENABLED")):
        pytest.skip("set N6700_HIL_PROTECTION_ENABLED=true to run the protection trip checks")
    ps_raw = os.environ.get("N6700_HIL_PROTECTION_PS_CHANNEL")
    load_raw = os.environ.get("N6700_HIL_PROTECTION_LOAD_CHANNEL")
    if not ps_raw:
        pytest.fail("N6700_HIL_PROTECTION_ENABLED=true requires N6700_HIL_PROTECTION_PS_CHANNEL")
    if os.environ.get("N6700_HIL_PROTECTION_CONFIRM") != CONFIRM_PHRASE:
        pytest.fail(
            f"set N6700_HIL_PROTECTION_CONFIRM={CONFIRM_PHRASE} after checking that no DUT is connected"
        )
    return int(ps_raw), int(load_raw) if load_raw else None


@pytest.fixture
def needs_load() -> None:
    """Skips before ``bench`` writes anything; list it before ``bench``."""
    if _channels_from_environment()[1] is None:
        pytest.skip("set N6700_HIL_PROTECTION_LOAD_CHANNEL to run the checks with a load")


@pytest.fixture
def needs_wiring(needs_load: None) -> None:
    if not _truthy(os.environ.get("N6700_HIL_PROTECTION_LOAD_WIRED")):
        pytest.skip("needs the supply wired to the load and N6700_HIL_PROTECTION_LOAD_WIRED=yes")


@pytest.fixture
def bench(hardware_driver: N6700, request: pytest.FixtureRequest) -> Iterator[ProtectionBench]:
    ps_channel, load_channel = _channels_from_environment()
    item = ProtectionBench(hardware_driver, ps_channel, load_channel)
    problems: list[str] = []
    try:
        item.prepare()
        yield item
    finally:
        problems = item.close()
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        report = {"check": request.node.name, "log": item.log, "teardown_problems": problems}
        (RESULTS_DIR / f"{stamp}_{request.node.name}.json").write_text(json.dumps(report, indent=2))
    assert not problems, problems


@pytest.mark.hardware
def test_ovp_trip_then_clear_stays_off(bench: ProtectionBench) -> None:
    bench.check_ovp()


@pytest.mark.hardware
def test_coupled_trip_disables_the_load_and_clears(needs_load: None, bench: ProtectionBench) -> None:
    bench.check_coupled_load_trip()


@pytest.mark.hardware
def test_ocp_trip_then_clear_stays_off(needs_wiring: None, bench: ProtectionBench) -> None:
    bench.check_ocp()
