"""Protocol-aware no-hardware simulator for unit and conformance tests."""

from __future__ import annotations

import copy
import logging
import math
import re
import struct
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, ClassVar

from scpi_driver_core.scpi.binary_block import encode_definite_length_block
from scpi_driver_core.simulation.scripted import ScriptedScpiTransport
from scpi_driver_core.transport.models import TransportDescriptor

from .scpi import parse_channel_list
from .sim_coupling import (
    AcquisitionConfig,
    ChannelSnapshot,
    CoupledMeasurement,
    CouplingError,
    DynamicMeasurementCoupling,
    MeasurementCoupling,
)

_log = logging.getLogger(__name__)

_CHANNEL_LIST = re.compile(r"\(@([^)]*)\)")
_CHANNEL_ITEM = re.compile(r"\s*(\d+)\s*(?::\s*(\d+)\s*)?")
_ERROR_QUERIES = {"SYST:ERR?", "SYSTEM:ERROR?"}
_GROUPED_COUNT_MODES = frozenset({"physical", "groups"})
_GROUP_CATALOG = {"SYST:GRO:CAT?", "SYSTEM:GROUP:CATALOG?"}
_GROUP_DEFINE = {"SYST:GRO:DEF", "SYSTEM:GROUP:DEFINE"}
_GROUP_DELETE = {"SYST:GRO:DEL", "SYSTEM:GROUP:DELETE"}
_GROUP_DELETE_ALL = {"SYST:GRO:DEL:ALL", "SYSTEM:GROUP:DELETE:ALL"}
_REBOOT = {"SYST:REB", "SYSTEM:REBOOT"}

#: Repeat counts and slew rates report INFinity as 9.9E37.
_INFINITE = 9.9e37
_UNHANDLED = object()
_SHAPE_KEYWORDS = {
    "STEP": "STEP", "RAMP": "RAMP", "STA": "STA", "SIN": "SIN", "PULS": "PULS",
    "TRAP": "TRAP", "EXP": "EXP", "UDEF": "UDEF", "CDW": "CDW", "SEQ": "SEQ", "NONE": "NONE",
}
# Power-on parameter defaults that differ from 0 (Programmer's Reference).
_ARB_DEFAULTS = {
    "SIN:FREQ": (1.0,), "STA:NST": (10.0,), "EXP:TCON": (1.0,), "EXP:TIM": (1.0,),
    "RAMP:RTIM": (1.0,), "PULS:TOP:TIM": (1.0,), "STA:TIM": (1.0,), "TRAP:RTIM": (1.0,),
    "TRAP:TOP:TIM": (1.0,), "TRAP:FTIM": (1.0,), "UDEF:DWEL": (0.001,), "CDW:DWEL": (0.001,),
}


