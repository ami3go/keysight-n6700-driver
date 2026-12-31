"""What every channel type shares: the driver protocol, the profile codec and the enable policy."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import NamedTuple, Protocol

from scpi_driver_core.exceptions import ResponseParseError
from scpi_driver_core.execution.polling import poll_until
from scpi_driver_core.scpi.parsers import parse_bool, parse_float, parse_int

from ._translate import translated
from .exceptions import (
    OPERATOR_ACTION_REQUIRED,
    DriverArgumentValueError,
    DriverError,
    DriverInterlockError,
    DriverMalformedResponseError,
    DriverOperationUncertainError,
    DriverPreconditionError,
    DriverResourceError,
    DriverUnsupportedOperationError,
)
from .module_capabilities import ChannelCapabilities
from .scpi import (
    format_channel_list,
    format_float,
)
from .types import (
    ChannelStatusSnapshot,
    Measurement,
    PowerMeasurement,
    ProtectionClearResult,
    ProtectionStatus,
    ScpiErrorRecord,
)
from .waveforms import (
    RepeatCount,
)

_SCPI_SENTINEL = 9.9e37


class _ListReadback(NamedTuple):
    levels: tuple[float, ...]
    dwell_s: tuple[float, ...]
    repeat_count: RepeatCount
    begin_step_triggers: tuple[bool, ...]
    end_step_triggers: tuple[bool, ...]
    minimum: float
    maximum: float


class _DriverProtocol(Protocol):
    def query_scpi(self, command: str) -> str: ...

    def write_scpi(self, command: str) -> None: ...

    def alias_lock(self) -> AbstractContextManager[bool]: ...

    def output_off_waiting(self) -> bool: ...

    def refusing_enables(self) -> AbstractContextManager[None]: ...

    def write_checked(self, command: str) -> None: ...

    def _measure_power(self, channel: int) -> PowerMeasurement: ...

    def _measure_channel(self, channel: int) -> Measurement: ...

    def _fetch_power(self, channel: int) -> PowerMeasurement: ...

    def _fetch_channel(self, channel: int) -> Measurement: ...

    def drain_errors(self) -> list[ScpiErrorRecord]: ...

    def check_errors(self) -> None: ...

    def _discard_earlier_errors(self, operation: str) -> None: ...

    def _switch_channels_verified(self, channels: Sequence[int], enabled: bool) -> None: ...

    def _begin_digitize(self, channel: int) -> None: ...

    def _claim_digitize_abort(self, channel: int) -> None: ...

    def _end_digitize(self, channel: int) -> None: ...

    def _require_digitize_access(self, command: str) -> None: ...

    def _require_no_acquisition_change(self, operation: str) -> None: ...

    def _query_binary_scpi(self, command: str, *, max_bytes: int) -> bytes: ...

    def _channel_supports_digitizing(self, channel: int) -> bool: ...

    def _addressable_channels(self, count: int) -> list[int]: ...


class _ProfileCodec:
    """Pure LIST/ARB validation and SCPI readback helpers shared by profile-capable channels."""

    capabilities: ChannelCapabilities

    # Repeat-count queries report INFinity as 9.9E37.
    _INFINITE_REPEAT = 9.9e37
    # Single-value parameter queries reply in NR3 with 7 significant digits.
    _NR3_REL_TOL = 1e-6

    @staticmethod
    def _finite(value: float, name: str) -> float:
        if isinstance(value, bool):
            raise DriverArgumentValueError(f"{name} must be numeric, not boolean")
        result = float(value)
        if not math.isfinite(result):
            raise DriverArgumentValueError(f"{name} must be finite")
        return result

    @classmethod
    def _finite_values(cls, values: Sequence[float], name: str) -> tuple[float, ...]:
        if isinstance(values, (str, bytes)):
            raise DriverArgumentValueError(f"{name} must be a numeric sequence")
        result = tuple(cls._finite(value, f"{name}[{index}]") for index, value in enumerate(values))
        if not result:
            raise DriverArgumentValueError(f"{name} must not be empty")
        return result

    @classmethod
    def _normalize_dwells(
        cls, dwell_s: float | Sequence[float], points: int, *, maximum_s: float
    ) -> tuple[float, ...]:
        if isinstance(dwell_s, Sequence) and not isinstance(dwell_s, (str, bytes)):
            values = cls._finite_values(dwell_s, "dwell_s")
            if len(values) not in {1, points}:
                raise DriverArgumentValueError(
                    "dwell_s must contain one value or one value per point"
                )
            values = values * points if len(values) == 1 else values
        else:
            values = (cls._finite(dwell_s, "dwell_s"),) * points  # type: ignore[arg-type]
        if any(value < 0 or value > maximum_s for value in values):
            raise DriverArgumentValueError(f"dwell_s values must be within 0..{maximum_s:g} s")
        return values

    @staticmethod
    def _require_duration(one_pass_s: float, repeat: RepeatCount, maximum_duration_s: float) -> float:
        """Bound a finite run, or one pass of an ``'infinite'`` profile."""
        limit = _ProfileCodec._finite(maximum_duration_s, "maximum_duration_s")
        duration = one_pass_s if repeat == "infinite" else one_pass_s * repeat
        if limit <= 0 or duration > limit:
            raise DriverArgumentValueError(
                f"profile duration {duration:g} s exceeds maximum_duration_s {limit:g} s"
            )
        return limit

    @staticmethod
    def _require_quantized_duration(
        one_pass_s: float, repeat: RepeatCount, limit: float, feature: str
    ) -> None:
        duration = one_pass_s if repeat == "infinite" else one_pass_s * repeat
        if duration > limit:
            raise DriverOperationUncertainError(
                f"quantized {feature} duration exceeds maximum_duration_s"
            )

    @property
    def _smu_dwell_timebase(self) -> bool:
        return self.capabilities.model.startswith("N678")

    @property
    def _maximum_dwell_s(self) -> float:
        # Programmer's Reference, [SOURce:]ARB/LIST dwell: 268.435 s on N678xA.
        return 268.435 if self._smu_dwell_timebase else 262.144

    # -- SCPI formatting and readback parsing --------------------------------

    @staticmethod
    def _csv(values: Sequence[float]) -> str:
        return ",".join(format_float(value) for value in values)

    @staticmethod
    def _flags_csv(flags: Sequence[bool]) -> str:
        return ",".join("1" if flag else "0" for flag in flags) if flags else "0"

    @staticmethod
    def _parse_csv_floats(raw: str, name: str) -> tuple[float, ...]:
        try:
            values = tuple(float(item.strip()) for item in raw.strip().split(",") if item.strip())
        except ValueError as exc:
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}") from exc
        if not values or any(not math.isfinite(value) for value in values):
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}")
        return values

    @classmethod
    def _parse_float(cls, raw: str, name: str) -> float:
        values = cls._parse_csv_floats(raw, name)
        if len(values) != 1:
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}")
        return values[0]

    @staticmethod
    def _parse_integer(raw: str, name: str) -> int:
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}") from exc
        if not math.isfinite(value) or not value.is_integer():
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}")
        return int(value)

    @classmethod
    def _parse_repeat(cls, raw: str, name: str) -> RepeatCount:
        try:
            value = float(raw.strip())
        except ValueError as exc:
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}") from exc
        # The instrument reports INFinity as 9.9E37.
        if value >= cls._INFINITE_REPEAT:
            return "infinite"
        return cls._parse_integer(raw, name)

    @classmethod
    def _parse_boolean(cls, raw: str, name: str) -> bool:
        value = cls._parse_integer(raw, name)
        if value not in {0, 1}:
            raise DriverMalformedResponseError(f"malformed {name} readback: {raw!r}")
        return bool(value)

    @classmethod
    def _parse_flags(cls, raw: str, name: str) -> tuple[bool, ...]:
        return tuple(cls._parse_boolean(item, name) for item in raw.strip().split(",") if item.strip())

    @staticmethod
    def _assert_profile_readback(
        expected: Sequence[float], actual: Sequence[float], name: str
    ) -> None:
        if len(expected) != len(actual) or any(
            not math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)
            for left, right in zip(expected, actual, strict=True)
        ):
            raise DriverOperationUncertainError(
                f"{name} readback does not match the requested profile"
            )

    @classmethod
    def _assert_level_readback(cls, expected: float, actual: float, name: str) -> None:
        # Single-value parameter queries reply in NR3 (+n.nnnnnnE+nn).
        if not math.isclose(expected, actual, rel_tol=cls._NR3_REL_TOL, abs_tol=1e-9):
            raise DriverOperationUncertainError(
                f"{name} readback does not match the requested value"
            )

    def _assert_dwell_readback(
        self, expected: Sequence[float], actual: Sequence[float], name: str
    ) -> None:
        """Accept only the range-dependent dwell quantization documented by Keysight."""
        if len(expected) != len(actual):
            raise DriverOperationUncertainError(
                f"{name} readback does not match the requested profile"
            )
        limits = (0.268435, 2.68435, 26.8435)
        resolutions = (1.024e-6, 10.24e-6, 102.4e-6, 1.024e-3)
        if not self._smu_dwell_timebase:
            limits = (0.262144, 2.62144, 26.2144)
            resolutions = (1e-6, 10e-6, 100e-6, 1e-3)
        for requested, returned in zip(expected, actual, strict=True):
            resolution = next(
                (value for limit, value in zip(limits, resolutions, strict=False) if requested <= limit),
                resolutions[-1],
            )
            if abs(requested - returned) > resolution + 1e-12:
                raise DriverOperationUncertainError(
                    f"{name} readback differs by more than one documented dwell quantum"
                )

    @staticmethod
    def _assert_flags_readback(
        expected: Sequence[bool], actual: Sequence[bool], name: str
    ) -> None:
        # A singleton reply applies to every point; () expects no trigger at all.
        if not expected:
            matches = not any(actual)
        elif len(actual) == 1:
            matches = all(flag == actual[0] for flag in expected)
        else:
            matches = tuple(actual) == tuple(expected)
        if not matches:
            raise DriverOperationUncertainError(f"{name} readback mismatch")


@contextmanager
def forget_profiles_after(forget: Callable[[], None]) -> Iterator[None]:
    """Run ``forget`` once a settings-erasing command may have reached the instrument.

    That includes a rejected command: the queued error can be older than it.
    A refusal raised before anything is sent leaves the cached profile alone.
    """
    try:
        yield
    except (DriverResourceError, DriverPreconditionError):
        raise
    except BaseException:
        forget()
        raise
    forget()


class BaseChannel:
    """Safe common operations shared by all module types."""

    def __init__(self, driver: _DriverProtocol, channel: int, capabilities: ChannelCapabilities) -> None:
        self._driver = driver
        self.channel = channel
        self.capabilities = capabilities

    @property
    def _chan(self) -> str:
        return format_channel_list(self.channel)

    @contextmanager
    def _channel_transaction(self, channel_lock: threading.RLock | None = None) -> Iterator[None]:
        """Hold the alias lock, and ``channel_lock`` if given, for a block that performs I/O.

        Lock order is alias lock, then channel lock. Teardown, rediscovery and
        terminal faults take the channel locks while holding the alias lock, so
        a block that takes the alias lock second, as any I/O does, can deadlock
        against them. Take ``channel_lock`` alone only for blocks without I/O.
        """
        with self._driver.alias_lock(), channel_lock or nullcontext():
            yield

    def _invalidate_discovery(self) -> None:
        """Revoke stale channel handles on rediscovery/disconnect."""
        self._discovery_valid = False

    def _transient_in_progress(self) -> bool:
        """Whether a transient is armed or running as far as this handle knows. No I/O."""
        return False

    def _forget_profile(self, *, reset: bool = False) -> None:
        """Drop the cached LIST/ARB/STEP profile the instrument no longer holds.

        ``reset`` also returns the cached trigger source to its ``*RST`` value.
        """

    def _assert_discovery_valid(self) -> None:
        if not getattr(self, "_discovery_valid", True):
            raise DriverPreconditionError(
                "channel discovery is stale; reacquire the channel from the driver"
            )

    def _query(self, command: str) -> str:
        self._assert_discovery_valid()
        return self._driver.query_scpi(command)

    def _write(self, command: str, *, checked: bool = True) -> None:
        """Send a command. ``checked=False`` is only for the emergency transient aborts.

        It skips the error queue, which those aborts must not wait for; the
        caller checks the queue afterwards. The digitizer lease exempts them.
        """
        self._assert_discovery_valid()
        if checked:
            self._driver.write_checked(command)
        else:
            self._driver.write_scpi(command)

    def _query_float(self, command: str, *, allow_sentinel: bool = False) -> float:
        raw = self._query(command)
        try:
            value = parse_float(raw)
        except ResponseParseError as exc:
            raise DriverMalformedResponseError(
                f"invalid floating-point reply {raw!r} for {command!r}", code="LPDS-PRT-010"
            ) from exc
        if abs(value) >= _SCPI_SENTINEL:
            if allow_sentinel:
                return math.nan
            raise DriverMalformedResponseError(
                f"instrument returned SCPI sentinel {value!r} for {command!r}",
                code="LPDS-PRT-011",
                details={"raw": raw},
            )
        return value

    def _query_int(self, command: str) -> int:
        raw = self._query(command)
        try:
            return parse_int(raw)
        except ResponseParseError as exc:
            raise DriverMalformedResponseError(
                f"invalid integer reply {raw!r} for {command!r}", code="LPDS-PRT-010"
            ) from exc

    def _query_bool(self, command: str) -> bool:
        raw = self._query(command)
        try:
            return parse_bool(raw)
        except ResponseParseError as exc:
            raise DriverMalformedResponseError(
                f"invalid boolean reply {raw!r} for {command!r}", code="LPDS-PRT-010"
            ) from exc

    def measure_voltage(self) -> float:
        return self._query_float(f"MEAS:VOLT? {self._chan}")

    def measure_current(self) -> float:
        return self._query_float(f"MEAS:CURR? {self._chan}")

    def measure_power(self) -> PowerMeasurement:
        return self._driver._measure_power(self.channel)

    def measure(self) -> Measurement:
        return self._driver._measure_channel(self.channel)

    def fetch_voltage(self) -> float:
        return self._query_float(f"FETC:VOLT? {self._chan}")

    def fetch_current(self) -> float:
        return self._query_float(f"FETC:CURR? {self._chan}")

    def fetch_power(self) -> PowerMeasurement:
        return self._driver._fetch_power(self.channel)

    def fetch(self) -> Measurement:
        return self._driver._fetch_channel(self.channel)

    def _get_enable_state(self) -> bool | None:
        raise DriverUnsupportedOperationError("generic channel has no enable state")

    def _set_enable_state(self, enabled: bool) -> None:
        raise DriverUnsupportedOperationError("generic channel has no enable command")

    def _set_enable_state_verified(self, enabled: bool) -> None:
        """Switch the output or load input and raise unless it reads back as requested."""
        self._driver._switch_channels_verified([self.channel], enabled)

    def _configure_then_enable(
        self, program: Callable[[], None], *, enable: bool, verify: bool
    ) -> None:
        """Run ``program``, check the error queue, then enable the output or load input.

        ``verify=False`` skips the check only when ``enable`` is false. A failure
        never switches off an output that was already ON; the error reports it.

        The whole sequence holds the alias lock, so another thread's call on the
        alias goes before or after it, never between the check and the enable.
        An output-off from ``shutdown_all()``, a teardown or a typed output-off
        still goes out early, between two commands. After that the enable is
        refused (``LPDS-SAF-030``) and the output is switched off and verified,
        even one that was ON before the call.
        """
        configure_then_enable([self], program, enable=enable, verify=verify)

    def _note_live_output(self, primary: BaseException) -> None:
        """Say on ``primary`` that the output is, or may be, ON; never switches it off."""
        try:
            if self._get_enable_state() is False:
                return
            outcome = f"channel {self.channel} output is STILL ON"
        except Exception:
            outcome = f"channel {self.channel} output state is UNKNOWN and may still be ON"
        self._attach_output_outcome(primary, outcome)

    def _switch_off_after_failed_enable(self, primary: BaseException) -> None:
        """Return an output this call tried to enable to OFF, without replacing ``primary``."""
        try:
            self._set_enable_state_verified(False)
            outcome = f"channel {self.channel} output verified OFF after the failed enable"
        except Exception as cleanup_error:
            outcome = (
                f"channel {self.channel} output may still be ON: switching it off after the "
                f"failed enable also failed: {type(cleanup_error).__name__}: {cleanup_error}"
            )
        self._attach_output_outcome(primary, outcome)

    @staticmethod
    def _attach_output_outcome(primary: BaseException, outcome: str) -> None:
        if isinstance(primary, DriverError):
            primary.message = f"{primary.message}; {outcome}"
        if hasattr(primary, "add_note"):
            primary.add_note(outcome)

    def get_protection_status(self) -> ProtectionStatus:
        return ProtectionStatus(
            channel=self.channel,
            raw_status=self._query_int(f"STAT:QUES:COND? {self._chan}"),
        )

    def get_status_snapshot(self) -> ChannelStatusSnapshot:
        return ChannelStatusSnapshot(
            channel=self.channel,
            output_or_input_enabled=self._get_enable_state(),
            protection=self.get_protection_status(),
        )

    def is_output_active(self) -> bool:
        """Return true only when the programmed output/input is on and no trip disables it."""
        state = self._get_enable_state()
        return state is True and not self.get_protection_status().tripped

    def clear_protection(
        self,
        *,
        restore_output: bool = False,
        force_output_off_first: bool = True,
        verify_cleared: bool = True,
        timeout_s: float = 1.0,
    ) -> ProtectionClearResult:
        """Clear protection without allowing the clear operation to re-energize unexpectedly.

        ``force_output_off_first`` is retained for API compatibility. For safety,
        version 0.6+ always commands OFF before clearing a latched protection,
        and the clear is sent only once OFF has been read back.

        The whole call holds the alias lock. ``restore_output=True`` follows the
        rules of every checked enable: nothing is switched on over a queued SCPI
        error, a failed enable is switched off again, and after an emergency
        output-off during the call the output stays OFF (``LPDS-SAF-030``).
        """
        del force_output_off_first
        with self._channel_transaction():
            before_prot = self.get_protection_status()
            before_state = self._get_enable_state()
            if before_state is not None:
                # The clear returns the output to its state before the fault, so
                # it must be known to be OFF by then.
                self._set_enable_state_verified(False)
            self._write(f"OUTP:PROT:CLE {self._chan}")

            if verify_cleared:
                with translated(operation="clear_protection"):
                    poll_until(
                        lambda: not self.get_protection_status().tripped,
                        timeout_s=timeout_s,
                        interval_s=0.05,
                        description=f"channel {self.channel} protection cleared",
                    )

            restored = False
            if restore_output and before_state:
                self._configure_then_enable(lambda: None, enable=True, verify=True)
                restored = True

            after_prot = self.get_protection_status() if verify_cleared else before_prot
            after_state = self._get_enable_state()
            if restored and (after_state is not True or after_prot.tripped):
                raise DriverOperationUncertainError(
                    "output could not be confirmed active after protection clear",
                    code="LPDS-STA-021",
                )
            return ProtectionClearResult(
                channel=self.channel,
                protection_before=before_prot,
                protection_after=after_prot,
                output_state_before=before_state,
                output_state_after=after_state,
                restored_output=restored,
                errors=tuple(self._driver.drain_errors()),
            )


_TRANSIENT_IN_PROGRESS = frozenset({"armed", "ready", "triggered"})


def _lost_transient_error(channel: int, output: str) -> DriverOperationUncertainError:
    """The handle was revoked while its transient was armed or running."""
    return DriverOperationUncertainError(
        f"the handle of channel {channel} was revoked by a transport fault, a reconnect or a "
        f"disconnect without a shutdown; its transient may still be running with the {output} ON",
        details={"channel": channel},
        recovery_action=OPERATOR_ACTION_REQUIRED,
    )


def configure_then_enable(
    channels: Sequence[BaseChannel],
    program: Callable[[], None],
    *,
    enable: bool,
    verify: bool,
    leave_live_on: bool = True,
) -> None:
    """:meth:`BaseChannel._configure_then_enable` for one or more channels of one alias.

    All channels are enabled with one command. After a failure only those that
    were OFF before it are switched off again; the error reports each channel.
    ``leave_live_on=False`` switches off those that were already ON as well.
    """
    driver = channels[0]._driver

    def refuse_after_output_off() -> None:
        if driver.output_off_waiting():
            numbers = ", ".join(str(item.channel) for item in channels)
            raise DriverInterlockError(
                f"channel {numbers} was not left enabled: an emergency output-off "
                "on this alias went out during the call and waits for it to end",
                code="LPDS-SAF-030",
                severity="high",
            )

    with driver.alias_lock():
        if enable:
            # Another thread's capture refuses the enable: say so before any I/O.
            numbers = ",".join(str(item.channel) for item in channels)
            driver._require_digitize_access(f"OUTP ON,(@{numbers})")
        try:
            if enable:
                refuse_after_output_off()
            program()
            if verify or enable:
                driver.check_errors()
            # Read after programming: a priority-mode change switches the output off.
            were_on = [
                item for item in channels if enable and item._get_enable_state() is not False
            ]
        except BaseException as primary:
            for item in channels:
                item._note_live_output(primary)
            raise
        if not enable:
            return
        try:
            # Refused under the client lock if an output-off went out first.
            with driver.refusing_enables():
                driver._switch_channels_verified([item.channel for item in channels], True)
            driver.check_errors()
            # An output-off sent right after the enable is still waiting now.
            refuse_after_output_off()
        except BaseException as primary:
            leave_on = were_on if leave_live_on and not driver.output_off_waiting() else []
            for item in channels:
                if item not in leave_on:
                    item._switch_off_after_failed_enable(primary)
            for item in leave_on:
                item._note_live_output(primary)
            raise
