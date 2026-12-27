"""``connect()`` is one transaction on its alias (issue #99).

The alias lock covers open, reset, error clearing, discovery and the cleanup
after a failure, so no step can act on a session another thread put there.
Every worker is a daemon thread joined with a timeout and every event wait is
bounded, so a regression fails the test instead of hanging CI.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverConnectionError, DriverPreconditionError

_JOIN_S = 5.0
_BLOCKED_S = 0.3


class _Worker(threading.Thread):
    """Daemon thread that keeps the exception its target raised."""

    def __init__(self, target: Callable[[], Any]) -> None:
        super().__init__(daemon=True)
        self._work = target
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self._work()
        except BaseException as exc:
            self.error = exc


def _join(*workers: _Worker) -> None:
    for worker in workers:
        worker.join(_JOIN_S)
    assert not any(worker.is_alive() for worker in workers), "connect() deadlocked"


class _PausedStep:
    """Stop ``connector`` at the start of one post-open step of ``connect()``."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        drv: N6700,
        step: str,
        *,
        failure: Exception | None = None,
        **connect_options: Any,
    ) -> None:
        self.reached, self.go = threading.Event(), threading.Event()
        self.connector = _Worker(
            lambda: drv.connect(connection_type="simulated", **connect_options)
        )
        original = getattr(drv, step)

        def paused(*args: Any, **kwargs: Any) -> Any:
            if threading.current_thread() is self.connector and not self.reached.is_set():
                self.reached.set()
                self.go.wait(2 * _JOIN_S)
                if failure is not None:
                    raise failure
            return original(*args, **kwargs)

        monkeypatch.setattr(drv, step, paused)
        self.connector.start()
        assert self.reached.wait(_JOIN_S)


@pytest.mark.parametrize(
    "step", ["reset_device", "clear_device_errors", "discover_modules", "get_connection_state"]
)
def test_failed_connect_does_not_disconnect_another_threads_session(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    drv = N6700()
    failure = RuntimeError(f"{step} failed")
    paused = _PausedStep(
        monkeypatch,
        drv,
        step,
        failure=failure,
        reset_on_connect=True,
        clear_errors_on_connect=True,
    )

    def take_over() -> None:
        drv.connect(connection_type="simulated", replace=True)
        drv.enable_output(1)

    other = _Worker(take_over)
    other.start()
    other.join(_BLOCKED_S)  # finishes here if connect() does not hold its alias
    paused.go.set()
    _join(paused.connector, other)

    assert paused.connector.error is failure
    assert other.error is None
    assert drv.list_connected_aliases() == ["default"]
    assert drv.is_connected()
    assert drv.channel_count() == 4
    assert drv.channel(1).get_output() is True  # not shut down by the failed connect
    drv.disconnect()


def test_reset_on_connect_never_resets_another_threads_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drv = N6700()
    paused = _PausedStep(monkeypatch, drv, "reset_device", reset_on_connect=True)

    def take_over() -> None:
        drv.connect(connection_type="simulated", replace=True)
        drv.enable_output(1)

    other = _Worker(take_over)
    other.start()
    other.join(_BLOCKED_S)
    paused.go.set()
    _join(paused.connector, other)

    assert paused.connector.error is None
    assert other.error is None
    assert drv.get_output_state(1) is True  # *RST went to the session it was meant for
    drv.disconnect()


@pytest.mark.parametrize("teardown", ["disconnect", "disconnect_all"])
def test_disconnect_waits_for_a_connect_in_progress(
    monkeypatch: pytest.MonkeyPatch, teardown: str
) -> None:
    drv = N6700()
    paused = _PausedStep(monkeypatch, drv, "discover_modules")
    closer = _Worker(getattr(drv, teardown))
    closer.start()
    closer.join(_BLOCKED_S)
    paused.go.set()
    _join(paused.connector, closer)

    assert paused.connector.error is None
    assert closer.error is None
    assert drv.list_connected_aliases() == []


@pytest.mark.parametrize("step", ["reset_device", "discover_modules"])
def test_slow_post_open_step_does_not_block_other_aliases(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    drv = N6700()
    paused = _PausedStep(monkeypatch, drv, step, alias="slow", reset_on_connect=True)

    def use_other_alias() -> None:
        drv.connect(connection_type="simulated", alias="other")
        drv.export_diagnostics()
        drv.disconnect("other")

    other = _Worker(use_other_alias)
    other.start()
    try:
        _join(other)
        assert other.error is None
    finally:
        paused.go.set()
    _join(paused.connector)
    assert paused.connector.error is None
    assert drv.list_connected_aliases() == ["slow"]
    drv.disconnect_all()


def test_connect_without_replace_is_refused_during_another_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drv = N6700()
    paused = _PausedStep(monkeypatch, drv, "discover_modules")
    refused = _Worker(lambda: drv.connect(connection_type="simulated"))
    refused.start()
    try:
        _join(refused)  # at once, not after the slow connect
        assert isinstance(refused.error, DriverConnectionError)
        assert refused.error.code == "LPDS-CON-001"
    finally:
        paused.go.set()
    _join(paused.connector)
    assert paused.connector.error is None
    assert drv.channel_count() == 4
    drv.disconnect()


@pytest.mark.parametrize("replacing", [False, True])
def test_connect_is_refused_while_holding_another_alias(replacing: bool) -> None:
    """Rule: never hold two alias locks; the reverse order would deadlock."""
    drv = N6700()
    drv.connect(connection_type="simulated", alias="a")
    if replacing:
        drv.connect(connection_type="simulated", alias="b")
        drv.enable_output(1, alias="b")

    with (
        drv._operation_lock("a"),
        pytest.raises(DriverPreconditionError, match="holding alias 'a'") as caught,
    ):
        drv.connect(connection_type="simulated", alias="b", replace=replacing)
    assert caught.value.code == "LPDS-STA-009"

    if replacing:
        assert drv.get_output_state(1, alias="b") is True  # refused before any teardown
    drv.connect(connection_type="simulated", alias="b", replace=replacing)
    drv.disconnect_all()


def test_disconnect_is_not_refused_while_holding_another_alias() -> None:
    """A teardown switches outputs off, so the rule must never refuse one."""
    drv = N6700()
    drv.connect(connection_type="simulated", alias="a")
    drv.connect(connection_type="simulated", alias="b")
    with drv._operation_lock("a"):
        drv.disconnect("b")
    shutdown = drv.get_last_shutdown_result("b")
    assert shutdown is not None and shutdown.success
    assert drv.list_connected_aliases() == ["a"]
    drv.disconnect()
