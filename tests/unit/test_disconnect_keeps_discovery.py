"""Channel discovery lives exactly as long as the published session (issue #115).

A refused disconnect must keep it: the lease blocks re-discovery, so without it
the owner of the capture could not get a channel handle any more.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from keysight_n6700 import (
    N6700,
    DriverError,
    DriverOperationUncertainError,
    DriverPreconditionError,
)
from keysight_n6700.exceptions import DriverResourceBusyError

LOAD = 2
_JOIN_S = 5.0
_MODELS = {1: "N6762A", LOAD: "N6791A"}
_REFUSED = [
    pytest.param("disconnect", DriverResourceBusyError, id="disconnect"),
    pytest.param("disconnect_all", DriverOperationUncertainError, id="disconnect_all"),
]
_TEARDOWNS = ["disconnect", "disconnect_all"]


def _connect(drv: N6700, alias: str = "default") -> None:
    drv.connect(
        alias=alias, connection_type="simulated", models=_MODELS, mainframe_model="N6705C"
    )


@pytest.fixture
def drv() -> Iterator[N6700]:
    driver = N6700()
    _connect(driver)
    yield driver
    driver.disconnect_all()


def _capture(drv: N6700, alias: str = "default") -> None:
    drv.load(LOAD, alias=alias).configure_digitize("voltage", points=10, interval_s=20.48e-6)


def _in_thread(work: Callable[[], Any]) -> None:
    """Run ``work`` in a thread that has exited on return; re-raise its error."""
    errors: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_JOIN_S)
    assert not thread.is_alive()
    if errors:
        raise errors[0]


@pytest.mark.parametrize("from_other_thread", [False, True], ids=["owner", "other-thread"])
@pytest.mark.parametrize(("teardown", "refusal"), _REFUSED)
def test_capture_survives_a_refused_disconnect_through_a_fresh_handle(
    drv: N6700, teardown: str, refusal: type[DriverError], from_other_thread: bool
) -> None:
    old = drv.load(LOAD)
    _capture(drv)
    with pytest.raises(refusal):
        if from_other_thread:
            _in_thread(getattr(drv, teardown))
        else:
            getattr(drv, teardown)()

    assert drv.list_connected_aliases() == ["default"]
    fresh = drv.load(LOAD)
    assert fresh is old
    fresh.arm_digitize()
    fresh.wait_digitize_armed()
    fresh.trigger_digitize()
    fresh.wait_digitize_complete(1.0)
    assert len(drv.load(LOAD).fetch_digitized_array().values) == 10


@pytest.mark.parametrize(("teardown", "refusal"), _REFUSED)
def test_capture_can_be_aborted_through_a_fresh_handle_after_a_refused_disconnect(
    drv: N6700, teardown: str, refusal: type[DriverError]
) -> None:
    _capture(drv)
    with pytest.raises(refusal):
        getattr(drv, teardown)()
    drv.load(LOAD).abort_digitize()
    assert drv._digitize_leases.owner("default") is None
    getattr(drv, teardown)()
    assert drv.list_connected_aliases() == []
    assert drv._discovery == {}


def test_capture_abandoned_after_a_refused_disconnect_all_is_still_aborted(
    drv: N6700, caplog: pytest.LogCaptureFixture
) -> None:
    """The recovery in the next disconnect needs a channel handle too."""

    def owner() -> None:
        _capture(drv)
        with pytest.raises(DriverOperationUncertainError):
            drv.disconnect_all()

    _in_thread(owner)
    drv.disconnect_all()
    assert "was not verified" not in caplog.text
    assert drv.list_connected_aliases() == []


def test_disconnect_all_clears_only_the_aliases_it_disconnected(drv: N6700) -> None:
    _connect(drv, "other")
    closed = drv.load(LOAD, alias="other")
    _capture(drv)
    with pytest.raises(DriverOperationUncertainError) as refused:
        drv.disconnect_all()
    assert set(refused.value.details) == {"default"}
    assert drv.list_connected_aliases() == ["default"]
    assert set(drv._discovery) == {"default"}
    with pytest.raises(DriverPreconditionError, match="stale"):
        closed.measure_voltage()
    drv.load(LOAD, alias="default").abort_digitize()


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_successful_disconnect_clears_discovery(drv: N6700, teardown: str) -> None:
    old = drv.load(LOAD)
    getattr(drv, teardown)()
    assert drv._discovery == {}
    with pytest.raises(DriverPreconditionError, match="stale"):
        old.measure_voltage()


@pytest.mark.parametrize("failing", ["shutdown", "close", "release"])
@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_disconnect_that_fails_part_way_leaves_no_stale_discovery(
    drv: N6700, monkeypatch: pytest.MonkeyPatch, teardown: str, failing: str
) -> None:
    """These failures do not keep the session, so its discovery must go too."""
    old = drv.load(LOAD)
    entry = drv._aliases["default"]

    def fail(*_: Any, **__: Any) -> None:
        raise OSError(f"{failing} failed")

    if failing == "shutdown":
        monkeypatch.setattr(drv, "_apply_safe_state", fail)
    elif failing == "close":
        monkeypatch.setattr(entry.session, "close", fail)
    else:  # after the alias was unpublished; suppressed, as before
        monkeypatch.setattr(entry, "release", fail)

    if failing == "release":
        getattr(drv, teardown)()
    else:
        with pytest.raises((DriverError, OSError)):
            getattr(drv, teardown)()
    assert drv.list_connected_aliases() == []
    assert drv._discovery == {}
    with pytest.raises(DriverPreconditionError, match="stale"):
        old.measure_voltage()

    monkeypatch.undo()
    _connect(drv)
    assert drv.load(LOAD) is not old


@pytest.mark.parametrize("teardown", _TEARDOWNS)
def test_disconnect_drops_discovery_under_the_alias_lock_only(
    drv: N6700, monkeypatch: pytest.MonkeyPatch, teardown: str
) -> None:
    """A session connected as soon as the lock is free must keep its own discovery."""
    original = drv._teardown_lock

    @contextmanager
    def reconnected_right_after(key: str) -> Iterator[Exception | None]:
        with original(key) as failure:
            yield failure
        monkeypatch.undo()
        _in_thread(lambda: _connect(drv))

    monkeypatch.setattr(drv, "_teardown_lock", reconnected_right_after)
    getattr(drv, teardown)()
    assert drv.list_connected_aliases() == ["default"]
    assert set(drv._discovery) == {"default"}
    assert set(drv.channels) == set(_MODELS)
