"""Trigger-system state and checks shared by the source and load transients.

Sources and loads run LIST/ARB profiles on the same channel trigger system
(``INIT:TRAN``, ``TRIG:TRAN``, ``STAT:OPER``), so tokens, polling, the software
trigger and the cleanup of a failed wait are the same and live here.

Configure, stop, arm and the emergency abort stay in each channel class,
because the hardware differs:

- A load settles after ``ABOR:TRAN`` and refuses mode changes until it is idle
  (+308), so its stop polls ``STAT:OPER:COND?``. The source stop does not poll.
- A load ARB is started by the mainframe-wide ``TRIG:ARB:SOUR``.
- Only sources offer a continuous arm (``INIT:CONT:TRAN ON``).
- ``SIM_LOAD`` and loads without LIST have no transient to abort in an emergency.

The public wait methods also stay there: they return each kind's own status
type, and only the source one handles a continuous arm.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from time import monotonic
from typing import ClassVar

from scpi_driver_core.execution.polling import poll_until

from ._translate import translated
from .channel_base import (
    _TRANSIENT_IN_PROGRESS,
    BaseChannel,
    _DriverProtocol,
    _lost_transient_error,
    _ProfileCodec,
)
from .exceptions import (
    DriverCommandRejectedError,
    DriverError,
    DriverOperationUncertainError,
    DriverPreconditionError,
    DriverUnsupportedOperationError,
)
from .module_capabilities import ChannelCapabilities
from .types import (
    LoadProfileConfiguration,
    LoadTransientToken,
    SourceTransientConfiguration,
    VoltageTransientToken,
)

_Token = VoltageTransientToken | LoadTransientToken


class _TransientLifecycle(_ProfileCodec, BaseChannel):
    """The part of a transient's life that does not depend on the channel kind."""

    # Used in messages and in the keys of ``DriverError.details``.
    _TRANSIENT_KIND: ClassVar[str]
    _TRANSIENT_OUTPUT: ClassVar[str]

    _WTG_TRANSIENT = 16
    _TRANSIENT_ACTIVE = 64
    # Completion-wait default: quantized profile duration plus this margin.
    _COMPLETE_TIMEOUT_MARGIN_S = 2.0
    _COMPLETE_TIMEOUT_MARGIN_FRACTION = 0.1
    # Undefined header / hardware missing: the module or mainframe lacks the feature.
    _UNSUPPORTED_SCPI_CODES = frozenset({-113, -241})

    def __init__(self, driver: _DriverProtocol, channel: int, capabilities: ChannelCapabilities) -> None:
        super().__init__(driver, channel, capabilities)
        self._transient_lock = threading.RLock()
        self._transient_generation = 0
        self._transient_state = "idle"
        self._transient_config: SourceTransientConfiguration | LoadProfileConfiguration | None = None
        self._transient_trigger_source = "bus"
        self._transient_triggered_at: float | None = None
        self._transient_lost = False

    def _abort_transient(self) -> None:
        """Call the public abort of the channel kind."""
        raise NotImplementedError

    def _transient_in_progress(self) -> bool:
        return self._transient_state in _TRANSIENT_IN_PROGRESS

    def _invalidate_discovery(self) -> None:
        super()._invalidate_discovery()
        with self._transient_lock:
            # Revoking the handle stops nothing on the instrument. "unknown":
            # an abort was tried and failed.
            if self._transient_state in {*_TRANSIENT_IN_PROGRESS, "unknown"}:
                self._transient_lost = True
            self._transient_generation += 1
            self._transient_config = None
            self._transient_state = "unknown"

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

    def _read_operation_event(self) -> int:
        # Reading the Operation Event register clears it.
        return self._parse_integer(
            self._query(f"STAT:OPER:EVEN? {self._chan}"), "operation event"
        )

    def _clear_transient_event_latch(self) -> None:
        """Latch TRAN_active rising edges from a clean event register.

        An external edge can start and finish the profile between two
        condition polls; the latched edge then tells "already ran" apart
        from "not initiated yet", which both read as idle.
        """
        ptr = self._parse_integer(
            self._query(f"STAT:OPER:PTR? {self._chan}"), "operation PTR filter"
        )
        if not ptr & self._TRANSIENT_ACTIVE:
            self._write(f"STAT:OPER:PTR {ptr | self._TRANSIENT_ACTIVE},{self._chan}")
        self._read_operation_event()

    def _require_transient_token(self, token: _Token) -> None:
        if token.channel != self.channel or token.generation != self._transient_generation:
            raise DriverPreconditionError(f"stale or foreign {self._TRANSIENT_KIND}-transient token")

    def _require_not_superseded(self, token: _Token) -> None:
        if self._transient_lost:
            raise _lost_transient_error(self.channel, self._TRANSIENT_OUTPUT)
        if token.generation != self._transient_generation:
            raise DriverOperationUncertainError(
                f"{self._TRANSIENT_KIND} transient was aborted or reconfigured while waiting",
                details={
                    f"{self._TRANSIENT_KIND}_transient_generation": token.generation,
                    "current_generation": self._transient_generation,
                },
            )

    def _cleanup_failed_transient(self, primary: BaseException) -> None:
        """Preserve a wait failure while recording best-effort abort outcome."""
        try:
            self._abort_transient()
        except Exception as cleanup_error:
            self._transient_state = "unknown"
            outcome = f"abort_failed: {type(cleanup_error).__name__}: {cleanup_error}"
        else:
            outcome = "aborted"
        if isinstance(primary, DriverError):
            primary.details[f"{self._TRANSIENT_KIND}_transient_cleanup"] = outcome
            primary.details[f"{self._TRANSIENT_KIND}_transient_generation"] = self._transient_generation
        if hasattr(primary, "add_note"):
            primary.add_note(f"{self._TRANSIENT_KIND} transient cleanup: {outcome}")

    def _poll_transient(
        self,
        token: _Token,
        predicate: Callable[[], bool],
        *,
        operation: str,
        description: str,
        timeout_s: float,
        poll_interval_s: float,
    ) -> None:
        try:
            with translated(operation=operation):
                poll_until(
                    predicate,
                    timeout_s=timeout_s,
                    interval_s=poll_interval_s,
                    description=description,
                )
        except BaseException as primary:
            # A superseded generation was already aborted by someone else;
            # aborting again could cancel a newer arm. A lost handle sends
            # nothing, but the failed cleanup belongs in the error.
            if token.generation == self._transient_generation or self._transient_lost:
                self._cleanup_failed_transient(primary)
            raise

    def _trigger_transient(self, token: _Token) -> None:
        with self._channel_transaction(self._transient_lock):
            self._require_transient_token(token)
            if self._transient_state != "ready":
                raise DriverPreconditionError(
                    f"wait_{self._TRANSIENT_KIND}_transient_ready() must succeed before triggering"
                )
            if self._transient_trigger_source != "bus":
                raise DriverPreconditionError("software trigger requires trigger source 'bus'")
            self._write(f"TRIG:TRAN {self._chan}")
            self._driver.check_errors()
            self._transient_triggered_at = monotonic()
            self._transient_state = "triggered"

    def _default_complete_timeout_s(self) -> float:
        config = self._transient_config
        duration = config.duration_s if config is not None else 0.0
        return (
            duration * (1.0 + self._COMPLETE_TIMEOUT_MARGIN_FRACTION)
            + self._COMPLETE_TIMEOUT_MARGIN_S
        )
