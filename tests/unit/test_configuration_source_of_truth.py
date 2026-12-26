"""Applied settings come from the configuration document, not from history (issue #75)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverCommandRejectedError
from keysight_n6700.exceptions import DriverRangeError

NON_DEFAULT: dict[str, Any] = {
    "safety": {"strict_error_checking": False, "auto_shutdown_on_disconnect": False},
    "timeouts": {"communication_timeout_s": 20},
    "logging": {"audit_log_path": "configured.jsonl"},
}
# Documents that omit the settings by section, by key, or altogether.
OMITTING: list[dict[str, Any]] = [
    {},
    {"safety": {}, "timeouts": {}, "logging": {}},
    {"transport": {"port": 5026}},
]


def _document(settings: dict[str, Any]) -> dict[str, Any]:
    document = N6700().get_driver_default_configuration()
    document["settings"] = settings
    return document


def _applied(driver: N6700) -> tuple[bool, bool, float | None, Path | None]:
    return (
        driver._strict_error_checking,
        driver._auto_shutdown_on_disconnect,
        driver._default_timeout_s,
        driver.audit_log_path,
    )


@pytest.fixture
def changed() -> N6700:
    driver = N6700()
    driver.import_driver_configuration(_document(NON_DEFAULT), apply=True)
    assert _applied(driver) == (False, False, 20.0, Path("configured.jsonl"))
    return driver


def test_packaged_defaults_are_the_safe_ones() -> None:
    assert _applied(N6700()) == (True, True, 5.0, None)


@pytest.mark.parametrize("settings", OMITTING)
def test_replace_returns_omitted_settings_to_default(
    changed: N6700, settings: dict[str, Any]
) -> None:
    changed.import_driver_configuration(_document(settings), mode="replace", apply=True)
    assert _applied(changed) == (True, True, 5.0, None)
    # The document itself is stored as imported.
    assert changed.get_driver_configuration() == _document(settings)


def test_reset_returns_every_setting_to_default(changed: N6700) -> None:
    changed.reset_driver_configuration()
    assert _applied(changed) == (True, True, 5.0, None)


@pytest.mark.parametrize("settings", OMITTING)
def test_reset_to_a_file_returns_omitted_settings_to_default(
    changed: N6700, tmp_path: Path, settings: dict[str, Any]
) -> None:
    path = tmp_path / "partial.json"
    path.write_text(json.dumps(_document(settings)), encoding="utf-8")
    changed.reset_driver_configuration(str(path))
    assert _applied(changed) == (True, True, 5.0, None)


def test_merge_keeps_omitted_settings_of_the_effective_document(changed: N6700) -> None:
    changed.import_driver_configuration(
        _document({"safety": {"auto_shutdown_on_disconnect": True}}), mode="merge", apply=True
    )
    assert _applied(changed) == (False, True, 20.0, Path("configured.jsonl"))


def test_apply_does_not_depend_on_earlier_setter_calls() -> None:
    driver = N6700()
    driver.set_strict_error_checking(False)
    driver.set_auto_shutdown_on_disconnect(False)
    driver.import_driver_configuration(_document({}), apply=True)
    assert _applied(driver) == (True, True, 5.0, None)


def test_constructor_audit_path_survives_a_document_that_omits_it(tmp_path: Path) -> None:
    driver = N6700(audit_log_path=tmp_path / "ctor.jsonl")
    driver.import_driver_configuration(_document({}), apply=True)
    assert driver.audit_log_path == tmp_path / "ctor.jsonl"


def test_strict_checking_is_active_again_on_the_simulator(changed: N6700) -> None:
    changed.audit_log_path = None
    changed.connect("SIM::N6700", connection_type="simulated")
    try:
        changed.write_checked("NOT:A:REAL:COMMAND 1")
        changed.drain_errors()
        changed.import_driver_configuration(_document({}), apply=True)
        with pytest.raises(DriverCommandRejectedError):
            changed.write_checked("NOT:A:REAL:COMMAND 1")
    finally:
        changed.disconnect()


@pytest.mark.parametrize("timeout", [1e-12, float("inf")])
def test_document_rejected_while_applying_changes_nothing(timeout: float) -> None:
    """The schema accepts these timeouts; the driver's own range check does not."""
    driver = N6700()
    before = driver.get_driver_configuration()
    bad = _document({**NON_DEFAULT, "timeouts": {"communication_timeout_s": timeout}})
    with pytest.raises(DriverRangeError):
        driver.import_driver_configuration(bad, apply=True)
    assert driver.get_driver_configuration() == before
    assert _applied(driver) == (True, True, 5.0, None)
