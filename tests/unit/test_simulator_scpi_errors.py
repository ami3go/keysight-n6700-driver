"""Issue #72: bad SCPI queues a SCPI error, never a Python exception, and changes nothing."""

from __future__ import annotations

import copy
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from keysight_n6700 import N6700
from keysight_n6700.sim_coupling import ChannelSnapshot, CoupledMeasurement
from keysight_n6700.sim_server import SimulatorServerConfig, SimulatorTCPServer
from keysight_n6700.simulator import SimN6700Instrument

MODELS = {1: "N6775A", 2: "N6791A"}


def sim(mainframe: str = "N6700C") -> SimN6700Instrument:
    return SimN6700Instrument(models=dict(MODELS), mainframe_model=mainframe)


def state(instrument: SimN6700Instrument) -> dict[str, Any]:
    """Everything a command can program, without the error queue."""
    skipped = {"errors", "_coupling", "_dynamic_coupling", "_last_snapshots"}
    return copy.deepcopy({k: v for k, v in vars(instrument).items() if k not in skipped})


def codes(instrument: SimN6700Instrument) -> list[int]:
    return [code for code, _ in instrument.errors]


# --- uninstalled channels ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "VOLT 5,(@3)",
        "VOLT 5,(@9)",
        "VOLT 5,(@0)",
        "VOLT 5,(@1,3)",
        "VOLT 5,(@1:999999999999)",
        "OUTP ON,(@1:3)",
        "OUTP ON,(@2,4)",
        "INIT:ACQ (@1:3)",
        "INIT:TRAN (@1:3)",
        "ABOR:TRAN (@3)",
        "ARB:COUN 2,(@3)",
        "SENS:SWE:POIN 10,(@1:3)",
        # An earlier or later valid unit must not be applied either.
        "VOLT 5,(@1);:OUTP ON,(@3)",
        "OUTP ON,(@3);:VOLT 5,(@1)",
        "*RST;OUTP ON,(@1:3)",
    ],
)
def test_uninstalled_channel_queues_222_and_changes_nothing(command: str) -> None:
    instrument = sim()
    instrument.execute("VOLT 3,(@1);:OUTP ON,(@2)")
    before = state(instrument)
    assert instrument.execute(command) is None
    assert codes(instrument) == [-222]
    assert state(instrument) == before


@pytest.mark.parametrize("command", ["MEAS:VOLT? (@4)", "MEAS:VOLT? (@1:3)", "VOLT? (@9)", "SYST:CHAN:MOD? (@1:4)"])
def test_query_of_an_uninstalled_channel_gets_an_empty_reply(command: str) -> None:
    instrument = sim()
    assert instrument.execute(command) == ""
    assert codes(instrument) == [-222]


@pytest.mark.parametrize(
    "channels", ["(@x)", "(@2:1)", "(@1,)", "(@1:2:3)", "(@3", "(@)", "(@  )"]
)
def test_malformed_channel_list_is_a_syntax_error(channels: str) -> None:
    instrument = sim()
    before = state(instrument)
    assert instrument.execute(f"OUTP ON,{channels}") is None
    assert codes(instrument) == [-102]
    assert state(instrument) == before


def test_omitted_channel_list_still_defaults_to_channel_one() -> None:
    instrument = sim()
    instrument.execute("OUTP ON")
    assert instrument.execute("OUTP? (@1:2)") == "1,0"
    assert codes(instrument) == []


def test_unclosed_query_channel_list_rejects_the_whole_message() -> None:
    instrument = sim()
    before = state(instrument)
    assert instrument.execute("OUTP ON,(@2);:OUTP? (@1") == ""
    assert codes(instrument) == [-102]
    assert state(instrument) == before


def test_rejected_message_still_answers_its_error_query() -> None:
    instrument = sim()
    reply = instrument.execute("OUTP ON,(@1:3);:MEAS:VOLT? (@1);:SYST:ERR?")
    assert isinstance(reply, str)
    assert reply.startswith(';-222,"')
    assert not instrument.channels[1].enabled
    assert instrument.errors == []


def test_error_queue_survives_a_rejected_message() -> None:
    instrument = sim()
    instrument.execute("BOGUS")
    instrument.execute("*CLS;OUTP ON,(@3)")
    assert codes(instrument) == [-113, -222]


def test_n6700c_global_arb_trigger_still_refuses_any_channel_list_with_108() -> None:
    instrument = sim()
    instrument.execute("TRIG:ARB:SOUR BUS,(@3)")
    assert codes(instrument) == [-108]


# --- parameters -------------------------------------------------------------------------------

