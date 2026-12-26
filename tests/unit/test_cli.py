"""n6700ctl changes only the channels the user targeted (#65)."""

from __future__ import annotations

from typing import Any

import pytest

from keysight_n6700 import N6700, DriverMalformedResponseError
from keysight_n6700 import driver as driver_module
from keysight_n6700.cli import main
from keysight_n6700.simulator import build_simulated_transport

READ_ONLY_COMMANDS = ["idn", "discover", "measure", "errors", "capabilities"]
LINKS = [["--sim"], ["--ethernet", "192.0.2.10"], ["--resource", "SIM::INSTR"]]


class Bench:
    """A simulated mainframe that is already powering DUTs and outlives the CLI session."""

    def __init__(self) -> None:
        self.transport: Any = build_simulated_transport()
        self.commands: list[str] = []
        self.connections = 0
        instrument = self.transport.instrument
        for state in instrument.channels.values():
            state.enabled = True
        execute = instrument.execute

        def record(command: str) -> Any:
            self.commands.append(command)
            return execute(command)

        instrument.execute = record

    def open(self, *_args: Any, **_kwargs: Any) -> Any:
        self.connections += 1
        return self.transport

    @property
    def on(self) -> list[int]:
        return [number for number, state in self.transport.instrument.channels.items() if state.enabled]

    @property
    def off_commands(self) -> list[str]:
        return [command for command in self.commands if command.upper().startswith(("OUTP OFF", "OUTP 0", "INP OFF"))]


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Bench:
    result = Bench()
    for name in ("build_simulated_transport", "TcpTransport", "VisaTransport"):
        monkeypatch.setattr(driver_module, name, result.open)
    return result


@pytest.fixture
def broken_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: N6700, alias: str | None = None) -> Any:
        raise DriverMalformedResponseError("injected discovery failure")

    monkeypatch.setattr(N6700, "discover_modules", fail)


@pytest.mark.parametrize("link", LINKS, ids=lambda link: link[0])
def test_output_off_switches_off_only_the_requested_channel(bench: Bench, link: list[str]) -> None:
    assert main([*link, "output-off", "--channels", "1"]) == 0
    assert bench.on == [2, 3, 4]
    assert len(bench.off_commands) == 1


def test_output_off_accepts_a_channel_list(bench: Bench) -> None:
    assert main(["--sim", "output-off", "--channels", "1,4"]) == 0
    assert bench.on == [2, 3]


@pytest.mark.parametrize("command", READ_ONLY_COMMANDS)
def test_read_only_commands_leave_every_output_on(bench: Bench, command: str) -> None:
    assert main(["--sim", command]) == 0
    assert bench.on == [1, 2, 3, 4]
    assert bench.off_commands == []


@pytest.mark.parametrize("link", LINKS, ids=lambda link: link[0])
@pytest.mark.parametrize("command", [*([name] for name in READ_ONLY_COMMANDS), ["output-off", "--channels", "1"]], ids=lambda c: c[0])
def test_a_failed_connect_leaves_every_output_on(
    bench: Bench, broken_discovery: None, link: list[str], command: list[str]
) -> None:
    with pytest.raises(DriverMalformedResponseError, match="injected discovery failure"):
        main([*link, *command])
    assert bench.connections == 1
    assert bench.on == [1, 2, 3, 4]
    assert bench.off_commands == []


@pytest.mark.parametrize("command", [["shutdown-all"], ["output-off"], ["output-off", "--channels", "ALL"]])
def test_commands_that_target_everything_switch_everything_off(bench: Bench, command: list[str]) -> None:
    assert main(["--sim", *command]) == 0
    assert bench.on == []


@pytest.mark.parametrize("command", [["shutdown-all"], ["output-off"]], ids=lambda c: c[0])
def test_commands_that_target_everything_keep_the_shutdown_when_connect_fails(
    bench: Bench, broken_discovery: None, command: list[str]
) -> None:
    with pytest.raises(DriverMalformedResponseError):
        main(["--sim", *command])
    assert bench.on == []


def test_output_off_reports_a_channel_that_is_not_installed(bench: Bench, capsys: pytest.CaptureFixture[str]) -> None:
    """The exit shutdown used to hide this; a skipped OFF must not look like success."""
    assert main(["--sim", "output-off", "--channels", "1,7"]) == 2
    assert "channel 7" in capsys.readouterr().err
    assert bench.on == [2, 3, 4]


@pytest.mark.parametrize("text", ["", ",", "one"])
def test_output_off_refuses_a_bad_channel_list_before_connecting(bench: Bench, text: str) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--sim", "output-off", "--channels", text])
    assert caught.value.code == 2
    assert bench.connections == 0


def test_library_users_keep_the_shutdown_on_exit(bench: Bench) -> None:
    with N6700.connect_simulated():
        assert bench.on == [1, 2, 3, 4]
    assert bench.on == []
