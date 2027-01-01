"""Real loopback SCPI socket tests; no physical instrument or HIL."""
from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from keysight_n6700.driver import N6700
from keysight_n6700.sim_server import (
    SimulatorServerConfig,
    SimulatorServerError,
    SimulatorTCPServer,
)


@contextmanager
def running_server() -> Iterator[SimulatorTCPServer]:
    server = SimulatorTCPServer(SimulatorServerConfig(port=0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def connect(port: int) -> socket.socket:
    result = socket.create_connection(("127.0.0.1", port), timeout=2)
    result.settimeout(2)
    return result


def wait_for_session_end(server: SimulatorTCPServer) -> None:
    """Wait until the server has ended the session of a client that just closed.

    It does so on its own thread; until then a new client is refused as busy.
    """
    assert server.owner_lock.acquire(timeout=2), "the previous session did not end"
    server.owner_lock.release()


def test_virtual_only_identity_banner_requires_no_client_request_or_credentials() -> None:
    with running_server() as server:
        identity_host, identity_port = server.identity_server.server_address
        # Connect and only read: a mistaken real instrument at this address
        # receives no SCPI instruction, IDN query or any user-controlled bytes.
        with socket.create_connection((identity_host, identity_port), timeout=2) as sock:
            sock.settimeout(2)
            banner = sock.recv(1024)
        assert banner.endswith(b"\n")
        identity = json.loads(banner)
        assert identity["service"] == "PST-N6700-VIRTUAL/1"
        assert identity["instance_id"] == "SIM-n6700c-virtual-v1"
        assert identity["origin"] == "SIMULATED"
        assert len(identity["topology_sha256"]) == 64
        assert identity["scpi_port"] == server.server_address[1]


def test_identity_port_range_checked_before_service_bind() -> None:
    with pytest.raises(SimulatorServerError, match="explicit identity_port"):
        SimulatorServerConfig(port=65535)
    with pytest.raises(SimulatorServerError, match="identity_port"):
        SimulatorServerConfig(identity_port=-1)


def test_exact_model_inventory_over_real_tcp_connection() -> None:
    with running_server() as server, connect(server.server_address[1]) as sock, sock.makefile("rb") as response:
        sock.sendall(b"*IDN?\r\nSYST:CHAN:COUN?\nSYST:CHAN:MOD? (@1:2)\n")
        assert b",N6700C," in response.readline()
        assert response.readline() == b"2\n"
        assert response.readline() == b"N6775A,N6791A\n"


def test_tcp_fragmented_compound_query_and_stateful_disconnect() -> None:
    with running_server() as server:
        port = server.server_address[1]
        with connect(port) as sock, sock.makefile("rb") as response:
            sock.sendall(b"OUTP ON,(@1)\n")
            sock.sendall(b"VOLT 12,(@1)\n")
            sock.sendall(b"OUTP? (@1);:VOLT? (@1);:STAT:QUES:COND? (@1);")
            sock.sendall(b":STAT:QUES:COND? (@2);:SYST:ERR?\n")
            assert response.readline() == b'1;12.0;0;0;0,"No error"\n'
        wait_for_session_end(server)
        with connect(port) as second, second.makefile("rb") as response:
            second.sendall(b"OUTP? (@1)\n")
            assert response.readline() == b"0\n"


def test_second_simultaneous_writer_is_refused() -> None:
    with running_server() as server:
        port = server.server_address[1]
        with connect(port) as owner, owner.makefile("rb") as primary:
            owner.sendall(b"*IDN?\n")
            assert b"N6700C" in primary.readline()
            with connect(port) as second, second.makefile("rb") as denied:
                assert b"Simulator busy" in denied.readline()
            owner.sendall(b"OUTP? (@1)\n")
            assert primary.readline() == b"0\n"


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.0.55", "localhost", "::1"])  # noqa: S104
def test_service_refuses_nonliteral_ipv4_loopback(host: str) -> None:
    with pytest.raises(SimulatorServerError, match=r"private-LAN|RFC1918"):
        SimulatorServerConfig(host=host)


@pytest.mark.parametrize("host", [
    "10.12.0.5", "172.20.1.3", "192.168.0.55",
])
def test_private_lan_explicit_opt_in_has_no_client_credentials(host: str) -> None:
    # Pure configuration: no network device or live LAN listener is contacted.
    settings = SimulatorServerConfig(host=host, port=5025, allow_private_lan=True)
    assert settings.host == host
    assert settings.allow_private_lan is True
    assert not hasattr(settings, "user")
    assert not hasattr(settings, "pin")
    assert not hasattr(settings, "client_token")


@pytest.mark.parametrize("host", [
    "0.0.0.0", "8.8.8.8", "169.254.0.1", "100.64.0.1",  # noqa: S104
    "203.0.113.10", "127.0.0.2", "::1", "localhost",
])
def test_private_lan_opt_in_never_allows_public_or_wildcard_bind(host: str) -> None:
    with pytest.raises(SimulatorServerError, match=r"RFC1918|private-LAN"):
        SimulatorServerConfig(host=host, allow_private_lan=True)


def test_private_lan_requires_explicit_opt_in_and_strict_type() -> None:
    with pytest.raises(SimulatorServerError, match="private-LAN"):
        SimulatorServerConfig(host="192.168.0.55")
    with pytest.raises(SimulatorServerError, match="boolean"):
        SimulatorServerConfig(allow_private_lan=1)  # type: ignore[arg-type]


def test_invalid_messages_fail_closed_and_cannot_exceed_buffer() -> None:
    with running_server() as server:
        port = server.server_address[1]
        with connect(port) as sock, sock.makefile("rb") as response:
            sock.sendall(b"BOGUS?\nSYST:ERR?\n")
            assert response.readline() == b"\n"
            assert b"-113" in response.readline()
        wait_for_session_end(server)
        with connect(port) as sock, sock.makefile("rb") as response:
            sock.sendall(b"X" * 65537)
            assert b"too long" in response.readline()


def test_definite_length_binary_reply_is_byte_preserving() -> None:
    with running_server() as server:
        st = server.instrument.channels[2]
        st.acquisition_state = "complete"
        st.acquisition_generation = 1
        st.completed_generation = 1
        st.sweep_points = 2
        st.voltage = 3.0
        server.instrument.array_format = "REAL"
        with connect(server.server_address[1]) as sock, sock.makefile("rb") as response:
            sock.sendall(b"FETC:ARR:VOLT? (@2)\n")
            payload = response.readline()
            assert payload.startswith(b"#18")
            assert payload.endswith(b"\n")
            assert len(payload) == 12  # 2 REAL32 samples + 3-block header + LF


def test_normal_driver_connects_and_discovers_over_tcp() -> None:
    with running_server() as server:
        driver = N6700.connect_ethernet("127.0.0.1", port=server.server_address[1])
        try:
            modules = driver.discover_modules()
            assert modules[1].model == "N6775A"
            assert modules[2].model == "N6791A"
            assert driver.get_output_state(1) is False
        finally:
            driver.disconnect_all()


def test_port_in_use_raises_bind_error_not_attribute_error() -> None:
    first = SimulatorTCPServer(SimulatorServerConfig(port=0, identity_port=0))
    try:
        port = first.server_address[1]
        with pytest.raises(OSError):
            SimulatorTCPServer(SimulatorServerConfig(port=port, identity_port=0))
    finally:
        first.server_close()
