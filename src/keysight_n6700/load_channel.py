"""Typed API of electronic-load channels."""

from __future__ import annotations

import hashlib
import logging
import math
import threading
from collections.abc import Callable, Sequence
from time import monotonic, sleep
from typing import ClassVar, Literal, NamedTuple

from scpi_driver_core.execution.polling import poll_until

from ._translate import translated
from .acquisition import AcquisitionSnapshot, AcquisitionState, AcquisitionTracker, DigitizeTiming
from .channel_base import (
    _TRANSIENT_IN_PROGRESS,
    BaseChannel,
    _DriverProtocol,
    _lost_transient_error,
    _ProfileCodec,
    forget_profiles_after,
)
from .exceptions import (
    DriverArgumentValueError,
    DriverCommandRejectedError,
    DriverError,
    DriverMalformedResponseError,
    DriverOperationUncertainError,
    DriverPreconditionError,
    DriverTimeoutError,
    DriverUnsupportedOperationError,
    DriverUnsupportedValueError,
)
from .module_capabilities import ChannelCapabilities
from .scpi import (
    format_bool,
    format_channel_list,
    format_float,
    parse_digitize_ascii,
    parse_digitize_real32,
    require_number,
)
from .types import (
    ArrayMeasurement,
    LoadProfileConfiguration,
    LoadProfileKind,
    LoadProfileMode,
    LoadTransientStatus,
    LoadTransientToken,
)
from .waveforms import (
    USER_DEFINED_MAXIMUM_POINTS,
    RepeatCount,
    normalize_repeat_count,
    normalize_trigger_flags,
    repeat_scpi,
)

_log = logging.getLogger("keysight_n6700.channel")  # the public module, not this file


class _SenseState(NamedTuple):
    """Pre-capture SENSe settings that a digitizer configuration overwrites."""

    voltage_enabled: bool
    current_enabled: bool
    interval_s: float
    points: int
    offset_points: int


