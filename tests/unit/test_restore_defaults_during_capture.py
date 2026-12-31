"""Issue #102: restore_measurement_defaults() must not run while a capture is held.

It rewrites SENS:SWE:* / SENS:FUNC:*. The manuals do not say whether that
keeps a completed, unfetched N679xA buffer, so it is refused for the capture
owner like ``measure_*`` and ``self_test()`` (#63/#91), and for other threads
as before, until the capture is fetched or aborted.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.acquisition import AcquisitionState
from keysight_n6700.exceptions import DriverResourceBusyError, DriverResourceConflictError

MODELS = {1: "N6751A", 2: "N6781A", 3: "N6791A", 4: "N6791A"}
CAPTURE = 3
POINTS = 10


@pytest.fixture(params=[True, False], ids=["strict", "not-strict"])
def bench(request: pytest.FixtureRequest) -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models=MODELS)
    instrument.set_strict_error_checking(request.param)
    try:
        yield instrument
    finally:
        if instrument._digitize_leases.owner("default") is not None:
            with suppress(Exception):
                instrument.abort_digitize(CAPTURE)
        with suppress(Exception):
            instrument.disconnect()


def _other_thread(call: Callable[[], Any]) -> Any:
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(call).result(timeout=5)


def _complete(driver: N6700) -> None:
    driver.load(CAPTURE).configure_digitize("voltage", points=POINTS, interval_s=20.48e-6)
    driver.arm_digitize(CAPTURE)
    driver.wait_digitize_armed(CAPTURE)
    driver.trigger_digitize(CAPTURE)
    driver.wait_digitize_complete(CAPTURE, 1.0)


def _sent(driver: N6700, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    transport = driver._session(None).transport
    sent: list[str] = []
    original = transport.write

    def spy(data: bytes, *args: object, **kwargs: object) -> object:
        sent.append(bytes(data).decode().strip())
        return original(data, *args, **kwargs)

    monkeypatch.setattr(transport, "write", spy)
    return sent


RESTORE: dict[str, Callable[[N6700], Any]] = {
    "channel_method": lambda d: d.load(CAPTURE).restore_measurement_defaults(),
    "driver_wrapper": lambda d: d.restore_load_measurement_defaults(CAPTURE),
    # Same alias, another digitizing load: the lease covers the whole
    # mainframe, and the sweep memory is shared between channels.
    "other_load_channel": lambda d: d.restore_load_measurement_defaults(4),
}


@pytest.mark.parametrize("name", RESTORE)
def test_owner_restore_is_refused_and_keeps_the_capture(
    bench: N6700, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _complete(bench)
    sent = _sent(bench, monkeypatch)
    with pytest.raises(DriverResourceConflictError) as typed:
        RESTORE[name](bench)
    assert sent == []
    assert "fetch or abort" in str(typed.value)
    with pytest.raises(DriverResourceConflictError) as raw:
        bench.query_scpi("MEAS:VOLT? (@3)")
    assert typed.value.code == raw.value.code
    load = bench.load(CAPTURE)
    assert load.digitize_status.state is AcquisitionState.COMPLETE
    assert len(bench.fetch_digitized_array(CAPTURE).values) == POINTS


@pytest.mark.parametrize("name", RESTORE)
def test_owner_restore_works_again_after_fetch(bench: N6700, name: str) -> None:
    _complete(bench)
    with pytest.raises(DriverResourceConflictError):
        RESTORE[name](bench)
    assert len(bench.fetch_digitized_array(CAPTURE).values) == POINTS
    assert RESTORE[name](bench)["points"] == 1024


@pytest.mark.parametrize("name", RESTORE)
def test_owner_restore_works_again_after_abort(bench: N6700, name: str) -> None:
    _complete(bench)
    with pytest.raises(DriverResourceConflictError):
        RESTORE[name](bench)
    bench.abort_digitize(CAPTURE)
    assert RESTORE[name](bench)["points"] == 1024


@pytest.mark.parametrize("name", RESTORE)
def test_other_thread_restore_is_still_refused(
    bench: N6700, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _complete(bench)
    sent = _sent(bench, monkeypatch)
    with pytest.raises(DriverResourceBusyError):
        _other_thread(lambda: RESTORE[name](bench))
    assert sent == []
    assert bench.load(CAPTURE).digitize_status.state is AcquisitionState.COMPLETE
    assert len(bench.fetch_digitized_array(CAPTURE).values) == POINTS
    assert _other_thread(lambda: RESTORE[name](bench))["points"] == 1024


def test_owner_read_only_sense_queries_stay_allowed(bench: N6700) -> None:
    """Reading the sweep settings changes nothing and stays allowed."""
    _complete(bench)
    load = bench.load(CAPTURE)
    assert load._read_sense_state().points == POINTS
    assert load._read_digitize_interval() == pytest.approx(20.48e-6)
    assert load.digitize_status.state is AcquisitionState.COMPLETE
    assert len(bench.fetch_digitized_array(CAPTURE).values) == POINTS


def test_owner_restore_on_another_alias_is_not_blocked(bench: N6700) -> None:
    bench.connect(alias="other", connection_type="simulated", models=MODELS)
    bench.select("default")
    _complete(bench)
    assert bench.restore_load_measurement_defaults(CAPTURE, alias="other")["points"] == 1024
    assert len(bench.fetch_digitized_array(CAPTURE).values) == POINTS
    bench.disconnect(alias="other")
