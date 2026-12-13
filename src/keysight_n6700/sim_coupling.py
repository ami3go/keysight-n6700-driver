"""Optional measurement coupling for the virtual N6700 simulator.

A coupling lets an external model (for example a DUT between a source channel and an
electronic-load channel) supply the *measured* values of one source channel and one load
channel, instead of the simulator's built-in approximations (a fixed 10 ohm internal load on
sources; programmed values echoed back on loads). This module knows nothing about any DUT
model: it defines the typed snapshots a coupling receives and the reading it returns.

Fail-closed rule: a coupling that cannot represent the programmed state raises
``CouplingError``; the simulator then reports SCPI error -221 and returns no value rather
than inventing a plausible number. Only MEAS/FETC of the two coupled channels are affected;
setpoint queries, status and all other channels behave as before.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class CouplingError(ValueError):
    """The coupled model cannot represent the programmed instrument state."""


@dataclass(frozen=True)
class ChannelSnapshot:
    """Programmed (not measured) state of one channel at the moment of a measurement."""

    channel: int
    model: str
    enabled: bool
    protection_active: bool
    voltage_setpoint_v: float = 0.0
    current_limit_a: float = 0.0
    # Load channels: "CURR", "VOLT", "RES" or "POW" and the programmed level of each.
    load_mode: str = ""
    load_current_a: float = 0.0
    load_voltage_v: float = 0.0
    load_resistance_ohm: float = 0.0
    load_power_w: float = 0.0


@dataclass(frozen=True)
class CoupledMeasurement:
    """Measured values for the coupled source and load channel (zeros when not conducting)."""

    source_voltage_v: float
    source_current_a: float
    load_voltage_v: float
    load_current_a: float
    load_power_w: float


@runtime_checkable
class MeasurementCoupling(Protocol):
    source_channel: int
    load_channel: int

    def measure(self, source: ChannelSnapshot, load: ChannelSnapshot) -> CoupledMeasurement:
        """Return the measured values, or raise ``CouplingError``."""
