"""Local LPDS-003-style instrument/session foundation for the N6700 driver."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, TypeVar

from scpi_driver_core.exceptions import ScpiDriverError
from scpi_driver_core.scpi.client import ScpiClient
from scpi_driver_core.session import ScpiSession, SessionRegistry, normalize_alias
from scpi_driver_core.tracing.observer import Tracer
from scpi_driver_core.transport.base import Transport
from scpi_driver_core.transport.models import TransportState

from ._translate import translated
from .exceptions import (
    RECONNECT_REQUIRED,
    DriverConnectionError,
    DriverError,
    DriverInternalError,
    DriverPreconditionError,
    DriverStateError,
)

__all__ = [
    "SUPPORT_STATE_PROJECTION",
    "BaseInstrument",
    "ConnectionInfo",
    "DriverMetadata",
    "SessionState",
]

_T = TypeVar("_T")
_log = logging.getLogger(__name__)


class SessionState(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CONFIGURED = "configured"
    BUSY = "busy"
    WAITING = "waiting"
    RECOVERING = "recovering"
    ERROR = "error"
    CLOSING = "closing"


SUPPORT_STATE_PROJECTION: Mapping[SessionState, str] = {
    SessionState.DISCONNECTED: "disconnected",
    SessionState.CONNECTING: "connecting",
    SessionState.CONNECTED: "connected",
    SessionState.CONFIGURED: "connected",
    SessionState.BUSY: "connected",
    SessionState.WAITING: "connected",
    SessionState.RECOVERING: "recovering",
    SessionState.ERROR: "faulted",
    SessionState.CLOSING: "disconnected",
}

_LEGAL_TRANSITIONS: Mapping[SessionState, frozenset[SessionState]] = {
    SessionState.DISCONNECTED: frozenset({SessionState.CONNECTING}),
    SessionState.CONNECTING: frozenset(
        {SessionState.CONNECTED, SessionState.ERROR, SessionState.DISCONNECTED, SessionState.CLOSING}
    ),
    SessionState.CONNECTED: frozenset(
        {
            SessionState.CONFIGURED,
            SessionState.BUSY,
            SessionState.WAITING,
            SessionState.RECOVERING,
            SessionState.CLOSING,
            SessionState.ERROR,
        }
    ),
    SessionState.CONFIGURED: frozenset(
        {
            SessionState.BUSY,
            SessionState.WAITING,
            SessionState.RECOVERING,
            SessionState.CLOSING,
            SessionState.ERROR,
        }
    ),
    SessionState.BUSY: frozenset(
        {
            SessionState.CONNECTED,
            SessionState.CONFIGURED,
            SessionState.ERROR,
            SessionState.RECOVERING,
            SessionState.CLOSING,
        }
    ),
    SessionState.WAITING: frozenset(
        {
            SessionState.CONNECTED,
            SessionState.CONFIGURED,
            SessionState.ERROR,
            SessionState.RECOVERING,
            SessionState.CLOSING,
        }
    ),
    SessionState.RECOVERING: frozenset(
        {SessionState.CONNECTED, SessionState.ERROR, SessionState.CLOSING}
    ),
    SessionState.ERROR: frozenset(
        {SessionState.CONNECTED, SessionState.CONFIGURED, SessionState.RECOVERING, SessionState.CLOSING}
    ),
    SessionState.CLOSING: frozenset({SessionState.DISCONNECTED}),
}


@dataclass(frozen=True)
class DriverMetadata:
    driver_name: str
    display_name: str
    version: str
    package_name: str
    manufacturer: str
    supported_models: tuple[str, ...]
    supported_transport_profiles: tuple[str, ...]


@dataclass
class ConnectionInfo:
    alias: str
    resource: str
    connected: bool
    communication_ok: bool | None
    transport_kind: str | None
    identity: Mapping[str, str] | None
    timeout_s: float | None
    state: SessionState


def _nothing_to_release() -> None:
    pass


@dataclass(frozen=True)
class TransportBuild:
    """An unopened transport plus the host resources its session owns."""

    transport: Transport
    tracer: Tracer | None = None
    release: Callable[[], None] = _nothing_to_release
    """Free host resources (e.g. a trace file); called once the session is gone."""


@dataclass
class _PreparedSession:
    """A session whose arguments were accepted, not published yet.

    Until an alias entry adopts it, :meth:`BaseInstrument._connect_transaction`
    closes it and releases its resources on the way out.
    """

    build: TransportBuild
    session: ScpiSession
    probe: bool = False
    opened: bool = False  # opened and its identity accepted
    adopted: bool = False  # an alias entry now owns the session and ``build.release``
    early_off_failure: Exception | None = None


@dataclass
class _AliasEntry:
    session: ScpiSession
    resource: str
    lock: threading.RLock  # shared by successive sessions of one alias
    release: Callable[[], None]
    state: SessionState = SessionState.DISCONNECTED
    io_timeout_s: float | None = None
    depth: int = 0


class BaseInstrument:
    """Connection lifecycle, state machine, locking, and operation execution."""

    def __init__(self, metadata: DriverMetadata, **kwargs: Any) -> None:
        self._metadata = metadata
        self._registry = SessionRegistry()
        self._aliases: dict[str, _AliasEntry] = {}
        # Lock order: alias lock -> a channel's transient/profile lock, and
        # alias lock -> _registry_lock. The registry lock is a leaf
        # guarding the alias maps only: never take an alias lock or perform
        # instrument I/O while holding it, and never hold two alias locks
        # (connecting is refused in that case, see _connect_transaction).
        self._registry_lock = threading.RLock()
        self._alias_locks: dict[str, threading.RLock] = {}
        super().__init__(**kwargs)  # cooperative: keywords are for the mixins

    @property
    def metadata(self) -> DriverMetadata:
        return self._metadata

    # -- hooks a concrete driver overrides -----------------------------------

    def _require_session_replacement_allowed(self, alias: str, session: ScpiSession) -> None:
        """Validate replacement while the alias operation lock is held."""

    def _precheck_session_replacement(self, alias: str) -> None:
        """Refuse a replacement early: before the new open, without I/O or the alias lock.

        Only a fast path; :meth:`_require_session_replacement_allowed` decides
        under the alias lock.
        """

    def _on_terminal_transport_fault(self, alias: str, session: ScpiSession) -> None:
        """A terminal byte-transport fault invalidates driver-local resource ownership.

        Implementations must not infer an instrument abort or electrically safe
        state from this notification. Called under the alias operation lock.
        """

    def _build_transport(
        self, *, alias: str, resource: str, connection_type: str, **options: Any
    ) -> TransportBuild:
        """Validate the arguments and build an unopened transport.

        Runs while a session being replaced is still live, so it must not
        perform instrument I/O or touch state belonging to ``alias``.
        """
        raise NotImplementedError

    def _validate_identity(self, identity: Mapping[str, str]) -> None:
        pass

    def _on_connected(self, alias: str, session: ScpiSession) -> None:
        pass

    def _apply_safe_state(self, alias: str, session: ScpiSession, *, reason: str) -> None:
        pass

    def _safe_state_unreachable(
        self, alias: str, early_off_failure: Exception | None
    ) -> DriverError | None:
        """The session was lost before the safe state could be applied.

        Returns the error to report once the session is closed, or ``None``.
        """
        return None

    def _on_disconnected(self, alias: str) -> None:
        pass

    def _key(self, alias: str) -> str:
        with translated(operation="alias"):
            return normalize_alias(alias)

    def _alias_lock(self, key: str) -> threading.RLock:
        """The one lock for ``key``, shared by every session it ever names.

        It outlives a replaced session, so it also serializes the gap in which
        the old session is gone and the new one is not published yet.
        """
        with self._registry_lock:
            return self._alias_locks.setdefault(key, threading.RLock())

    def _require_alias_free(self, key: str) -> None:
        with self._registry_lock:
            if key in self._aliases:
                raise DriverConnectionError(
                    f"alias {key!r} is already connected; pass replace=True to reconnect",
                    code="LPDS-CON-001",
                )

    @contextmanager
    def _teardown_lock(self, key: str) -> Iterator[Exception | None]:
        """Take the alias lock to close the session of ``key``.

        A driver may act on the outputs while it waits for a busy alias. If
        that failed, it yields the error for :meth:`_disconnect_session`.
        """
        with self._alias_lock(key):
            yield None

    @contextmanager
    def _connect_transaction(
        self,
        key: str,
        *,
        replace: bool,
        prepare: Callable[[], _PreparedSession],
        probe: bool = False,
    ) -> Iterator[_PreparedSession]:
        """Hold the lock of ``key`` alone for a whole connect.

        It covers the driver's post-open steps too: until it ends no other
        thread can replace or close the session being set up. ``prepare`` runs
        before the wait for the lock, so that everything that can reject the
        arguments does so before the outputs of a session being replaced are
        touched: a typo must not switch them off.

        A replacement also opens the new session, and checks its identity,
        before it waits for the lock, so that an unreachable host leaves the
        session being replaced published and untouched (#101). The alias is
        not held meanwhile, so a slow open does not block it. Before that open,
        :meth:`_precheck_session_replacement` refuses what it can without I/O.

        A session that no alias entry adopted is closed on the way out, on
        every path.
        """
        with self._registry_lock:
            locks = dict(self._alias_locks)
        # Waiting for a second alias lock can deadlock against a thread taking
        # them in the reverse order. Only connecting is refused: a disconnect
        # switches outputs off and must never be turned away by this rule.
        held = sorted(
            name
            for name, lock in locks.items()
            # What threading.Condition uses too; there is no public equivalent.
            if name != key and lock._is_owned()  # type: ignore[attr-defined]
        )
        if held:
            raise DriverPreconditionError(
                f"cannot connect alias {key!r} while holding alias {held[0]!r}: "
                "finish the operation on that alias first",
                code="LPDS-STA-009",
            )
        if not replace:
            # Refuse at once rather than wait out a long operation on the alias.
            self._require_alias_free(key)
        prepared = prepare()
        prepared.probe = probe
        try:
            if replace:
                self._precheck_session_replacement(key)
                self._open_prepared(prepared)
            with self._teardown_lock(key) if replace else self._alias_lock(key) as early_off:
                if not replace:
                    self._require_alias_free(key)
                elif isinstance(early_off, Exception):
                    prepared.early_off_failure = early_off
                yield prepared
        finally:
            if not prepared.adopted:
                with suppress(Exception):
                    prepared.session.close()  # idempotent, also if it never opened
                with suppress(Exception):
                    prepared.build.release()

    def _set_state(self, alias: str, new_state: SessionState) -> None:
        entry = self._aliases[alias]
        current = entry.state
        if new_state not in _LEGAL_TRANSITIONS.get(current, frozenset()) and new_state is not current:
            raise DriverStateError(
                f"illegal transition {current.value} -> {new_state.value} for alias {alias!r}",
                code="LPDS-STA-001",
            )
        entry.state = new_state

    def _prepare_session(
        self,
        key: str,
        *,
        resource: str,
        connection_type: str,
        timeout_s: float | None,
        **options: Any,
    ) -> _PreparedSession:
        """Build an unopened session; every invalid argument is rejected here."""
        build = self._build_transport(
            alias=key, resource=resource, connection_type=connection_type, **options
        )
        try:
            with translated(operation="connect"):
                client = ScpiClient(build.transport, timeout_s=timeout_s)
                session = ScpiSession(
                    key, client, communication_timeout_s=timeout_s, tracer=build.tracer
                )
        except BaseException:
            with suppress(Exception):
                build.release()
            raise
        return _PreparedSession(build, session)

    def _open_prepared(self, prepared: _PreparedSession) -> None:
        """Open the prepared session and check its identity; publish nothing.

        Holds no alias lock and no registry lock. On failure the caller's
        :meth:`_connect_transaction` closes the session.
        """
        with translated(operation="connect"):
            prepared.session.open(probe=prepared.probe, validate_identity=self._validate_from_core)
        prepared.opened = True

    def _connect_session(
        self,
        key: str,
        prepared: _PreparedSession,
        *,
        resource: str,
        timeout_s: float | None,
    ) -> ScpiSession:
        """Open the prepared session if needed, close the one it replaces, publish it.

        Runs inside :meth:`_connect_transaction`. A replacement opened the new
        session already, so the old one is only shut down and closed once the
        new one is known to work. If that teardown fails, it is logged and the
        new session is published all the same, as before #101. Either the new
        session is published completely or it is closed.
        """
        build, session = prepared.build, prepared.session
        previous = self._aliases.get(key)
        if previous is not None:
            # The check before the open ran without the alias lock and can race
            # a new acquisition; validate and tear down the same old session
            # under the lock. A refusal leaves it untouched.
            self._require_session_replacement_allowed(key, previous.session)
        if not prepared.opened:
            self._open_prepared(prepared)
        if previous is not None:
            self._disconnect_session(
                key, raise_on_error=False, early_off_failure=prepared.early_off_failure
            )

        entry = _AliasEntry(
            session=session,
            resource=resource,
            lock=self._alias_lock(key),
            release=build.release,
            state=SessionState.CONNECTING,
            io_timeout_s=timeout_s,
        )
        prepared.adopted = True

        try:
            # Publish only a verified session; the registry lock is not held
            # during the open.
            with translated(operation="connect"), self._registry_lock:
                self._registry.register(key, session, replace=True)
                self._aliases[key] = entry
            self._set_state(key, SessionState.CONNECTED)
            self._on_connected(key, session)
            return session
        except BaseException:
            with suppress(Exception):
                session.close()
            self._unpublish(key)
            with suppress(Exception):
                self._on_disconnected(key)
            with suppress(Exception):
                entry.release()
            raise

    def _unpublish(self, key: str) -> None:
        """Drop ``key`` from both alias maps; the caller holds its alias lock."""
        with self._registry_lock:
            self._aliases.pop(key, None)
            with suppress(Exception):
                if key in self._registry:
                    self._registry.remove(key)

    def _validate_from_core(self, identity: Any) -> None:
        self._validate_identity(
            {
                "manufacturer": identity.manufacturer,
                "model": identity.model,
                "serial_number": identity.serial_number or "",
                "firmware_version": identity.firmware_version or "",
            }
        )

    def _disconnect_session(
        self, alias: str, *, raise_on_error: bool, early_off_failure: Exception | None = None
    ) -> None:
        """Shut down and close the session of ``alias``.

        ``early_off_failure`` is what :meth:`_teardown_lock` yielded. If the
        session is lost, by that or by an earlier fault, the safe state cannot
        be verified any more. The session is closed all the same, and this
        reports it instead of an ordinary disconnect.
        """
        key = self._key(alias)
        # While still connected, attempt the best-effort source/load safe
        # state. CLOSING disallows typed SCPI calls and must not be entered
        # before the shutdown hook has had a chance to run.
        failure: BaseException | None = None
        with self._alias_lock(key):
            # Resolved under the lock: the alias may have been replaced or
            # disconnected by the thread this one was waiting for.
            entry = self._aliases.get(key)
            if entry is None:
                if raise_on_error:
                    raise DriverPreconditionError(
                        f"no session is connected as alias {key!r}", code="LPDS-STA-002"
                    )
                return
            if entry.session.is_connected:
                try:
                    self._apply_safe_state(key, entry.session, reason="disconnect")
                except BaseException as exc:
                    failure = exc
                    _log.error("safe state NOT confirmed for alias %r: %s", key, exc)
            else:
                failure = self._safe_state_unreachable(key, early_off_failure)
                if failure is not None:
                    _log.error("safe state NOT confirmed for alias %r: %s", key, failure)

            with suppress(DriverStateError):
                self._set_state(key, SessionState.CLOSING)
            try:
                with translated(operation="disconnect"):
                    entry.session.close()
            except BaseException as exc:
                if failure is None:
                    failure = exc
                _log.error("transport close failed for alias %r: %s", key, exc)
            finally:
                self._unpublish(key)
                with suppress(Exception):
                    self._on_disconnected(key)
                with suppress(Exception):
                    entry.release()

        if failure is not None and raise_on_error:
            if isinstance(failure, Exception):
                raise failure
            raise DriverInternalError(
                f"disconnect failed with {type(failure).__name__}", code="LPDS-INT-003"
            )

    def _resolve_alias(self, alias: str | None) -> str:
        if alias is not None:
            return self._key(alias)
        active = self._registry.active_alias
        if active is None:
            raise DriverPreconditionError(
                "no N6700 session is connected; call connect() first", code="LPDS-STA-003"
            )
        return active

    def _entry(self, alias: str | None) -> _AliasEntry:
        key = self._resolve_alias(alias)
        try:
            return self._aliases[key]
        except KeyError as exc:
            raise DriverPreconditionError(
                f"unknown alias {key!r}; known aliases: {sorted(self._aliases)}",
                code="LPDS-STA-004",
            ) from exc

    def _session(self, alias: str | None) -> ScpiSession:
        return self._entry(alias).session

    @contextmanager
    def _operation_lock(self, alias: str | None = None) -> Iterator[None]:
        """Serialize a multi-command operation across one shared session.

        Lock order is alias lock then core client.  Individual operations use
        the same order and both locks are reentrant, so channel code may call
        the normal write/query choke points while holding this transaction.
        """
        entry = self._entry(alias)
        with entry.lock, entry.session.operation_lock():
            yield

    # -- the operation-execution wrapper, LPDS-003 §17.1 -----------------------
    def _execute_operation(
        self,
        operation_name: str,
        action: Callable[[ScpiSession], _T],
        *,
        alias: str | None = None,
        timeout_s: float | None = None,
        required_states: frozenset[SessionState] = frozenset(
            {SessionState.CONNECTED, SessionState.CONFIGURED}
        ),
    ) -> _T:
        del timeout_s
        key = self._resolve_alias(alias)
        entry = self._entry(key)
        with entry.lock:
            if entry.depth:
                try:
                    with translated(operation=operation_name):
                        return action(entry.session)
                except DriverError:
                    raise
                except Exception as exc:
                    raise DriverInternalError(
                        f"unexpected {type(exc).__name__}: {exc}",
                        code="LPDS-INT-002",
                        operation=operation_name,
                    ) from exc

            if entry.state not in required_states:
                raise DriverPreconditionError(
                    f"{operation_name} requires state in "
                    f"{sorted(state.value for state in required_states)}, was {entry.state.value}",
                    code="LPDS-STA-005",
                    operation=operation_name,
                )
            # A terminal byte-transport fault is authoritative even if the
            # previous SCPI call never reached the driver fault wrapper.
            # Drop only the affected host reservation before a stale lease
            # policy can mask the actual connection error.
            if entry.session.transport.state in {TransportState.FAULTED, TransportState.CLOSED}:
                self._set_state(key, SessionState.ERROR)
                self._on_terminal_transport_fault(key, entry.session)
                raise DriverConnectionError(
                    "transport is terminally faulted; reconnect and independently verify instrument state",
                    code="LPDS-CON-002",
                    operation=operation_name,
                )
            previous = entry.state
            self._set_state(key, SessionState.BUSY)
            entry.depth += 1
            try:
                with translated(operation=operation_name):
                    return action(entry.session)
            except DriverError as exc:
                if entry.session.transport.state in {TransportState.FAULTED, TransportState.CLOSED}:
                    # A dead transport cannot safely preserve its in-process
                    # acquisition reservation. It also cannot prove hardware OFF.
                    exc.retryable = False
                    exc.recovery_action = RECONNECT_REQUIRED
                    exc.details.setdefault("transport_state", entry.session.transport.state.name)
                    self._set_state(key, SessionState.ERROR)
                    self._on_terminal_transport_fault(key, entry.session)
                elif not entry.session.is_connected:
                    exc.retryable = False
                    exc.recovery_action = RECONNECT_REQUIRED
                    exc.details.setdefault("transport_state", entry.session.transport.state.name)
                    if entry.state is not SessionState.ERROR:
                        self._set_state(key, SessionState.ERROR)
                else:
                    self._set_state(key, SessionState.ERROR)
                    self._set_state(
                        key,
                        previous if previous is not SessionState.BUSY else SessionState.CONNECTED,
                    )
                raise
            except Exception as exc:
                self._set_state(key, SessionState.ERROR)
                if entry.session.is_connected:
                    self._set_state(
                        key,
                        previous if previous is not SessionState.BUSY else SessionState.CONNECTED,
                    )
                raise DriverInternalError(
                    f"unexpected {type(exc).__name__}: {exc}",
                    code="LPDS-INT-002",
                    operation=operation_name,
                ) from exc
            finally:
                entry.depth -= 1
                if entry.state is SessionState.BUSY:
                    self._set_state(
                        key,
                        previous if previous is not SessionState.BUSY else SessionState.CONNECTED,
                    )

    def is_connected(self, alias: str | None = None) -> bool:
        try:
            entry = self._entry(alias)
        except DriverError:
            return False
        return entry.session.is_connected

    def _connection_info(self, alias: str | None = None, refresh: bool = False) -> ConnectionInfo:
        key = self._resolve_alias(alias)
        entry = self._entry(key)
        with entry.lock:
            identity: Mapping[str, str] | None = None
            communication_ok: bool | None = None
            if refresh and entry.session.is_connected:
                communication_ok = self._execute_operation(
                    "check_communication",
                    lambda session: session.check_communication(),
                    alias=key,
                    required_states=frozenset(
                        {
                            SessionState.CONNECTED,
                            SessionState.CONFIGURED,
                            SessionState.BUSY,
                            SessionState.WAITING,
                        }
                    ),
                )
            if entry.session.is_connected:
                try:
                    current = entry.session.get_identity(refresh=False)
                    identity = {
                        "manufacturer": current.manufacturer,
                        "model": current.model,
                        "serial_number": current.serial_number or "",
                        "firmware_version": current.firmware_version or "",
                    }
                except ScpiDriverError:
                    identity = None
            return ConnectionInfo(
                alias=key,
                resource=entry.resource,
                connected=entry.session.is_connected,
                communication_ok=communication_ok,
                transport_kind=(
                    entry.session.transport.descriptor.kind if entry.session.is_connected else None
                ),
                identity=identity,
                timeout_s=entry.io_timeout_s,
                state=entry.state,
            )

    def check_communication(self, alias: str | None = None) -> bool:
        return self._execute_operation(
            "check_communication",
            lambda session: session.check_communication(),
            alias=alias,
            required_states=frozenset(
                {
                    SessionState.CONNECTED,
                    SessionState.CONFIGURED,
                    SessionState.BUSY,
                    SessionState.WAITING,
                }
            ),
        )

    def set_communication_timeout(self, timeout_s: float, alias: str | None = None) -> float:
        key = self._resolve_alias(alias)
        entry = self._entry(key)
        with entry.lock, translated(operation="set_communication_timeout"):
            entry.session.set_communication_timeout(timeout_s)
            entry.io_timeout_s = timeout_s
        return timeout_s

    def get_communication_timeout(self, alias: str | None = None) -> float | None:
        return self._entry(alias).io_timeout_s

    def _io_timeout(self, alias: str | None = None) -> float | None:
        return self._entry(alias).io_timeout_s

    def _reconnect_info(self, alias: str | None = None) -> ConnectionInfo:
        key = self._resolve_alias(alias)
        with self._alias_lock(key):
            entry = self._entry(key)  # under the lock: never reopen a replaced session
            self._set_state(key, SessionState.RECOVERING)
            # The instrument may have been rebooted or power-cycled meanwhile.
            self._on_disconnected(key)
            try:
                with translated(operation="reconnect"):
                    with suppress(Exception):
                        entry.session.close()
                    entry.session.open(probe=False, validate_identity=self._validate_from_core)
                self._set_state(key, SessionState.CONNECTED)
            except DriverError:
                self._set_state(key, SessionState.ERROR)
                raise
        return self._connection_info(key)

    def get_driver_information(self) -> dict[str, Any]:
        return {
            "driver_name": self._metadata.driver_name,
            "display_name": self._metadata.display_name,
            "version": self._metadata.version,
            "package_name": self._metadata.package_name,
            "manufacturer": self._metadata.manufacturer,
            "supported_models": list(self._metadata.supported_models),
            "supported_transport_profiles": list(self._metadata.supported_transport_profiles),
        }

    def list_connected_aliases(self) -> list[str]:
        with self._registry_lock:
            return sorted(self._aliases)

    def export_diagnostics(self) -> dict[str, Any]:
        with self._registry_lock:
            snapshot = dict(self._aliases)
        return {
            "schema": "keysight_n6700.diagnostics",
            "schema_version": "1.0",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "driver": self.get_driver_information(),
            "sessions": {
                alias: {
                    "resource": entry.resource,
                    "state": entry.state.value,
                    "connected": entry.session.is_connected,
                    "generation": entry.session.generation,
                }
                for alias, entry in snapshot.items()
            },
        }