class ElectronicLoadChannel(_ProfileCodec, BaseChannel):
    """Electronic-load channel API for verified N679xA models and SIM_LOAD."""

    _MODE_TO_SCPI: ClassVar[dict[str, str]] = {
        "cc": "CURR",
        "cv": "VOLT",
        "cr": "RES",
        "cp": "POW",
    }
    _SCPI_TO_MODE: ClassVar[dict[str, Literal["cc", "cv", "cr", "cp"]]] = {
        "CURR": "cc",
        "VOLT": "cv",
        "RES": "cr",
        "POW": "cp",
    }
    _TRIGGER_SOURCE_TO_SCPI: ClassVar[dict[str, str]] = {
        "bus": "BUS",
        "voltage": "VOLT",
        "current": "CURR",
        "external": "EXT",
        "transient": "TRAN",
    }

    def __init__(self, driver: _DriverProtocol, channel: int, capabilities: ChannelCapabilities) -> None:
        super().__init__(driver, channel, capabilities)
        self._digitize_function: Literal["voltage", "current", "both"] | None = None
        self._digitize_interval_s: float | None = None
        self._digitize_offset_points: int | None = None
        self._digitize_timing: DigitizeTiming | None = None
        self._digitize_previous_format: str | None = None
        self._digitize_previous_sense: _SenseState | None = None
        self._sense_restore_status: str = "not_needed"
        self._acquisition = AcquisitionTracker()
        self._profile_lock = threading.RLock()
        self._profile_generation = 0
        self._profile_state = "idle"
        self._profile_config: LoadProfileConfiguration | None = None
        self._profile_trigger_source = "bus"
        self._profile_triggered_at: float | None = None
        self._profile_lost = False

    def _invalidate_discovery(self) -> None:
        super()._invalidate_discovery()
        with self._profile_lock:
            # See PowerSupplyChannel._invalidate_discovery().
            if self._profile_state in {*_TRANSIENT_IN_PROGRESS, "unknown"}:
                self._profile_lost = True
            self._profile_generation += 1
            self._profile_config = None
            self._profile_state = "unknown"

    def _transient_in_progress(self) -> bool:
        return self._profile_state in _TRANSIENT_IN_PROGRESS

    def _forget_profile(self, *, reset: bool = False) -> None:
        with self._profile_lock:
            if reset:
                self._profile_trigger_source = "bus"
                # No capture is held here: the lease refuses *RST and *TST?.
                self._forget_digitize_configuration()
                self._digitize_previous_sense = None
                self._digitize_previous_format = None
            if self._profile_config is None:
                return
            self._profile_generation += 1
            self._profile_config = None
            self._profile_state = "unknown"
            self._profile_triggered_at = None

    def _forget_digitize_configuration(self) -> None:
        """The sweep settings are about to change or have changed: arming needs a new configure."""
        self._digitize_function = None
        self._digitize_interval_s = None
        self._digitize_offset_points = None
        self._digitize_timing = None
        self._acquisition.forget()

    @property
    def digitize_status(self) -> AcquisitionSnapshot:
        """Conservative driver-observed state of this channel's latest capture."""
        return self._acquisition.snapshot()

    @property
    def digitize_timing(self) -> DigitizeTiming | None:
        """Last instrument-verified sweep configuration, or None."""
        return self._digitize_timing

    def _require_verified_or_sim(self) -> None:
        if self.capabilities.module_type != "electronic_load":
            raise DriverUnsupportedOperationError(
                f"channel {self.channel} is not an electronic load"
            )
        if (
            self.capabilities.model != "SIM_LOAD"
            and not self.capabilities.verified_real_load_commands
        ):
            raise DriverUnsupportedOperationError(
                "electronic-load SCPI commands are not verified for this exact module"
            )

    @property
    def _is_sim(self) -> bool:
        return self.capabilities.model == "SIM_LOAD"

    def input_on(self) -> None:
        """Switch the input on; see :meth:`set_input`."""
        self.set_input(True)

    def input_off(self) -> None:
        """Switch the input off; see :meth:`set_input`."""
        self.set_input(False)

    def set_input(self, enabled: bool) -> None:
        """Switch the input on or off, then read it back (``OUTP?``, ``SIM:LOAD:INP?``).

        Switching off sends the input-off first, with no error-queue read
        before it, and does not wait for another thread's call on the alias.

        Switching on first checks the SCPI error queue, whatever the strict
        error checking says, and never enables over a queued error. If enabling
        an OFF input fails, the input is switched off again (verified) and the
        outcome is added to the error. An input that was already ON is never
        switched off: the error says ``channel N output is STILL ON`` (or
        ``UNKNOWN and may still be ON``).
        """
        self._require_verified_or_sim()
        self._assert_discovery_valid()
        if enabled:
            self._configure_then_enable(lambda: None, enable=True, verify=True)
        else:
            self._set_enable_state_verified(False)

    def _write_input(self, enabled: bool) -> None:
        """Bare input switch, without readback; the driver's verified path wraps it."""
        self._require_verified_or_sim()
        if self._is_sim:
            self._write(f"SIM:LOAD:INP {format_bool(enabled)},{self._chan}")
        else:
            self._write(f"OUTP {format_bool(enabled)},{self._chan}")

    def get_input(self) -> bool:
        self._require_verified_or_sim()
        if self._is_sim:
            return self._query_bool(f"SIM:LOAD:INP? {self._chan}")
        return self._query_bool(f"OUTP? {self._chan}")

    def _get_enable_state(self) -> bool | None:
        return self.get_input()

    def _set_enable_state(self, enabled: bool) -> None:
        self._write_input(enabled)

    def set_load_mode(self, mode: Literal["cc", "cv", "cr", "cp"]) -> None:
        """Select the load's priority mode.

        Changing the mode turns an N679xA input off and returns its settings to
        their ``*RST`` values, so a configured LIST/ARB profile must be
        configured again. Program levels and limits after this call.
        """
        self._require_verified_or_sim()
        if mode not in self._MODE_TO_SCPI:
            raise DriverUnsupportedValueError(
                f"invalid load mode {mode!r}", code="LPDS-ARG-017"
            )
        if self._is_sim:
            self._write(f"SIM:LOAD:MODE {mode.upper()},{self._chan}")
            return
        command = f"FUNC {self._MODE_TO_SCPI[mode]},{self._chan}"
        with self._channel_transaction(self._profile_lock):
            config = self._profile_config
            # A profile is only accepted in its own priority mode, so
            # selecting that mode again is not a switch.
            if config is not None and config.mode == mode:
                self._write(command)
                return
            with forget_profiles_after(self._forget_profile):
                self._write(command)

    def get_load_mode(self) -> Literal["cc", "cv", "cr", "cp"]:
        self._require_verified_or_sim()
        if self._is_sim:
            reply = self._query(f"SIM:LOAD:MODE? {self._chan}").strip().lower()
            if reply in self._MODE_TO_SCPI:
                return reply  # type: ignore[return-value]
            raise DriverMalformedResponseError(
                f"invalid SIM load mode {reply!r}", code="LPDS-PRT-014"
            )
        reply = self._query(f"FUNC? {self._chan}").strip().upper()
        for scpi_mode, mode in self._SCPI_TO_MODE.items():
            if scpi_mode in reply:
                return mode
        raise DriverMalformedResponseError(
            f"unrecognized load priority mode reply: {reply!r}", code="LPDS-PRT-014"
        )

    def _set_level(self, name: str, command: str, value: float) -> None:
        self._require_verified_or_sim()
        level = require_number(name, value, minimum=0.0)
        self._write(f"{command} {level:.12g},{self._chan}")

    def set_load_current(self, value: float) -> None:
        self._set_level(
            "load_current", "SIM:LOAD:CURR" if self._is_sim else "CURR", value
        )

    def get_load_current(self) -> float:
        self._require_verified_or_sim()
        return self._query_float(
            f"{'SIM:LOAD:CURR' if self._is_sim else 'CURR'}? {self._chan}"
        )

    def set_load_voltage(self, value: float) -> None:
        self._set_level(
            "load_voltage", "SIM:LOAD:VOLT" if self._is_sim else "VOLT", value
        )

    def get_load_voltage(self) -> float:
        self._require_verified_or_sim()
        return self._query_float(
            f"{'SIM:LOAD:VOLT' if self._is_sim else 'VOLT'}? {self._chan}"
        )

    def set_load_resistance(self, value: float) -> None:
        self._set_level(
            "load_resistance", "SIM:LOAD:RES" if self._is_sim else "RES", value
        )

    def get_load_resistance(self) -> float:
        self._require_verified_or_sim()
        return self._query_float(
            f"{'SIM:LOAD:RES' if self._is_sim else 'RES'}? {self._chan}"
        )

    def set_load_power(self, value: float) -> None:
        self._set_level(
            "load_power", "SIM:LOAD:POW" if self._is_sim else "POW", value
        )

    def get_load_power(self) -> float:
        self._require_verified_or_sim()
        return self._query_float(
            f"{'SIM:LOAD:POW' if self._is_sim else 'POW'}? {self._chan}"
        )

    def set_load_current_limit(self, value: float) -> None:
        self._require_verified_or_sim()
        if self._is_sim:
            raise DriverUnsupportedOperationError("current limit is not modeled by SIM_LOAD")
        current = require_number("load_current_limit", value, minimum=0.0)
        self._write(f"CURR:LIM {current:.12g},{self._chan}")

    def get_load_current_limit(self) -> float:
        self._require_verified_or_sim()
        if self._is_sim:
            raise DriverUnsupportedOperationError("current limit is not modeled by SIM_LOAD")
        return self._query_float(f"CURR:LIM? {self._chan}")

    def set_load_voltage_on(self, value: float) -> float:
        """Program ``VOLT:INH:VON`` and return the instrument's verified readback.

        The load does not sink below this input voltage, so CP's worst-case
        current is ``maximum_level / VON``. The write is followed by an SCPI
        error-queue check and a readback; a rejected command or a readback that
        differs from the request raises instead of returning an unverified value.
        """
        self._require_verified_or_sim()
        if self._is_sim:
            raise DriverUnsupportedOperationError("voltage-on level is not modeled by SIM_LOAD")
        level = require_number("load_voltage_on", value, minimum=0.0)
        self._write(f"VOLT:INH:VON {level:.12g},{self._chan}")
        self._driver.check_errors()
        readback = self.get_load_voltage_on()
        if not math.isclose(readback, level, rel_tol=1e-3, abs_tol=1e-3):
            raise DriverPreconditionError(
                f"VOLT:INH:VON readback {readback:g} V does not match requested {level:g} V"
            )
        return readback

    def get_load_voltage_on(self) -> float:
        self._require_verified_or_sim()
        if self._is_sim:
            raise DriverUnsupportedOperationError("voltage-on level is not modeled by SIM_LOAD")
        return self._query_float(f"VOLT:INH:VON? {self._chan}")

    def configure_cc(self, current: float, *, input_on: bool = False, verify: bool = True) -> None:
        """Select constant-current mode and program it.

        With ``input_on=True`` the input is enabled last, only after the SCPI
        error queue has been read back empty, and its state is verified.
        ``verify=False`` skips the error-queue check only when ``input_on`` is
        false: a call that enables the input always checks.

        A failed setting raises and never switches the input on. An input that
        was already ON is not switched off, and the error says so.
        """

        def program() -> None:
            self.set_load_mode("cc")
            self.set_load_current(current)

        self._configure_then_enable(program, enable=input_on, verify=verify)

    def configure_cv(
        self,
        voltage: float,
        *,
        current_limit: float | None = None,
        input_on: bool = False,
        verify: bool = True,
    ) -> None:
        """Select constant-voltage mode and program it.

        ``input_on`` and ``verify`` work as in :meth:`configure_cc`.
        """

        def program() -> None:
            self.set_load_mode("cv")
            self.set_load_voltage(voltage)
            if current_limit is not None:
                self.set_load_current_limit(current_limit)

        self._configure_then_enable(program, enable=input_on, verify=verify)

    def configure_cr(
        self, resistance: float, *, input_on: bool = False, verify: bool = True
    ) -> None:
        """Select constant-resistance mode and program it.

        ``input_on`` and ``verify`` work as in :meth:`configure_cc`.
        """

        def program() -> None:
            self.set_load_mode("cr")
            self.set_load_resistance(resistance)

        self._configure_then_enable(program, enable=input_on, verify=verify)

    def configure_cp(self, power: float, *, input_on: bool = False, verify: bool = True) -> None:
        """Select constant-power mode and program it.

        ``input_on`` and ``verify`` work as in :meth:`configure_cc`.
        """

        def program() -> None:
            self.set_load_mode("cp")
            self.set_load_power(power)

        self._configure_then_enable(program, enable=input_on, verify=verify)

    # -- Digitized/buffered measurement (SENS:SWEep + TRIG:ACQuire + FETC:ARRay) --
    #
    # Per the N6705C manual's "Digitizing Measurements" chapter (see
    # Keysight_documents/N6791A_manual.pdf.md): the same remote-only command
    # surface the N679xA "Load Model Differences" table marks available
    # ("SCPI command array readback", "SCPI command programmable sample
    # rate"). Unlike the plain load setpoints above, there is no simulated-
    # waveform twin for this — SIM_LOAD raises, the same precedent
    # set_load_current_limit uses for real-hardware-only behavior the
    # simulator cannot meaningfully model.

    # -- LIST / ARB load profiles --------------------------------------------
    #
    # Commands follow the N6705 Programmer's Reference [SOURce:]LIST and ARB
    # subsystems, which mark POWer/RESistance as N679xA-only. Behaviour on an
    # N6700C (E.02.09) with an N6791A was confirmed on hardware with the input
    # OFF: every LIST and ARB type is accepted with exact readback, a LIST is
    # started by its channel's TRIG:TRAN:SOUR, and an ARB by the mainframe-wide
    # TRIG:ARB:SOUR, whose IMMediate default starts the ARB at INIT:TRAN.

    _PROFILE_SCPI: ClassVar[tuple[str, ...]] = ("CURR", "VOLT", "RES", "POW")
    # The ARB data node is spelled :RESISTANCE with no short form; ARB:RES:...
    # returns -113 on N6700C E.02.09, while ARB:FUNC:TYPE accepts/returns RES.
    _ARB_NODE: ClassVar[dict[str, str]] = {
        "CURR": "CURR",
        "VOLT": "VOLT",
        "RES": "RESISTANCE",
        "POW": "POW",
    }
    _PROFILE_UNITS: ClassVar[dict[str, str]] = {"cc": "A", "cv": "V", "cr": "ohm", "cp": "W"}
    _LIST_MAXIMUM_POINTS = 512
    _CDW_MINIMUM_DWELL_S = 10.24e-6
    _CDW_MAXIMUM_DWELL_S = 0.30
    _MAXIMUM_CDW_ASCII_COMMAND_BYTES = 65_536
    _WTG_TRANSIENT = 16
    _TRANSIENT_ACTIVE = 64
    _UNSUPPORTED_SCPI_CODES = frozenset({-113, -241})
    _COMPLETE_TIMEOUT_MARGIN_S = 2.0
    _COMPLETE_TIMEOUT_MARGIN_FRACTION = 0.1

    def _require_profile_support(self, kind: LoadProfileKind) -> None:
        self._require_verified_or_sim()
        if self._is_sim or not self.capabilities.supports_list_mode:
            raise DriverUnsupportedOperationError(
                f"{self.capabilities.model} does not advertise load LIST/ARB support"
            )
        if kind != "list" and self.capabilities.arb_trigger_dialect != "mainframe_global":
            raise DriverUnsupportedOperationError(
                f"{self.capabilities.model} in {self.capabilities.mainframe_model or 'unknown mainframe'} "
                "has no approved load ARB trigger dialect"
            )

    def _profile_scpi(self, mode: LoadProfileMode) -> str:
        if mode not in self._MODE_TO_SCPI:
            raise DriverArgumentValueError(f"mode must be one of cc, cv, cr, cp; got {mode!r}")
        return self._MODE_TO_SCPI[mode]

    def _validate_load_profile(
        self,
        kind: LoadProfileKind,
        mode: LoadProfileMode,
        levels: Sequence[float],
        *,
        minimum: float,
        maximum: float,
        maximum_points: int,
        maximum_current_a: float | None,
    ) -> tuple[tuple[float, ...], float, float]:
        """Offline checks: mode, envelope ordering, points and current bound."""
        self._require_profile_support(kind)
        self._profile_scpi(mode)
        unit = self._PROFILE_UNITS[mode]
        low = self._finite(minimum, "minimum_level")
        high = self._finite(maximum, "maximum_level")
        if low < 0 or high <= low:
            raise DriverArgumentValueError(
                "load profile bounds require 0 <= minimum_level < maximum_level"
            )
        if mode == "cr" and low <= 0:
            # Zero ohms is a short circuit across the source under test.
            raise DriverArgumentValueError("resistance profiles require minimum_level > 0 ohm")
        values = self._finite_values(levels, "levels")
        if len(values) > maximum_points:
            raise DriverArgumentValueError(f"levels exceeds {maximum_points} points")
        if any(value < low or value > high for value in values):
            raise DriverArgumentValueError(
                f"every level must stay within the approved {low:g}..{high:g} {unit} envelope"
            )
        if mode == "cc":
            if maximum_current_a is not None:
                raise DriverArgumentValueError(
                    "maximum_current_a applies to cv/cr/cp profiles; in cc mode "
                    "maximum_level is the current bound"
                )
        elif maximum_current_a is None or self._finite(maximum_current_a, "maximum_current_a") <= 0:
            raise DriverArgumentValueError(
                f"{mode} profiles require maximum_current_a > 0: the sinking current is "
                "not the programmed quantity"
            )
        return values, low, high

    def get_load_range(self, mode: LoadProfileMode) -> float:
        """Live range of ``mode``'s quantity: A (cc), V (cv), ohm (cr) or W (cp)."""
        self._require_verified_or_sim()
        if self._is_sim:
            raise DriverUnsupportedOperationError("load ranges are not modeled by the simulator")
        scpi = self._profile_scpi(mode)
        return self._parse_float(self._query(f"{scpi}:RANG? {self._chan}"), f"{scpi} range")

    def _check_load_envelope(
        self, mode: LoadProfileMode, low: float, high: float, maximum_current_a: float | None
    ) -> float | None:
        """Live checks: priority mode, range, protection and current limit."""
        scpi = self._MODE_TO_SCPI[mode]
        function = self._query(f"FUNC? {self._chan}").strip().upper()
        if not function.startswith(scpi):
            raise DriverPreconditionError(
                f"{mode} load profile requires priority mode FUNC {scpi}; "
                f"the load is in {function!r} (call set_load_mode() first)"
            )
        live_range = self.get_load_range(mode)
        if high > live_range:
            raise DriverArgumentValueError(
                f"approved maximum {high:g} {self._PROFILE_UNITS[mode]} exceeds the "
                f"instrument range {live_range:g}"
            )
        protection = self.get_protection_status()
        if protection.active:
            raise DriverPreconditionError(
                f"load profiles require cleared protection; STAT:QUES:COND={protection.raw_status}"
            )
        if mode == "cc":
            return None
        # Worst-case sinking current from instrument-enforced settings only.
        # CURR:LIM applies in voltage priority alone (+315 otherwise).
        if mode == "cv":
            bound = self._parse_float(self._query(f"CURR:LIM? {self._chan}"), "load current limit")
            remedy = "lower it with set_load_current_limit()"
        elif mode == "cp":
            # I = P/V, and the load does not sink below the voltage-on level.
            von = self._parse_float(
                self._query(f"VOLT:INH:VON? {self._chan}"), "load voltage-on level"
            )
            if von <= 0:
                raise DriverPreconditionError(
                    "power profiles require a positive voltage-on level (VOLT:INH:VON) to bound current"
                )
            bound = high / von
            remedy = f"raise VOLT:INH:VON above {von:g} V or lower maximum_level"
        else:
            # I = V/R, and the input cannot exceed the live voltage range.
            voltage_range = self.get_load_range("cv")
            bound = voltage_range / low
            remedy = f"raise minimum_level or select a voltage range below {voltage_range:g} V"
        if maximum_current_a is None or bound > maximum_current_a:
            raise DriverPreconditionError(
                f"worst-case {mode} sinking current {bound:g} A exceeds maximum_current_a "
                f"{maximum_current_a} A; {remedy}"
            )
        return bound

    def _check_profile_errors(self, feature: str) -> None:
        """Map "feature absent" SCPI errors to a clean unsupported-operation error."""
        try:
            self._driver.check_errors()
        except DriverCommandRejectedError as exc:
            codes = {code for code, _ in exc.scpi_errors}
            if codes & self._UNSUPPORTED_SCPI_CODES:
                raise DriverUnsupportedOperationError(
                    f"{self.capabilities.model} channel {self.channel} rejected {feature} "
                    f"commands as unsupported: {list(exc.scpi_errors)}"
                ) from exc
            raise

    def _assert_load_modes(self, mode: LoadProfileMode, expected: str) -> None:
        """The driven quantity is in ``expected``; the other three stayed FIX."""
        driven = self._MODE_TO_SCPI[mode]
        for scpi in self._PROFILE_SCPI:
            want = expected if scpi == driven else "FIX"
            if not self._query(f"{scpi}:MODE? {self._chan}").strip().upper().startswith(want):
                raise DriverOperationUncertainError(f"{scpi} mode did not read back {want}")

    def _stop_profile_system(self, *, timeout_s: float = 2.0) -> None:
        # ABORt does not stop continuous initiation, so turn that off first. A
        # rejected or stale-error first write must not suppress the abort.
        try:
            self._write(f"INIT:CONT:TRAN OFF,{self._chan}")
        finally:
            self._write(f"ABOR:TRAN {self._chan}")
        # ABOR:TRAN settles asynchronously (~0.2 s for an armed N6791A ARB);
        # MODE changes before idle are refused with +308.
        deadline = monotonic() + timeout_s
        while True:
            raw = self._parse_integer(self._query(f"STAT:OPER:COND? {self._chan}"), "operation status")
            if not raw & (self._WTG_TRANSIENT | self._TRANSIENT_ACTIVE):
                return
            if monotonic() >= deadline:
                raise DriverOperationUncertainError(
                    f"channel {self.channel} transient system did not return to idle after ABOR:TRAN",
                    details={"operation_status": raw},
                )
            sleep(0.01)

    def _profile_configuration_failed(self, primary: BaseException) -> None:
        """Best-effort return to FIX without ever replacing ``primary``."""
        failures: list[str] = []
        try:
            self._stop_profile_system()
        except BaseException as cleanup_error:
            failures.append(f"abort: {type(cleanup_error).__name__}: {cleanup_error}")
        for command in [f"{scpi}:MODE FIX,{self._chan}" for scpi in self._PROFILE_SCPI]:
            try:
                self._write(command)
            except BaseException as cleanup_error:
                failures.append(f"{command}: {type(cleanup_error).__name__}: {cleanup_error}")
        self._profile_generation += 1
        self._profile_state = "unknown"
        self._profile_config = None
        outcome = "cleanup completed" if not failures else "cleanup failures: " + "; ".join(failures)
        if isinstance(primary, DriverError):
            primary.details["load_profile_configuration_cleanup"] = outcome
        if hasattr(primary, "add_note"):
            primary.add_note(f"load profile configuration {outcome}")

    def _run_profile_configuration(
        self,
        mode: LoadProfileMode,
        low: float,
        high: float,
        maximum_current_a: float | None,
        program: Callable[[], None],
        verify: Callable[[float | None], LoadProfileConfiguration],
    ) -> LoadProfileConfiguration:
        """Input-OFF guarded program/verify transaction with cleanup on failure.

        Holds the alias lock but not the core client lock, see
        :meth:`PowerSupplyChannel._run_configuration`.
        """
        with self._channel_transaction(self._profile_lock):
            # Checked before any write: a refused call must not abort a
            # profile that is already running on an energized input.
            if self.get_input():
                raise DriverPreconditionError(
                    "load profiles must be configured while the input is OFF"
                )
            limit = self._check_load_envelope(mode, low, high, maximum_current_a)
            try:
                self._profile_generation += 1
                self._stop_profile_system()
                for scpi in self._PROFILE_SCPI:
                    self._write(f"{scpi}:MODE FIX,{self._chan}")
                program()
                config = verify(limit)
            except BaseException as primary:
                self._profile_configuration_failed(primary)
                raise
            self._profile_config = config
            self._profile_state = "configured"
            return config

    def configure_load_list(
        self,
        mode: LoadProfileMode,
        levels: Sequence[float],
        dwell_s: float | Sequence[float],
        *,
        maximum_level: float,
        minimum_level: float = 0.0,
        maximum_current_a: float | None = None,
        repeat_count: RepeatCount = 1,
        step_mode: Literal["auto", "once"] = "auto",
        terminate_last: bool = False,
        maximum_duration_s: float = 60.0,
        begin_step_triggers: bool | Sequence[bool] = False,
        end_step_triggers: bool | Sequence[bool] = False,
    ) -> LoadProfileConfiguration:
        """Configure and verify a bounded LIST (up to 512 steps) without enabling the input.

        ``mode`` selects the listed quantity and must match the load's priority
        mode. ``maximum_current_a`` is required for cv/cr/cp and must cover the
        worst-case sinking current: ``CURR:LIM`` (cv), ``maximum_level / VOLT:INH:VON``
        (cp) or ``VOLT:RANG / minimum_level`` (cr).
        """
        values, low, high = self._validate_load_profile(
            "list",
            mode,
            levels,
            minimum=minimum_level,
            maximum=maximum_level,
            maximum_points=self._LIST_MAXIMUM_POINTS,
            maximum_current_a=maximum_current_a,
        )
        dwells = self._normalize_dwells(dwell_s, len(values), maximum_s=self._maximum_dwell_s)
        repeat = normalize_repeat_count(repeat_count, 256)
        if step_mode not in {"auto", "once"}:
            raise DriverArgumentValueError("step_mode must be 'auto' or 'once'")
        begin = normalize_trigger_flags(begin_step_triggers, len(values), "begin_step_triggers")
        end = normalize_trigger_flags(end_step_triggers, len(values), "end_step_triggers")
        duration_limit = self._require_duration(sum(dwells), repeat, maximum_duration_s)
        scpi = self._MODE_TO_SCPI[mode]
        label = f"LIST {scpi}"

        def program() -> None:
            self._write(f"LIST:{scpi} {self._csv(values)},{self._chan}")
            self._write(f"LIST:DWEL {self._csv(dwells)},{self._chan}")
            self._write(f"LIST:TOUT:BOST {self._flags_csv(begin)},{self._chan}")
            self._write(f"LIST:TOUT:EOST {self._flags_csv(end)},{self._chan}")
            self._write(f"LIST:COUN {repeat_scpi(repeat)},{self._chan}")
            self._write(f"LIST:STEP {step_mode.upper()},{self._chan}")
            self._write(f"LIST:TERM:LAST {format_bool(terminate_last)},{self._chan}")
            self._write(f"{scpi}:MODE LIST,{self._chan}")
            self._check_profile_errors(f"load {mode} LIST")

        def verify(limit: float | None) -> LoadProfileConfiguration:
            level_readback = self._parse_csv_floats(self._query(f"LIST:{scpi}? {self._chan}"), label)
            dwell_readback = self._parse_csv_floats(
                self._query(f"LIST:DWEL? {self._chan}"), "LIST dwell"
            )
            self._assert_profile_readback(values, level_readback, label)
            self._assert_dwell_readback(dwells, dwell_readback, "LIST dwell")
            self._require_quantized_duration(sum(dwell_readback), repeat, duration_limit, "LIST")
            if self._parse_repeat(self._query(f"LIST:COUN? {self._chan}"), "LIST repeat count") != repeat:
                raise DriverOperationUncertainError("LIST repeat-count readback mismatch")
            if not self._query(f"LIST:STEP? {self._chan}").strip().upper().startswith(step_mode.upper()):
                raise DriverOperationUncertainError("LIST step-mode readback mismatch")
            if self._parse_boolean(
                self._query(f"LIST:TERM:LAST? {self._chan}"), "LIST termination"
            ) != bool(terminate_last):
                raise DriverOperationUncertainError("LIST termination readback mismatch")
            self._assert_flags_readback(
                begin,
                self._parse_flags(self._query(f"LIST:TOUT:BOST? {self._chan}"), "LIST BOST"),
                "LIST begin-of-step trigger",
            )
            self._assert_flags_readback(
                end,
                self._parse_flags(self._query(f"LIST:TOUT:EOST? {self._chan}"), "LIST EOST"),
                "LIST end-of-step trigger",
            )
            self._assert_load_modes(mode, "LIST")
            return LoadProfileConfiguration(
                channel=self.channel,
                kind="list",
                mode=mode,
                levels=level_readback,
                dwell_s=dwell_readback,
                repeat_count=repeat,
                terminate_last=bool(terminate_last),
                minimum_level=low,
                maximum_level=high,
                worst_case_current_a=limit,
                step_mode=step_mode,
                begin_step_triggers=begin,
                end_step_triggers=end,
            )

        return self._run_profile_configuration(mode, low, high, maximum_current_a, program, verify)

    def _verify_arb_common(
        self, mode: LoadProfileMode, shape: str, repeat: RepeatCount, terminate_last: bool
    ) -> None:
        if self._parse_repeat(self._query(f"ARB:COUN? {self._chan}"), "ARB repeat count") != repeat:
            raise DriverOperationUncertainError("ARB repeat-count readback mismatch")
        if self._parse_boolean(
            self._query(f"ARB:TERM:LAST? {self._chan}"), "ARB termination"
        ) != bool(terminate_last):
            raise DriverOperationUncertainError("ARB termination readback mismatch")
        function = self._query(f"ARB:FUNC:TYPE? {self._chan}").strip().upper()
        shape_readback = self._query(f"ARB:FUNC:SHAP? {self._chan}").strip().upper()
        if not function.startswith(self._MODE_TO_SCPI[mode]) or not shape_readback.startswith(shape):
            raise DriverOperationUncertainError("ARB function/shape readback mismatch")
        self._assert_load_modes(mode, "ARB")

    def configure_load_arb(
        self,
        mode: LoadProfileMode,
        levels: Sequence[float],
        dwell_s: float | Sequence[float],
        *,
        maximum_level: float,
        minimum_level: float = 0.0,
        maximum_current_a: float | None = None,
        repeat_count: RepeatCount = 1,
        terminate_last: bool = False,
        maximum_duration_s: float = 60.0,
        begin_step_triggers: bool | Sequence[bool] = False,
    ) -> LoadProfileConfiguration:
        """Configure and verify a user-defined ARB (up to 511 points, one dwell per point).

        Same envelope rules as :meth:`configure_load_list`; ``mode`` may also
        be ``'cr'`` or ``'cp'``, the N679xA-only resistance and power ARB types.
        """
        values, low, high = self._validate_load_profile(
            "arb",
            mode,
            levels,
            minimum=minimum_level,
            maximum=maximum_level,
            maximum_points=USER_DEFINED_MAXIMUM_POINTS,
            maximum_current_a=maximum_current_a,
        )
        dwells = self._normalize_dwells(dwell_s, len(values), maximum_s=self._maximum_dwell_s)
        repeat = normalize_repeat_count(repeat_count, 16_777_216)
        begin = normalize_trigger_flags(begin_step_triggers, len(values), "begin_step_triggers")
        duration_limit = self._require_duration(sum(dwells), repeat, maximum_duration_s)
        scpi = self._MODE_TO_SCPI[mode]
        node = self._ARB_NODE[scpi]
        label = f"ARB {scpi} UDEF level"

        def program() -> None:
            self._write(f"ARB:FUNC:TYPE {scpi},{self._chan}")
            self._write(f"ARB:FUNC:SHAP UDEF,{self._chan}")
            self._write(f"ARB:{node}:UDEF:LEV {self._csv(values)},{self._chan}")
            self._write(f"ARB:{node}:UDEF:DWEL {self._csv(dwells)},{self._chan}")
            self._write(f"ARB:{node}:UDEF:BOST {self._flags_csv(begin)},{self._chan}")
            self._write(f"ARB:COUN {repeat_scpi(repeat)},{self._chan}")
            self._write(f"ARB:TERM:LAST {format_bool(terminate_last)},{self._chan}")
            self._write(f"{scpi}:MODE ARB,{self._chan}")
            self._check_profile_errors(f"load {mode} ARB")

        def verify(limit: float | None) -> LoadProfileConfiguration:
            level_readback = self._parse_csv_floats(
                self._query(f"ARB:{node}:UDEF:LEV? {self._chan}"), label
            )
            dwell_readback = self._parse_csv_floats(
                self._query(f"ARB:{node}:UDEF:DWEL? {self._chan}"), "ARB UDEF dwell"
            )
            self._assert_profile_readback(values, level_readback, label)
            self._assert_dwell_readback(dwells, dwell_readback, "ARB UDEF dwell")
            self._require_quantized_duration(sum(dwell_readback), repeat, duration_limit, "ARB")
            self._assert_flags_readback(
                begin,
                self._parse_flags(self._query(f"ARB:{node}:UDEF:BOST? {self._chan}"), "ARB BOST"),
                "ARB begin-of-step trigger",
            )
            self._verify_arb_common(mode, "UDEF", repeat, terminate_last)
            return LoadProfileConfiguration(
                channel=self.channel,
                kind="arb",
                mode=mode,
                levels=level_readback,
                dwell_s=dwell_readback,
                repeat_count=repeat,
                terminate_last=bool(terminate_last),
                minimum_level=low,
                maximum_level=high,
                worst_case_current_a=limit,
                begin_step_triggers=begin,
            )

        return self._run_profile_configuration(mode, low, high, maximum_current_a, program, verify)

    def configure_load_constant_dwell_arb(
        self,
        mode: LoadProfileMode,
        levels: Sequence[float],
        dwell_s: float,
        *,
        maximum_level: float,
        minimum_level: float = 0.0,
        maximum_current_a: float | None = None,
        repeat_count: RepeatCount = 1,
        terminate_last: bool = False,
        maximum_duration_s: float = 60.0,
    ) -> LoadProfileConfiguration:
        """Configure and verify a constant-dwell ARB (up to 65,535 points, one shared dwell)."""
        values, low, high = self._validate_load_profile(
            "constant_dwell_arb",
            mode,
            levels,
            minimum=minimum_level,
            maximum=maximum_level,
            maximum_points=65_535,
            maximum_current_a=maximum_current_a,
        )
        dwell = self._finite(dwell_s, "dwell_s")
        if not self._CDW_MINIMUM_DWELL_S <= dwell <= self._CDW_MAXIMUM_DWELL_S:
            raise DriverArgumentValueError(
                f"constant-dwell dwell_s must be within {self._CDW_MINIMUM_DWELL_S:g}.."
                f"{self._CDW_MAXIMUM_DWELL_S:g} s"
            )
        # "For constant-dwell Arbs only, the maximum count is limited to 256."
        repeat = normalize_repeat_count(repeat_count, 256)
        duration_limit = self._require_duration(dwell * len(values), repeat, maximum_duration_s)
        scpi = self._MODE_TO_SCPI[mode]
        node = self._ARB_NODE[scpi]
        level_command = f"ARB:{node}:CDW {self._csv(values)},{self._chan}"
        encoded_bytes = len(level_command.encode("ascii")) + 1
        if encoded_bytes > self._MAXIMUM_CDW_ASCII_COMMAND_BYTES:
            raise DriverArgumentValueError(
                f"constant-dwell ASCII command is {encoded_bytes} bytes; maximum is "
                f"{self._MAXIMUM_CDW_ASCII_COMMAND_BYTES} bytes"
            )

        def program() -> None:
            self._write(f"ARB:FUNC:TYPE {scpi},{self._chan}")
            self._write(f"ARB:FUNC:SHAP CDW,{self._chan}")
            self._write(f"ARB:{node}:CDW:DWEL {format_float(dwell)},{self._chan}")
            self._write(level_command)
            self._write(f"ARB:COUN {repeat_scpi(repeat)},{self._chan}")
            self._write(f"ARB:TERM:LAST {format_bool(terminate_last)},{self._chan}")
            self._write(f"{scpi}:MODE ARB,{self._chan}")
            self._check_profile_errors(f"load {mode} constant-dwell ARB")

        def verify(limit: float | None) -> LoadProfileConfiguration:
            level_readback = self._parse_csv_floats(
                self._query(f"ARB:{node}:CDW? {self._chan}"), "constant-dwell level"
            )
            if self._parse_integer(
                self._query(f"ARB:{node}:CDW:POIN? {self._chan}"), "constant-dwell point count"
            ) != len(values):
                raise DriverOperationUncertainError("constant-dwell point-count readback mismatch")
            dwell_readback = self._parse_float(
                self._query(f"ARB:{node}:CDW:DWEL? {self._chan}"), "constant-dwell dwell"
            )
            self._assert_profile_readback(values, level_readback, "constant-dwell level")
            # Rounded to the nearest 10.24 microseconds.
            if abs(dwell_readback - dwell) > self._CDW_MINIMUM_DWELL_S / 2 + 1e-12:
                raise DriverOperationUncertainError(
                    "constant-dwell dwell readback differs by more than half a 10.24 us quantum"
                )
            self._require_quantized_duration(
                dwell_readback * len(level_readback), repeat, duration_limit, "constant-dwell ARB"
            )
            self._verify_arb_common(mode, "CDW", repeat, terminate_last)
            return LoadProfileConfiguration(
                channel=self.channel,
                kind="constant_dwell_arb",
                mode=mode,
                levels=level_readback,
                dwell_s=(dwell_readback,),
                repeat_count=repeat,
                terminate_last=bool(terminate_last),
                minimum_level=low,
                maximum_level=high,
                worst_case_current_a=limit,
            )

        return self._run_profile_configuration(mode, low, high, maximum_current_a, program, verify)

    # -- load-profile trigger lifecycle ----------------------------------------

    def _profile_trigger_commands(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Source queries for the configured kind: LIST per channel, ARB also mainframe-wide."""
        config = self._profile_config
        channel_query = f"TRIG:TRAN:SOUR? {self._chan}"
        if config is not None and config.kind != "list":
            return ("TRIG:TRAN:SOUR", "TRIG:ARB:SOUR"), (channel_query, "TRIG:ARB:SOUR?")
        return ("TRIG:TRAN:SOUR",), (channel_query,)

    def configure_load_transient_trigger(self, source: Literal["bus", "external"] = "bus") -> None:
        """Select what starts the configured profile.

        An ARB start is gated by the mainframe-wide ``TRIG:ARB:SOUR``, which
        this also sets: it applies to every channel's ARB and the instrument
        refuses the change (+308) while any channel's transient is initiated.
        """
        if source not in {"bus", "external"}:
            raise DriverArgumentValueError("source must be 'bus' or 'external'")
        with self._channel_transaction(self._profile_lock):
            if self._profile_config is None:
                raise DriverPreconditionError("configure a load LIST/ARB profile first")
            if self._profile_state in {"armed", "ready", "triggered"}:
                raise DriverPreconditionError(
                    "load transient trigger source cannot change while a profile is armed"
                )
            expected = "BUS" if source == "bus" else "EXT"
            setters, queries = self._profile_trigger_commands()
            for setter in setters:
                suffix = f",{self._chan}" if setter == "TRIG:TRAN:SOUR" else ""
                self._write(f"{setter} {expected}{suffix}")
            self._driver.check_errors()
            for query in queries:
                if not self._query(query).strip().upper().startswith(expected):
                    raise DriverOperationUncertainError(f"{query} readback mismatch")
            self._profile_trigger_source = source

    def _read_profile_trigger_source(self) -> Literal["bus", "external"]:
        # The instrument, not the cached default, decides what INIT:TRAN waits for.
        _, queries = self._profile_trigger_commands()
        readbacks = {self._query(query).strip().upper()[:3] for query in queries}
        if readbacks == {"BUS"}:
            source: Literal["bus", "external"] = "bus"
        elif readbacks == {"EXT"}:
            source = "external"
        else:
            # IMMediate would start an ARB at INIT:TRAN without any trigger.
            raise DriverPreconditionError(
                f"load profile trigger sources read {sorted(readbacks)}; "
                "call configure_load_transient_trigger() first"
            )
        self._profile_trigger_source = source
        return source

    def arm_load_transient(self) -> LoadTransientToken:
        """Arm the configured profile with ``INIT:TRAN``; the input must already be ON."""
        with self._channel_transaction(self._profile_lock):
            config = self._profile_config
            if config is None or self._profile_state not in {"configured", "complete", "aborted"}:
                raise DriverPreconditionError("a verified load LIST/ARB must be configured first")
            if not self.get_input():
                raise DriverPreconditionError("load input must be ON before arming a profile")
            source = self._read_profile_trigger_source()
            if config.kind == "list" and config.step_mode == "once" and source == "bus":
                raise DriverPreconditionError(
                    "LIST step_mode 'once' requires the 'external' transient trigger source"
                )
            self._profile_generation += 1
            token = LoadTransientToken(self.channel, self._profile_generation)
            self._profile_state = "armed"
            self._profile_triggered_at = None
            try:
                if source == "external":
                    self._clear_profile_event_latch()
                self._write(f"INIT:TRAN {self._chan}")
                self._driver.check_errors()
            except BaseException as primary:
                self._cleanup_failed_load_transient(primary)
                raise
            return token

    def _read_operation_event(self) -> int:
        # Reading the Operation Event register clears it.
        return self._parse_integer(self._query(f"STAT:OPER:EVEN? {self._chan}"), "operation event")

    def _clear_profile_event_latch(self) -> None:
        """Latch TRAN_active rising edges so a fast external run is not missed."""
        ptr = self._parse_integer(self._query(f"STAT:OPER:PTR? {self._chan}"), "operation PTR filter")
        if not ptr & self._TRANSIENT_ACTIVE:
            self._write(f"STAT:OPER:PTR {ptr | self._TRANSIENT_ACTIVE},{self._chan}")
        self._read_operation_event()

    def _require_profile_token(self, token: LoadTransientToken) -> None:
        if token.channel != self.channel or token.generation != self._profile_generation:
            raise DriverPreconditionError("stale or foreign load-transient token")

    def _require_profile_not_superseded(self, token: LoadTransientToken) -> None:
        if self._profile_lost:
            raise _lost_transient_error(self.channel, "load input")
        if token.generation != self._profile_generation:
            raise DriverOperationUncertainError(
                "load transient was aborted or reconfigured while waiting",
                details={
                    "load_transient_generation": token.generation,
                    "current_generation": self._profile_generation,
                },
            )

    def get_load_transient_status(self) -> LoadTransientStatus:
        raw = self._parse_integer(self._query(f"STAT:OPER:COND? {self._chan}"), "operation status")
        config = self._profile_config
        return LoadTransientStatus(
            channel=self.channel,
            kind=config.kind if config is not None else None,
            mode=config.mode if config is not None else None,
            state=self._profile_state,  # type: ignore[arg-type]
            generation=self._profile_generation,
            trigger_source=self._profile_trigger_source,  # type: ignore[arg-type]
            operation_status=raw,
            waiting_for_trigger=bool(raw & self._WTG_TRANSIENT),
            transient_active=bool(raw & self._TRANSIENT_ACTIVE),
        )

    def _cleanup_failed_load_transient(self, primary: BaseException) -> None:
        """Preserve a wait failure while recording best-effort abort outcome."""
        try:
            self.abort_load_transient()
        except Exception as cleanup_error:
            self._profile_state = "unknown"
            outcome = f"abort_failed: {type(cleanup_error).__name__}: {cleanup_error}"
        else:
            outcome = "aborted"
        if isinstance(primary, DriverError):
            primary.details["load_transient_cleanup"] = outcome
            primary.details["load_transient_generation"] = self._profile_generation
        if hasattr(primary, "add_note"):
            primary.add_note(f"load transient cleanup: {outcome}")

    def _poll_profile(
        self,
        token: LoadTransientToken,
        predicate: Callable[[], bool],
        *,
        operation: str,
        description: str,
        timeout_s: float,
        poll_interval_s: float,
    ) -> None:
        try:
            with translated(operation=operation):
                poll_until(predicate, timeout_s=timeout_s, interval_s=poll_interval_s, description=description)
        except BaseException as primary:
            # A superseded generation was already aborted; aborting again
            # could cancel a newer arm. A lost handle sends nothing, but the
            # failed cleanup belongs in the error.
            if token.generation == self._profile_generation or self._profile_lost:
                self._cleanup_failed_load_transient(primary)
            raise

    def wait_load_transient_ready(
        self,
        token: LoadTransientToken,
        *,
        timeout_s: float = 5.0,
        poll_interval_s: float = 0.01,
    ) -> LoadTransientStatus:
        """Wait until the armed profile accepts a trigger.

        With the ``'external'`` source the trigger may land between polls, so a
        running profile or a latched TRAN_active edge also ends the wait and
        the state advances to ``'triggered'``.
        """
        with self._profile_lock:
            self._require_profile_token(token)
            if self._profile_state != "armed":
                raise DriverPreconditionError("load transient is not armed")
            external = self._profile_trigger_source == "external"
        last: LoadTransientStatus | None = None

        def predicate() -> bool:
            nonlocal last
            self._require_profile_not_superseded(token)
            last = self.get_load_transient_status()
            if last.waiting_for_trigger or not external:
                return last.waiting_for_trigger
            if last.transient_active:
                return True
            return bool(self._read_operation_event() & self._TRANSIENT_ACTIVE)

        self._poll_profile(
            token,
            predicate,
            operation="wait_load_transient_ready",
            description=f"channel {self.channel} load transient trigger ready",
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
        )
        with self._profile_lock:
            self._require_profile_not_superseded(token)
            waiting = last is not None and last.waiting_for_trigger
            self._profile_state = "ready" if waiting else "triggered"
        return self.get_load_transient_status()

    def trigger_load_transient(self, token: LoadTransientToken) -> None:
        """Send the channel-scoped software trigger ``TRIG:TRAN``, never ``*TRG``."""
        with self._channel_transaction(self._profile_lock):
            self._require_profile_token(token)
            if self._profile_state != "ready":
                raise DriverPreconditionError("wait_load_transient_ready() must succeed before triggering")
            if self._profile_trigger_source != "bus":
                raise DriverPreconditionError("software trigger requires trigger source 'bus'")
            self._write(f"TRIG:TRAN {self._chan}")
            self._driver.check_errors()
            self._profile_triggered_at = monotonic()
            self._profile_state = "triggered"

    def _default_profile_timeout_s(self) -> float:
        config = self._profile_config
        duration = config.duration_s if config is not None else 0.0
        return duration * (1.0 + self._COMPLETE_TIMEOUT_MARGIN_FRACTION) + self._COMPLETE_TIMEOUT_MARGIN_S

    def wait_load_transient_complete(
        self,
        token: LoadTransientToken,
        *,
        timeout_s: float | None = None,
        poll_interval_s: float = 0.01,
    ) -> LoadTransientStatus:
        """Wait for a clean completion; the idle bits also follow protection or input OFF."""
        with self._profile_lock:
            self._require_profile_token(token)
            config = self._profile_config
            if self._profile_state not in {"ready", "triggered"}:
                raise DriverPreconditionError("load transient is not armed/triggered")
            if config is not None and math.isinf(config.duration_s):
                raise DriverPreconditionError(
                    "an infinitely repeating profile never completes; stop it with abort_load_transient()"
                )
            if timeout_s is None:
                timeout_s = self._default_profile_timeout_s()

        def predicate() -> bool:
            self._require_profile_not_superseded(token)
            status = self.get_load_transient_status()
            return not status.waiting_for_trigger and not status.transient_active

        self._poll_profile(
            token,
            predicate,
            operation="wait_load_transient_complete",
            description=f"channel {self.channel} load transient complete",
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
        )
        with self._channel_transaction(self._profile_lock):
            self._require_profile_not_superseded(token)
            try:
                self._driver.check_errors()
                protection = self.get_protection_status()
                input_on = self.get_input()
                if protection.active or not input_on:
                    reason = (
                        f"protection fault active (STAT:QUES:COND {protection.raw_status})"
                        if protection.active
                        else "input is OFF"
                    )
                    raise DriverOperationUncertainError(
                        f"load transient ended without a clean completion: {reason}",
                        details={"protection_raw_status": protection.raw_status, "input_on": input_on},
                    )
            except BaseException:
                self._profile_state = "unknown"
                raise
            self._profile_state = "complete"
        return self.get_load_transient_status()

    def abort_load_transient(self) -> None:
        """Return the transient system to idle; the profile stays configured for re-arming."""
        with self._channel_transaction(self._profile_lock):
            self._profile_generation += 1
            try:
                self._stop_profile_system()
                self._driver.check_errors()
            except BaseException:
                self._profile_state = "unknown"
                raise
            self._profile_state = "aborted"

    def _emergency_abort_load_transient(self, *, checked: bool = True) -> None:
        """Send only ``INIT:CONT:TRAN OFF`` and ``ABOR:TRAN`` for shutdown.

        Both pass a digitizer lease held by another thread. The caller holds
        the alias lock; this skips the profile lock, so whoever holds that
        cannot delay shutdown.
        ``checked=False`` also skips the error-queue check, so the caller can
        send output-off without waiting; the caller must check the queue after.
        """
        if self._is_sim or not self.capabilities.supports_list_mode:
            return
        self._profile_generation += 1
        try:
            try:
                self._write(f"INIT:CONT:TRAN OFF,{self._chan}", checked=checked)
            finally:
                self._write(f"ABOR:TRAN {self._chan}", checked=checked)
        except BaseException:
            self._profile_state = "unknown"
            raise
        self._profile_state = "aborted"

    def clear_load_profile(self) -> None:
        """Abort and return every load quantity to FIX (no LIST/ARB left selected)."""
        with self._channel_transaction(self._profile_lock):
            self.abort_load_transient()
            for scpi in self._PROFILE_SCPI:
                self._write(f"{scpi}:MODE FIX,{self._chan}")
            self._driver.check_errors()
            self._profile_config = None
            self._profile_state = "idle"

    def _require_digitizing(self) -> None:
        self._require_verified_or_sim()
        if self._is_sim:
            raise DriverUnsupportedOperationError("digitized measurement is not modeled by the simulator")
        if not self.capabilities.supports_digitizing:
            raise DriverUnsupportedOperationError(
                f"{self.capabilities.model} does not support digitized measurement"
            )

    def _refuse_other_threads(self, command: str) -> None:
        """Raise if another thread owns a capture. Call before touching ``_acquisition``.

        The tracker is shared: a refusal inside a ``try`` that marks the
        capture UNKNOWN would make the owner lose a good one.
        """
        if getattr(self, "_discovery_valid", True):  # else the I/O reports the stale handle
            self._driver._require_digitize_access(command)

    def configure_digitize(
        self,
        function: Literal["voltage", "current", "both"],
        *,
        points: int,
        interval_s: float,
        offset_points: int = 0,
    ) -> None:
        """Select the measured quantity, sample interval, point count, and trigger offset.

        ``function="both"`` enables voltage and current in one acquisition
        (modules with ``supports_simultaneous_vi``); fetch both arrays with
        ``fetch_digitized_arrays``. Each enabled function uses ``points`` of
        the mainframe's shared 524288-point memory, so ``"both"`` allows at
        most 262144 points, and less while other channels hold part of it.

        ``offset_points`` moves the acquisition window relative to the
        trigger: negative values capture pre-trigger samples, positive values
        delay the first sample after the trigger by ``offset_points *
        interval_s``.
        """
        self._require_digitizing()
        if function not in {"voltage", "current", "both"}:
            raise DriverArgumentValueError(
                f"function must be 'voltage', 'current' or 'both', got {function!r}"
            )
        if function == "both" and not self.capabilities.supports_simultaneous_vi:
            raise DriverUnsupportedOperationError(
                f"{self.capabilities.model} cannot digitize voltage and current simultaneously"
            )
        if isinstance(points, bool) or not isinstance(points, int):
            raise DriverArgumentValueError(f"points must be an integer, got {points!r}")
        if isinstance(offset_points, bool) or not isinstance(offset_points, int):
            raise DriverArgumentValueError(
                f"offset_points must be an integer, got {offset_points!r}"
            )
        if not math.isfinite(interval_s):
            raise DriverArgumentValueError(f"interval_s must be finite, got {interval_s!r}")
        min_interval = self.capabilities.digitize_min_interval_s
        if min_interval is not None and interval_s < min_interval:
            raise DriverArgumentValueError(
                f"interval_s {interval_s:.12g} is below the {min_interval:.12g} s "
                f"minimum for {self.capabilities.model}"
            )
        if points < 1:
            raise DriverArgumentValueError(f"points must be >= 1, got {points}")
        if points > 512 * 1024:
            raise DriverArgumentValueError(f"points must be <= 524288, got {points}")
        if function == "both" and points > 512 * 1024 // 2:
            # Best case only; _verify_digitize_shared_memory still checks the
            # budget against what other channels have claimed.
            raise DriverArgumentValueError(
                "points must be <= 262144 for function='both' (voltage and current share "
                f"the mainframe's 524288-point memory), got {points}"
            )
        if offset_points < -(points - 1) or offset_points > 2_000_000_000:
            raise DriverArgumentValueError(
                f"offset_points must be within {-points + 1}..2000000000 for {points} points, "
                f"got {offset_points}"
            )
        self._acquisition.require(
            AcquisitionState.IDLE,
            AcquisitionState.CONFIGURED,
            AcquisitionState.COMPLETE,
            AcquisitionState.FETCHED,
            AcquisitionState.ABORTED,
        )
        self._driver._begin_digitize(self.channel)
        self._digitize_timing = None
        try:
            previous_format = self._query("FORM?").strip().upper()
            if not (previous_format.startswith("ASC") or previous_format.startswith("REAL")):
                raise DriverMalformedResponseError(
                    f"unsupported instrument response format {previous_format!r}"
                )
            self._digitize_previous_format = previous_format
            self._write("FORM ASC")
            if not self._query("FORM?").strip().upper().startswith("ASC"):
                raise DriverOperationUncertainError("instrument did not accept ASCII array format")
            if self._digitize_previous_sense is None:
                # Keep the first pre-capture state across reconfigurations so
                # abort_digitize() returns DC MEASure to its original aperture.
                self._digitize_previous_sense = self._read_sense_state()
            wanted = {"voltage": ("VOLT",), "current": ("CURR",), "both": ("VOLT", "CURR")}[function]
            for kind in ("VOLT", "CURR"):
                if kind not in wanted:
                    self._write(f"SENS:FUNC:{kind} OFF,{self._chan}")
            for kind in wanted:
                self._write(f"SENS:FUNC:{kind} ON,{self._chan}")
            self._write(f"SENS:SWE:TINT {format_float(interval_s)},{self._chan}")
            self._write(f"SENS:SWE:POIN {points},{self._chan}")
            # Always write zero too: don't inherit a prior pre-trigger offset.
            self._write(f"SENS:SWE:OFFS:POIN {offset_points},{self._chan}")
            effective = self._read_digitize_interval()
            actual_points = self._read_digitize_integral("SENS:SWE:POIN?")
            actual_offset = self._read_digitize_integral("SENS:SWE:OFFS:POIN?")
            if not math.isfinite(effective) or effective <= 0:
                raise DriverMalformedResponseError(
                    f"invalid instrument-reported digitizing interval {effective!r}"
                )
            if actual_points != points or actual_offset != offset_points:
                raise DriverOperationUncertainError(
                    f"channel {self.channel} digitizing readback mismatch: "
                    f"requested points/offset={points}/{offset_points}, "
                    f"reported={actual_points}/{actual_offset}"
                )
            timing = DigitizeTiming(
                requested_interval_s=interval_s,
                actual_interval_s=effective,
                points=actual_points,
                offset_points=actual_offset,
            )
            self._verify_digitize_shared_memory()
            self._driver.check_errors()
        except Exception:
            # A readback/protocol failure can leave partially modified hardware.
            # Full SCPI error-queue verification/rollback remains PR05.
            self._acquisition.unknown()
            # Retain lease: partially configured instrument must be explicitly
            # aborted before another channel can start a capture.
            raise
        self._acquisition.configure()
        self._digitize_function = function
        self._digitize_interval_s = timing.actual_interval_s
        self._digitize_offset_points = timing.offset_points
        self._digitize_timing = timing

    def _read_digitize_interval(self) -> float:
        """Reject failed/unparseable effective timebases as protocol errors."""
        raw = self._query(f"SENS:SWE:TINT? {self._chan}").strip()
        try:
            return float(raw)
        except ValueError as exc:
            raise DriverMalformedResponseError(
                f"invalid instrument digitizing interval readback {raw!r}"
            ) from exc

    def _read_digitize_integral(self, command: str) -> int:
        """Read an exact integer from NR3/numeric SCPI format; reject truncation."""
        raw = self._query(f"{command} {self._chan}").strip()
        try:
            value = float(raw)
        except ValueError as exc:
            raise DriverMalformedResponseError(f"invalid {command} response {raw!r}") from exc
        if not math.isfinite(value) or not value.is_integer():
            raise DriverMalformedResponseError(f"non-integral {command} response {raw!r}")
        return int(value)

    def _verify_digitize_shared_memory(self) -> None:
        """Read back the mainframe's shared digitizer point/parameter budget."""
        try:
            count = int(self._query("SYST:CHAN:COUN?").strip())
        except (ValueError, OverflowError) as exc:
            raise DriverMalformedResponseError("invalid instrument channel count") from exc
        if not 1 <= count <= 4:
            raise DriverMalformedResponseError("unexpected digitizer mainframe channel count")
        total = 0
        active = 0
        # Group members (SYST:GRO) are driven through their group's lowest
        # channel and refuse channel commands; visit addressable channels only.
        for channel in self._driver._addressable_channels(count):
            # A non-digitizing channel (e.g. a plain power-supply module) can
            # answer SENS:FUNC:VOLT?/CURR? (ordinary measurement enables) but
            # never replies at all to SENS:SWE:POIN? -- no SCPI error, just a
            # silent hang, the same failure mode already known for FUNC:MODE?
            # on N679xA. Only digitizing-capable channels have a SWEep
            # subsystem or any claim on the shared digitizer memory budget.
            # self.channel is always digitizing-capable here -- _require_digitizing
            # already enforced that -- so it's trusted directly rather than via
            # discovery, which a caller may not have run against this exact object.
            if channel != self.channel and not self._driver._channel_supports_digitizing(channel):
                continue
            selectors = format_channel_list(channel)
            enabled = 0
            for kind in ("VOLT", "CURR"):
                reply = self._query(f"SENS:FUNC:{kind}? {selectors}").strip().upper()
                if reply not in {"0", "1", "+0", "+1", "ON", "OFF"}:
                    raise DriverMalformedResponseError(
                        f"invalid {kind} enable readback for channel {channel}"
                    )
                enabled += int(reply in {"1", "+1", "ON"})
            if enabled:
                samples = self._query(f"SENS:SWE:POIN? {selectors}").strip()
                try:
                    numeric = float(samples)
                except ValueError as exc:
                    raise DriverMalformedResponseError("invalid sweep points readback") from exc
                if not math.isfinite(numeric) or not numeric.is_integer():
                    raise DriverMalformedResponseError("non-integral sweep points readback")
                count_samples = int(numeric)
                if count_samples < 1:
                    raise DriverMalformedResponseError("invalid sweep points <= 0")
                active += enabled
                total += enabled * count_samples
        if total > 512 * 1024:
            raise DriverArgumentValueError(
                f"digitizer requests {total} shared points; mainframe limit is 524288"
            )
        resolution = self._query("SENS:SWE:TINT:RES?").strip().upper()
        if resolution not in {"RES20", "RES40"}:
            raise DriverMalformedResponseError("invalid sweep resolution readback")
        if (resolution == "RES20" and active > 4) or active > 8:
            raise DriverArgumentValueError(
                f"{active} active measurement parameters exceed {resolution} limits"
            )
        if self._digitize_timing is None:
            # Called before committing metadata; verify actual interval directly.
            actual = self._read_digitize_interval()
        else:
            actual = self._digitize_timing.actual_interval_s
        minimum = 40.96e-6 if active > 4 else 20.48e-6 if active > 2 else 10.24e-6
        if actual < minimum * (1 - 1e-7):
            raise DriverOperationUncertainError(
                f"instrument effective interval {actual:.9g} below {minimum:.9g} "
                f"required for {active} parameters"
            )

    def _read_sense_state(self) -> _SenseState:
        enabled: dict[str, bool] = {}
        for kind in ("VOLT", "CURR"):
            reply = self._query(f"SENS:FUNC:{kind}? {self._chan}").strip().upper()
            if reply not in {"0", "1", "+0", "+1", "ON", "OFF"}:
                raise DriverMalformedResponseError(f"invalid {kind} enable readback {reply!r}")
            enabled[kind] = reply in {"1", "+1", "ON"}
        return _SenseState(
            voltage_enabled=enabled["VOLT"],
            current_enabled=enabled["CURR"],
            interval_s=self._read_digitize_interval(),
            points=self._read_digitize_integral("SENS:SWE:POIN?"),
            offset_points=self._read_digitize_integral("SENS:SWE:OFFS:POIN?"),
        )

    def _write_sense_state(self, target: _SenseState) -> _SenseState:
        """Program SENSe function/sweep settings and return the readback."""
        # Zero the offset first: its valid range depends on the point count.
        self._write(f"SENS:SWE:OFFS:POIN 0,{self._chan}")
        self._write(f"SENS:SWE:POIN {target.points},{self._chan}")
        self._write(f"SENS:SWE:TINT {format_float(target.interval_s)},{self._chan}")
        self._write(f"SENS:SWE:OFFS:POIN {target.offset_points},{self._chan}")
        # Enable before disable so the channel never has zero sensed functions.
        for kind, on in sorted(
            (("VOLT", target.voltage_enabled), ("CURR", target.current_enabled)),
            key=lambda item: not item[1],
        ):
            self._write(f"SENS:FUNC:{kind} {'ON' if on else 'OFF'},{self._chan}")
        return self._read_sense_state()

    def _restore_digitize_sense(self) -> None:
        """Return sweep/function settings to their pre-capture values.

        N6700 ``MEASure`` integrates over the configured sweep (default 1024
        points at 20.48 us, about 21 ms). A leftover digitizer record, e.g.
        48830 points at 10.24 us, makes every later DC reading on this channel
        take the whole capture window and keeps its share of the shared
        512 Ki point memory.
        """
        previous = self._digitize_previous_sense
        if previous is None:
            self._sense_restore_status = "not_needed"
            return
        actual = self._write_sense_state(previous)
        if (
            actual.voltage_enabled != previous.voltage_enabled
            or actual.current_enabled != previous.current_enabled
            or actual.points != previous.points
            or actual.offset_points != previous.offset_points
            or not math.isclose(actual.interval_s, previous.interval_s, rel_tol=1e-6)
        ):
            raise DriverOperationUncertainError(
                f"channel {self.channel} could not restore pre-capture sense settings: "
                f"expected {previous}, reported {actual}"
            )
        self._digitize_previous_sense = None
        self._sense_restore_status = "restored"

    @property
    def measurement_restore_status(self) -> str:
        """Outcome of the last post-capture SENSe restore.

        ``"restored"``, ``"not_needed"``, or ``"failed: <error>"``. A failure
        does not fail ``abort_digitize``: the capture itself is cancelled and
        idle-verified. The snapshot is kept, so a later abort or
        ``restore_measurement_defaults()`` can still recover DC MEASure speed.
        """
        return self._sense_restore_status

    def restore_measurement_defaults(self) -> dict[str, bool | float | int]:
        """Program the documented DC measurement defaults and verify them.

        For instruments whose sweep settings were left behind by an earlier
        capture (for example by a driver release that only restored ``FORM``),
        so there is no correct pre-capture snapshot to return to. Sets 1024
        points at 20.48 us, zero offset, and enables voltage (plus current
        where the module measures both simultaneously). Not allowed while a
        capture is configured or in flight, and not while any capture on this
        mainframe is held (completed but not yet fetched or aborted): it is
        not known whether a sweep change keeps that buffer (#102). Afterwards
        the digitizer must be configured again before it can be armed, and an
        already fetched capture cannot be fetched again.
        """
        self._require_digitizing()
        self._acquisition.require(
            AcquisitionState.IDLE,
            AcquisitionState.COMPLETE,
            AcquisitionState.FETCHED,
            AcquisitionState.ABORTED,
        )
        if getattr(self, "_discovery_valid", True):  # else the I/O reports the stale handle
            self._driver._require_no_acquisition_change("restore_measurement_defaults()")
        target = _SenseState(
            voltage_enabled=True,
            current_enabled=bool(self.capabilities.supports_simultaneous_vi),
            interval_s=20.48e-6,
            points=1024,
            offset_points=0,
        )
        # Before the writes: a restore that fails half-way changes the sweep too.
        self._forget_digitize_configuration()
        actual = self._write_sense_state(target)
        self._driver.check_errors()
        # The instrument may round TINT to its active resolution (RES20/RES40).
        if (
            actual.points != target.points
            or actual.offset_points != target.offset_points
            or actual.voltage_enabled is not True
            or actual.current_enabled != target.current_enabled
            or not 0 < actual.interval_s <= 2 * target.interval_s
        ):
            raise DriverOperationUncertainError(
                f"channel {self.channel} measurement defaults not applied: reported {actual}"
            )
        self._digitize_previous_sense = None
        self._sense_restore_status = "restored"
        return actual._asdict()

    def _restore_digitize_format(self) -> None:
        previous = self._digitize_previous_format
        if previous is not None and not previous.startswith("ASC"):
            self._write(f"FORM {previous}")
            confirmed = self._query("FORM?").strip().upper()
            if not confirmed.startswith(previous):
                raise DriverOperationUncertainError(
                    f"could not restore array response format {previous!r}"
                )
        self._digitize_previous_format = None

    def configure_digitize_trigger(
        self,
        source: Literal["bus", "voltage", "current", "external", "transient"],
        *,
        level: float | None = None,
        slope: Literal["pos", "neg"] | None = None,
        source_channel: int | None = None,
    ) -> None:
        """Select what arms the acquisition.

        ``source_channel`` defaults to this channel, i.e. self-triggering —
        the common case of arming on this load's own measured voltage or
        current crossing ``level`` — but ``voltage``/``current``/``transient``
        can reference any other channel's level or transient system instead,
        per the manual's "Select another output's level as the trigger"
        example.
        """
        self._require_digitizing()
        if source not in self._TRIGGER_SOURCE_TO_SCPI:
            raise DriverArgumentValueError(f"unsupported digitize trigger source: {source!r}")
        if slope is not None and slope not in {"pos", "neg"}:
            raise DriverArgumentValueError(f"slope must be 'pos' or 'neg', got {slope!r}")
        if level is not None and not math.isfinite(level):
            raise DriverArgumentValueError(f"trigger level must be finite, got {level!r}")
        if source in {"voltage", "current"} and (level is None or slope is None):
            raise DriverArgumentValueError(
                f"{source} trigger requires both level and slope to avoid stale instrument settings"
            )
        src_chan = source_channel if source_channel is not None else self.channel
        format_channel_list(src_chan)  # validate even when no level/slope command follows
        scpi_source = self._TRIGGER_SOURCE_TO_SCPI[source]
        if source in {"voltage", "current", "transient"}:
            scpi_source = f"{scpi_source}{src_chan}"
        self._acquisition.require(
            AcquisitionState.CONFIGURED, AcquisitionState.COMPLETE, AcquisitionState.FETCHED
        )
        self._refuse_other_threads(f"TRIG:ACQ:SOUR {scpi_source},{self._chan}")
        try:
            self._write(f"TRIG:ACQ:SOUR {scpi_source},{self._chan}")
            if source in {"voltage", "current"}:
                level_function = "VOLT" if source == "voltage" else "CURR"
                src_chanlist = format_channel_list(src_chan)
                if level is not None:
                    self._write(f"TRIG:ACQ:{level_function} {format_float(level)},{src_chanlist}")
                if slope is not None:
                    scpi_slope = "POS" if slope == "pos" else "NEG"
                    self._write(f"TRIG:ACQ:{level_function}:SLOP {scpi_slope},{src_chanlist}")
        except Exception:
            self._acquisition.unknown()
            raise
        self._acquisition.configure()

    def arm_digitize(self) -> None:
        """Enable the trigger system to receive the trigger configured by ``configure_digitize_trigger``."""
        self._require_digitizing()
        self._acquisition.require(
            AcquisitionState.CONFIGURED, AcquisitionState.COMPLETE, AcquisitionState.FETCHED
        )
        self._driver._begin_digitize(self.channel)
        try:
            self._write(f"INIT:ACQ {self._chan}")
        except Exception:
            self._acquisition.unknown()
            raise
        self._acquisition.arm()

    @staticmethod
    def _validate_digitize_timeout(timeout_s: float) -> None:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise DriverArgumentValueError(
                f"digitize timeout must be a positive finite number of seconds, got {timeout_s!r}"
            )

    def _cleanup_failed_digitize(self, primary: BaseException) -> None:
        """Preserve the original failure and attach bounded cleanup evidence.

        A failure to communicate with the instrument remains UNKNOWN; it is
        never misreported as a successful abort. Per-command transport timeouts
        remain governed by the connected session's configured I/O timeout.
        """
        if self._acquisition.state is AcquisitionState.ABORTED:
            outcome = "already_aborted"
        else:
            try:
                self.abort_digitize(timeout_s=2.0)
            except Exception as cleanup_error:
                self._acquisition.unknown()
                outcome = f"abort_failed: {type(cleanup_error).__name__}: {cleanup_error}"
            else:
                outcome = "aborted_and_idle_verified"
        if isinstance(primary, DriverError):
            primary.details["acquisition_cleanup"] = outcome
            primary.details["acquisition_generation"] = self._acquisition.generation
        # Python 3.11+ adds exception notes; keep exception class and cause
        # unchanged for Python 3.10 compatibility.
        if hasattr(primary, "add_note"):
            primary.add_note(f"digitizing cleanup: {outcome}")

    def _digitize_status_mask(self) -> int:
        return self._parse_integer(self._query(f"STAT:OPER:COND? {self._chan}"), "operation status")

    def wait_digitize_armed(
        self,
        timeout_s: float = 5.0,
        *,
        pretrigger_guard_s: float = 0.005,
        abort_requested: Callable[[], bool] | None = None,
    ) -> None:
        """Wait for WTG_meas AND pre-trigger history before reporting readiness.

        The Keysight N6705C User's Guide (p. 213) warns that a trigger
        occurring before pre-trigger samples fill is ignored. The conservative
        fill clock starts only after WTG_meas is first *observed*, not when
        INIT was sent, because INIT-to-ready latency is firmware-dependent.

        The guard is a configurable engineering margin, not a qualified
        guarantee for spontaneous external events. For negative offsets, total
        timeout includes WTG polling plus pre-trigger fill and guard.
        """
        self._require_digitizing()
        self._validate_digitize_timeout(timeout_s)
        if (
            isinstance(pretrigger_guard_s, bool)
            or not isinstance(pretrigger_guard_s, (int, float))
            or not math.isfinite(pretrigger_guard_s)
            or pretrigger_guard_s < 0
        ):
            raise DriverArgumentValueError(
                f"pretrigger_guard_s must be a nonnegative finite number, got {pretrigger_guard_s!r}"
            )
        self._acquisition.require(AcquisitionState.ARMED, AcquisitionState.WAITING)
        timing = self._digitize_timing
        if timing is None:
            raise DriverPreconditionError("digitizing timing not verified; reconfigure sweep")
        deadline = monotonic() + timeout_s

        def check_abort() -> None:
            if abort_requested is not None and abort_requested():
                raise DriverOperationUncertainError(
                    f"channel {self.channel} pretrigger fill canceled by operator"
                )

        def predicate() -> bool:
            check_abort()
            mask = self._digitize_status_mask()
            return self._acquisition.observe(mask) is AcquisitionState.WAITING

        try:
            with translated(operation="wait_digitize_armed"):
                poll_until(
                    predicate,
                    timeout_s=timeout_s,
                    interval_s=0.05,
                    description=f"channel {self.channel} armed for digitizing",
                )

            # No negative offset: there is no pre-trigger buffer to fill.
            fill_s = timing.pretrigger_fill_s
            if fill_s > 0:
                # Start after first WTG observation; avoid assuming readiness
                # existed at INIT submission or completion.
                barrier = monotonic() + fill_s + pretrigger_guard_s
                if barrier > deadline:
                    raise DriverTimeoutError(
                        f"channel {self.channel} pretrigger fill requires "
                        f"{fill_s + pretrigger_guard_s:.6g} s after WTG_meas, "
                        f"but only {max(0.0, deadline - monotonic()):.6g} s remain"
                    )
                while True:
                    check_abort()
                    now = monotonic()
                    if now >= barrier:
                        break
                    if now >= deadline:
                        raise DriverTimeoutError(
                            f"channel {self.channel} pretrigger buffer did not fill "
                            f"within {timeout_s} s (requires {fill_s + pretrigger_guard_s:.6g} s "
                            "after WTG_meas observation)"
                        )
                    sleep(min(0.01, barrier - now, deadline - now))
                # The level/external trigger may already have fired; this
                # API must not report that an event can still be generated.
                check_abort()
                mask = self._digitize_status_mask()
                if self._acquisition.observe(mask) is not AcquisitionState.WAITING:
                    raise DriverOperationUncertainError(
                        f"channel {self.channel} is no longer waiting for trigger "
                        "after pretrigger buffer fill"
                    )
        except BaseException as primary:
            self._cleanup_failed_digitize(primary)
            raise

    def trigger_digitize(self) -> None:
        """Force an immediate trigger after waiting status was observed."""
        self._require_digitizing()
        self._acquisition.require(AcquisitionState.WAITING)
        self._refuse_other_threads(f"TRIG:ACQ {self._chan}")
        try:
            self._write(f"TRIG:ACQ {self._chan}")
        except Exception:
            self._acquisition.unknown()
            raise
        self._acquisition.triggered()

    def wait_digitize_complete(
        self,
        timeout_s: float,
        *,
        abort_requested: Callable[[], bool] | None = None,
    ) -> None:
        """Wait for proven completion; abort if canceled, timed out, or failed.

        The current-generation status must have been observed waiting or
        active before cleared status can prove completion. A missing trigger
        cannot be mistaken for a successful waveform. Timeout/transport fault
        cleanup is best-effort, and may be UNKNOWN if communication is lost.
        """
        self._require_digitizing()
        self._validate_digitize_timeout(timeout_s)
        self._acquisition.require(
            AcquisitionState.ARMED,
            AcquisitionState.WAITING,
            AcquisitionState.ACQUIRING,
            AcquisitionState.COMPLETE,
        )

        def predicate() -> bool:
            if abort_requested is not None and abort_requested():
                self.abort_digitize()
                raise DriverOperationUncertainError(
                    f"channel {self.channel} digitizing aborted by operator request"
                )
            mask = self._digitize_status_mask()
            return self._acquisition.observe(mask) is AcquisitionState.COMPLETE

        try:
            with translated(operation="wait_digitize_complete"):
                poll_until(
                    predicate,
                    timeout_s=timeout_s,
                    interval_s=0.05,
                    description=f"channel {self.channel} digitizing complete",
                )
        except BaseException as primary:
            self._cleanup_failed_digitize(primary)
            raise

    def abort_digitize(self, *, timeout_s: float = 2.0) -> None:
        """Cancel a capture and confirm that WTG_meas/MEAS_active are clear.

        If the device is unreachable or does not acknowledge idle status,
        the acquisition remains UNKNOWN rather than being labeled aborted.

        Also releases the capture: the SENSe function/sweep settings that
        ``configure_digitize`` replaced are restored and read back, so later
        DC ``MEASure`` queries use their pre-capture aperture again. A fetched
        capture can still be re-fetched or re-armed until this is called.

        Any thread may abort a capture whose owner thread has exited. While
        the owner is alive, other threads get ``DriverResourceBusyError`` and
        the capture is left untouched.
        """
        self._require_digitizing()
        self._validate_digitize_timeout(timeout_s)
        self._driver._claim_digitize_abort(self.channel)
        try:
            self._write(f"ABOR:ACQ {self._chan}")

            def idle() -> bool:
                mask = self._digitize_status_mask()
                return not bool(mask & (8 | 32))

            with translated(operation="abort_digitize"):
                poll_until(
                    idle,
                    timeout_s=timeout_s,
                    interval_s=0.05,
                    description=f"channel {self.channel} acquisition idle after abort",
                )
        except BaseException:
            self._acquisition.unknown()
            raise
        try:
            self._restore_digitize_format()
        except Exception:
            self._acquisition.unknown()
            raise
        try:
            self._restore_digitize_sense()
        except Exception as exc:
            # Housekeeping must not fail a verified abort or keep the lease.
            self._sense_restore_status = f"failed: {type(exc).__name__}: {exc}"
            _log.warning(
                "channel %s: capture aborted but SENSe sweep settings were not restored: %s",
                self.channel,
                exc,
            )
        self._acquisition.aborted()
        self._driver._end_digitize(self.channel)

    @staticmethod
    def _validate_transfer_format(transfer_format: str) -> None:
        """Reject a bad argument before any I/O, so the finished capture stays fetchable."""
        if transfer_format not in {"auto", "ascii", "real32"}:
            raise DriverArgumentValueError(f"unknown waveform transfer format {transfer_format!r}")

    @staticmethod
    def _uses_real32(timing: DigitizeTiming, transfer_format: str) -> bool:
        return transfer_format == "real32" or (
            transfer_format == "auto" and timing.points >= 4096
        )

    def _discard_errors_before_fetch(self, timing: DigitizeTiming, transfer_format: str) -> None:
        """Keep an older queued error from being blamed on the fetch's own writes (#89).

        Call before the ``try`` that marks the capture UNKNOWN: if the queue
        cannot be read, the finished capture stays fetchable. A fetch that
        writes nothing leaves the queue alone.
        """
        previous = self._digitize_previous_format
        restores_format = previous is not None and not previous.startswith("ASC")
        if self._uses_real32(timing, transfer_format) or restores_format:
            self._driver._discard_earlier_errors(f"digitizer fetch on channel {self.channel}")

    def _restore_transfer_format(self, border: str, primary: BaseException | None) -> None:
        """Return to ASCII and ``border``, trying each even if the other fails.

        Failures are logged and listed in ``details["format_restore_failures"]``
        of ``primary``, the transfer error being raised. Without one, the first
        restore failure is raised.
        """
        failures: list[tuple[str, Exception]] = []
        for command in ("FORM ASC", f"FORM:BORD {border}"):
            try:
                self._write(command)
            except Exception as exc:
                failures.append((command, exc))
        if not failures:
            return
        report = [f"{command}: {type(exc).__name__}: {exc}" for command, exc in failures]
        _log.warning(
            "channel %s: array transfer format was not cleanly restored: %s", self.channel, report
        )
        error = primary if primary is not None else failures[0][1]
        if isinstance(error, DriverError):
            error.details["format_restore_failures"] = report
        if primary is None:
            raise error

    def _transfer_digitize_array(
        self,
        scpi_function: str,
        timing: DigitizeTiming,
        transfer_format: str,
    ) -> tuple[tuple[float, ...], Literal["ascii", "real"], str | None]:
        """Transfer one FETCh:ARRay buffer.

        The caller validates ``transfer_format`` first and restores the format afterwards.
        """
        payload_hash: str | None = None
        data_format: Literal["ascii", "real"] = "ascii"
        if not self._query("FORM?").strip().upper().startswith("ASC"):
            raise DriverOperationUncertainError("digitizer transfer format changed unexpectedly")
        if self._uses_real32(timing, transfer_format):
            previous_border = self._query("FORM:BORD?").strip().upper()
            if previous_border not in {"SWAP", "NORM"}:
                raise DriverMalformedResponseError(
                    f"unsupported instrument byte order {previous_border!r}"
                )
            try:
                # A rejected write may still have taken effect, so both are
                # covered by the restore below.
                self._write("FORM:BORD SWAP")
                self._write("FORM REAL")
                if not self._query("FORM?").strip().upper().startswith("REAL"):
                    raise DriverOperationUncertainError("instrument rejected REAL32 array format")
                raw_bytes = self._driver._query_binary_scpi(
                    f"FETC:ARR:{scpi_function}? {self._chan}",
                    max_bytes=4 * timing.points,
                )
            except BaseException as primary:
                self._restore_transfer_format(previous_border, primary)
                raise
            self._restore_transfer_format(previous_border, None)
            values = parse_digitize_real32(raw_bytes, expected_points=timing.points)
            payload_hash = hashlib.sha256(raw_bytes).hexdigest()
            data_format = "real"
        else:
            raw = self._query(f"FETC:ARR:{scpi_function}? {self._chan}")
            values = parse_digitize_ascii(raw, expected_points=timing.points)
        return values, data_format, payload_hash

    def fetch_digitized_arrays(
        self,
        *,
        transfer_format: Literal["auto", "ascii", "real32"] = "auto",
    ) -> tuple[ArrayMeasurement, ArrayMeasurement]:
        """Fetch voltage and current from one ``configure_digitize("both")`` acquisition.

        Returns ``(voltage, current)`` sharing the same interval and offset.
        """
        self._require_digitizing()
        if self._digitize_function != "both":
            raise DriverPreconditionError(
                "fetch_digitized_arrays requires configure_digitize(function='both')"
            )
        self._acquisition.require(AcquisitionState.COMPLETE, AcquisitionState.FETCHED)
        timing = self._digitize_timing
        if timing is None:
            raise DriverPreconditionError("cannot fetch digitizer without verified timing")
        self._validate_transfer_format(transfer_format)
        self._refuse_other_threads(f"FETC:ARR:VOLT? {self._chan}")
        self._discard_errors_before_fetch(timing, transfer_format)
        results: list[ArrayMeasurement] = []
        try:
            if not self._query("FORM?").strip().upper().startswith("ASC"):
                raise DriverOperationUncertainError("digitizer transfer format changed unexpectedly")
            for scpi_function, unit in (("VOLT", "V"), ("CURR", "A")):
                values, data_format, payload_hash = self._transfer_digitize_array(
                    scpi_function, timing, transfer_format
                )
                results.append(
                    ArrayMeasurement(
                        channel=self.channel,
                        values=values,
                        unit=unit,  # type: ignore[arg-type]
                        format=data_format,
                        interval_s=self._digitize_interval_s,
                        offset_points=self._digitize_offset_points,
                        raw_sha256=payload_hash,
                    )
                )
            self._restore_digitize_format()
        except Exception:
            self._acquisition.unknown()
            raise
        self._acquisition.fetched()
        self._driver._end_digitize(self.channel)
        return results[0], results[1]

    def fetch_digitized_array(
        self,
        function: Literal["voltage", "current"] | None = None,
        *,
        transfer_format: Literal["auto", "ascii", "real32"] = "auto",
    ) -> ArrayMeasurement:
        """Retrieve the full acquisition buffer. Blocks if the acquisition has not completed yet.

        ``function`` defaults to whatever ``configure_digitize`` last
        selected. Fetch immediately after the acquisition completes: any
        subsequent ``MEASure`` command starts a new acquisition and overwrites
        this triggered buffer on real N6700 firmware.
        """
        self._require_digitizing()
        resolved = function or self._digitize_function
        if resolved is None:
            raise DriverArgumentValueError(
                "fetch_digitized_array requires configure_digitize to run first, or an explicit function"
            )
        self._acquisition.require(AcquisitionState.COMPLETE, AcquisitionState.FETCHED)
        if self._digitize_function == "both":
            raise DriverArgumentValueError(
                "both functions were configured: use fetch_digitized_arrays() "
                "so voltage and current come from one acquisition"
            )
        if resolved != self._digitize_function:
            raise DriverArgumentValueError(
                f"cannot fetch {resolved!r}: only {self._digitize_function!r} was configured"
            )
        scpi_function = "VOLT" if resolved == "voltage" else "CURR"
        timing = self._digitize_timing
        if timing is None:
            raise DriverPreconditionError("cannot fetch digitizer without verified timing")
        self._validate_transfer_format(transfer_format)
        self._refuse_other_threads(f"FETC:ARR:{scpi_function}? {self._chan}")
        self._discard_errors_before_fetch(timing, transfer_format)
        try:
            values, data_format, payload_hash = self._transfer_digitize_array(
                scpi_function, timing, transfer_format
            )
            self._restore_digitize_format()
        except Exception:
            self._acquisition.unknown()
            raise
        self._acquisition.fetched()
        self._driver._end_digitize(self.channel)
        return ArrayMeasurement(
            channel=self.channel,
            values=values,
            unit="V" if resolved == "voltage" else "A",
            format=data_format,
            interval_s=self._digitize_interval_s,
            offset_points=self._digitize_offset_points,
            raw_sha256=payload_hash,
        )
