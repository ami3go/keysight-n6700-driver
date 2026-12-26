"""audit_log_path follows the configuration unless the constructor set it (issue #75)."""

from __future__ import annotations

import copy
from pathlib import Path

from keysight_n6700 import N6700


def _config_with(driver: N6700, path: str | None) -> dict:
    cfg = copy.deepcopy(driver.get_driver_configuration())
    cfg["settings"]["logging"]["audit_log_path"] = path
    return cfg


def test_config_can_change_and_clear_audit_path(tmp_path: Path) -> None:
    d = N6700()
    d.import_driver_configuration(_config_with(d, str(tmp_path / "a.jsonl")), apply=True)
    assert d.audit_log_path == tmp_path / "a.jsonl"
    d.import_driver_configuration(_config_with(d, str(tmp_path / "b.jsonl")), apply=True)
    assert d.audit_log_path == tmp_path / "b.jsonl"
    d.reset_driver_configuration()
    assert d.audit_log_path is None


def test_constructor_path_wins_over_configuration(tmp_path: Path) -> None:
    d = N6700(audit_log_path=str(tmp_path / "ctor.jsonl"))
    d.import_driver_configuration(_config_with(d, str(tmp_path / "a.jsonl")), apply=True)
    assert d.audit_log_path == tmp_path / "ctor.jsonl"
    d.reset_driver_configuration()
    assert d.audit_log_path == tmp_path / "ctor.jsonl"
