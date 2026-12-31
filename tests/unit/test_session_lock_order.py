"""Lock-order regressions for the session lifecycle (issue #64).

The global order is alias lock -> ``_registry_lock``, and ``_registry_lock`` is
never held across instrument I/O. Every worker is a daemon thread joined with
a timeout, so a reintroduced deadlock fails the test instead of hanging CI.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import pytest
from scpi_driver_core.session.session import ScpiSession

from keysight_n6700 import N6700, DriverConnectionError, DriverError

_JOIN_S = 5.0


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
    assert not any(worker.is_alive() for worker in workers), "session lifecycle deadlocked"


@pytest.mark.parametrize("teardown", ["disconnect", "disconnect_all"])
def test_replace_racing_a_disconnect_does_not_deadlock(
    monkeypatch: pytest.MonkeyPatch, teardown: str
) -> None:
    drv = N6700.connect_simulated()
    inside, go = threading.Event(), threading.Event()
    original = drv._apply_safe_state

    def slow_safe_state(*args: Any, **kwargs: Any) -> None:
        if threading.current_thread() is closer:
            inside.set()
            go.wait(_JOIN_S)
        original(*args, **kwargs)

    monkeypatch.setattr(drv, "_apply_safe_state", slow_safe_state)
    closer = _Worker(getattr(drv, teardown))
    replacer = _Worker(lambda: drv.connect(connection_type="simulated", replace=True))

    closer.start()
    assert inside.wait(_JOIN_S)  # closer holds the alias lock
    replacer.start()
    replacer.join(0.3)  # let it reach the lock the closer holds
    assert replacer.is_alive()
    go.set()
    _join(closer, replacer)

    assert closer.error is None
    assert replacer.error is None
    assert drv.list_connected_aliases() == ["default"]
    assert drv.channel_count() == 4
    drv.disconnect()


@pytest.mark.parametrize("replacing", [False, True])
def test_slow_open_does_not_block_other_aliases(
    monkeypatch: pytest.MonkeyPatch, replacing: bool
) -> None:
    drv = N6700()
    if replacing:
        drv.connect(connection_type="simulated", alias="slow")
    opening, go = threading.Event(), threading.Event()
    original = ScpiSession.open

    def slow_open(self: ScpiSession, *args: Any, **kwargs: Any) -> Any:
        if self.alias == "slow":
            opening.set()
            go.wait(4 * _JOIN_S)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ScpiSession, "open", slow_open)
    slow = _Worker(
        lambda: drv.connect(connection_type="simulated", alias="slow", replace=replacing)
    )
    slow.start()
    assert opening.wait(_JOIN_S)

    def use_other_alias() -> None:
        drv.connect(connection_type="simulated", alias="other")
        # The new "slow" is not published yet; a replaced one still is (#101).
        assert drv.list_connected_aliases() == (["other", "slow"] if replacing else ["other"])
        drv.export_diagnostics()
        drv.disconnect("other")

    other = _Worker(use_other_alias)
    other.start()
    try:
        _join(other)
        assert other.error is None
    finally:
        go.set()
    _join(slow)
    assert slow.error is None
    assert drv.list_connected_aliases() == ["slow"]
    drv.disconnect_all()


def test_concurrent_connects_on_one_alias_open_one_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drv = N6700()
    opening, go = threading.Event(), threading.Event()
    opened: list[ScpiSession] = []
    original = ScpiSession.open

    def slow_open(self: ScpiSession, *args: Any, **kwargs: Any) -> Any:
        opened.append(self)
        opening.set()
        go.wait(_JOIN_S)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ScpiSession, "open", slow_open)
    first = _Worker(lambda: drv.connect(connection_type="simulated"))
    second = _Worker(lambda: drv.connect(connection_type="simulated"))
    first.start()
    assert opening.wait(_JOIN_S)
    second.start()
    second.join(0.2)
    go.set()
    _join(first, second)

    assert first.error is None
    assert isinstance(second.error, DriverConnectionError)
    assert second.error.code == "LPDS-CON-001"
    assert len(opened) == 1
    drv.disconnect()


def test_connect_without_replace_is_refused_while_the_alias_is_busy() -> None:
    drv = N6700.connect_simulated()
    with drv._operation_lock():
        refused = _Worker(lambda: drv.connect(connection_type="simulated"))
        refused.start()
        _join(refused)
    assert isinstance(refused.error, DriverConnectionError)
    drv.disconnect()


@pytest.mark.parametrize("operation", ["shutdown_all", "reconnect"])
def test_call_that_waited_out_a_replace_acts_on_the_new_session(operation: str) -> None:
    drv = N6700.connect_simulated()
    old = drv._session(None)
    waiter = _Worker(getattr(drv, operation))
    with drv._operation_lock():
        waiter.start()
        waiter.join(0.3)  # let it resolve the old session and block on the lock
        assert waiter.is_alive()
        drv.connect(connection_type="simulated", replace=True)
        drv.enable_output(1)
    _join(waiter)

    assert waiter.error is None
    assert not old.is_connected  # reconnect must not resurrect the replaced session
    if operation == "shutdown_all":
        assert drv.get_output_state(1) is False
    drv.disconnect()


def test_replace_and_disconnect_stress_leaves_a_usable_driver() -> None:
    drv = N6700()

    def repeat(action: Callable[[], Any]) -> Callable[[], None]:
        def loop() -> None:
            for _ in range(40):
                with suppress(DriverError):  # losing a race is reported, never a KeyError
                    action()

        return loop

    workers = [
        _Worker(repeat(lambda: drv.connect(connection_type="simulated", replace=True))),
        _Worker(repeat(lambda: drv.connect(connection_type="simulated", replace=True))),
        _Worker(repeat(drv.disconnect)),
        _Worker(repeat(drv.disconnect_all)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(20)
    assert not any(worker.is_alive() for worker in workers), "session lifecycle deadlocked"
    assert [worker.error for worker in workers] == [None] * len(workers)

    drv.disconnect_all()
    drv.connect(connection_type="simulated")
    assert drv.channel_count() == 4
    drv.disconnect()
