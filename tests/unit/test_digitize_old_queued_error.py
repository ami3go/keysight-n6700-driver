"""Issue #89: an unrelated old SCPI error must not cost a finished REAL32 capture."""
from __future__ import annotations

import logging
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.acquisition import AcquisitionState
from keysight_n6700.channel import ElectronicLoadChannel
from keysight_n6700.exceptions import DriverCommandRejectedError, DriverError
from keysight_n6700.module_capabilities import classify_module

POINTS = 64
FUNCTIONS = pytest.mark.parametrize("function", ["voltage", "both"])


def _captured(driver: N6700, function: str, points: int = POINTS) -> ElectronicLoadChannel:
    load = ElectronicLoadChannel(driver, 3, classify_module("N6791A"))
    driver.write_scpi("FORM:BORD NORM")
    load.configure_digitize(function, points=points, interval_s=20.48e-6)  # type: ignore[arg-type]
    load.arm_digitize()
    load.wait_digitize_armed()
    load.trigger_digitize()
    load.wait_digitize_complete(2)
    return load


def _fetch(load: ElectronicLoadChannel, function: str, transfer_format: Any = "real32") -> Any:
    if function == "both":
        return load.fetch_digitized_arrays(transfer_format=transfer_format)
    return (load.fetch_digitized_array(transfer_format=transfer_format),)


def _queue_old_error(driver: N6700) -> None:
    """Below the lease, which refuses unknown raw commands during a capture."""
    driver._session(None).client.write("NOT:A:REAL:COMMAND 1")


def _assert_format_restored(driver: N6700) -> None:
    assert driver.query_scpi("FORM?") == "ASC"
    assert driver.query_scpi("FORM:BORD?") == "NORM"


def _fail_write(
    load: ElectronicLoadChannel, monkeypatch: pytest.MonkeyPatch, *commands: str
) -> list[str]:
    """Make each command fail once without reaching the instrument; log all writes."""
    pending = list(commands)
    sent: list[str] = []
    write = load._write

    def fake(command: str) -> None:
        sent.append(command)
        if command in pending:
            pending.remove(command)
            raise DriverCommandRejectedError(f"injected failure of {command}")
        write(command)

    monkeypatch.setattr(load, "_write", fake)
    return sent


@FUNCTIONS
@pytest.mark.parametrize(("points", "transfer_format"), [(POINTS, "real32"), (4096, "auto")])
def test_old_error_does_not_lose_the_capture(
    driver: N6700, caplog: pytest.LogCaptureFixture, function: str, points: int, transfer_format: str
) -> None:
    load = _captured(driver, function, points)
    _queue_old_error(driver)
    with caplog.at_level(logging.WARNING, logger="keysight_n6700"):
        arrays = _fetch(load, function, transfer_format)
    assert all(a.format == "real" and len(a.values) == points for a in arrays)
    assert load.digitize_status.state is AcquisitionState.FETCHED
    _assert_format_restored(driver)
    # Drained, but never silently.
    assert "-113" in caplog.text and "NOT:A:REAL:COMMAND" in caplog.text
    assert driver.drain_errors() == []
    load.abort_digitize()


@FUNCTIONS
def test_old_error_with_a_non_ascii_previous_format(driver: N6700, function: str) -> None:
    """An ASCII fetch also writes when it puts back the pre-capture format."""
    driver.write_scpi("FORM REAL")
    load = _captured(driver, function)
    _queue_old_error(driver)
    arrays = _fetch(load, function, "ascii")
    assert all(len(a.values) == POINTS for a in arrays)
    assert load.digitize_status.state is AcquisitionState.FETCHED
    assert driver.query_scpi("FORM?") == "REAL"
    load.abort_digitize()


