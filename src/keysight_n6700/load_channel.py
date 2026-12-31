"""Typed API of electronic-load channels."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Sequence
from time import monotonic, sleep
from typing import ClassVar, Literal

from scpi_driver_core.execution.polling import poll_until

from ._translate import translated
from .channel_base import (
    _TRANSIENT_IN_PROGRESS,
    _DriverProtocol,
    _lost_transient_error,
    forget_profiles_after,
)
from .exceptions import (
    DriverArgumentValueError,
    DriverCommandRejectedError,
    DriverError,
    DriverMalformedResponseError,
    DriverOperationUncertainError,
    DriverPreconditionError,
    DriverUnsupportedOperationError,
    DriverUnsupportedValueError,
)
from .load_digitizer import _LoadDigitizer
from .module_capabilities import ChannelCapabilities
from .scpi import (
    format_bool,
    format_float,
    require_number,
)
from .types import (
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


class ElectronicLoadChannel(_LoadDigitizer):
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

    def __init__(self, driver: _DriverProtocol, channel: int, capabilities: ChannelCapabilities) -> None:
        super().__init__(driver, channel, capabilities)
        self._transient_lock = threading.RLock()
        self._transient_generation = 0
        self._transient_state = "idle"
        self._transient_config: LoadProfileConfiguration | None = None
        self._transient_trigger_source = "bus"
        self._transient_triggered_at: float | None = None
        self._transient_lost = False

    def _invalidate_discovery(self) -> None:
        super()._invalidate_discovery()
        with self._transient_lock:
            # See PowerSupplyChannel._invalidate_discovery().
            if self._transient_state in {*_TRANSIENT_IN_PROGRESS, "unknown"}:
                self._transient_lost = True
            self._transient_generation += 1
            self._transient_config = None
            self._transient_state = "unknown"

    def _transient_in_progress(self) -> bool:
        return self._transient_state in _TRANSIENT_IN_PROGRESS

    def _forget_profile(self, *, reset: bool = False) -> None:
        with self._transient_lock:
            if reset:
                self._transient_trigger_source = "bus"
                # No capture is held here: the lease refuses *RST and *TST?.
                self._forget_digitize_configuration()
                self._digitize_previous_sense = None
                self._digitize_previous_format = None
            if self._transient_config is None:
                return
            self._transient_generation += 1
            self._transient_config = None
            self._transient_state = "unknown"
            self._transient_triggered_at = None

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
        with self._channel_transaction(self._transient_lock):
            config = self._transient_config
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

    def _check_transient_errors(self, feature: str) -> None:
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
        self._transient_generation += 1
        self._transient_state = "unknown"
        self._transient_config = None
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
        with self._channel_transaction(self._transient_lock):
            # Checked before any write: a refused call must not abort a
            # profile that is already running on an energized input.
            if self.get_input():
                raise DriverPreconditionError(
                    "load profiles must be configured while the input is OFF"
                )
            limit = self._check_load_envelope(mode, low, high, maximum_current_a)
            try:
                self._transient_generation += 1
                self._stop_profile_system()
                for scpi in self._PROFILE_SCPI:
                    self._write(f"{scpi}:MODE FIX,{self._chan}")
                program()
                config = verify(limit)
            except BaseException as primary:
                self._profile_configuration_failed(primary)
                raise
            self._transient_config = config
            self._transient_state = "configured"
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
            self._check_transient_errors(f"load {mode} LIST")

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
            self._check_transient_errors(f"load {mode} ARB")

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
            self._check_transient_errors(f"load {mode} constant-dwell ARB")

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
        config = self._transient_config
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
        with self._channel_transaction(self._transient_lock):
            if self._transient_config is None:
                raise DriverPreconditionError("configure a load LIST/ARB profile first")
            if self._transient_state in {"armed", "ready", "triggered"}:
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
            self._transient_trigger_source = source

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
        self._transient_trigger_source = source
        return source

    def arm_load_transient(self) -> LoadTransientToken:
        """Arm the configured profile with ``INIT:TRAN``; the input must already be ON."""
        with self._channel_transaction(self._transient_lock):
            config = self._transient_config
            if config is None or self._transient_state not in {"configured", "complete", "aborted"}:
                raise DriverPreconditionError("a verified load LIST/ARB must be configured first")
            if not self.get_input():
                raise DriverPreconditionError("load input must be ON before arming a profile")
            source = self._read_profile_trigger_source()
            if config.kind == "list" and config.step_mode == "once" and source == "bus":
                raise DriverPreconditionError(
                    "LIST step_mode 'once' requires the 'external' transient trigger source"
                )
            self._transient_generation += 1
            token = LoadTransientToken(self.channel, self._transient_generation)
            self._transient_state = "armed"
            self._transient_triggered_at = None
            try:
                if source == "external":
                    self._clear_transient_event_latch()
                self._write(f"INIT:TRAN {self._chan}")
                self._driver.check_errors()
            except BaseException as primary:
                self._cleanup_failed_transient(primary)
                raise
            return token

    def _read_operation_event(self) -> int:
        # Reading the Operation Event register clears it.
        return self._parse_integer(self._query(f"STAT:OPER:EVEN? {self._chan}"), "operation event")

    def _clear_transient_event_latch(self) -> None:
        """Latch TRAN_active rising edges so a fast external run is not missed."""
        ptr = self._parse_integer(self._query(f"STAT:OPER:PTR? {self._chan}"), "operation PTR filter")
        if not ptr & self._TRANSIENT_ACTIVE:
            self._write(f"STAT:OPER:PTR {ptr | self._TRANSIENT_ACTIVE},{self._chan}")
        self._read_operation_event()

    def _require_transient_token(self, token: LoadTransientToken) -> None:
        if token.channel != self.channel or token.generation != self._transient_generation:
            raise DriverPreconditionError("stale or foreign load-transient token")

    def _require_not_superseded(self, token: LoadTransientToken) -> None:
        if self._transient_lost:
            raise _lost_transient_error(self.channel, "load input")
        if token.generation != self._transient_generation:
            raise DriverOperationUncertainError(
                "load transient was aborted or reconfigured while waiting",
                details={
                    "load_transient_generation": token.generation,
                    "current_generation": self._transient_generation,
                },
            )

    def get_load_transient_status(self) -> LoadTransientStatus:
        raw = self._parse_integer(self._query(f"STAT:OPER:COND? {self._chan}"), "operation status")
        config = self._transient_config
        return LoadTransientStatus(
            channel=self.channel,
            kind=config.kind if config is not None else None,
            mode=config.mode if config is not None else None,
            state=self._transient_state,  # type: ignore[arg-type]
            generation=self._transient_generation,
            trigger_source=self._transient_trigger_source,  # type: ignore[arg-type]
            operation_status=raw,
            waiting_for_trigger=bool(raw & self._WTG_TRANSIENT),
            transient_active=bool(raw & self._TRANSIENT_ACTIVE),
        )

    def _cleanup_failed_transient(self, primary: BaseException) -> None:
        """Preserve a wait failure while recording best-effort abort outcome."""
        try:
            self.abort_load_transient()
        except Exception as cleanup_error:
            self._transient_state = "unknown"
            outcome = f"abort_failed: {type(cleanup_error).__name__}: {cleanup_error}"
        else:
            outcome = "aborted"
        if isinstance(primary, DriverError):
            primary.details["load_transient_cleanup"] = outcome
            primary.details["load_transient_generation"] = self._transient_generation
        if hasattr(primary, "add_note"):
            primary.add_note(f"load transient cleanup: {outcome}")

    def _poll_transient(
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
            if token.generation == self._transient_generation or self._transient_lost:
                self._cleanup_failed_transient(primary)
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
        with self._transient_lock:
            self._require_transient_token(token)
            if self._transient_state != "armed":
                raise DriverPreconditionError("load transient is not armed")
            external = self._transient_trigger_source == "external"
        last: LoadTransientStatus | None = None

        def predicate() -> bool:
            nonlocal last
            self._require_not_superseded(token)
            last = self.get_load_transient_status()
            if last.waiting_for_trigger or not external:
                return last.waiting_for_trigger
            if last.transient_active:
                return True
            return bool(self._read_operation_event() & self._TRANSIENT_ACTIVE)

        self._poll_transient(
            token,
            predicate,
            operation="wait_load_transient_ready",
            description=f"channel {self.channel} load transient trigger ready",
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
        )
        with self._transient_lock:
            self._require_not_superseded(token)
            waiting = last is not None and last.waiting_for_trigger
            self._transient_state = "ready" if waiting else "triggered"
        return self.get_load_transient_status()

    def trigger_load_transient(self, token: LoadTransientToken) -> None:
        """Send the channel-scoped software trigger ``TRIG:TRAN``, never ``*TRG``."""
        with self._channel_transaction(self._transient_lock):
            self._require_transient_token(token)
            if self._transient_state != "ready":
                raise DriverPreconditionError("wait_load_transient_ready() must succeed before triggering")
            if self._transient_trigger_source != "bus":
                raise DriverPreconditionError("software trigger requires trigger source 'bus'")
            self._write(f"TRIG:TRAN {self._chan}")
            self._driver.check_errors()
            self._transient_triggered_at = monotonic()
            self._transient_state = "triggered"

    def _default_complete_timeout_s(self) -> float:
        config = self._transient_config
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
        with self._transient_lock:
            self._require_transient_token(token)
            config = self._transient_config
            if self._transient_state not in {"ready", "triggered"}:
                raise DriverPreconditionError("load transient is not armed/triggered")
            if config is not None and math.isinf(config.duration_s):
                raise DriverPreconditionError(
                    "an infinitely repeating profile never completes; stop it with abort_load_transient()"
                )
            if timeout_s is None:
                timeout_s = self._default_complete_timeout_s()

        def predicate() -> bool:
            self._require_not_superseded(token)
            status = self.get_load_transient_status()
            return not status.waiting_for_trigger and not status.transient_active

        self._poll_transient(
            token,
            predicate,
            operation="wait_load_transient_complete",
            description=f"channel {self.channel} load transient complete",
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
        )
        with self._channel_transaction(self._transient_lock):
            self._require_not_superseded(token)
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
                self._transient_state = "unknown"
                raise
            self._transient_state = "complete"
        return self.get_load_transient_status()

    def abort_load_transient(self) -> None:
        """Return the transient system to idle; the profile stays configured for re-arming."""
        with self._channel_transaction(self._transient_lock):
            self._transient_generation += 1
            try:
                self._stop_profile_system()
                self._driver.check_errors()
            except BaseException:
                self._transient_state = "unknown"
                raise
            self._transient_state = "aborted"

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
        self._transient_generation += 1
        try:
            try:
                self._write(f"INIT:CONT:TRAN OFF,{self._chan}", checked=checked)
            finally:
                self._write(f"ABOR:TRAN {self._chan}", checked=checked)
        except BaseException:
            self._transient_state = "unknown"
            raise
        self._transient_state = "aborted"

    def clear_load_profile(self) -> None:
        """Abort and return every load quantity to FIX (no LIST/ARB left selected)."""
        with self._channel_transaction(self._transient_lock):
            self.abort_load_transient()
            for scpi in self._PROFILE_SCPI:
                self._write(f"{scpi}:MODE FIX,{self._chan}")
            self._driver.check_errors()
            self._transient_config = None
            self._transient_state = "idle"
