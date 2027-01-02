"""A reply that no query asked for must never answer the next query (loopback only)."""

from __future__ import annotations

import socketserver
import threading
import time
from collections.abc import Iterator

import pytest

from keysight_n6700 import N6700, DriverError
from keysight_n6700.simulator import SimN6700Instrument


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.instrument = SimN6700Instrument(models={1: "N6775A"}, mainframe_model="N6700C")
        self.commands: list[str] = []
        self.surplus = b""
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(socketserver.StreamRequestHandler):
    server: _Server

    def handle(self) -> None:
        for raw in self.rfile:
            command = raw.decode().strip()
            self.server.commands.append(command)
            reply = self.server.instrument.execute(command)
            if reply is not None:
                data = reply if isinstance(reply, bytes) else reply.encode() + b"\n"
                if command.startswith("MEAS:VOLT?"):
                    data, self.server.surplus = data + self.server.surplus, b""
                self.wfile.write(data)


@pytest.fixture
def server() -> Iterator[_Server]:
    with _Server() as running:
        threading.Thread(
            target=running.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()
        yield running
        running.shutdown()


@pytest.fixture
def driver(server: _Server) -> Iterator[N6700]:
    session = N6700.connect_ethernet("127.0.0.1", port=server.server_address[1], timeout_s=1.0)
    session.discover_modules()
    session.set_auto_shutdown_on_disconnect(False)
    yield session
    session.disconnect()


@pytest.mark.parametrize("surplus", [b"9.99\n", b"9"])
def test_a_surplus_reply_faults_the_session_before_the_next_query(
    server: _Server, driver: N6700, surplus: bytes
) -> None:
    server.surplus = surplus
    driver.measure_dc_voltage(1)
    time.sleep(0.05)
    sent = len(server.commands)
    for _ in range(2):
        with pytest.raises(DriverError):
            driver.measure_dc_voltage(1)
    assert server.commands[sent:] == []


def test_an_output_off_still_goes_out_over_a_surplus_reply(server: _Server, driver: N6700) -> None:
    driver.set_dc_voltage(5.0, 1)
    driver.enable_output(1)
    server.surplus = b"9.99\n"
    driver.measure_dc_voltage(1)
    time.sleep(0.05)
    with pytest.raises(DriverError):
        driver.disable_output(1)
    assert server.instrument.channels[1].enabled is False


def test_normal_queries_are_not_affected(server: _Server, driver: N6700) -> None:
    for _ in range(50):
        driver.measure_dc_voltage(1)
