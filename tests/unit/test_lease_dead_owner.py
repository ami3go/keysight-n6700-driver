"""Issue #69: a lease whose owner thread has exited must be recoverable.

Workers are daemon threads joined with a timeout, so a regression fails the
test instead of hanging CI.
"""
from __future__ import annotations

import _thread
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.acquisition_lease import AcquisitionCoordinator, AcquisitionOwner
from keysight_n6700.exceptions import DriverError, DriverResourceBusyError

_JOIN_S = 5.0
_MODELS = {1: "N6751A", 2: "N6791A", 3: "N6791A"}


class _Worker(threading.Thread):
    def __init__(self, work: Callable[[], Any]) -> None:
        super().__init__(daemon=True)
        self._work = work
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self._work()
        except BaseException as exc:
            self.error = exc


def _run(work: Callable[[], Any]) -> None:
    """Run ``work`` in a thread that has exited when this returns."""
    worker = _Worker(work)
    worker.start()
    worker.join(_JOIN_S)
    assert not worker.is_alive(), "worker did not finish"
    if worker.error is not None:
        raise worker.error


def _capture(driver: N6700) -> None:
    driver.configure_digitize_verified(3, "voltage", points=10, interval_s=20.48e-6)
    driver.arm_digitize(3)


@pytest.fixture
def bench() -> Iterator[N6700]:
    driver = N6700.connect_simulated(models=_MODELS)
    try:
        yield driver
    finally:
        with suppress(DriverError):
            driver.disconnect()


@pytest.fixture
def orphan(bench: N6700) -> N6700:
    """A session whose armed capture belongs to a thread that has exited."""
    _run(lambda: _capture(bench))
    assert bench._digitize_leases.owner("default") is not None
    return bench