@FUNCTIONS
@pytest.mark.parametrize(("strict", "transfer_format"), [(True, "ascii"), (False, "real32")])
def test_old_error_stays_queued_when_the_fetch_checks_nothing(
    driver: N6700, function: str, strict: bool, transfer_format: str
) -> None:
    driver.set_strict_error_checking(strict)
    load = _captured(driver, function)
    _queue_old_error(driver)
    _fetch(load, function, transfer_format)
    assert [record.code for record in driver.drain_errors()] == [-113]
    load.abort_digitize()


@FUNCTIONS
def test_unreadable_error_queue_leaves_the_capture_fetchable(
    driver: N6700, monkeypatch: pytest.MonkeyPatch, function: str
) -> None:
    load = _captured(driver, function)

    def broken(*args: object, **kwargs: object) -> None:
        raise DriverError("error queue unreadable")

    with monkeypatch.context() as patch:
        patch.setattr(driver, "drain_errors", broken)
        with pytest.raises(DriverError, match="unreadable"):
            _fetch(load, function)
    assert load.digitize_status.state is AcquisitionState.COMPLETE
    _assert_format_restored(driver)
    assert all(len(a.values) == POINTS for a in _fetch(load, function))
    load.abort_digitize()


@FUNCTIONS
@pytest.mark.parametrize("rejected", ["FORM:BORD SWAP", "FORM REAL"])
def test_genuinely_rejected_format_write_restores_and_still_raises(
    driver: N6700, monkeypatch: pytest.MonkeyPatch, function: str, rejected: str
) -> None:
    load = _captured(driver, function)
    client = driver._session(None).client
    write = client.write

    def also_reject(command: str, *args: Any, **kwargs: Any) -> Any:
        result = write(command, *args, **kwargs)
        if command == rejected:
            write("NOT:A:REAL:COMMAND 1", *args, **kwargs)
        return result

    monkeypatch.setattr(client, "write", also_reject)
    with pytest.raises(DriverCommandRejectedError, match=rejected):
        _fetch(load, function)
    assert load.digitize_status.state is AcquisitionState.UNKNOWN
    _assert_format_restored(driver)
    load.abort_digitize()


@FUNCTIONS
def test_failed_form_asc_still_restores_byte_order(
    driver: N6700, monkeypatch: pytest.MonkeyPatch, function: str
) -> None:
    load = _captured(driver, function)
    _fail_write(load, monkeypatch, "FORM ASC")
    with pytest.raises(DriverCommandRejectedError, match="FORM ASC"):
        _fetch(load, function)
    assert driver.query_scpi("FORM:BORD?") == "NORM"
    assert load.digitize_status.state is AcquisitionState.UNKNOWN


@FUNCTIONS
def test_both_restore_failures_are_reported(
    driver: N6700, monkeypatch: pytest.MonkeyPatch, function: str
) -> None:
    load = _captured(driver, function)
    sent = _fail_write(load, monkeypatch, "FORM ASC", "FORM:BORD NORM")
    with pytest.raises(DriverCommandRejectedError, match="FORM ASC") as caught:
        _fetch(load, function)
    assert sent[-2:] == ["FORM ASC", "FORM:BORD NORM"]
    reported = caught.value.details["format_restore_failures"]
    assert len(reported) == 2
    assert reported[0].startswith("FORM ASC: ")
    assert reported[1].startswith("FORM:BORD NORM: ")


@FUNCTIONS
def test_restore_failure_does_not_hide_the_transfer_failure(
    driver: N6700,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    function: str,
) -> None:
    load = _captured(driver, function)
    _fail_write(load, monkeypatch, "FORM ASC")

    def broken(*args: object, **kwargs: object) -> bytes:
        raise DriverError("transfer broke")

    monkeypatch.setattr(driver, "_query_binary_scpi", broken)
    with (
        caplog.at_level(logging.WARNING, logger="keysight_n6700"),
        pytest.raises(DriverError, match="transfer broke") as caught,
    ):
        _fetch(load, function)
    assert "FORM ASC" in caught.value.details["format_restore_failures"][0]
    assert "FORM ASC" in caplog.text
    assert driver.query_scpi("FORM:BORD?") == "NORM"