_PARAMETER_COMMANDS = [
    "ARB:COUN", "ARB:FUNC:TYPE", "ARB:FUNC:SHAP", "ARB:TERM:LAST", "ARB:SEQ:COUN",
    "ARB:SEQ:STEP:FUNC:SHAP", "ARB:SEQ:STEP:PAC", "ARB:SEQ:STEP:COUN", "ARB:SEQ:STEP:VOLT:PULS:TOP",
    "ARB:VOLT:UDEF:LEV", "LIST:VOLT", "LIST:COUN", "LIST:STEP", "LIST:TERM:LAST",
    "VOLT:LIM", "VOLT:INH:VON", "VOLT:SLEW", "VOLT:SLEW:MAX", "VOLT:MODE", "VOLT:TRIG", "STEP:TOUT",
    "TRIG:TRAN:SOUR", "TRIG:ARB:SOUR", "INIT:CONT:TRAN", "STAT:OPER:PTR",
    "SENS:FUNC:VOLT", "SENS:SWE:POIN", "SENS:SWE:OFFS:POIN", "SENS:SWE:TINT", "SENS:SWE:TINT:RES",
    "TRIG:ACQ:SOUR", "TRIG:ACQ:VOLT", "TRIG:ACQ:VOLT:SLOP",
]


@pytest.mark.parametrize("suffix", ["", " (@1)"])
@pytest.mark.parametrize("command", _PARAMETER_COMMANDS)
def test_missing_parameter_queues_109_and_changes_nothing(command: str, suffix: str) -> None:
    instrument = sim("N6705C")
    before = state(instrument)
    assert instrument.execute(command + suffix) is None
    assert codes(instrument) == [-109]
    assert state(instrument) == before


@pytest.mark.parametrize("command", ["ARB:SEQ:STEP:PAC TRIG", "ARB:SEQ:STEP:FUNC:SHAP PULS", "ARB:SEQ:STEP:VOLT:PULS:TOP 1"])
def test_missing_sequence_step_index_queues_109(command: str) -> None:
    instrument = sim()
    before = state(instrument)
    assert instrument.execute(command) is None
    assert codes(instrument) == [-109]
    assert state(instrument) == before


def test_missing_parameter_in_a_query_gets_an_empty_reply() -> None:
    instrument = sim()
    assert instrument.execute("ARB:SEQ:STEP:PAC?") == ""
    assert codes(instrument) == [-109]


@pytest.mark.parametrize("command", ["OUTP", "VOLT", "VOLT (@1)", "CURR:LIM", "FORM", "FORM:BORD"])
def test_existing_error_for_a_missing_parameter_is_kept(command: str) -> None:
    instrument = sim()
    before = state(instrument)
    instrument.execute(command)
    assert len(instrument.errors) == 1 and instrument.errors[0][0] in {-222, -113}
    assert state(instrument) == before


def test_missing_parameter_rolls_back_the_earlier_units_of_the_message() -> None:
    instrument = sim()
    instrument.execute("ARB:SEQ:STEP:FUNC:SHAP PULS,0,(@1)")
    before = state(instrument)
    held = instrument.channels[1]  # callers keep references to the state objects
    instrument.execute(
        "OUTP ON,(@1);:ARB:VOLT:UDEF:LEV 1,2,(@1);:ARB:SEQ:STEP:FUNC:SHAP SIN,1,(@1);"
        ":ARB:SEQ:STEP:VOLT:PULS:TOP 4,0,(@1);:FORM REAL;:ARB:COUN"
    )
    assert codes(instrument) == [-109]
    assert state(instrument) == before
    assert instrument.channels[1] is held


@pytest.mark.parametrize(
    "command",
    ["ARB:COUN abc", "ARB:COUN nan", "SENS:SWE:POIN inf", "SENS:SWE:TINT inf", "VOLT:LIM abc", "VOLT:SLEW abc",
     "VOLT:TRIG abc", "STAT:OPER:PTR abc", "ARB:VOLT:UDEF:LEV 1,abc", "ARB:SEQ:STEP:PAC TRIG,abc", "LIST:COUN abc"],
)
def test_unparsable_number_queues_222(command: str) -> None:
    instrument = sim()
    before = state(instrument)
    assert instrument.execute(command) is None
    assert codes(instrument) == [-222]
    assert state(instrument) == before


@pytest.mark.parametrize("message", [":", "VOLT 5,(@1);:"])
def test_lone_colon_is_a_syntax_error(message: str) -> None:
    instrument = sim()
    assert instrument.execute(message) is None
    assert codes(instrument) == [-102]
    assert instrument.channels[1].voltage == 0.0


# --- catch-all --------------------------------------------------------------------------------


def _break(instrument: SimN6700Instrument, monkeypatch: pytest.MonkeyPatch) -> None:
    original = instrument._execute_one

    def broken(command: str) -> str | bytes | None:
        if command.startswith("BUG"):
            instrument.channels[1].enabled = True
            raise KeyError('quoted "text"\nΩ')
        return original(command)

    monkeypatch.setattr(instrument, "_execute_one", broken)


