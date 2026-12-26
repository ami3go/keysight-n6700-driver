"""Issue #62: typed writes are verified by default, and always honour the lease."""
from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

import pytest

from keysight_n6700 import N6700
from keysight_n6700.exceptions import (
    DriverCommandRejectedError,
    DriverResourceBusyError,
    DriverResourceConflictError,
)
from keysight_n6700.simulator import SimN6700Instrument

ROOT = Path(__file__).resolve().parents[2]
MODELS = {1: "N6751A", 2: "N6781A", 3: "N6791A", 4: "N6731B"}


@pytest.fixture
def bench() -> Iterator[N6700]:
    instrument = N6700.connect_simulated(models=MODELS)
    try:
        yield instrument
    finally:
        with suppress(Exception):
            instrument.disconnect()


def _sent(driver: N6700, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every command handed to the client's write()."""
    client = driver._session(None).client
    sent: list[str] = []
    original = client.write

    def spy(command: str, *args: object, **kwargs: object) -> object:
        sent.append(command)
        return original(command, *args, **kwargs)

    monkeypatch.setattr(client, "write", spy)
    return sent


def test_strict_checking_is_on_by_default() -> None:
    driver = N6700()
    assert driver._strict_error_checking is True
    safety = driver.get_driver_configuration()["settings"]["safety"]
    assert safety["strict_error_checking"] is True


@pytest.mark.parametrize(
    "path",
    [
        "config/default.json",
        "config/example.json",
        "config/profiles/simulator.json",
        "src/keysight_n6700/resources/config_default.json",
    ],
)
def test_shipped_configurations_keep_strict_checking_on(path: str) -> None:
    document = json.loads((ROOT / path).read_text(encoding="utf-8"))
    assert document["settings"]["safety"]["strict_error_checking"] is True


@pytest.mark.parametrize(
    "path", ["config/schema.json", "src/keysight_n6700/resources/config_schema.json"]
)
def test_schema_default_is_strict(path: str) -> None:
    schema = json.loads((ROOT / path).read_text(encoding="utf-8"))
    safety = schema["properties"]["settings"]["properties"]["safety"]["properties"]
    assert safety["strict_error_checking"]["default"] is True


def test_default_write_checked_raises_on_rejected_command(bench: N6700) -> None:
    with pytest.raises(DriverCommandRejectedError) as caught:
        bench.write_checked("NOT:A:REAL:COMMAND 1")
    assert caught.value.scpi_errors[0][0] == -113
    assert bench.drain_errors() == []


def test_strict_checking_can_still_be_disabled_explicitly(bench: N6700) -> None:
    document = bench.get_driver_default_configuration()
    document["settings"]["safety"]["strict_error_checking"] = False
    bench.import_driver_configuration(document, apply=True)
    bench.write_checked("NOT:A:REAL:COMMAND 1")
    assert [record.code for record in bench.drain_errors()] == [-113]
    bench.reset_driver_configuration()
    assert bench._strict_error_checking is True


@pytest.mark.parametrize("strict", [True, False])
def test_lease_rejects_cross_thread_typed_write(bench: N6700, strict: bool) -> None:
    bench.set_strict_error_checking(strict)
    before = bench.get_dc_voltage_setpoint(1)
    capture = bench.load(3)
    capture.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    with ThreadPoolExecutor(1) as pool, pytest.raises(DriverResourceBusyError):
        pool.submit(bench.set_dc_voltage, 1.0, 1).result(timeout=4)
    capture.abort_digitize()
    assert bench.get_dc_voltage_setpoint(1) == before


@pytest.mark.parametrize("strict", [True, False])
def test_lease_rejects_owner_reset(bench: N6700, strict: bool) -> None:
    bench.set_strict_error_checking(strict)
    capture = bench.load(3)
    capture.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    with pytest.raises(DriverResourceConflictError):
        bench.reset()
    capture.abort_digitize()


@pytest.mark.parametrize("strict", [True, False])
def test_cross_thread_output_off_passes_the_lease(bench: N6700, strict: bool) -> None:
    bench.set_strict_error_checking(strict)
    bench.enable_output(1)
    capture = bench.load(3)
    capture.configure_digitize("voltage", points=10, interval_s=20.48e-6)
    with ThreadPoolExecutor(1) as pool:
        pool.submit(bench.disable_output, 1).result(timeout=4)
    capture.abort_digitize()
    assert bench.get_output_state(1) is False


def test_output_off_is_sent_even_with_a_stale_queue_error(bench: N6700) -> None:
    bench.enable_output(1)
    bench.write_scpi("NOT:A:REAL:COMMAND 1")
    with pytest.raises(DriverCommandRejectedError):
        bench.disable_output(1)
    assert bench.get_output_state(1) is False


def test_stale_queue_error_does_not_fail_a_verified_shutdown(bench: N6700) -> None:
    bench.enable_output(1)
    bench.write_scpi("NOT:A:REAL:COMMAND 1")
    result = bench.shutdown_all()
    assert result.success, result
    assert bench.get_output_state(1) is False
    bench.write_scpi("NOT:A:REAL:COMMAND 1")
    bench.disconnect()  # must not report "safe state not confirmed"


def test_shutdown_sends_output_off_before_any_error_queue_query(bench: N6700) -> None:
    bench.enable_output(1)
    transport = bench._session(None).transport
    seen: list[str] = []
    original = transport.write

    def spy(data: bytes, *args: object, **kwargs: object) -> object:
        seen.append(bytes(data).decode().strip())
        return original(data, *args, **kwargs)

    transport.write = spy  # type: ignore[method-assign]
    bench.shutdown_all()
    off = next(i for i, text in enumerate(seen) if text.startswith("OUTP OFF"))
    assert "ABOR:TRAN (@1)" in seen[:off]
    assert not [text for text in seen[:off] if text.startswith("SYST:ERR")]
    assert [text for text in seen[off:] if text.startswith("SYST:ERR")]


@pytest.mark.parametrize("channel", [1, 3])
def test_shutdown_still_reports_a_genuinely_rejected_abort(
    bench: N6700, monkeypatch: pytest.MonkeyPatch, channel: int
) -> None:
    client = bench._session(None).client
    original = client.write

    def reject(command: str, *args: object, **kwargs: object) -> object:
        if command == f"ABOR:TRAN (@{channel})":
            command = "NOT:A:REAL:COMMAND 1"
        return original(command, *args, **kwargs)

    monkeypatch.setattr(client, "write", reject)
    result = bench.shutdown_all()
    by_channel = {item.channel: item for item in result.results}
    assert by_channel[channel].success is False
    assert "transient abort failed" in (by_channel[channel].error or "")
    assert all(item.success for number, item in by_channel.items() if number != channel)
    monkeypatch.undo()


@pytest.mark.parametrize("kind", ["source", "load"])
def test_stale_queue_error_cannot_suppress_transient_abort(
    bench: N6700, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    channel = 1 if kind == "source" else 3
    if kind == "source":
        bench.power_supply(1)
        bench.configure_voltage_list(1, [2.0, 1.0], 0.01, maximum_voltage_v=3.0)
        abort = bench.power_supply(1).abort_voltage_transient
    else:
        abort = bench.load(3).abort_load_transient
    bench.write_scpi("NOT:A:REAL:COMMAND 1")
    sent = _sent(bench, monkeypatch)
    with pytest.raises(DriverCommandRejectedError):
        abort()
    assert f"INIT:CONT:TRAN OFF,(@{channel})" in sent
    assert f"ABOR:TRAN (@{channel})" in sent


def test_connect_clears_old_errors_before_the_checked_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = SimN6700Instrument.__init__

    def with_old_error(self: SimN6700Instrument, *args: object, **kwargs: object) -> None:
        original(self, *args, **kwargs)
        self.errors.append((-113, "left by an earlier session"))

    monkeypatch.setattr(SimN6700Instrument, "__init__", with_old_error)
    with pytest.raises(DriverCommandRejectedError, match="earlier session"):
        N6700.connect_simulated(reset_on_connect=True)
    driver = N6700.connect_simulated(reset_on_connect=True, clear_errors_on_connect=True)
    assert driver.drain_errors() == []
    driver.disconnect()
