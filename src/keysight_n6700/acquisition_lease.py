"""Session-scoped exclusion for digitizer ownership and SCPI buffer integrity.

Coordinates in-process callers sharing *one N6700 instance*. The lease spans
configuration through validated FETCH or confirmed ABORt, not just one I/O
transaction. Independent controllers/processes must use an external lease.

A lease belongs to the thread that began it. No other thread can take it while
that thread is alive. Once the thread has exited, another thread may adopt the
lease, but only to abort the capture and release it.
"""
from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from .exceptions import DriverResourceBusyError, DriverResourceConflictError

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AcquisitionOwner:
    channel: int
    thread: threading.Thread
    thread_id: int

    @classmethod
    def current(cls, channel: int) -> AcquisitionOwner:
        return cls(channel, threading.current_thread(), threading.get_ident())

    @property
    def is_current_thread(self) -> bool:
        # The id alone is not enough: CPython reuses the id of an exited thread.
        if self.thread_id != threading.get_ident():
            return False
        current = threading.current_thread()
        # A thread Python did not start may get a new placeholder per callback.
        return current is self.thread or (
            isinstance(current, threading._DummyThread)
            and isinstance(self.thread, threading._DummyThread)
        )

    @property
    def is_abandoned(self) -> bool:
        """Whether the owning thread is known to have exited.

        Python cannot observe the exit of a thread it did not start (for
        example a native GUI or C callback thread), so such an owner is never
        reported as abandoned.
        """
        return (
            not self.is_current_thread
            and not isinstance(self.thread, threading._DummyThread)
            and not self.thread.is_alive()
        )

    @property
    def recovery_hint(self) -> str:
        if not self.is_abandoned:
            return ""
        return f"; its owner thread has exited, call abort_digitize({self.channel}) to recover"


# A quoted string (a doubled quote stays inside it), a separator, an arbitrary
# block header, or an unmatched quote.
_TOKENS = re.compile(r"""\"[^\"]*\"|'[^']*'|;|\#\d|["']""")


def _program_message_units(message: str) -> list[str] | None:
    """Split a SCPI program message into units with their full header path.

    Headers are upper case without the leading colon, and white space is
    collapsed; the result is for classification only, never for sending.
    Returns ``None`` when the units cannot be determined reliably: unbalanced
    quotes, arbitrary block data (its payload may contain ``;`` or quotes),
    control or non-ASCII characters, or no unit at all.
    """
    text = message.rstrip("\r\n").replace("\t", " ")
    if not (text.isascii() and text.isprintable()):
        return None
    raw_units: list[str] = []
    start = 0
    for token in _TOKENS.finditer(text):
        if token[0] == ";":
            raw_units.append(text[start : token.start()])
            start = token.end()
        elif len(token[0]) == 1 or token[0].startswith("#"):
            return None
    raw_units.append(text[start:])

    units: list[str] = []
    path = ""
    for raw in raw_units:
        unit = " ".join(raw.upper().split())
        if not unit:
            continue
        if not unit.startswith("*"):  # common commands leave the path alone
            unit = unit[1:] if unit.startswith(":") else path + unit
            header = unit.partition(" ")[0]
            path = header[: header.rfind(":") + 1]
        units.append(unit)
    return units or None