def test_simulator_bug_becomes_a_200_error(monkeypatch, caplog) -> None:
    instrument = sim()
    _break(instrument, monkeypatch)
    assert instrument.execute("BUG 1") is None
    assert instrument.execute("BUG?") == ""
    assert not instrument.channels[1].enabled
    assert codes(instrument) == [-200, -200]
    reply = instrument.execute("SYST:ERR?")
    assert isinstance(reply, str)
    assert reply.isascii() and "\n" not in reply and reply.count('"') == 2
    assert "KeyError" in caplog.text  # the bug stays visible to simulator developers


def test_failing_coupling_callback_cannot_escape_execute() -> None:
    class Broken:
        source_channel, load_channel = 1, 2
        fail = False

        def measure(self, source: ChannelSnapshot, load: ChannelSnapshot) -> CoupledMeasurement:
            raise RuntimeError("measure bug")

        def state_changed(self, source: ChannelSnapshot, load: ChannelSnapshot) -> None:
            if self.fail:
                raise RuntimeError("callback bug")

        def acquisition_arm(self, config: Any) -> None: ...
        def acquisition_trigger(self, channel: int) -> None: ...
        def acquisition_abort(self, channel: int) -> None: ...
        def acquisition_state(self, channel: int) -> str: return "idle"
        def acquisition_fetch(self, channel: int, quantity: str) -> tuple[float, ...]: return ()

    instrument, coupling = sim(), Broken()
    instrument.set_coupling(coupling)
    assert instrument.execute("MEAS:VOLT? (@1)") == ""
    coupling.fail = True
    assert instrument.execute("OUTP ON,(@1)") is None
    assert codes(instrument) == [-200, -200]
    assert not instrument.channels[1].enabled


# --- in-process driver session ----------------------------------------------------------------


def test_bad_raw_command_does_not_fault_the_simulated_session() -> None:
    with N6700.connect_simulated(models=dict(MODELS), mainframe_model="N6700C") as driver:
        for command, code in (("OUTP ON,(@1:3)", -222), ("ARB:COUN", -109)):
            driver.write_scpi(command)
            assert [error.code for error in driver.drain_errors()] == [code]
        assert driver.query_scpi("OUTP? (@1:2)").strip() == "0,0"


# --- models validation ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "models",
    [
        {1: "N6751A", 3: "N6791A"},
        {2: "N6751A"},
        {0: "N6751A", 1: "N6751A"},
        dict.fromkeys(range(1, 6), "N6751A"),
        {"1": "N6751A"},
        {True: "N6751A"},
        {1.0: "N6751A"},
    ],
)
def test_invalid_models_map_is_rejected_at_construction(models: Any) -> None:
    with pytest.raises(ValueError, match=r"models.*1\.\.N"):
        SimN6700Instrument(models=models)
    with pytest.raises(ValueError, match=r"models.*1\.\.N"):
        N6700.connect_simulated(models=models)


def test_models_order_does_not_matter() -> None:
    instrument = SimN6700Instrument(models={2: "N6791A", 1: "N6775A"})
    assert list(instrument.channels) == [1, 2]
    assert instrument.execute("SYST:CHAN:COUN?") == "2"


# --- TCP --------------------------------------------------------------------------------------


@contextmanager
def client(instrument: SimN6700Instrument | None = None) -> Iterator[tuple[SimulatorTCPServer, socket.socket, Any]]:
    server = SimulatorTCPServer(SimulatorServerConfig(port=0), instrument=instrument)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=2) as sock:
            sock.settimeout(2)
            with sock.makefile("rb") as response:
                yield server, sock, response
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_tcp_client_survives_an_uninstalled_channel() -> None:
    with client() as (_, sock, response):
        sock.sendall(b"OUTP ON,(@1:3)\nSYST:ERR?\n")
        assert response.readline().startswith(b'-222,"')
        sock.sendall(b"OUTP? (@1:2)\nMEAS:VOLT? (@4)\nARB:COUN\nSYST:ERR?\nSYST:ERR?\n*OPC?\n")
        assert response.readline() == b"0,0\n"
        assert response.readline() == b"\n"
        assert response.readline().startswith(b'-222,"')
        assert response.readline().startswith(b'-109,"')
        assert response.readline() == b"1\n"


def test_tcp_client_survives_a_bug_that_escapes_execute(monkeypatch) -> None:
    instrument = sim()
    original = instrument.execute

    def execute(message: str) -> str | bytes | None:
        if message.startswith("BUG"):
            raise RuntimeError("escaped")
        # A non-ASCII reply cannot be encoded for the wire.
        return "Ω" if message == "OHM?" else original(message)

    monkeypatch.setattr(instrument, "execute", execute)
    with client(instrument) as (_, sock, response):
        sock.sendall(b"BUG 1\nBUG? 1\nOHM?\nSYST:ERR?\nSYST:ERR?\nSYST:ERR?\nSYST:ERR?\n")
        # One empty reply per failed query, none for the failed write.
        assert response.readline() == b"\n"
        assert response.readline() == b"\n"
        for _ in range(3):
            assert response.readline().startswith(b'-200,"')
        assert response.readline() == b'0,"No error"\n'
