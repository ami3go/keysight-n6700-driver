"""Buffered (digitized) measurements of N679xA load channels."""

from __future__ import annotations

import hashlib
import logging
import math
from collections.abc import Callable
from time import monotonic, sleep
from typing import ClassVar, Literal, NamedTuple

from scpi_driver_core.execution.polling import poll_until

from ._translate import translated
from .acquisition import AcquisitionSnapshot, AcquisitionState, AcquisitionTracker, DigitizeTiming
from .channel_base import (
    BaseChannel,
    _DriverProtocol,
    _ProfileCodec,
)
from .exceptions import (
    DriverArgumentValueError,
    DriverError,
    DriverMalformedResponseError,
    DriverOperationUncertainError,
    DriverPreconditionError,
    DriverTimeoutError,
    DriverUnsupportedOperationError,
)
from .module_capabilities import ChannelCapabilities
from .scpi import (
    format_channel_list,
    format_float,
    parse_digitize_ascii,
    parse_digitize_real32,
)
from .types import (
    ArrayMeasurement,
)

_log = logging.getLogger("keysight_n6700.channel")  # the public module, not this file


class _SenseState(NamedTuple):
    """Pre-capture SENSe settings that a digitizer configuration overwrites."""

    voltage_enabled: bool
    current_enabled: bool
    interval_s: float
    points: int
    offset_points: int


class _LoadDigitizer(_ProfileCodec, BaseChannel):
    """The digitizer part of :class:`ElectronicLoadChannel`, with the model checks both need."""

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