def _record_commands(driver: N6700, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    client = driver._session(None).client
    original = client.write
    sent: list[str] = []

    def write(command: str, **kwargs: Any) -> None:
        sent.append(command)
        original(command, **kwargs)

    monkeypatch.setattr(client, "write", write)
    return sent


def _never_idle(driver: N6700, monkeypatch: pytest.MonkeyPatch) -> None:
    client = driver._session(None).client
    original = client.query

    def query(command: str, **kwargs: Any) -> str:
        return "8" if command.startswith("STAT:OPER:COND?") else original(command, **kwargs)

    monkeypatch.setattr(client, "query", query)


# -- recovery ----------------------------------------------------------------


def test_abort_from_another_thread_releases_a_dead_owners_lease(orphan: N6700) -> None:
    orphan.abort_digitize(3)
    assert orphan._digitize_leases.owner("default") is None
    assert int(orphan.query_scpi("STAT:OPER:COND? (@3)")) & (8 | 32) == 0
    _capture(orphan)  # a new capture can start
    orphan.abort_digitize(3)


@pytest.mark.parametrize("teardown", ["disconnect", "disconnect_all"])
def test_disconnect_aborts_a_dead_owners_capture(
    orphan: N6700, monkeypatch: pytest.MonkeyPatch, teardown: str
) -> None:
    sent = _record_commands(orphan, monkeypatch)
    getattr(orphan, teardown)()
    assert "ABOR:ACQ (@3)" in sent
    assert orphan._digitize_leases.owner("default") is None
    assert not orphan._aliases


def test_with_block_exits_cleanly_after_the_owner_died() -> None:
    with N6700.connect_simulated(models=_MODELS) as driver:
        _run(lambda: _capture(driver))
    assert not driver._aliases


def test_replace_aborts_a_dead_owners_capture(
    orphan: N6700, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_commands(orphan, monkeypatch)
    orphan.connect(connection_type="simulated", models=_MODELS, replace=True)
    assert "ABOR:ACQ (@3)" in sent
    assert orphan._digitize_leases.owner("default") is None
    _capture(orphan)
    orphan.abort_digitize(3)


def test_unverified_abort_keeps_the_lease_and_can_be_retried(
    orphan: N6700, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        _never_idle(orphan, patch)
        with pytest.raises(DriverError):
            orphan.load(3).abort_digitize(timeout_s=0.1)
    assert orphan._digitize_leases.owner("default") is not None
    orphan.abort_digitize(3)
    assert orphan._digitize_leases.owner("default") is None


def test_disconnect_still_switches_off_and_closes_when_the_abort_is_unverified(
    orphan: N6700, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    simulated = orphan._session(None).transport.instrument
    simulated.channels[1].enabled = True
    _never_idle(orphan, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="keysight_n6700.driver"):
        orphan.disconnect()
    assert "not verified" in caplog.text
    assert simulated.channels[1].enabled is False
    assert not orphan._aliases
    assert orphan._digitize_leases.owner("default") is None


# -- what a dead owner's lease still protects ----------------------------------


@pytest.mark.parametrize(
    "action",
    [
        lambda d: d.query_scpi("MEAS:VOLT? (@3)"),
        lambda d: d.write_scpi("*RST"),
        lambda d: d.write_scpi("ABOR:ACQ (@3)"),
        lambda d: d.discover_modules(),
        lambda d: d._begin_digitize(3),
        lambda d: d.load(2).configure_digitize("voltage", points=5, interval_s=20.48e-6),
        lambda d: d.abort_digitize(2),
    ],
    ids=["measure", "reset", "raw-abort", "discover", "same-channel", "other-channel", "abort-other"],
)
def test_everything_else_stays_blocked_and_names_the_recovery(
    orphan: N6700, action: Callable[[N6700], Any]
) -> None:
    with pytest.raises(DriverResourceBusyError, match=r"abort_digitize\(3\)"):
        action(orphan)
    assert orphan._digitize_leases.owner("default") is not None


def test_emergency_off_still_passes(orphan: N6700) -> None:
    orphan.write_scpi("OUTP OFF,(@3)")
    assert orphan._digitize_leases.owner("default") is not None


# -- a live owner keeps its lease ----------------------------------------------


def test_a_live_owner_cannot_be_displaced(
    bench: N6700, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, finish = threading.Event(), threading.Event()

    def own() -> None:
        _capture(bench)
        captured.set()
        assert finish.wait(_JOIN_S)
        # The refused intruders must not have spoiled the capture.
        load = bench.load(3)
        load.wait_digitize_armed()
        load.trigger_digitize()
        load.wait_digitize_complete(1.0)
        assert len(load.fetch_digitized_array().values) == 10

    owner = _Worker(own)
    owner.start()
    try:
        assert captured.wait(_JOIN_S)
        lease = bench._digitize_leases.owner("default")
        sent = _record_commands(bench, monkeypatch)
        for action in (
            lambda: bench.abort_digitize(3),
            bench.disconnect,
            lambda: bench.connect(connection_type="simulated", models=_MODELS, replace=True),
        ):
            with pytest.raises(DriverResourceBusyError):
                action()
        with pytest.raises(DriverError):
            bench._end_digitize(3)
        assert bench._digitize_leases.owner("default") == lease
        assert sent == []
    finally:
        finish.set()
        owner.join(_JOIN_S)
    assert not owner.is_alive()
    assert owner.error is None
    assert bench._digitize_leases.owner("default") is None


def test_a_reused_thread_id_does_not_inherit_ownership() -> None:
    leases = AcquisitionCoordinator()
    _run(lambda: leases.begin("default", 3))
    owner = leases.owner("default")
    assert owner is not None

    def intrude() -> None:
        seen.append(threading.get_ident())
        with pytest.raises(DriverError):
            leases.release("default", 3)
        with pytest.raises(DriverResourceBusyError):
            leases.begin("default", 3)

    # CPython usually hands the exited thread's id straight to the next one.
    seen: list[int] = []
    for _ in range(20):
        _run(intrude)
    if owner.thread_id not in seen:
        pytest.skip("this platform did not reuse the thread id")


def test_only_one_thread_adopts_a_dead_owners_lease() -> None:
    leases = AcquisitionCoordinator()
    _run(lambda: leases.begin("default", 3))
    assert leases.adopt_abandoned("default", 2) is None  # wrong channel
    assert leases.adopt_abandoned("default") == 3
    adopted: list[int | None] = []
    _run(lambda: adopted.append(leases.adopt_abandoned("default")))
    assert adopted == [None]
    leases.release("default", 3)
    assert leases.owner("default") is None
    assert leases.adopt_abandoned("default") is None


def test_a_thread_python_did_not_start_is_never_presumed_dead() -> None:
    # Its liveness cannot be observed, so the lease fails closed.
    leases = AcquisitionCoordinator()
    done = threading.Event()
    failures: list[BaseException] = []

    def foreign() -> None:
        try:
            leases.begin("default", 3)
            leases.begin("default", 3)  # still recognised as the owner
        except BaseException as exc:
            failures.append(exc)
        finally:
            done.set()

    _thread.start_new_thread(foreign, ())
    assert done.wait(_JOIN_S)
    assert not failures
    assert leases.adopt_abandoned("default") is None
    with pytest.raises(DriverResourceBusyError):
        leases.require_idle("default", "disconnect")


def _lease_of_a_dead_thread_with_this_threads_id() -> AcquisitionCoordinator:
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join(_JOIN_S)
    coordinator = AcquisitionCoordinator()
    coordinator._owners["default"] = AcquisitionOwner(3, dead, threading.get_ident())
    return coordinator


@pytest.mark.parametrize("command", ["SENS:SWE:POIN 10,(@3)", "MEAS:VOLT? (@3)"])
def test_typed_access_does_not_trust_a_reused_thread_id(command: str) -> None:
    coordinator = _lease_of_a_dead_thread_with_this_threads_id()
    with pytest.raises(DriverResourceBusyError, match=r"abort_digitize\(3\)"):
        coordinator.require_typed_access("default", command)


def test_acquisition_change_does_not_trust_a_reused_thread_id() -> None:
    coordinator = _lease_of_a_dead_thread_with_this_threads_id()
    with pytest.raises(DriverResourceBusyError, match=r"abort_digitize\(3\)"):
        coordinator.require_no_acquisition_change("default", "restore")
