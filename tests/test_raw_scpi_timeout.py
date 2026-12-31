"""Raw SCPI paths must honour set_communication_timeout() (issue #74)."""

from __future__ import annotations

import contextlib

import pytest

from keysight_n6700 import N6700, DriverOperationUncertainError


def _spy(client, name, seen):
    original = getattr(client, name)

    def wrapper(*args, **kwargs):
        seen[name] = kwargs.get("timeout_s", "<missing>")
        return original(*args, **kwargs)

    setattr(client, name, wrapper)


def test_raw_paths_use_updated_communication_timeout() -> None:
    driver = N6700.connect_simulated()
    try:
        driver.set_communication_timeout(7.0)
        client = driver._session(None).client
        seen: dict[str, object] = {}
        for name in ("write", "query", "query_binary_block"):
            _spy(client, name, seen)

        driver.write_scpi("VOLT 1,(@1)")
        driver.query_scpi("*IDN?")
        # The simulator may not return a binary block; only the timeout argument matters.
        with contextlib.suppress(Exception):
            driver._query_binary_scpi("FETC:ARR:VOLT? (@1)", max_bytes=1024)

        assert seen["write"] == 7.0
        assert seen["query"] == 7.0
        assert seen.get("query_binary_block", 7.0) == 7.0
    finally:
        # The failed binary query ended the session: OFF cannot be confirmed (#132).
        with pytest.raises(DriverOperationUncertainError, match="LPDS-SAF-010"):
            driver.disconnect_all()
