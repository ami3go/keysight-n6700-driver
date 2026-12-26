"""Profile directory is fixed at construction and ``scope`` is honoured (issue #75)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from keysight_n6700 import N6700, DriverConfigurationError

METADATA_KEYS = {"lpds014_version", "schema_version", "driver"}


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Start in ``first``; tests move to ``second`` after constructing the driver."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    return first, second


def _changed(driver: N6700) -> dict[str, Any]:
    document = driver.get_driver_default_configuration()
    document["settings"]["timeouts"]["communication_timeout_s"] = 12.5
    document["settings"]["safety"]["strict_error_checking"] = False
    document["settings"]["device"]["supported_manufacturers"] = ["KEYSIGHT TECHNOLOGIES"]
    return document


@pytest.mark.parametrize(
    ("profile_dir", "expected"),
    [(None, "config/profiles"), ("bench/profiles", "bench/profiles"), (Path("p"), "p")],
)
def test_chdir_after_construction_does_not_move_profiles(
    dirs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    profile_dir: str | Path | None,
    expected: str,
) -> None:
    first, second = dirs
    driver = N6700(profile_dir=profile_dir)
    driver.import_driver_configuration(_changed(driver), apply=True)

    monkeypatch.chdir(second)
    saved = driver.save_driver_configuration("bench_a")

    assert saved == first / expected / "bench_a.json"
    assert saved.is_file()
    assert list(second.iterdir()) == []
    driver.reset_driver_configuration()
    driver.load_driver_configuration("bench_a", apply=True)
    assert driver.get_driver_configuration() == _changed(driver)


def test_default_profile_dir_without_argument_survives_chdir(
    dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = dirs
    driver = N6700()
    monkeypatch.chdir(second)
    saved = driver.save_driver_configuration("bench_a")
    assert first / "config" / "profiles" / "bench_a.json" == saved
    assert saved.is_file()


def test_absolute_profile_dir_is_used_as_given(dirs: tuple[Path, Path], tmp_path: Path) -> None:
    target = tmp_path / "shared"
    saved = N6700(profile_dir=target).save_driver_configuration("bench_a")
    assert saved == target / "bench_a.json"
    # A second driver pointed at the same directory sees the profile.
    assert N6700(profile_dir=str(target)).load_driver_configuration("bench_a")["valid"]


def test_profile_name_guard_still_applies_with_profile_dir(tmp_path: Path) -> None:
    driver = N6700(profile_dir=tmp_path / "profiles")
    for name in ("../escape", "..", "a/b", ""):
        with pytest.raises(DriverConfigurationError):
            driver.save_driver_configuration(name)
    assert list(tmp_path.iterdir()) == []


def test_explicit_scope_of_default_configuration_has_no_settings() -> None:
    driver = N6700()
    default = driver.get_driver_default_configuration()
    explicit = driver.get_driver_configuration(scope="explicit")
    assert explicit == {**{key: default[key] for key in METADATA_KEYS}, "settings": {}}


def test_explicit_scope_contains_only_settings_that_differ() -> None:
    driver = N6700()
    driver.import_driver_configuration(_changed(driver), apply=True)
    assert driver.get_driver_configuration(scope="explicit")["settings"] == {
        "timeouts": {"communication_timeout_s": 12.5},
        "safety": {"strict_error_checking": False},
        "device": {"supported_manufacturers": ["KEYSIGHT TECHNOLOGIES"]},
    }


def test_effective_scope_is_the_whole_document() -> None:
    driver = N6700()
    driver.import_driver_configuration(_changed(driver), apply=True)
    assert driver.get_driver_configuration() == _changed(driver)
    assert driver.get_driver_configuration(scope="effective") == _changed(driver)


def test_explicit_export_merge_import_reproduces_effective(tmp_path: Path) -> None:
    source = N6700()
    source.import_driver_configuration(_changed(source), apply=True)
    path = tmp_path / "explicit.json"
    exported = source.export_driver_configuration(path, scope="explicit")
    assert json.loads(path.read_text(encoding="utf-8")) == exported
    assert exported != source.get_driver_configuration()

    target = N6700()
    assert target.validate_driver_configuration(exported, mode="merge")["valid"]
    target.import_driver_configuration(path, mode="merge", apply=True)
    assert target.get_driver_configuration() == source.get_driver_configuration()
    assert target._strict_error_checking is False


def test_explicit_document_is_a_copy() -> None:
    driver = N6700()
    driver.import_driver_configuration(_changed(driver), apply=True)
    before = copy.deepcopy(driver.get_driver_configuration())
    explicit = driver.get_driver_configuration(scope="explicit")
    explicit["driver"]["driver_name"] = "x"
    explicit["settings"]["device"]["supported_manufacturers"].append("x")
    assert driver.get_driver_configuration() == before


@pytest.mark.parametrize("scope", ["", "Explicit", "all", None, []])
def test_unknown_scope_is_rejected(tmp_path: Path, scope: Any) -> None:
    driver = N6700()
    with pytest.raises(DriverConfigurationError, match="scope") as caught:
        driver.get_driver_configuration(scope=scope)
    assert caught.value.code == "LPDS-CFG-006"
    destination = tmp_path / "out.json"
    with pytest.raises(DriverConfigurationError, match="scope"):
        driver.export_driver_configuration(destination, scope=scope)
    assert not destination.exists()
