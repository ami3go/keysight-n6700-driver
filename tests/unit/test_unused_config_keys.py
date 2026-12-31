"""Configuration keys that used to be read by nothing (issue #104).

Implemented (they now take effect, explicit call-time arguments still win):
``transport.connection_type``, ``transport.port``,
``device.discover_modules_on_connect`` and ``device.supported_manufacturers``.
Reserved, not implemented (accepted, warned about when set):
``retry.automatic_retry`` and ``simulation.enabled``.

Simulator and loopback simulator server only; no hardware.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import keysight_n6700.driver as driver_module
from keysight_n6700 import N6700
from keysight_n6700.exceptions import (
    DriverArgumentValueError,
    DriverCommandRejectedError,
    DriverConfigurationError,
)
from keysight_n6700.sim_server import SimulatorServerConfig, SimulatorTCPServer

ROOT = Path(__file__).resolve().parents[2]
_LOGGER = "keysight_n6700.driver"


class _Stop(Exception):
    """Raised by the spy instead of opening a transport."""


def _document(settings: dict[str, Any]) -> dict[str, Any]:
    document = N6700().get_driver_default_configuration()
    document["settings"] = settings
    return document


def _configured(settings: dict[str, Any]) -> N6700:
    driver = N6700()
    driver.import_driver_configuration(_document(settings), apply=True)
    return driver


@pytest.fixture
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record what connect() resolves, then stop before any transport is built."""
    calls: list[dict[str, Any]] = []

    def spy(self: N6700, key: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        raise _Stop

    monkeypatch.setattr(N6700, "_prepare_session", spy)
    return calls


def _resolved(driver: N6700, calls: list[dict[str, Any]], *args: Any, **kwargs: Any) -> dict[str, Any]:
    with pytest.raises(_Stop):
        driver.connect(*args, **kwargs)
    return calls[-1]


@contextmanager
def _sim_server() -> Iterator[int]:
    server = SimulatorTCPServer(SimulatorServerConfig(port=0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def idn(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Let a test choose the manufacturer the simulator reports in ``*IDN?``."""
    chosen = {"manufacturer": "KEYSIGHT TECHNOLOGIES"}
    real = driver_module.build_simulated_transport

    def build(*args: Any, **kwargs: Any) -> Any:
        transport = real(*args, **kwargs)
        instrument = transport.instrument  # type: ignore[attr-defined]
        instrument.idn = f"{chosen['manufacturer']},N6705C,SIM000001,B.00.00"
        return transport

    monkeypatch.setattr(driver_module, "build_simulated_transport", build)
    return chosen


# -- packaged default reproduces the behaviour before #104 --------------------


def test_default_connect_arguments_are_unchanged(prepared: list[dict[str, Any]]) -> None:
    driver = N6700()
    resolved = _resolved(driver, prepared, "USB0::1::INSTR")
    assert (resolved["connection_type"], resolved["port"]) == ("visa", 5025)


def test_default_connect_without_resource_still_needs_one() -> None:
    with pytest.raises(DriverArgumentValueError, match="VISA resource string"):
        N6700().connect()


def test_default_still_discovers_on_connect() -> None:
    driver = N6700()
    driver.connect(connection_type="simulated")
    assert set(driver.channels) == {1, 2, 3, 4}
    driver.disconnect()


@pytest.mark.parametrize(
    "manufacturer",
    ["KEYSIGHT TECHNOLOGIES", "AGILENT TECHNOLOGIES", "HEWLETT-PACKARD", "keysight  technologies"],
)
def test_default_accepts_the_same_manufacturers(idn: dict[str, str], manufacturer: str) -> None:
    idn["manufacturer"] = manufacturer
    driver = N6700()
    driver.connect(connection_type="simulated", discover=False)
    driver.disconnect()


def test_default_refuses_other_manufacturers(idn: dict[str, str]) -> None:
    idn["manufacturer"] = "ACME INSTRUMENTS"
    with pytest.raises(DriverCommandRejectedError) as refused:
        N6700().connect(connection_type="simulated", discover=False)
    assert refused.value.code == "LPDS-DEV-005"


def test_default_logs_no_configuration_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        driver = N6700()
        driver.reset_driver_configuration()
        driver.import_driver_configuration(driver.get_driver_default_configuration(), apply=True)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# -- transport.connection_type / transport.port --------------------------------


def test_configured_transport_is_the_default_for_connect(prepared: list[dict[str, Any]]) -> None:
    driver = _configured({"transport": {"connection_type": "ethernet", "port": 5026}})
    resolved = _resolved(driver, prepared, "192.0.2.1")
    assert (resolved["connection_type"], resolved["port"]) == ("ethernet", 5026)


def test_call_time_transport_arguments_win(prepared: list[dict[str, Any]]) -> None:
    driver = _configured({"transport": {"connection_type": "ethernet", "port": 5026}})
    resolved = _resolved(driver, prepared, "USB0::1::INSTR", connection_type="visa")
    assert resolved["connection_type"] == "visa"
    resolved = _resolved(driver, prepared, "192.0.2.1", port=5099)
    assert (resolved["connection_type"], resolved["port"]) == ("ethernet", 5099)


def test_configured_port_reaches_the_loopback_simulator() -> None:
    with _sim_server() as port:
        driver = _configured({"transport": {"connection_type": "ethernet", "port": port}})
        state = driver.connect("127.0.0.1", discover=False, timeout_s=2)
        assert state["connected"] is True
        driver.disconnect()


def test_transport_is_recomputed_on_every_apply(prepared: list[dict[str, Any]]) -> None:
    driver = _configured({"transport": {"connection_type": "ethernet", "port": 5026}})
    driver.import_driver_configuration(_document({}), apply=True)
    resolved = _resolved(driver, prepared, "USB0::1::INSTR")
    assert (resolved["connection_type"], resolved["port"]) == ("visa", 5025)


def test_configured_simulator_is_used_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    driver = _configured({"transport": {"connection_type": "simulated"}})
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        state = driver.connect()
    assert state["transport"] == "simulated"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "transport.connection_type" in warnings[0].getMessage()
    assert "simulat" in warnings[0].getMessage()
    driver.disconnect()


def test_configured_simulator_refuses_a_hardware_resource(prepared: list[dict[str, Any]]) -> None:
    """A resource names real hardware; the configuration must not swap it for the simulator."""
    driver = _configured({"transport": {"connection_type": "simulated"}})
    with pytest.raises(DriverArgumentValueError, match="simulat"):
        driver.connect("TCPIP0::192.0.2.1::INSTR")
    assert prepared == []  # refused before anything was built
    assert driver.get_current_alias() is None


def test_configured_simulator_accepts_simulator_options() -> None:
    driver = _configured({"transport": {"connection_type": "simulated"}})
    driver.connect(mainframe_model="N6700C", discover=False)
    assert driver.idn().model == "N6700C"
    driver.disconnect()


def test_classmethod_constructors_keep_their_transport(prepared: list[dict[str, Any]]) -> None:
    with pytest.raises(_Stop):
        N6700.connect_visa("USB0::1::INSTR")
    assert prepared[-1]["connection_type"] == "visa"


# -- device.discover_modules_on_connect ----------------------------------------


def test_discovery_on_connect_can_be_switched_off() -> None:
    driver = _configured({"device": {"discover_modules_on_connect": False}})
    driver.connect(connection_type="simulated")
    assert driver.channels == {}
    # Discovery then happens lazily, on the first channel access.
    assert driver.channel(1).channel == 1
    assert set(driver.channels) == {1, 2, 3, 4}
    driver.disconnect()


def test_call_time_discover_wins_over_configuration() -> None:
    driver = _configured({"device": {"discover_modules_on_connect": False}})
    driver.connect(connection_type="simulated", discover=True)
    assert set(driver.channels) == {1, 2, 3, 4}
    driver.disconnect()
    driver.reset_driver_configuration()
    driver.connect(connection_type="simulated", discover=False)
    assert driver.channels == {}
    driver.disconnect()


def test_discovery_setting_is_recomputed_on_every_apply() -> None:
    driver = _configured({"device": {"discover_modules_on_connect": False}})
    driver.import_driver_configuration(_document({"device": {}}), apply=True)
    driver.connect(connection_type="simulated")
    assert set(driver.channels) == {1, 2, 3, 4}
    driver.disconnect()


# -- device.supported_manufacturers --------------------------------------------


def test_configured_manufacturers_narrow_the_identity_check(idn: dict[str, str]) -> None:
    driver = _configured({"device": {"supported_manufacturers": ["KEYSIGHT TECHNOLOGIES"]}})
    idn["manufacturer"] = "AGILENT TECHNOLOGIES"
    with pytest.raises(DriverCommandRejectedError) as refused:
        driver.connect(connection_type="simulated", discover=False)
    assert refused.value.code == "LPDS-DEV-005"
    assert driver.get_current_alias() is None
    idn["manufacturer"] = "Keysight Technologies"
    driver.connect(connection_type="simulated", discover=False)
    driver.disconnect()


def test_configured_manufacturers_are_normalized(idn: dict[str, str]) -> None:
    driver = _configured({"device": {"supported_manufacturers": [" agilent   technologies "]}})
    idn["manufacturer"] = "AGILENT TECHNOLOGIES"
    driver.connect(connection_type="simulated", discover=False)
    driver.disconnect()


def test_configured_manufacturers_cannot_widen_the_identity_check(
    idn: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        driver = _configured(
            {"device": {"supported_manufacturers": ["KEYSIGHT TECHNOLOGIES", "ACME INSTRUMENTS"]}}
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "ACME INSTRUMENTS" in warnings[0]
    assert "supported_manufacturers" in warnings[0]
    idn["manufacturer"] = "ACME INSTRUMENTS"
    with pytest.raises(DriverCommandRejectedError):
        driver.connect(connection_type="simulated", discover=False)


def test_manufacturers_are_recomputed_on_every_apply(idn: dict[str, str]) -> None:
    driver = _configured({"device": {"supported_manufacturers": ["KEYSIGHT TECHNOLOGIES"]}})
    driver.import_driver_configuration(_document({}), apply=True)
    idn["manufacturer"] = "HEWLETT-PACKARD"
    driver.connect(connection_type="simulated", discover=False)
    driver.disconnect()


def test_empty_manufacturer_list_refuses_every_instrument(idn: dict[str, str]) -> None:
    driver = _configured({"device": {"supported_manufacturers": []}})
    with pytest.raises(DriverCommandRejectedError):
        driver.connect(connection_type="simulated", discover=False)


# -- reserved keys: retry.automatic_retry, simulation.enabled -------------------


@pytest.mark.parametrize(
    ("settings", "names"),
    [
        ({"retry": {"automatic_retry": True}}, ["retry.automatic_retry"]),
        ({"simulation": {"enabled": True}}, ["simulation.enabled"]),
        (
            {"retry": {"automatic_retry": True}, "simulation": {"enabled": True}},
            ["retry.automatic_retry", "simulation.enabled"],
        ),
    ],
)
def test_reserved_keys_load_with_a_single_warning(
    caplog: pytest.LogCaptureFixture, settings: dict[str, Any], names: list[str]
) -> None:
    driver = N6700()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        result = driver.import_driver_configuration(_document(settings), apply=True)
    assert result["valid"] is True
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    for name in names:
        assert name in warnings[0]
    assert "not implemented" in warnings[0]


def test_reserved_keys_at_their_default_do_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        _configured({"retry": {"automatic_retry": False}, "simulation": {"enabled": False}})
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_simulation_enabled_never_selects_the_simulator(prepared: list[dict[str, Any]]) -> None:
    driver = _configured({"simulation": {"enabled": True}})
    resolved = _resolved(driver, prepared, "USB0::1::INSTR")
    assert resolved["connection_type"] == "visa"


def test_simulation_enabled_does_not_connect_without_a_resource() -> None:
    driver = _configured({"simulation": {"enabled": True}})
    with pytest.raises(DriverArgumentValueError, match="VISA resource string"):
        driver.connect()
    assert driver.get_current_alias() is None


def test_shipped_simulator_profile_still_loads(caplog: pytest.LogCaptureFixture) -> None:
    driver = N6700(profile_dir=ROOT / "config" / "profiles")
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        result = driver.load_driver_configuration("simulator", apply=True)
    assert result["valid"] is True
    assert "simulation.enabled" in caplog.text


@pytest.mark.parametrize(
    "path", ["config/schema.json", "src/keysight_n6700/resources/config_schema.json"]
)
def test_schema_marks_reserved_keys(path: str) -> None:
    settings = json.loads((ROOT / path).read_text(encoding="utf-8"))["properties"]["settings"]
    reserved = [
        settings["properties"]["retry"]["properties"]["automatic_retry"],
        settings["properties"]["simulation"]["properties"]["enabled"],
    ]
    for entry in reserved:
        assert entry.get("x-lpds-reserved") is True
        assert "reserved, not implemented" in entry["description"]
    for section, key in [
        ("transport", "connection_type"),
        ("transport", "port"),
        ("device", "supported_manufacturers"),
        ("device", "discover_modules_on_connect"),
    ]:
        entry = settings["properties"][section]["properties"][key]
        assert "x-lpds-reserved" not in entry
        assert entry["description"]


def test_configuration_errors_are_still_raised_for_invalid_values() -> None:
    bad = _document({"device": {"supported_manufacturers": "KEYSIGHT TECHNOLOGIES"}})
    with pytest.raises(DriverConfigurationError):
        N6700().import_driver_configuration(bad, apply=True)