class AcquisitionCoordinator:
    """Fail-closed SCPI command policy while a capture owns the mainframe."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owners: dict[str, AcquisitionOwner] = {}
        self._closing: dict[str, set[threading.Thread]] = {}

    def owner(self, alias: str) -> AcquisitionOwner | None:
        with self._lock:
            return self._owners.get(alias)

    def begin(self, alias: str, channel: int) -> None:
        with self._lock:
            owner = self._owners.get(alias)
            if owner is not None and not (owner.channel == channel and owner.is_current_thread):
                raise DriverResourceBusyError(
                    f"digitizer on {alias!r} is owned by channel {owner.channel} in another "
                    f"acquisition{owner.recovery_hint}"
                )
            if self._closing.get(alias):
                raise DriverResourceBusyError(
                    f"cannot start a digitizer capture: another thread is closing {alias!r}"
                )
            self._owners[alias] = AcquisitionOwner.current(channel)

    def announce_close(self, alias: str) -> bool:
        """Refuse new captures until ``withdraw_close``; ``False`` if one is held already.

        For a teardown that acts on the outputs before it holds the alias lock:
        no later capture can then get that teardown refused. Any lease counts,
        even an abandoned one, because another thread may still adopt it.
        """
        with self._lock:
            if alias in self._owners:
                return False
            self._closing.setdefault(alias, set()).add(threading.current_thread())
            return True

    def withdraw_close(self, alias: str) -> None:
        """End this thread's ``announce_close``, if any."""
        with self._lock:
            self._closing.get(alias, set()).discard(threading.current_thread())

    def adopt_abandoned(self, alias: str, channel: int | None = None) -> int | None:
        """Take over a lease whose owner thread has exited, in order to abort it.

        Returns the adopted channel, or ``None`` when there is nothing to
        adopt: no lease, a live (or unobservable) owner, or a lease on another
        channel than ``channel``. The lease stays held, now by this thread, so
        the buffer remains protected until the abort is verified.
        """
        with self._lock:
            owner = self._owners.get(alias)
            if owner is None or not owner.is_abandoned or channel not in {None, owner.channel}:
                return None
            self._owners[alias] = AcquisitionOwner.current(owner.channel)
        _log.warning(
            "digitizer lease on %r channel %s: owner thread %r has exited; adopted for abort",
            alias,
            owner.channel,
            owner.thread.name,
        )
        return owner.channel

    def claim_abort(self, alias: str, channel: int) -> None:
        """Require that this thread may abort ``channel``, adopting an abandoned lease."""
        with self._lock:
            self.adopt_abandoned(alias, channel)
            owner = self._owners.get(alias)
            if owner is not None and not owner.is_current_thread:
                raise DriverResourceBusyError(
                    f"cannot abort channel {channel}: digitizer on {alias!r} is owned by "
                    f"channel {owner.channel} in another thread{owner.recovery_hint}"
                )

    def release(self, alias: str, channel: int) -> None:
        with self._lock:
            owner = self._owners.get(alias)
            if owner is None:
                return
            if owner.channel != channel or not owner.is_current_thread:
                raise DriverResourceConflictError(
                    "only the originating capture owner may release acquisition ownership"
                )
            del self._owners[alias]

    def invalidate_terminal_session(self, alias: str) -> None:
        """Drop only this alias's bookkeeping after independently proven terminal I/O fault.

        This does NOT send ABORt, establish transport recovery, prove an idle
        acquisition, or verify any output safe-OFF state. The driver must gate
        all subsequent I/O until a new verified session is connected.
        """
        with self._lock:
            self._owners.pop(alias, None)

    def require_idle(self, alias: str, operation: str) -> None:
        with self._lock:
            owner = self._owners.get(alias)
            if owner is not None:
                raise DriverResourceBusyError(
                    f"{operation} is blocked while a digitizer acquisition is reserved on "
                    f"{alias}{owner.recovery_hint}"
                )

    @staticmethod
    def _is_output_off(cmd: str) -> bool:
        return bool(re.match(r"^(OUTP(?:UT)?)(?:\s|:STAT(?:E)?\s)(?:OFF|0)(?:\s*,|$)", cmd))

    @classmethod
    def is_only_output_off(cls, command: str) -> bool:
        """Whether ``command`` does nothing except switch outputs off."""
        units = _program_message_units(command)
        return bool(units) and all(
            cls._is_output_off(unit) and cls._is_exempt(unit) for unit in units or ()
        )

    @staticmethod
    def _is_emergency_abort(cmd: str) -> bool:
        # Only the source-transient abort is safety-relevant; ABOR:ACQ from a
        # non-owner thread would silently cancel another caller's capture.
        # ABOR:TRAN does not stop continuous initiation, so turning that off
        # is part of the same abort.
        return bool(
            re.match(r"^ABOR(?:T)?:TRAN(?:SIENT)?(?:\s|$)", cmd)
            or re.match(
                r"^INIT(?:IATE)?:CONT(?:INUOUS)?:TRAN(?:SIENT)?\s(?:OFF|0)(?:\s*,|$)", cmd
            )
        )

    @staticmethod
    def _is_safe_owner_command(cmd: str) -> bool:
        # Explicitly allow only commands used by the existing capture API,
        # status/error inspection, and deliberately commanded source/load
        # setpoints; all unknown raw SCPI is rejected until ownership ends.
        allowed = (
            "SENS:FUNC:", "SENS:SWE:", "TRIG:ACQ:", "TRIG:ACQ ",
            "INIT:ACQ", "ABOR:ACQ", "FETC:ARR:", "STAT:OPER:COND?",
            "STAT:OPER:EVEN?", "STAT:OPER:PTR", "STAT:QUES:COND?", "OUTP?", "TRIG:ARB:SOUR?",
            "SYST:ERR?", "SYST:CHAN:COUN?", "FORM?", "FORM ", "FORM:BORD?", "FORM:BORD ",
            "CURR ", "VOLT ", "RES ", "POW ", "FUNC ",
            "LIST:", "ARB:", "TRIG:TRAN", "INIT:TRAN", "INIT:CONT:TRAN", "ABOR:TRAN",
            "OUTP ", "OUTP:", "OUTPUT ",
        )
        return cmd.startswith(allowed)

    @staticmethod
    def _is_status_readback(cmd: str) -> bool:
        # Reads no measurement data and starts nothing. A transient supervisor
        # in another thread needs these to see a trip, and an output-off needs
        # OUTP? to be verified. One query per message: anything may follow a ";".
        return bool(
            re.fullmatch(
                r"(?:STAT:OPER:COND|STAT:OPER:EVEN|STAT:QUES:COND|OUTP)\? ?\(@[0-9,: ]+\)", cmd
            )
        )

    @staticmethod
    def _overwrites_capture(cmd: str) -> bool:
        # Every MEASure starts a new acquisition over the previous data, and
        # *TST? forces an *RST. FETCh only reads the buffer.
        return any(
            re.match(r":?MEAS(?:URE)?:|\*TST\?", part.strip()) is not None
            for part in cmd.split(";")
        )

    def require_typed_access(self, alias: str, command: str) -> None:
        """Refuse a typed command that conflicts with a held capture.

        The owner may send anything that cannot overwrite its own capture.
        Other threads may only send the emergency commands and single-query
        status readbacks. Call this while holding the alias operation lock, so
        a reservation cannot start between the check and the I/O.
        """
        with self._lock:
            owner = self._owners.get(alias)
        if owner is None:
            return
        normalized = " ".join(command.strip().upper().split())
        if owner.thread_id == threading.get_ident():
            if self._overwrites_capture(normalized):
                raise DriverResourceConflictError(
                    f"{command!r} would overwrite the capture held on channel {owner.channel}; "
                    "fetch or abort it first"
                )
            return
        units = _program_message_units(normalized)
        if units is not None and all(
            self._is_exempt(unit) or self._is_status_readback(unit) for unit in units
        ):
            return
        raise DriverResourceBusyError(
            f"digitizer acquisition on channel {owner.channel} owns {alias}; "
            f"{command!r} from another thread rejected"
        )

    def require_no_acquisition_change(self, alias: str, operation: str) -> None:
        """Refuse a typed operation that changes acquisition settings during a held capture.

        For calls outside the capture's own configure/trigger/fetch/abort
        path that rewrite ``SENS:SWE:*`` / ``SENS:FUNC:*``. The commands
        themselves stay allowed for the owner, because its own configure and
        abort send them, so the whole operation is refused instead: by the
        owner like a capture-destroying ``MEASure``, by any other thread like
        every other conflicting call. It is not known whether such a change
        keeps a completed, unfetched buffer (#102). Call this before any I/O.
        """
        with self._lock:
            owner = self._owners.get(alias)
        if owner is None:
            return
        if owner.thread_id == threading.get_ident():
            raise DriverResourceConflictError(
                f"{operation} would change the acquisition settings of the capture held "
                f"on channel {owner.channel}; fetch or abort it first"
            )
        raise DriverResourceBusyError(
            f"digitizer acquisition on channel {owner.channel} owns {alias}; "
            f"{operation} from another thread rejected{owner.recovery_hint}"
        )

    @classmethod
    def _is_exempt(cls, unit: str) -> bool:
        """Emergency OFF/abort units, which must never be blocked by a lease.

        None of them takes a string argument, so a quoted one is not exempt.
        """
        return not re.search("[\"']", unit) and (
            cls._is_output_off(unit) or cls._is_emergency_abort(unit)
        )

    @contextmanager
    def command(self, alias: str, command: str) -> Iterator[None]:
        """Atomic lease check versus reservation and subsequent command I/O.

        Every unit of a compound message must be permitted; one refused unit
        rejects the whole message, so nothing of it is sent.
        """
        with self._lock:
            owner = self._owners.get(alias)
            if owner is not None:
                is_owner = owner.is_current_thread
                units = _program_message_units(command)
                if units is None:
                    refused: str | None = command
                else:
                    refused = next(
                        (
                            unit
                            for unit in units
                            if not self._is_exempt(unit)
                            and not (
                                self._is_safe_owner_command(unit)
                                if is_owner
                                else unit.startswith("STAT:OPER:COND?")
                            )
                        ),
                        None,
                    )
                if refused is not None:
                    if not is_owner:
                        raise DriverResourceBusyError(
                            f"digitizer acquisition owns {alias}; "
                            f"conflicting SCPI command rejected: {refused!r}{owner.recovery_hint}"
                        )
                    raise DriverResourceConflictError(
                        f"SCPI command {refused!r} would risk invalidating "
                        f"channel {owner.channel} digitizer data"
                    )
        # The driver holds its alias operation lock across SCPI I/O. Do not
        # retain the coordinator lock while transport callbacks can block: a
        # timeout must not stop another thread's emergency-OFF lease check.
        yield