class _RejectedMessageError(Exception):
    """A SCPI error that rejects the whole program message; never leaves ``execute``."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(code, message)
        self.code = code
        self.message = message


def _number(raw: str) -> float:
    try:
        return float(raw)
    except ValueError:
        raise _RejectedMessageError(-222, f"Data out of range: {raw}") from None


def _integer(raw: str) -> int:
    value = _number(raw)
    if not math.isfinite(value):
        raise _RejectedMessageError(-222, f"Data out of range: {raw}")
    return int(value)


def _require_arguments(arguments: tuple[str, ...], count: int = 1) -> None:
    if len(arguments) < count:
        raise _RejectedMessageError(-109, "Missing parameter")


def _validated_models(models: dict[int, str]) -> dict[int, str]:
    """Return ``models`` in channel order; module slots are numbered without gaps."""
    if (
        any(type(channel) is not int for channel in models)
        or sorted(models) != list(range(1, len(models) + 1))
        or len(models) > 4
    ):
        raise ValueError(
            f"models must map contiguous integer channels 1..N (N <= 4), got {list(models)}"
        )
    return dict(sorted(models.items()))


def _validated_groups(
    groups: Iterable[Iterable[int]] | None, channels: dict[int, _ChannelState]
) -> tuple[tuple[int, ...], ...]:
    """Power-on groups: two or more installed, identical, non-SMU channels; none shared."""
    result: list[tuple[int, ...]] = []
    seen: set[int] = set()
    for raw in groups or ():
        group = tuple(sorted(raw))
        if (
            len(group) < 2
            or len(set(group)) != len(group)
            or any(type(channel) is not int or channel not in channels for channel in group)
        ):
            raise ValueError(f"a group needs two or more installed channels, got {raw!r}")
        if seen & set(group):
            raise ValueError(f"channel groups must not share a channel, got {raw!r}")
        error = _group_definition_error(group, channels)
        if error is not None:
            raise ValueError(f"group {raw!r} cannot be defined: {error[1]}")
        seen |= set(group)
        result.append(group)
    return tuple(sorted(result))


def _group_definition_error(
    group: tuple[int, ...], channels: dict[int, _ChannelState]
) -> tuple[int, str] | None:
    states = [channels[channel] for channel in group]
    # Output grouping does not apply to N678xA SMUs (N6705 Programmer's
    # Reference, SYST:GRO:DEF note). The manual names no error code for it;
    # +310 is the documented "not supported by this model" error.
    if any(state.is_smu for state in states):
        return 310, "The command is not supported by this model"
    if len({(state.model, state.option) for state in states}) != 1:
        return 311, "This group of channel has non-identical features"
    return None


def _new_sequence_step(shape: str = "PULS") -> dict[str, Any]:
    return {"shape": shape, "pacing": "DWEL", "count": 1.0, "params": {}}


def _count(raw: str) -> float:
    value = raw.strip().upper()
    return _INFINITE if value in {"INF", "INFINITY", "MAX"} else _integer(raw.strip())


def _shape_keyword(raw: str) -> str | None:
    value = raw.strip().upper()
    return next((short for prefix, short in _SHAPE_KEYWORDS.items() if value.startswith(prefix)), None)


@dataclass
class _ChannelState:
    model: str
    serial: str
    option: str = ""
    enabled: bool = False
    voltage: float = 0.0
    current: float = 0.0
    current_limit: float = 1.0
    voltage_limit: float = 20.0
    voltage_range: float = 20.0
    current_range: float = 1.0
    min_voltage: float = 0.0
    max_voltage: float = 20.0
    min_current: float = 0.0
    max_current: float = 5.0
    # Immutable-in-practice model rating; distinct from programmable POW:RANG.
    rated_power_w: float | None = None
    ovp: float = 20.0
    remote_ovp: float = 20.0
    ocp: bool = False
    ocp_delay_s: float = 0.02
    output_rise_delay_s: float = 0.0
    output_fall_delay_s: float = 0.0
    smu_mode: str = "VOLT"
    smu_off_mode: str = "HIGHZ"
    load_mode: str = "CC"
    load_current: float = 0.0
    load_voltage: float = 0.0
    load_resistance: float = 1.0
    load_power: float = 0.0
    resistance: float = 100.0
    power: float = 10.0
    load_current_limit: float = 1.0
    protection_active: bool = False
    questionable_status: int = 0
    operation_condition: int = 0
    # STAT:OPER:PTR filter (preset 127) and the latched, read-to-clear event register.
    operation_ptr: int = 127
    operation_event: int = 0
    sweep_points: int = 1024
    sweep_interval_s: float = 20.48e-6
    measure_voltage_enabled: bool = False
    measure_current_enabled: bool = False
    sweep_offset_points: int = 0
    # TRIG:ACQ settings (stored; only a dynamic coupling acts on them).
    trigger_acq_source: str = "BUS"
    trigger_acq_volt_level: float = 0.0
    trigger_acq_curr_level: float = 0.0
    trigger_acq_volt_slope: str = "POS"
    trigger_acq_curr_slope: str = "POS"
    sweep_resolution: str = "RES20"
    acquisition_state: str = "idle"
    acquisition_generation: int = 0
    completed_generation: int | None = None
    voltage_slew_v_per_s: float = 9.9e37
    current_slew_a_per_s: float = 9.9e37
    voltage_mode: str = "FIX"
    current_mode: str = "FIX"
    # N679xA loads also run resistance/power LIST and ARB profiles.
    resistance_mode: str = "FIX"
    power_mode: str = "FIX"
    voltage_triggered: float = 0.0
    current_triggered: float = 0.0
    resistance_triggered: float = 0.0
    power_triggered: float = 0.0
    resistance_range: float = 8000.0
    power_range: float = 102.0
    # N679xA VOLT:INH:VON: the load does not sink below this input voltage.
    voltage_on_level: float = 0.01
    step_trigger_output: bool = False
    voltage_list: tuple[float, ...] = (0.0,)
    current_list: tuple[float, ...] = (1.0,)
    resistance_list: tuple[float, ...] = (1.0,)
    power_list: tuple[float, ...] = (1.0,)
    dwell_list: tuple[float, ...] = (0.001,)
    list_bost: tuple[float, ...] = (0.0,)
    list_eost: tuple[float, ...] = (0.0,)
    list_count: float = 1
    list_step: str = "AUTO"
    list_terminate_last: bool = False
    arb_type: str = "VOLT"
    arb_shape: str = "NONE"
    # "<VOLT|CURR>:<suffix>" -> values, e.g. "VOLT:UDEF:LEV" or "CURR:RAMP:RTIM".
    arb_values: dict[str, tuple[float, ...]] = field(default_factory=dict)
    arb_count: float = 1
    arb_terminate_last: bool = False
    sequence_steps: list[dict[str, Any]] = field(default_factory=lambda: [_new_sequence_step()])
    sequence_count: float = 1
    sequence_terminate_last: bool = False
    transient_trigger_source: str = "BUS"
    arb_trigger_source: str = "BUS"
    transient_state: str = "idle"
    transient_generation: int = 0
    transient_initial_voltage: float = 0.0
    transient_initial_current: float = 1.0
    transient_active_quantity: str = "VOLT"
    transient_step_once: bool = False
    transient_continuous: bool = False
    transient_steps_left: float = 0
    transient_polls_left: int = 0
    abort_polls_left: int = 0

    @property
    def operation_status(self) -> int:
        return self.operation_condition

    @operation_status.setter
    def operation_status(self, value: int) -> None:
        self.operation_event |= value & ~self.operation_condition & self.operation_ptr
        self.operation_condition = value

    @property
    def is_smu(self) -> bool:
        return self.model in {"N6781A", "N6782A", "N6784A", "N6785A", "N6786A"}

    @property
    def is_real_load(self) -> bool:
        return self.model in {"N6791A", "N6792A"}

    @property
    def is_sim_load(self) -> bool:
        return self.model == "SIM_LOAD"


#: Output/load settings that ``*RST`` and a priority-mode switch return to their power-on values.
_OUTPUT_SETTINGS = (
    "voltage", "current", "voltage_limit", "voltage_range", "current_range", "remote_ovp",
    "ocp", "ocp_delay_s", "output_rise_delay_s", "output_fall_delay_s", "smu_mode",
    "smu_off_mode", "load_mode", "load_current", "load_voltage", "load_resistance", "load_power",
    "resistance", "power", "load_current_limit", "voltage_slew_v_per_s", "current_slew_a_per_s",
    "voltage_mode", "current_mode", "resistance_mode", "power_mode", "voltage_triggered",
    "current_triggered", "resistance_triggered", "power_triggered", "resistance_range",
    "power_range", "voltage_on_level", "step_trigger_output", "voltage_list", "current_list",
    "resistance_list", "power_list", "dwell_list", "list_bost", "list_eost", "list_count",
    "list_step", "list_terminate_last", "arb_type", "arb_shape", "arb_values", "arb_count",
    "arb_terminate_last", "sequence_steps", "sequence_count", "sequence_terminate_last",
)
#: Measurement and trigger settings that only ``*RST`` resets.
_RESET_ONLY_SETTINGS = (
    "sweep_points", "sweep_interval_s", "sweep_offset_points", "sweep_resolution",
    "transient_trigger_source", "arb_trigger_source",
)


class SimN6700Instrument:
    """Small simulator with SCPI header-path and model-applicability checks."""

    def __init__(
        self,
        models: dict[int, str] | None = None,
        *,
        mainframe_model: str = "N6705C",
        sequence_step_base: int = 0,
        channel_groups: Iterable[Iterable[int]] | None = None,
        grouped_channel_count: str = "physical",
    ) -> None:
        if sequence_step_base not in {0, 1}:
            raise ValueError("sequence_step_base must be 0 or 1")
        if grouped_channel_count not in _GROUPED_COUNT_MODES:
            raise ValueError(
                f"grouped_channel_count must be one of {sorted(_GROUPED_COUNT_MODES)}"
            )
        models = _validated_models(
            models or {1: "N6751A", 2: "N6781A", 3: "SIM_LOAD", 4: "N6731B"}
        )
        self.channels: dict[int, _ChannelState] = {}
        for channel, model in models.items():
            state = _ChannelState(model=model.upper(), serial=f"SIM{channel:04d}")
            if state.is_smu:
                state.min_voltage = -20.0
                state.max_voltage = 20.0
                state.min_current = -3.0
                state.max_current = 3.0
                state.current_limit = 3.0
                state.current_range = 3.0
            elif state.is_real_load:
                state.load_mode = "CURR"
                state.max_voltage = 60.0
                state.max_current = 20.0 if state.model == "N6791A" else 40.0
                state.load_current_limit = state.max_current
                state.voltage_range = state.max_voltage
                state.current_range = state.max_current
                state.rated_power_w = 100.0 if state.model == "N6791A" else 200.0
            elif state.model.startswith("N67"):
                # A module's electrical capability must not inherit the
                # generic simulator fixture's 50 V range.  Do not modify
                # legacy fixture defaults for unrelated N67xx modules.
                maximum_voltage = 60.0 if state.model == "N6775A" else 50.0
                state.min_voltage = 0.0
                state.max_voltage = maximum_voltage
                state.min_current = 0.0
                state.max_current = 5.0
                state.voltage_range = maximum_voltage
                state.current_range = 5.0
                state.current_limit = 5.0
                state.ovp = maximum_voltage + 5.0
            self.channels[channel] = state
        self._power_on = {
            channel: copy.deepcopy(
                {name: getattr(state, name) for name in _OUTPUT_SETTINGS + _RESET_ONLY_SETTINGS}
            )
            for channel, state in self.channels.items()
        }
        # Paralleled output groups (SYST:GRO). ``defined_groups`` is the
        # non-volatile definition that SYST:GRO:DEF/DEL change and SYST:GRO:CAT?
        # reports; ``active_groups`` is what the outputs obey, and only follows
        # the definition after SYST:REB (a definition takes effect on reboot).
        # ``channel_groups`` are groups already in effect at power-on.
        self.defined_groups = _validated_groups(channel_groups, self.channels)
        self.active_groups = self.defined_groups
        # The manuals do not say whether SYST:CHAN:COUN? counts physical
        # channels or groups once outputs are grouped: "physical" or "groups".
        self.grouped_channel_count = grouped_channel_count
        self.errors: list[tuple[int, str]] = []
        self.remote_state = "LOC"
        self.watchdog_enabled = False
        self.watchdog_delay_s = 60.0
        self.array_format = "ASC"
        self.array_border = "NORM"
        self.idn = f"KEYSIGHT TECHNOLOGIES,{mainframe_model.upper()},SIM000001,B.00.00"
        self.sequence_step_base = sequence_step_base
        # On the N6700C one TRIG:ARB:SOUR without a channel list gates every
        # ARB start; the channel-scoped form returns -108, and the IMMediate
        # default starts an ARB at INIT:TRAN (confirmed on E.02.09 hardware).
        self.mainframe_global_arb_trigger = mainframe_model.upper() == "N6700C"
        self.global_arb_trigger_source = "IMM"
        # Status polls a triggered AUTO profile stays TRAN_active; 0 completes
        # immediately on the trigger.
        self.transient_active_polls = 0
        # Status polls an aborted, initiated transient stays TRAN_active; real
        # hardware takes ~0.2 s and refuses MODE changes meanwhile (+308).
        self.abort_settle_polls = 0
        # Instrument file system for MMEM:STOR/LOAD:ARB:SEQ.
        self.files: dict[str, tuple[str, list[dict[str, Any]], float, bool]] = {}
        # Optional external model that supplies MEAS/FETC values of one source and one load channel.
        self._coupling: MeasurementCoupling | None = None
        self._dynamic_coupling: DynamicMeasurementCoupling | None = None
        self._last_snapshots: tuple[ChannelSnapshot, ChannelSnapshot] | None = None

    def set_coupling(self, coupling: MeasurementCoupling | None) -> None:
        """Attach (or remove) a measurement coupling for one source and one load channel."""
        if coupling is None:
            self._coupling = None
            self._dynamic_coupling = None
            self._last_snapshots = None
            return
        if not isinstance(coupling, MeasurementCoupling):
            raise TypeError("a coupling needs source_channel, load_channel and measure()")
        source = self.channels.get(coupling.source_channel)
        load = self.channels.get(coupling.load_channel)
        if source is None or load is None or coupling.source_channel == coupling.load_channel:
            raise ValueError("the coupling must name two different installed channels")
        if source.is_real_load or source.is_sim_load or source.is_smu:
            raise ValueError("the coupled source channel must be a power-supply module")
        if not (load.is_real_load or load.is_sim_load):
            raise ValueError("the coupled load channel must be an electronic-load module")
        self._coupling = coupling
        self._dynamic_coupling = (
            coupling if isinstance(coupling, DynamicMeasurementCoupling) else None
        )
        self._last_snapshots = None
        self._notify_coupling()

    def _notify_coupling(self) -> None:
        """Tell a dynamic coupling when the programmed state of its two channels changed."""
        coupling = self._dynamic_coupling
        if coupling is None:
            return
        snapshots = (self._snapshot(coupling.source_channel), self._snapshot(coupling.load_channel))
        if snapshots == self._last_snapshots:
            return
        self._last_snapshots = snapshots
        try:
            coupling.state_changed(*snapshots)
        except CouplingError as exc:
            self._push_error(-221, f"Settings conflict: {exc}")

    def _dynamic_channel(self, channel: int) -> DynamicMeasurementCoupling | None:
        coupling = self._dynamic_coupling
        if coupling is not None and channel in (coupling.source_channel, coupling.load_channel):
            return coupling
        return None

    def _refresh_dynamic_acquisitions(self) -> None:
        """Bring digitizer status up to date from the coupling (time passes between commands)."""
        coupling = self._dynamic_coupling
        if coupling is None:
            return
        for channel in (coupling.source_channel, coupling.load_channel):
            st = self.channels[channel]
            if st.acquisition_state not in {"waiting", "active"}:
                continue
            try:
                progress = coupling.acquisition_state(channel)
            except CouplingError as exc:
                self._push_error(-221, f"Settings conflict: {exc}")
                progress = "aborted"
            if progress == "waiting":
                st.acquisition_state = "waiting"
                st.operation_status |= 8 | 32
            elif progress == "active":
                st.acquisition_state = "active"
                st.operation_status = (st.operation_status & ~8) | 32
            elif progress == "complete":
                st.acquisition_state = "complete"
                st.completed_generation = st.acquisition_generation
                st.operation_status &= ~(8 | 32)
            else:
                st.acquisition_state = "aborted" if progress == "aborted" else "idle"
                st.completed_generation = None
                st.operation_status &= ~(8 | 32)

    def _array_values(
        self, channel: int, quantity: str, constant: float, points: int,
    ) -> tuple[float, ...] | None:
        """Fetched array: from a dynamic coupling on a coupled channel, else the legacy constant."""
        dynamic = self._dynamic_channel(channel)
        if dynamic is None:
            return (constant,) * points
        try:
            return tuple(dynamic.acquisition_fetch(channel, quantity))
        except CouplingError as exc:
            self._push_error(-221, f"Settings conflict: {exc}")
            return None

    def _acquisition_config(self, channel: int) -> AcquisitionConfig:
        st = self.channels[channel]
        source = st.trigger_acq_source.upper()
        trigger_channel: int | None = None
        level, slope = 0.0, "POS"
        kind = source.rstrip("0123456789")
        if kind in {"VOLT", "CURR"} and source[len(kind):].isdigit():
            trigger_channel = int(source[len(kind):])
            other = self.channels.get(trigger_channel)
            if other is None:
                raise CouplingError(f"trigger source {source} names an uninstalled channel")
            level = other.trigger_acq_volt_level if kind == "VOLT" else other.trigger_acq_curr_level
            slope = other.trigger_acq_volt_slope if kind == "VOLT" else other.trigger_acq_curr_slope
            source = kind
        return AcquisitionConfig(
            channel=channel, points=st.sweep_points, interval_s=st.sweep_interval_s,
            offset_points=st.sweep_offset_points, trigger_source=source,
            trigger_channel=trigger_channel, level=level, slope=slope,
        )

    def _snapshot(self, channel: int) -> ChannelSnapshot:
        state = self.channels[channel]
        return ChannelSnapshot(
            channel=channel, model=state.model, enabled=state.enabled,
            protection_active=state.protection_active,
            voltage_setpoint_v=state.voltage, current_limit_a=state.current_limit,
            load_mode=state.load_mode, load_current_a=state.load_current,
            load_voltage_v=state.load_voltage, load_resistance_ohm=state.load_resistance,
            load_power_w=state.load_power,
        )

    _MODE_ATTRIBUTES: ClassVar[dict[str, str]] = {
        "VOLT": "voltage_mode",
        "CURR": "current_mode",
        "RES": "resistance_mode",
        "POW": "power_mode",
    }
    _LIST_ATTRIBUTES: ClassVar[dict[str, str]] = {
        "VOLT": "voltage_list",
        "CURR": "current_list",
        "RES": "resistance_list",
        "POW": "power_list",
    }

    @classmethod
    def _active_mode(cls, st: _ChannelState) -> str:
        return str(getattr(st, cls._MODE_ATTRIBUTES[st.transient_active_quantity]))

    def _reset_output(self, channel: int) -> None:
        """Turn one output/load input off and return its settings to their ``*RST`` values."""
        st = self.channels[channel]
        power_on = self._power_on[channel]
        st.enabled = False
        for name in _OUTPUT_SETTINGS:
            setattr(st, name, copy.deepcopy(power_on[name]))
        st.current_limit = st.max_current
        st.transient_continuous = False
        st.transient_state = "idle"
        st.abort_polls_left = 0
        st.operation_status &= ~(16 | 64)

    def _reset_instrument(self) -> None:
        for channel in self.channels:
            self._reset_channel(channel)
        self.global_arb_trigger_source = "IMM"

    def _reset_channel(self, channel: int) -> None:
        """``*RST`` for one channel."""
        self._reset_output(channel)
        st = self.channels[channel]
        for name in _RESET_ONLY_SETTINGS:
            setattr(st, name, self._power_on[channel][name])
        st.protection_active = False
        st.questionable_status = 0
        st.operation_status &= ~(8 | 32)
        st.acquisition_state = "idle"
        st.completed_generation = None

    def _select_priority(self, channel: int, attribute: str, mode: str) -> None:
        """Switch priority mode; a real change resets the output, a repeat does nothing.

        A latched protection trip and the measurement settings survive the
        switch: the manual mentions only the output and its settings.
        """
        st = self.channels[channel]
        if getattr(st, attribute) == mode:
            return
        if st.is_smu or st.is_real_load:
            self._reset_output(channel)
        setattr(st, attribute, mode)

    def _initiate_transient(self, st: _ChannelState) -> None:
        for quantity, attribute in self._MODE_ATTRIBUTES.items():
            if getattr(st, attribute) != "FIX":
                st.transient_active_quantity = quantity
                break
        else:
            self._push_error(309, "Cannot initiate, voltage and current in fixed mode")
            return
        mode = self._active_mode(st)
        st.transient_generation += 1
        st.transient_initial_voltage = st.voltage
        st.transient_initial_current = st.current_limit
        st.transient_state = "waiting"
        st.transient_step_once = mode == "LIST" and st.list_step == "ONCE"
        if st.transient_step_once:
            levels = getattr(st, self._LIST_ATTRIBUTES[st.transient_active_quantity])
            st.transient_steps_left = len(levels) * st.list_count
        # TRAN_active stays set from INIT until the trigger system is idle.
        st.operation_status |= 16 | 64
        if mode == "ARB" and self.mainframe_global_arb_trigger and self.global_arb_trigger_source == "IMM":
            # IMMediate needs no trigger: the ARB runs as soon as it is initiated.
            self._finish_transient(st)

    @staticmethod
    def _transient_is_infinite(st: _ChannelState) -> bool:
        mode = SimN6700Instrument._active_mode(st)
        if mode == "LIST":
            return st.list_count >= _INFINITE
        if mode == "ARB" and st.arb_shape == "SEQ":
            return st.sequence_count >= _INFINITE or any(
                step["count"] >= _INFINITE for step in st.sequence_steps
            )
        if mode == "ARB":
            return st.arb_count >= _INFINITE
        return False

    def _finish_transient(self, st: _ChannelState) -> None:
        quantity = st.transient_active_quantity
        mode = self._active_mode(st)
        final: float | None = None
        if mode == "STEP":
            final = st.voltage_triggered if quantity == "VOLT" else st.current_triggered
        elif mode == "LIST" and st.list_terminate_last:
            final = getattr(st, self._LIST_ATTRIBUTES[quantity])[-1]
        elif mode == "ARB" and st.arb_shape == "UDEF" and st.arb_terminate_last:
            final = st.arb_values.get(f"{quantity}:UDEF:LEV", (None,))[-1]
        if quantity == "VOLT":
            st.voltage = st.transient_initial_voltage if final is None else final
        elif quantity == "CURR":
            st.current_limit = st.transient_initial_current if final is None else final
        elif final is not None:
            setattr(st, "resistance" if quantity == "RES" else "power", final)
        st.transient_state = "complete"
        st.operation_status &= ~(16 | 64)
        if st.transient_continuous:
            self._initiate_transient(st)

    def _sequence_step(self, st: _ChannelState, raw_index: str) -> dict[str, Any] | None:
        index = _integer(raw_index) - self.sequence_step_base
        if not 0 <= index < len(st.sequence_steps):
            self._push_error(-222, "ARB sequence step does not exist")
            return None
        step: dict[str, Any] = st.sequence_steps[index]
        return step

    def _execute_arb(self, norm: str, upper: str) -> object:
        """ARB subsystem; returns :data:`_UNHANDLED` for unknown headers."""
        channels = self._channels_from_command(norm)
        st = self.channels[channels[0]]
        query = upper.split(None, 1)[0].endswith("?")
        arguments = self._split_arguments(norm)
        settings: list[tuple[str, Any]] = [
            ("ARB:FUNC:TYPE", "arb_type"),
            ("ARB:FUNC:SHAP", "arb_shape"),
            ("ARB:COUN", "arb_count"),
            ("ARB:TERM:LAST", "arb_terminate_last"),
            ("ARB:SEQ:COUN", "sequence_count"),
            ("ARB:SEQ:TERM:LAST", "sequence_terminate_last"),
        ]
        header = upper.split(None, 1)[0].rstrip("?")
        for command, attribute in settings:
            if header != command:
                continue
            if query:
                value = getattr(st, attribute)
                return ("1" if value else "0") if isinstance(value, bool) else str(value)
            _require_arguments(arguments)
            raw = arguments[0]
            parsed: Any
            if attribute == "arb_type":
                parsed = next(
                    (name for name in ("CURR", "RES", "POW") if raw.upper().startswith(name)), "VOLT"
                )
            elif attribute == "arb_shape":
                parsed = _shape_keyword(raw)
                if parsed is None:
                    self._push_error(-222, "Invalid ARB shape")
                    return None
            elif attribute.endswith("terminate_last"):
                parsed = raw.upper() in {"ON", "1"}
            else:
                parsed = _count(raw)
            for ch in channels:
                setattr(self.channels[ch], attribute, parsed)
            return None
        if header == "ARB:SEQ:RES":
            for ch in channels:
                self.channels[ch].sequence_steps = [_new_sequence_step()]
            return None
        if header == "ARB:SEQ:LEN":
            return str(len(st.sequence_steps))
        if header == "ARB:SEQ:QUAL":
            fixed_points = 0
            smooth_shapes = 0
            for sequence_step in st.sequence_steps:
                shape = sequence_step["shape"]
                if shape in {"RAMP", "TRAP", "EXP", "SIN"}:
                    smooth_shapes += 1
                elif shape == "PULS":
                    fixed_points += 3
                elif shape == "STEP":
                    fixed_points += 2
                elif shape == "STA":
                    values = sequence_step["params"].get(
                        f"{st.arb_type}:STA:NST", (10.0,)
                    )
                    fixed_points += int(values[0]) + 1
                elif shape == "UDEF":
                    values = sequence_step["params"].get(
                        f"{st.arb_type}:UDEF:LEV", (0.0,)
                    )
                    fixed_points += len(values)
            if not smooth_shapes:
                return "100"
            return str(min(100, max(16, (511 - fixed_points) // smooth_shapes)))
        if header == "ARB:SEQ:STEP:FUNC:SHAP":
            _require_arguments(arguments, 1 if query else 2)
            if query:
                step = self._sequence_step(st, arguments[0])
                return "" if step is None else step["shape"]
            shape = _shape_keyword(arguments[0])
            index = _integer(arguments[1]) - self.sequence_step_base
            if shape is None or shape in {"CDW", "SEQ", "NONE"}:
                self._push_error(-222, "Invalid ARB sequence step shape")
            elif index == len(st.sequence_steps):
                st.sequence_steps.append(_new_sequence_step(shape))
            elif 0 <= index < len(st.sequence_steps):
                st.sequence_steps[index] = _new_sequence_step(shape)
            else:
                self._push_error(-222, "Sequence steps must be specified sequentially")
            return None
        for command, key in (("ARB:SEQ:STEP:PAC", "pacing"), ("ARB:SEQ:STEP:COUN", "count")):
            if header != command:
                continue
            _require_arguments(arguments, 1 if query else 2)
            step = self._sequence_step(st, arguments[-1])
            if step is None:
                return "" if query else None
            if query:
                return str(step[key])
            step[key] = ("TRIG" if arguments[0].upper().startswith("TRIG") else "DWEL") if key == "pacing" else _count(arguments[0])
            return None
        match = re.match(r"^ARB:SEQ:STEP:(VOLT|CURR):([A-Z:]+)$", header)
        if match:
            _require_arguments(arguments, 1 if query else 2)
            step = self._sequence_step(st, arguments[-1])
            if step is None:
                return "" if query else None
            key = f"{match.group(1)}:{match.group(2)}"
            if query:
                values = step["params"].get(key, _ARB_DEFAULTS.get(match.group(2), (0.0,)))
                return ",".join(str(value) for value in values)
            step["params"][key] = tuple(_number(value) for value in arguments[:-1])
            return None
        # The resistance node has no short form: ARB:RES:... is undefined.
        match = re.match(r"^ARB:(VOLT|CURR|RESISTANCE|POW):([A-Z:]+)$", header)
        if match:
            key = f"{match.group(1).replace('RESISTANCE', 'RES')}:{match.group(2)}"
            if key.endswith(":POIN"):
                return str(len(st.arb_values.get(key[: -len(":POIN")], (0.0,))))
            if query:
                values = st.arb_values.get(key, _ARB_DEFAULTS.get(match.group(2), (0.0,)))
                return ",".join(str(value) for value in values)
            _require_arguments(arguments)
            levels = tuple(_number(value) for value in arguments)
            for ch in channels:
                self.channels[ch].arb_values[key] = levels
            return None
        return _UNHANDLED

    def clear(self) -> None:
        self.errors.clear()

    def _push_error(self, code: int, message: str) -> None:
        self.errors.append((code, message))

    def _channels_from_command(self, command: str) -> list[int]:
        channels = parse_channel_list(command)
        return channels or [1]

    def _query_values(self, channels: list[int], attribute: str) -> str:
        return ",".join(str(getattr(self.channels[channel], attribute)) for channel in channels)

    @staticmethod
    def _expand_message(message: str) -> list[str]:
        """Apply the SCPI program-message header-path rule."""
        units: list[str] = []
        path = ""
        for raw in message.strip().split(";"):
            unit = raw.strip()
            if not unit:
                continue
            if unit.startswith("*"):
                units.append(unit)
                continue
            full = unit[1:].strip() if unit.startswith(":") else path + unit
            if not full:
                raise _RejectedMessageError(-102, "Syntax error: empty program message unit")
            header = full.split(None, 1)[0].rstrip("?")
            path = header[: header.rfind(":") + 1] if ":" in header else ""
            units.append(full)
        return units

    @staticmethod
    def _header(command: str) -> str:
        return command.split(None, 1)[0].upper()

    @staticmethod
    def _arguments(command: str) -> str:
        parts = command.split(None, 1)
        return parts[1].strip() if len(parts) == 2 else ""

    @staticmethod
    def _first_argument(command: str) -> str:
        return SimN6700Instrument._arguments(command).split(",", 1)[0].strip().upper()

    @staticmethod
    def _range_bounds(state: _ChannelState, attribute: str) -> tuple[float, float]:
        """Return (minimum, maximum) selectable range for a range attribute."""
        current = float(getattr(state, attribute))
        if attribute == "voltage_range":
            return state.max_voltage / 2.0, state.max_voltage
        if attribute == "current_range":
            return state.max_current / 10.0, state.max_current
        # Resistance and power ranges have no model-independent envelope; keep
        # the simulator's configured range as the default and bracket it.
        return current / 10.0, current * 10.0

    def _range_value(self, command: str, state: _ChannelState, attribute: str) -> float:
        argument = self._first_argument(command)
        minimum, maximum = self._range_bounds(state, attribute)
        if argument == "MAX":
            return maximum
        if argument == "MIN":
            return minimum
        if argument == "DEF":
            return float(getattr(state, attribute))
        try:
            return float(argument)
        except ValueError:
            self._push_error(-222, f"Data out of range: {argument}")
            return float(getattr(state, attribute))

    @staticmethod
    def _valid_rated_load_level(state: _ChannelState, attribute: str, value: float) -> bool:
        """Validate a programmed N679x operating-point demand, without clipping.

        No DUT-specific acceptance value is used. The simulator's currently
        programmed terminal V and I are a *model approximation*, not evidence
        of real analog behavior. Power validation is revisited on every change.
        """
        if not math.isfinite(value) or value < 0:
            return False
        if not state.is_real_load:
            return True
        if attribute == "load_voltage":
            return (
                value <= state.max_voltage
                and value * state.load_current <= (state.rated_power_w or 0.0) + 1e-9
            )
        if attribute == "load_current":
            return (
                value <= state.max_current
                and value * state.load_voltage <= (state.rated_power_w or 0.0) + 1e-9
            )
        if attribute == "load_power":
            return state.rated_power_w is not None and value <= state.rated_power_w
        if attribute == "load_resistance":
            return value > 0
        return True

    def _set_numeric(
        self,
        command: str,
        attribute: str,
        *,
        minimum_attribute: str | None = None,
        maximum_attribute: str | None = None,
        minimum: float | None = None,
        maximum: float | None = None,
    ) -> None:
        argument = self._first_argument(command)
        try:
            value = float(argument)
        except ValueError:
            self._push_error(-222, f"Data out of range: {argument}")
            return
        channels = self._channels_from_command(command)
        # Rated N679x loads commit atomically across a multi-channel command.
        # Failure must leave the entire virtual command unmodified.
        if any(self.channels[ch].is_real_load for ch in channels):
            for channel in channels:
                state = self.channels[channel]
                low = getattr(state, minimum_attribute) if minimum_attribute else minimum
                high = getattr(state, maximum_attribute) if maximum_attribute else maximum
                if (
                    not math.isfinite(value)
                    or (low is not None and value < low)
                    or (high is not None and value > high)
                    or not self._valid_rated_load_level(state, attribute, value)
                ):
                    self._push_error(-222, f"Data out of range: {value}")
                    return
            for channel in channels:
                setattr(self.channels[channel], attribute, value)
            return
        for channel in channels:
            state = self.channels[channel]
            low = getattr(state, minimum_attribute) if minimum_attribute else minimum
            high = getattr(state, maximum_attribute) if maximum_attribute else maximum
            if not math.isfinite(value) or (low is not None and value < low) or (high is not None and value > high):
                self._push_error(-222, f"Data out of range: {value}")
                continue
            setattr(state, attribute, value)

    def _level_attribute(self, state: _ChannelState, subsystem: str) -> str:
        if state.is_real_load:
            return {
                "VOLT": "load_voltage",
                "CURR": "load_current",
                "RES": "load_resistance",
                "POW": "load_power",
            }[subsystem]
        if subsystem == "CURR" and not state.is_smu:
            return "current_limit"
        return {
            "VOLT": "voltage",
            "CURR": "current",
            "RES": "resistance",
            "POW": "power",
        }[subsystem]

    @classmethod
    def _split_arguments(cls, command: str) -> tuple[str, ...]:
        """Parameters without the channel list; may be empty."""
        payload = re.sub(r",?\s*\(@[^)]*\)\s*$", "", cls._arguments(command))
        return tuple(value.strip() for value in payload.split(",") if value.strip())

    @classmethod
    def _argument_values(cls, command: str) -> tuple[str, ...]:
        """Parameters of a command that needs at least one (else -109)."""
        arguments = cls._split_arguments(command)
        _require_arguments(arguments)
        return arguments

    @classmethod
    def _float_arguments(cls, command: str) -> tuple[float, ...]:
        return tuple(float(value) for value in cls._argument_values(command))

    def _check_channel_list(self, unit: str) -> None:
        """Reject a malformed channel list or one that names an uninstalled channel."""
        if self.mainframe_global_arb_trigger and unit.upper().startswith("TRIG:ARB:SOUR"):
            return  # takes no channel list at all; the command itself answers -108
        if "(@" not in unit:
            return
        match = _CHANNEL_LIST.search(unit)
        if match is None:
            raise _RejectedMessageError(-102, "Syntax error: unclosed channel list")
        for item in match.group(1).split(","):
            bounds = _CHANNEL_ITEM.fullmatch(item)
            if bounds is None:
                raise _RejectedMessageError(-102, "Syntax error: invalid channel list")
            first = int(bounds.group(1))
            last = int(bounds.group(2) or first)
            if last < first:
                raise _RejectedMessageError(-102, "Syntax error: descending channel range")
            # Installed channels are always contiguous 1..N.
            for channel in (first, last):
                if channel not in self.channels:
                    raise _RejectedMessageError(
                        -222, f"Data out of range: channel {channel} is not installed"
                    )
            # A group is addressed through its lowest channel; channel-specific
            # commands to another member are refused (+312). SYSTem commands
            # (group definition, module identity) are not channel settings.
            if not unit.upper().startswith("SYST"):
                for channel in range(first, last + 1):
                    if channel in self._group_members():
                        raise _RejectedMessageError(
                            312, "The command is disabled when the channel is grouped"
                        )

    _MESSAGE_STATE: ClassVar[tuple[str, ...]] = (
        "remote_state", "watchdog_enabled", "watchdog_delay_s", "array_format", "array_border",
        "global_arb_trigger_source", "defined_groups", "active_groups",
    )

    def _group_members(self) -> dict[int, int]:
        """Each grouped channel other than the lowest, mapped to the group's lowest channel."""
        return {member: group[0] for group in self.active_groups for member in group[1:]}

    def _group_catalog(self) -> str:
        grouped = {channel for group in self.defined_groups for channel in group}
        entries = list(self.defined_groups) + [
            (channel,) for channel in self.channels if channel not in grouped
        ]
        return ",".join(
            '"' + ",".join(str(channel) for channel in group) + '"'
            for group in sorted(entries)
        )

    def _define_group(self, command: str) -> None:
        group = tuple(sorted(set(parse_channel_list(command))))
        if len(group) < 2:
            raise _RejectedMessageError(-222, "Data out of range: a group needs two or more channels")
        error = _group_definition_error(group, self.channels)
        if error is not None:
            raise _RejectedMessageError(*error)
        if any(set(group) & set(existing) for existing in self.defined_groups):
            # Not documented; refuse rather than guess how groups would merge.
            raise _RejectedMessageError(-221, "Settings conflict: channel is already grouped")
        self.defined_groups = tuple(sorted((*self.defined_groups, group)))

    def _delete_group_channel(self, command: str) -> None:
        channel = _integer(self._argument_values(command)[0])
        if channel not in self.channels:
            raise _RejectedMessageError(-222, f"Data out of range: channel {channel}")
        remaining: list[tuple[int, ...]] = []
        for group in self.defined_groups:
            kept = tuple(item for item in group if item != channel)
            if len(kept) >= 2:
                remaining.append(kept)
        self.defined_groups = tuple(remaining)

    def _reboot(self) -> None:
        """SYST:REB: back to the power-on state with the defined groups in effect."""
        self.active_groups = self.defined_groups
        for channel in self.channels:
            self._reset_channel(channel)
        self.global_arb_trigger_source = "IMM"
        self.errors.clear()

    def _checkpoint(self) -> Callable[[], None]:
        """Capture the programmable state; the returned function restores it in place."""
        settings = {name: getattr(self, name) for name in self._MESSAGE_STATE}
        errors = list(self.errors)
        files = dict(self.files)
        channels = {}
        for channel, st in self.channels.items():
            saved = dict(vars(st))
            # The only channel attributes that commands mutate in place.
            saved["arb_values"] = dict(st.arb_values)
            saved["sequence_steps"] = [
                {**step, "params": dict(step["params"])} for step in st.sequence_steps
            ]
            channels[channel] = saved

        def restore() -> None:
            for name, value in settings.items():
                setattr(self, name, value)
            self.errors[:] = errors
            self.files = files
            for channel, saved in channels.items():
                vars(self.channels[channel]).update(saved)

        return restore

    def execute(self, message: str) -> str | bytes | None:
        """Execute one SCPI program message; bad input queues a SCPI error and never raises.

        An uninstalled channel or a missing or unparsable parameter rejects the whole
        message: no unit takes effect, each query gets an empty reply, and an error query in
        the same message reports the rejection. An unexpected exception (a simulator or
        coupling bug) is logged and handled the same way, as error -200. Channel lists are
        checked before the first unit runs; for the other rejections a dynamic coupling may
        briefly see, and is then told to leave, the state set by earlier units.
        """
        restore = self._checkpoint()
        units: list[str] | None = None
        try:
            units = self._expand_message(message)
            for unit in units:
                self._check_channel_list(unit)
            return self._execute_units(units)
        except _RejectedMessageError as exc:
            code, text = exc.code, exc.message
        except Exception as exc:
            _log.exception("simulator failed on %r", message)
            code, text = -200, f"Execution error: unexpected {type(exc).__name__} in the simulator"
        restore()
        try:
            self._notify_coupling()
        except Exception:
            _log.exception("coupling failed while a message was rolled back")
        self._push_error(code, text)
        if units is None:
            return "" if message.rstrip().endswith("?") else None
        queries = [header for header in map(self._header, units) if header.endswith("?")]
        if not queries:
            return None
        return ";".join(
            self._next_error() if header in _ERROR_QUERIES else "" for header in queries
        )

    def _next_error(self) -> str:
        if not self.errors:
            return '0,"No error"'
        code, text = self.errors.pop(0)
        return f'{code},"{text}"'

    def _execute_units(self, units: list[str]) -> str | bytes | None:
        """Run the units of one program message and preserve all query replies.

        The real N6700C commits source VOLT/CURR program-message writes at
        the terminator.  A query in the *same* program message therefore
        observes the previous setpoint.  Only these bench-traced headers are
        deferred; other, untraced command families retain legacy semantics.
        """
        responses: list[str | bytes] = []
        staged: list[str] = []
        has_query = any(unit.split(None, 1)[0].endswith("?") for unit in units)
        for unit in units:
            header = self._header(unit)
            if len(units) > 1 and has_query and header in {"VOLT", "CURR"}:
                staged.append(unit)
                continue
            current = self._execute_one(unit)
            self._notify_coupling()
            if current is not None:
                responses.append(current)
        # The committed setpoint must be installed even when an earlier
        # query returns a stale value (the real hardware's observed order).
        for unit in staged:
            self._execute_one(unit)
            self._notify_coupling()
        if not responses:
            return None
        if len(responses) == 1:
            return responses[0]
        if any(isinstance(reply, bytes) for reply in responses):
            self._push_error(-221, "Compound binary query response unsupported")
            return ""
        # The binary type guard above is authoritative; retain a typed list
        # for strict mypy without changing the ordered SCPI response.
        ascii_replies = [reply for reply in responses if isinstance(reply, str)]
        return ";".join(ascii_replies)

    def _execute_one(self, command: str) -> str | bytes | None:
        self._refresh_dynamic_acquisitions()
        norm = " ".join(command.strip().split())
        upper = norm.upper()
        header = self._header(norm)

        if upper == "*IDN?":
            return self.idn
        if upper == "*OPT?":
            return "+0"
        if upper == "*CLS":
            self.errors.clear()
            return None
        if upper == "*RST":
            self._reset_instrument()
            return None
        if upper == "*OPC?":
            return "1"
        if upper == "*WAI":
            return None
        if upper == "*STB?":
            return "0"
        if upper == "*ESR?":
            return "0"
        if upper == "*TST?":
            self._reset_instrument()  # "*TST? also forces an *RST command"
            return '0,"No error"'
        if upper == "*RDT?":
            return ";".join(
                f"CHAN{channel}:{state.model}" for channel, state in self.channels.items()
            )

        if header in _ERROR_QUERIES:
            return self._next_error()
        if header in {"SYST:CHAN:COUN?", "SYSTEM:CHANNEL:COUNT?"}:
            if self.grouped_channel_count == "groups":
                return str(len(self.channels) - len(self._group_members()))
            return str(len(self.channels))
        if header in _GROUP_CATALOG:
            return self._group_catalog()
        if header in _GROUP_DEFINE:
            self._define_group(norm)
            return None
        if header in _GROUP_DELETE_ALL:
            self.defined_groups = ()
            return None
        if header in _GROUP_DELETE:
            self._delete_group_channel(norm)
            return None
        if header in _REBOOT:
            self._reboot()
            return None
        if header in {"SYST:CHAN:MOD?", "SYSTEM:CHANNEL:MODEL?"}:
            return self._query_values(self._channels_from_command(norm), "model")
        if header in {"SYST:CHAN:OPT?", "SYSTEM:CHANNEL:OPTION?"}:
            return ",".join(
                self.channels[channel].option or "0"
                for channel in self._channels_from_command(norm)
            )
        if header in {"SYST:CHAN:SER?", "SYSTEM:CHANNEL:SERIAL?"}:
            return self._query_values(self._channels_from_command(norm), "serial")

        if header == "SYST:COMM:RLST?":
            return self.remote_state
        if header == "SYST:COMM:RLST":
            argument = self._first_argument(norm)
            if argument.startswith("LOC"):
                self.remote_state = "LOC"
            elif argument.startswith("REM"):
                self.remote_state = "REM"
            elif argument.startswith("RWL"):
                self.remote_state = "RWL"
            else:
                self._push_error(-222, f"Data out of range: {argument}")
            return None
        if upper.startswith("STAT:QUES:COND?") or upper.startswith("STATUS:QUESTIONABLE:CONDITION?"):
            channels = self._channels_from_command(norm)
            return ",".join(str(self.channels[ch].questionable_status) for ch in channels)
        if upper.startswith("STAT:OPER:COND?") or upper.startswith("STATUS:OPERATION:CONDITION?"):
            channels = self._channels_from_command(norm)
            for ch in channels:
                st = self.channels[ch]
                if st.abort_polls_left > 0:
                    st.abort_polls_left -= 1
                    if st.abort_polls_left <= 0:
                        st.operation_status &= ~64
                if st.transient_state == "active" and st.transient_polls_left > 0:
                    st.transient_polls_left -= 1
                    if st.transient_polls_left <= 0:
                        self._finish_transient(st)
            return ",".join(str(self.channels[ch].operation_status) for ch in channels)
        if upper.startswith("STAT:OPER:PTR?") or upper.startswith("STATUS:OPERATION:PTRANSITION?"):
            channels = self._channels_from_command(norm)
            return ",".join(str(self.channels[ch].operation_ptr) for ch in channels)
        if upper.startswith("STAT:OPER:PTR") or upper.startswith("STATUS:OPERATION:PTRANSITION"):
            ptr = _integer(self._argument_values(norm)[0])
            for ch in self._channels_from_command(norm):
                self.channels[ch].operation_ptr = ptr
            return None
        if upper.startswith("STAT:OPER?") or upper.startswith("STAT:OPER:EVEN?") or upper.startswith(
            "STATUS:OPERATION?"
        ) or upper.startswith("STATUS:OPERATION:EVENT?"):
            channels = self._channels_from_command(norm)
            events = []
            for ch in channels:
                events.append(str(self.channels[ch].operation_event))
                self.channels[ch].operation_event = 0
            return ",".join(events)
        if upper.startswith("OUTP:PROT?") or upper.startswith("OUTPUT:PROTECTION?"):
            self._push_error(-113, f"Undefined header: {command}")
            return ""

        if header == "OUTP:PROT:WDOG?":
            return "1" if self.watchdog_enabled else "0"
        if header == "OUTP:PROT:WDOG":
            argument = self._first_argument(norm)
            if argument not in {"0", "1", "OFF", "ON"}:
                self._push_error(-222, f"Data out of range: {argument}")
            else:
                self.watchdog_enabled = argument in {"1", "ON"}
            return None
        if header == "OUTP:PROT:WDOG:DEL?":
            return str(self.watchdog_delay_s)
        if header == "OUTP:PROT:WDOG:DEL":
            try:
                value = float(self._first_argument(norm))
            except ValueError:
                self._push_error(-222, "Data out of range")
                return None
            if not 1.0 <= value <= 3600.0:
                self._push_error(-222, "Data out of range")
            else:
                self.watchdog_delay_s = value
            return None

        if header in {"OUTP:PROT:CLE", "OUTPUT:PROTECTION:CLEAR"}:
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                state.protection_active = False
                state.questionable_status = 0
            return None
        if header in {"OUTP:DEL:RISE?", "OUTPUT:DELAY:RISE?"}:
            return self._query_values(self._channels_from_command(norm), "output_rise_delay_s")
        if header in {"OUTP:DEL:FALL?", "OUTPUT:DELAY:FALL?"}:
            return self._query_values(self._channels_from_command(norm), "output_fall_delay_s")
        if header in {"OUTP:DEL:RISE", "OUTPUT:DELAY:RISE"}:
            self._set_numeric(norm, "output_rise_delay_s", minimum=0.0)
            return None
        if header in {"OUTP:DEL:FALL", "OUTPUT:DELAY:FALL"}:
            self._set_numeric(norm, "output_fall_delay_s", minimum=0.0)
            return None

        if header in {"OUTP:TMOD?", "OUTPUT:TMODE?"}:
            channel = self._channels_from_command(norm)[0]
            state = self.channels[channel]
            if not state.is_smu:
                self._push_error(-113, f"Undefined header: {command}")
                return ""
            return state.smu_off_mode
        if header in {"OUTP:TMOD", "OUTPUT:TMODE"}:
            argument = self._first_argument(norm)
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                if not state.is_smu:
                    self._push_error(-113, f"Undefined header: {command}")
                    continue
                if argument not in {"HIGHZ", "LOWZ"}:
                    self._push_error(-222, f"Data out of range: {argument}")
                    continue
                state.smu_off_mode = argument
            return None

        if header in {"OUTP?", "OUTPUT?"}:
            return ",".join(
                "1" if self.channels[channel].enabled else "0"
                for channel in self._channels_from_command(norm)
            )
        if header in {"OUTP", "OUTPUT"}:
            argument = self._first_argument(norm)
            if argument not in {"ON", "OFF", "1", "0"}:
                self._push_error(-222, f"Data out of range: {argument}")
                return None
            enabled = argument in {"ON", "1"}
            members = self._group_members()
            for channel in self._channels_from_command(norm):
                self.channels[channel].enabled = enabled
                # Paralleled members follow the group's lowest channel.
                for member, master in members.items():
                    if master == channel:
                        self.channels[member].enabled = enabled
            return None

        if header == "FUNC?":
            channel = self._channels_from_command(norm)[0]
            state = self.channels[channel]
            if state.is_smu:
                return state.smu_mode
            if state.is_real_load or state.is_sim_load:
                return state.load_mode
            self._push_error(-113, f"Undefined header: {command}")
            return ""
        if header == "FUNC":
            argument = self._first_argument(norm)
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                if state.is_smu and argument in {"VOLT", "VOLTAGE", "CURR", "CURRENT"}:
                    self._select_priority(
                        channel, "smu_mode", "CURR" if argument.startswith("CURR") else "VOLT"
                    )
                elif state.is_real_load or state.is_sim_load:
                    if argument.startswith("CURR"):
                        self._select_priority(channel, "load_mode", "CURR")
                    elif argument.startswith("VOLT"):
                        self._select_priority(channel, "load_mode", "VOLT")
                    elif argument.startswith("RES"):
                        self._select_priority(channel, "load_mode", "RES")
                    elif argument.startswith("POW"):
                        self._select_priority(channel, "load_mode", "POW")
                    else:
                        self._push_error(-222, f"Invalid FUNC: {argument}")
                else:
                    self._push_error(-113, f"Undefined header: {command}")
            return None

        if header == "SIM:LOAD:INP?":
            return ",".join(
                "1" if self.channels[channel].enabled else "0"
                for channel in self._channels_from_command(norm)
            )
        if header == "SIM:LOAD:INP":
            argument = self._first_argument(norm)
            if argument not in {"ON", "OFF", "1", "0"}:
                self._push_error(-222, f"Data out of range: {argument}")
            else:
                enabled = argument in {"ON", "1"}
                for channel in self._channels_from_command(norm):
                    self.channels[channel].enabled = enabled
            return None
        if header == "SIM:LOAD:MODE?":
            channel = self._channels_from_command(norm)[0]
            return self.channels[channel].load_mode
        if header == "SIM:LOAD:MODE":
            argument = self._first_argument(norm)
            if argument not in {"CC", "CV", "CR", "CP"}:
                self._push_error(-222, f"Data out of range: {argument}")
            else:
                self.channels[self._channels_from_command(norm)[0]].load_mode = argument
            return None
        for name, attribute in (
            ("SIM:LOAD:CURR", "load_current"),
            ("SIM:LOAD:VOLT", "load_voltage"),
            ("SIM:LOAD:RES", "load_resistance"),
            ("SIM:LOAD:POW", "load_power"),
        ):
            if header == name + "?":
                return self._query_values(self._channels_from_command(norm), attribute)
            if header == name:
                self._set_numeric(norm, attribute, minimum=0.0)
                return None
        for quantity, attribute in (
            ("VOLT", "voltage_range"),
            ("CURR", "current_range"),
            ("RES", "resistance_range"),
            ("POW", "power_range"),
        ):
            if header in {f"{quantity}:RANG?", f"{quantity}:RANGE?"}:
                argument = self._first_argument(norm)
                range_values: list[str] = []
                for channel in self._channels_from_command(norm):
                    state = self.channels[channel]
                    minimum, maximum = self._range_bounds(state, attribute)
                    if argument == "MIN":
                        value = minimum
                    elif argument == "MAX":
                        value = maximum
                    else:
                        value = getattr(state, attribute)
                    range_values.append(str(value))
                return ",".join(range_values)
            if header in {f"{quantity}:RANG", f"{quantity}:RANGE"}:
                for channel in self._channels_from_command(norm):
                    state = self.channels[channel]
                    setattr(state, attribute, self._range_value(norm, state, attribute))
                return None

        if header in {"VOLT:PROT:REM?", "VOLTAGE:PROTECTION:REMOTE?"}:
            channel = self._channels_from_command(norm)[0]
            state = self.channels[channel]
            if not state.is_smu:
                self._push_error(-113, f"Undefined header: {command}")
                return ""
            return str(state.remote_ovp)
        if header in {"VOLT:PROT:REM", "VOLTAGE:PROTECTION:REMOTE"}:
            argument = self._first_argument(norm)
            try:
                value = float(argument)
            except ValueError:
                self._push_error(-222, f"Data out of range: {argument}")
                return None
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                if not state.is_smu:
                    self._push_error(-113, f"Undefined header: {command}")
                else:
                    state.remote_ovp = value
            return None

        for name, attr in (
            ("VOLT:INH:VON", "voltage_on_level"),
            ("VOLT:LIM", "voltage_limit"),
            ("VOLTAGE:LIMIT", "voltage_limit"),
        ):
            if upper.startswith(name + "?"):
                channels = self._channels_from_command(norm)
                return self._query_values(channels, attr)
            if upper.startswith(name):
                value = _number(self._argument_values(norm)[0])
                for ch in self._channels_from_command(norm):
                    setattr(self.channels[ch], attr, value)
                return None

        if header in {"VOLT:PROT?", "VOLTAGE:PROTECTION?"}:
            channel = self._channels_from_command(norm)[0]
            state = self.channels[channel]
            if state.is_smu:
                self._push_error(-113, f"Undefined header: {command}")
                return ""
            return str(state.ovp)
        if header in {"VOLT:PROT", "VOLTAGE:PROTECTION"}:
            argument = self._first_argument(norm)
            try:
                value = float(argument)
            except ValueError:
                self._push_error(-222, f"Data out of range: {argument}")
                return None
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                if state.is_smu:
                    self._push_error(-113, f"Undefined header: {command}")
                else:
                    state.ovp = value
            return None
        if header in {"CURR:LIM?", "CURRENT:LIMIT?"}:
            channel = self._channels_from_command(norm)[0]
            state = self.channels[channel]
            if state.is_smu:
                return str(state.current_limit)
            if state.is_real_load or state.is_sim_load:
                return str(state.load_current_limit)
            self._push_error(-113, f"Undefined header: {command}")
            return ""
        if header in {"CURR:LIM", "CURRENT:LIMIT"}:
            argument = self._first_argument(norm)
            try:
                value = float(argument)
            except ValueError:
                self._push_error(-222, f"Data out of range: {argument}")
                return None
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                if st.is_smu:
                    if value < 0.0 or value > st.max_current:
                        self._push_error(-222, f"Data out of range: {value}")
                    else:
                        st.current_limit = value
                elif st.is_real_load or st.is_sim_load:
                    if st.model.startswith("N679") and st.load_mode != "VOLT":
                        # Confirmed on an N6791A: CURR:LIM applies in voltage priority only.
                        self._push_error(
                            315,
                            f"Settings conflict error; chan {ch} must be in voltage priority mode",
                        )
                        continue
                    if value < 0.0:
                        self._push_error(-222, f"Data out of range: {value}")
                    else:
                        st.load_current_limit = value
                else:
                    self._push_error(-113, f"Undefined header: {command}")
            return None
        # Source LIST/ARB/STEP/slew and the output transient trigger system.
        # These branches intentionally precede the generic VOLT/CURR handlers.
        for quantity, slew_attribute in (("VOLT", "voltage_slew_v_per_s"), ("CURR", "current_slew_a_per_s")):
            if upper.startswith(f"{quantity}:SLEW:MAX?"):
                st = self.channels[self._channels_from_command(norm)[0]]
                return "1" if getattr(st, slew_attribute) >= _INFINITE else "0"
            if upper.startswith(f"{quantity}:SLEW:MAX"):
                enabled = self._argument_values(norm)[0].upper() in {"ON", "1"}
                for ch in self._channels_from_command(norm):
                    if enabled:
                        setattr(self.channels[ch], slew_attribute, _INFINITE)
                return None
            if upper.startswith(f"{quantity}:SLEW?"):
                return self._query_values(self._channels_from_command(norm), slew_attribute)
            if upper.startswith(f"{quantity}:SLEW"):
                raw = self._argument_values(norm)[0].upper()
                value = _INFINITE if raw in {"INF", "INFINITY", "MAX"} else _number(raw)
                for ch in self._channels_from_command(norm):
                    setattr(self.channels[ch], slew_attribute, value)
                return None
        for quantity, mode_attribute, triggered_attribute in (
            ("VOLT", "voltage_mode", "voltage_triggered"),
            ("CURR", "current_mode", "current_triggered"),
            ("RES", "resistance_mode", "resistance_triggered"),
            ("POW", "power_mode", "power_triggered"),
        ):
            if upper.startswith(f"{quantity}:MODE?"):
                return self._query_values(self._channels_from_command(norm), mode_attribute)
            if upper.startswith(f"{quantity}:MODE"):
                if any(self.channels[ch].abort_polls_left > 0 for ch in self._channels_from_command(norm)):
                    self._push_error(308, "Cannot change while transient trigger is initiated")
                    return None
                mode = self._argument_values(norm)[0].upper()
                if mode not in {"FIX", "FIXED", "LIST", "ARB", "STEP"}:
                    self._push_error(-222, "Invalid transient mode")
                else:
                    normalized_mode = "FIX" if mode == "FIXED" else mode
                    for ch in self._channels_from_command(norm):
                        setattr(self.channels[ch], mode_attribute, normalized_mode)
                return None
            if upper.startswith(f"{quantity}:TRIG?"):
                return self._query_values(self._channels_from_command(norm), triggered_attribute)
            if upper.startswith(f"{quantity}:TRIG"):
                value = _number(self._argument_values(norm)[0])
                for ch in self._channels_from_command(norm):
                    setattr(self.channels[ch], triggered_attribute, value)
                return None
        if upper.startswith("STEP:TOUT?"):
            st = self.channels[self._channels_from_command(norm)[0]]
            return "1" if st.step_trigger_output else "0"
        if upper.startswith("STEP:TOUT"):
            step_output = self._argument_values(norm)[0].upper() in {"ON", "1"}
            for ch in self._channels_from_command(norm):
                self.channels[ch].step_trigger_output = step_output
            return None
        for list_header, attribute in (
            ("LIST:VOLT", "voltage_list"),
            ("LIST:CURR", "current_list"),
            ("LIST:RES", "resistance_list"),
            ("LIST:POW", "power_list"),
            ("LIST:DWEL", "dwell_list"),
            ("LIST:TOUT:BOST", "list_bost"),
            ("LIST:TOUT:EOST", "list_eost"),
        ):
            if upper.startswith(list_header + ":POIN?"):
                profile_values = getattr(
                    self.channels[self._channels_from_command(norm)[0]], attribute
                )
                return str(len(profile_values))
            if upper.startswith(list_header + "?"):
                profile_values = getattr(
                    self.channels[self._channels_from_command(norm)[0]], attribute
                )
                return ",".join(str(value) for value in profile_values)
            if upper.startswith(list_header):
                try:
                    profile_values = self._float_arguments(norm)
                except ValueError:
                    self._push_error(-222, "Invalid LIST level")
                    return None
                channels = self._channels_from_command(norm)
                demand_attribute = {
                    "voltage_list": "load_voltage",
                    "current_list": "load_current",
                    "resistance_list": "load_resistance",
                    "power_list": "load_power",
                }.get(attribute)
                if demand_attribute is not None and any(
                    self.channels[ch].is_real_load
                    and any(
                        not self._valid_rated_load_level(self.channels[ch], demand_attribute, value)
                        for value in profile_values
                    )
                    for ch in channels
                ):
                    self._push_error(-222, "LIST exceeds installed load capability")
                    return None
                for ch in channels:
                    setattr(self.channels[ch], attribute, profile_values)
                return None
        if upper.startswith("LIST:COUN?"):
            return self._query_values(self._channels_from_command(norm), "list_count")
        if upper.startswith("LIST:COUN"):
            list_count_value = _count(self._argument_values(norm)[0])
            for ch in self._channels_from_command(norm):
                self.channels[ch].list_count = list_count_value
            return None
        if upper.startswith("LIST:STEP?"):
            return self._query_values(self._channels_from_command(norm), "list_step")
        if upper.startswith("LIST:STEP"):
            list_step_value = self._argument_values(norm)[0].upper()
            for ch in self._channels_from_command(norm):
                self.channels[ch].list_step = list_step_value
            return None
        if upper.startswith("LIST:TERM:LAST?"):
            st = self.channels[self._channels_from_command(norm)[0]]
            return "1" if st.list_terminate_last else "0"
        if upper.startswith("LIST:TERM:LAST"):
            list_terminate_last = self._argument_values(norm)[0].upper() in {"ON", "1"}
            for ch in self._channels_from_command(norm):
                self.channels[ch].list_terminate_last = list_terminate_last
            return None
        if upper.startswith("ARB:"):
            arb_response = self._execute_arb(norm, upper)
            if arb_response is not _UNHANDLED:
                return arb_response  # type: ignore[return-value]
        if upper.startswith(("MMEM:STOR:ARB:SEQ", "MMEM:LOAD:ARB:SEQ")):
            match = re.search(r'"([^"]*)"', norm)
            filename = match.group(1) if match else ""
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                if upper.startswith("MMEM:STOR"):
                    self.files[filename] = (
                        st.arb_type,
                        copy.deepcopy(st.sequence_steps),
                        st.sequence_count,
                        st.sequence_terminate_last,
                    )
                elif filename not in self.files:
                    self._push_error(-256, "File name not found")
                else:
                    arb_type, steps, count, terminate = self.files[filename]
                    st.arb_type = arb_type
                    st.sequence_steps = copy.deepcopy(steps)
                    st.sequence_count = count
                    st.sequence_terminate_last = terminate
            return None
        if upper.startswith("TRIG:ARB:SOUR") and self.mainframe_global_arb_trigger:
            if "(@" in norm:
                self._push_error(-108, "Parameter not allowed")
                return "" if upper.startswith("TRIG:ARB:SOUR?") else None
            if upper.startswith("TRIG:ARB:SOUR?"):
                return self.global_arb_trigger_source
            if any(st.transient_state in {"waiting", "active"} for st in self.channels.values()):
                self._push_error(308, "Cannot change while transient trigger is initiated")
                return None
            raw = self._argument_values(norm)[0].upper()
            self.global_arb_trigger_source = "EXT" if raw.startswith("EXT") else raw[:3]
            return None
        if upper.startswith("TRIG:ARB:SOUR?"):
            return self._query_values(self._channels_from_command(norm), "arb_trigger_source")
        if upper.startswith("TRIG:ARB:SOUR"):
            arb_source = self._argument_values(norm)[0].upper()
            for ch in self._channels_from_command(norm):
                self.channels[ch].arb_trigger_source = arb_source
            return None
        if upper.startswith("TRIG:TRAN:SOUR?"):
            return self._query_values(self._channels_from_command(norm), "transient_trigger_source")
        if upper.startswith("TRIG:TRAN:SOUR"):
            transient_source = self._argument_values(norm)[0].upper()
            for ch in self._channels_from_command(norm):
                self.channels[ch].transient_trigger_source = transient_source
            return None
        if upper.startswith("INIT:CONT:TRAN?"):
            st = self.channels[self._channels_from_command(norm)[0]]
            return "1" if st.transient_continuous else "0"
        if upper.startswith("INIT:CONT:TRAN"):
            continuous = self._argument_values(norm)[0].upper() in {"ON", "1"}
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                st.transient_continuous = continuous
                if continuous and st.transient_state not in {"waiting", "active"}:
                    self._initiate_transient(st)
            return None
        if upper.startswith("INIT:TRAN"):
            for ch in self._channels_from_command(norm):
                self._initiate_transient(self.channels[ch])
            return None
        if upper.startswith("TRIG:TRAN"):
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                if st.transient_state != "waiting":
                    self._push_error(-230, "Transient system is not armed")
                    continue
                if st.transient_step_once:
                    # One step per trigger; WTG returns for the next step.
                    st.transient_steps_left -= 1
                    if st.transient_steps_left <= 0:
                        self._finish_transient(st)
                    continue
                st.operation_status &= ~16
                st.operation_status |= 64
                if self._transient_is_infinite(st):
                    st.transient_state = "active"
                    st.transient_polls_left = -1
                elif self.transient_active_polls > 0:
                    st.transient_state = "active"
                    st.transient_polls_left = self.transient_active_polls
                else:
                    self._finish_transient(st)
            return None
        if upper.startswith("ABOR:TRAN"):
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                settling = st.transient_state in {"waiting", "active"} and self.abort_settle_polls > 0
                if st.transient_state in {"waiting", "active"}:
                    st.voltage = st.transient_initial_voltage
                    st.current_limit = st.transient_initial_current
                st.transient_state = "aborted"
                st.operation_status &= ~(16 | 64)
                if settling:
                    st.abort_polls_left = self.abort_settle_polls
                    st.operation_status |= 64
                if st.transient_continuous:
                    # Continuous initiation re-arms the system right away.
                    self._initiate_transient(st)
            return None

        if header in {"CURR:PROT:STAT?", "CURRENT:PROTECTION:STATE?"}:
            channel = self._channels_from_command(norm)[0]
            return "1" if self.channels[channel].ocp else "0"
        if header in {"CURR:PROT:STAT", "CURRENT:PROTECTION:STATE"}:
            argument = self._first_argument(norm)
            if argument not in {"ON", "OFF", "1", "0"}:
                self._push_error(-222, f"Data out of range: {argument}")
            else:
                enabled = argument in {"ON", "1"}
                for channel in self._channels_from_command(norm):
                    self.channels[channel].ocp = enabled
            return None
        if header in {"CURR:PROT:DEL?", "CURRENT:PROTECTION:DELAY?"}:
            return self._query_values(self._channels_from_command(norm), "ocp_delay_s")
        if header in {"CURR:PROT:DEL", "CURRENT:PROTECTION:DELAY"}:
            self._set_numeric(norm, "ocp_delay_s", minimum=0.0, maximum=0.255)
            return None
        if header.startswith("CURR:PROT") or header.startswith("CURRENT:PROTECTION"):
            self._push_error(-113, f"Undefined header: {command}")
            return None

        if header in {"VOLT?", "VOLTAGE?", "CURR?", "CURRENT?"}:
            is_voltage = header.startswith("VOLT")
            subsystem = "VOLT" if is_voltage else "CURR"
            argument = self._first_argument(norm)
            level_values: list[str] = []
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                if argument == "MIN":
                    value = state.min_voltage if is_voltage else state.min_current
                elif argument == "MAX":
                    value = state.max_voltage if is_voltage else state.max_current
                else:
                    value = getattr(state, self._level_attribute(state, subsystem))
                level_values.append(str(value))
            return ",".join(level_values)

        if header in {"VOLT", "VOLTAGE", "CURR", "CURRENT", "RES", "RESISTANCE", "POW", "POWER"}:
            if header.startswith("VOLT"):
                subsystem = "VOLT"
            elif header.startswith("CURR"):
                subsystem = "CURR"
            elif header.startswith("RES"):
                subsystem = "RES"
            else:
                subsystem = "POW"
            argument = self._first_argument(norm)
            try:
                value = float(argument)
            except ValueError:
                self._push_error(-222, f"Data out of range: {argument}")
                return None
            for channel in self._channels_from_command(norm):
                state = self.channels[channel]
                attribute = self._level_attribute(state, subsystem)
                if subsystem == "VOLT" and not state.is_real_load:
                    low, high = state.min_voltage, state.max_voltage
                elif subsystem == "CURR" and state.is_smu:
                    low, high = state.min_current, state.max_current
                elif subsystem == "CURR" and not state.is_real_load:
                    low, high = 0.0, state.max_current
                else:
                    low, high = 0.0, None
                if (
                    not math.isfinite(value)
                    or value < low
                    or (high is not None and value > high)
                    or (state.is_real_load and not self._valid_rated_load_level(state, attribute, value))
                ):
                    self._push_error(-222, f"Data out of range: {value}")
                else:
                    setattr(state, attribute, value)
            return None

        if header in {"RES?", "RESISTANCE?", "POW?", "POWER?"}:
            subsystem = "RES" if header.startswith("RES") else "POW"
            return ",".join(
                str(
                    getattr(
                        self.channels[channel],
                        self._level_attribute(self.channels[channel], subsystem),
                    )
                )
                for channel in self._channels_from_command(norm)
            )

        # Digitized/buffered measurement (SENS:SWEep + TRIG:ACQuire + FETC:ARRay):
        # kept to "accept the configuration, replay a flat buffer on fetch" —
        # enough to exercise the driver's configure/arm/poll/fetch sequence
        # without pretending to simulate real transient waveforms. Order matters:
        # the colon-qualified sub-commands must be checked before their shorter
        # prefixes (TRIG:ACQ:VOLT:SLOP before TRIG:ACQ:VOLT before bare TRIG:ACQ).
        if upper == "FORM:BORD?":
            return self.array_border
        if upper.startswith("FORM:BORD "):
            border_value = upper.split(None, 1)[1].split(",")[0]
            if border_value not in {"SWAP", "NORM"}:
                self._push_error(-222, "Invalid array byte order")
            else:
                self.array_border = border_value
            return None
        if upper == "FORM?":
            return self.array_format
        if upper.startswith("FORM "):
            fmt = upper.split(None, 1)[1].split(",")[0].strip()
            if fmt not in {"ASC", "REAL"}:
                self._push_error(-222, "Invalid measurement format")
            else:
                self.array_format = fmt
            return None
        if upper.startswith("SENS:FUNC:VOLT?"):
            ch = self._channels_from_command(norm)[0]
            return "1" if self.channels[ch].measure_voltage_enabled else "0"
        if upper.startswith("SENS:FUNC:CURR?"):
            ch = self._channels_from_command(norm)[0]
            return "1" if self.channels[ch].measure_current_enabled else "0"
        if upper.startswith("SENS:FUNC:VOLT") or upper.startswith("SENS:FUNC:CURR"):
            kind = "voltage" if upper.startswith("SENS:FUNC:VOLT") else "current"
            enabled = self._argument_values(upper)[0] in {"1", "ON"}
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                if kind == "voltage":
                    st.measure_voltage_enabled = enabled
                else:
                    st.measure_current_enabled = enabled
            return None
        if upper.startswith("SENS:SWE:OFFS:POIN?"):
            return self._query_values(self._channels_from_command(norm), "sweep_offset_points")
        if upper.startswith("SENS:SWE:OFFS:POIN"):
            value = _integer(self._argument_values(norm)[0])
            for ch in self._channels_from_command(norm):
                self.channels[ch].sweep_offset_points = value
            return None
        if upper.startswith("SENS:SWE:TINT:RES?"):
            return self.channels[self._channels_from_command(norm)[0]].sweep_resolution
        if upper.startswith("SENS:SWE:TINT:RES"):
            mode = self._argument_values(norm)[0].upper()
            if mode not in {"RES20", "RES40"}:
                self._push_error(-222, f"Invalid time interval resolution: {mode}")
            else:
                for ch in self._channels_from_command(norm):
                    self.channels[ch].sweep_resolution = mode
            return None
        if upper.startswith("SENS:SWE:TINT?"):
            return self._query_values(self._channels_from_command(norm), "sweep_interval_s")
        if upper.startswith("SENS:SWE:TINT"):
            requested = _number(self._argument_values(norm)[0])
            if not math.isfinite(requested):
                raise _RejectedMessageError(-222, f"Data out of range: {requested}")
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                # Approximate the manual's interval quantization, not the
                # analog response or multi-channel memory scheduling.
                step = (
                    10.24e-6
                    if requested <= 20.48e-6
                    else 40.96e-6 if st.sweep_resolution == "RES40" else 20.48e-6
                )
                st.sweep_interval_s = max(step, int(requested / step + 0.5) * step)
            return None
        if upper.startswith("SENS:SWE:POIN?"):
            return self._query_values(self._channels_from_command(norm), "sweep_points")
        if upper.startswith("SENS:SWE:POIN"):
            value = _integer(self._argument_values(norm)[0])
            for ch in self._channels_from_command(norm):
                self.channels[ch].sweep_points = value
            return None
        if upper.startswith("TRIG:ACQ:SOUR"):
            if not upper.startswith("TRIG:ACQ:SOUR?"):
                source = self._argument_values(upper)[0]
                for ch in self._channels_from_command(norm):
                    self.channels[ch].trigger_acq_source = source
            return None
        if upper.startswith("TRIG:ACQ:VOLT:SLOP") or upper.startswith("TRIG:ACQ:CURR:SLOP"):
            if not upper.split(None, 1)[0].endswith("?"):
                slope = self._argument_values(upper)[0]
                for ch in self._channels_from_command(norm):
                    if upper.startswith("TRIG:ACQ:VOLT"):
                        self.channels[ch].trigger_acq_volt_slope = slope
                    else:
                        self.channels[ch].trigger_acq_curr_slope = slope
            return None
        if upper.startswith("TRIG:ACQ:VOLT") or upper.startswith("TRIG:ACQ:CURR"):
            if not upper.split(None, 1)[0].endswith("?"):
                try:
                    level = float(self._argument_values(norm)[0])
                except ValueError:
                    self._push_error(-222, f"Data out of range: {norm}")
                    return None
                for ch in self._channels_from_command(norm):
                    if upper.startswith("TRIG:ACQ:VOLT"):
                        self.channels[ch].trigger_acq_volt_level = level
                    else:
                        self.channels[ch].trigger_acq_curr_level = level
            return None
        if upper.startswith("INIT:ACQ"):
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                st.acquisition_generation += 1
                st.completed_generation = None
                st.acquisition_state = "waiting"
                st.operation_status |= 8 | 32  # WTG_meas and MEAS_active
                dynamic = self._dynamic_channel(ch)
                if dynamic is not None:
                    try:
                        dynamic.acquisition_arm(self._acquisition_config(ch))
                    except CouplingError as exc:
                        self._push_error(-221, f"Settings conflict: {exc}")
                        st.acquisition_state = "idle"
                        st.operation_status &= ~(8 | 32)
            return None
        if upper.startswith("TRIG:ACQ"):
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                if st.acquisition_state != "waiting":
                    self._push_error(-230, "Acquisition is not armed")
                    continue
                dynamic = self._dynamic_channel(ch)
                if dynamic is not None:
                    # A time-aware coupling decides when the capture completes.
                    try:
                        dynamic.acquisition_trigger(ch)
                    except CouplingError as exc:
                        self._push_error(-221, f"Settings conflict: {exc}")
                    self._refresh_dynamic_acquisitions()
                    continue
                st.acquisition_state = "complete"
                st.completed_generation = st.acquisition_generation
                st.operation_status &= ~(8 | 32)
            return None
        if upper.startswith("ABOR:ACQ"):
            for ch in self._channels_from_command(norm):
                st = self.channels[ch]
                st.acquisition_state = "aborted"
                st.completed_generation = None
                st.operation_status &= ~(8 | 32)
                dynamic = self._dynamic_channel(ch)
                if dynamic is not None:
                    with suppress(CouplingError):
                        dynamic.acquisition_abort(ch)
            return None
        if upper.startswith("FETC:ARR:VOLT?") or upper.startswith("FETCH:ARRAY:VOLTAGE?"):
            st = self.channels[self._channels_from_command(norm)[0]]
            if st.acquisition_state != "complete" or st.completed_generation != st.acquisition_generation:
                self._push_error(-230, "No completed acquisition buffer")
                return ""
            channel = self._channels_from_command(norm)[0]
            values = self._array_values(channel, "VOLT", st.voltage, st.sweep_points)
            if values is None:
                return ""
            if self.array_format == "REAL":
                fmt = "<" if self.array_border == "SWAP" else ">"
                payload = struct.pack(f"{fmt}{len(values)}f", *values)
                return encode_definite_length_block(payload) + b"\n"
            return ",".join(str(value) for value in values)
        if upper.startswith("FETC:ARR:CURR?") or upper.startswith("FETCH:ARRAY:CURRENT?"):
            st = self.channels[self._channels_from_command(norm)[0]]
            if st.acquisition_state != "complete" or st.completed_generation != st.acquisition_generation:
                self._push_error(-230, "No completed acquisition buffer")
                return ""
            channel = self._channels_from_command(norm)[0]
            values = self._array_values(channel, "CURR", st.current_limit, st.sweep_points)
            if values is None:
                return ""
            if self.array_format == "REAL":
                fmt = "<" if self.array_border == "SWAP" else ">"
                payload = struct.pack(f"{fmt}{len(values)}f", *values)
                return encode_definite_length_block(payload) + b"\n"
            return ",".join(str(value) for value in values)

        if header.startswith("MEAS:") or header.startswith("FETC:") or header.startswith("FETCH:"):
            channels = self._channels_from_command(norm)
            if header.startswith("MEAS:"):
                for channel in channels:
                    state = self.channels[channel]
                    if state.acquisition_state in {"waiting", "active"}:
                        dynamic = self._dynamic_channel(channel)
                        if dynamic is not None:
                            with suppress(CouplingError):
                                dynamic.acquisition_abort(channel)
                    state.acquisition_state = "idle"
                    state.completed_generation = None
                    state.operation_status &= ~(8 | 32)
            measurement_values: list[str] = []
            coupled: CoupledMeasurement | None = None
            coupling = self._coupling
            if coupling is not None and (
                coupling.source_channel in channels or coupling.load_channel in channels
            ):
                try:
                    coupled = coupling.measure(
                        self._snapshot(coupling.source_channel),
                        self._snapshot(coupling.load_channel),
                    )
                except CouplingError as exc:
                    # Never invent a value for a state the coupled model cannot represent.
                    self._push_error(-221, f"Settings conflict: {exc}")
                    return ""
            for channel in channels:
                state = self.channels[channel]
                active = state.enabled and not state.protection_active
                if coupled is not None and coupling is not None and channel == coupling.load_channel:
                    # An electronic load with its input off still measures the voltage at its
                    # terminals (the DUT's open-circuit output); only its current and power are 0.
                    measured_voltage = coupled.load_voltage_v if not state.protection_active else 0.0
                    measured_current = coupled.load_current_a if active else 0.0
                    measured_power = coupled.load_power_w if active else 0.0
                elif coupled is not None and coupling is not None and channel == coupling.source_channel:
                    measured_voltage = coupled.source_voltage_v if active else 0.0
                    measured_current = coupled.source_current_a if active else 0.0
                    measured_power = measured_voltage * measured_current
                elif state.is_sim_load or state.is_real_load:
                    measured_voltage = state.load_voltage if active else 0.0
                    measured_current = state.load_current if active else 0.0
                    measured_power = (
                        state.load_power or measured_voltage * measured_current
                    ) if active else 0.0
                else:
                    measured_voltage = state.voltage if active else 0.0
                    if state.is_smu and state.smu_mode == "CURR":
                        measured_current = state.current if active else 0.0
                    else:
                        measured_current = (
                            min(state.current_limit, abs(state.voltage) / 10.0)
                            if active
                            else 0.0
                        )
                    measured_power = measured_voltage * measured_current

                if "VOLT" in header:
                    value = measured_voltage
                elif "CURR" in header:
                    value = measured_current
                elif "POW" in header:
                    if (
                        not state.model.startswith(("N676", "N678", "N679"))
                        and not state.is_sim_load
                    ):
                        self._push_error(310, "The command is not supported by this model")
                        return ""
                    value = measured_power
                else:
                    self._push_error(-113, f"Undefined header: {command}")
                    return ""
                measurement_values.append(str(value))
            return ",".join(measurement_values)

        self._push_error(-113, f"Undefined header: {command}")
        return "" if norm.rstrip().endswith("?") else None


_DISABLE_BUILTIN_ERROR_QUEUE = "\x00__n6700_simulator_disabled_error_query__\x00"


def build_simulated_transport(
    models: dict[int, str] | None = None,
    *,
    mainframe_model: str = "N6705C",
    sequence_step_base: int = 0,
    channel_groups: Iterable[Iterable[int]] | None = None,
    grouped_channel_count: str = "physical",
) -> ScriptedScpiTransport:
    """Build a scripted transport whose replies come from :class:`SimN6700Instrument`."""
    instrument = SimN6700Instrument(
        models,
        mainframe_model=mainframe_model,
        sequence_step_base=sequence_step_base,
        channel_groups=channel_groups,
        grouped_channel_count=grouped_channel_count,
    )
    transport = ScriptedScpiTransport(
        descriptor=TransportDescriptor(kind="simulated", address="sim://n6700"),
        error_query=_DISABLE_BUILTIN_ERROR_QUEUE,
        unknown_command_error=None,
    )
    transport.on_predicate(lambda _command: True, lambda command: instrument.execute(command))
    transport.instrument = instrument  # type: ignore[attr-defined]
    return transport
