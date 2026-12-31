"""Issue #139: ``*TST?`` resets and the sweep default is 1024 points.

Programmer's Reference (``Keysight_documents/N6775A.pdf.md``): "*TST? also forces
an *RST command"; "1024 data points at 20.48 microsecond intervals".
"""

from __future__ import annotations

import pytest

from keysight_n6700.simulator import SimN6700Instrument


@pytest.fixture
def sim() -> SimN6700Instrument:
    return SimN6700Instrument(models={1: "N6762A", 2: "N6791A"})


def _ask(sim: SimN6700Instrument, command: str) -> str:
    reply = sim.execute(command)
    assert isinstance(reply, str)
    return reply


def test_self_test_resets_the_outputs_and_settings(sim: SimN6700Instrument) -> None:
    default = _ask(sim, "VOLT? (@1)")
    sim.execute("VOLT 5,(@1)")
    sim.execute("OUTP ON,(@1)")
    assert _ask(sim, "OUTP? (@1)") == "1"
    assert _ask(sim, "*TST?").startswith("0")
    assert _ask(sim, "OUTP? (@1)") == "0"
    assert _ask(sim, "VOLT? (@1)") == default


def test_sweep_defaults_to_1024_points(sim: SimN6700Instrument) -> None:
    assert int(_ask(sim, "SENS:SWE:POIN? (@2)")) == 1024
    assert float(_ask(sim, "SENS:SWE:TINT? (@2)")) == pytest.approx(20.48e-6)
    sim.execute("SENS:SWE:POIN 16,(@2)")
    sim.execute("*RST")
    assert int(_ask(sim, "SENS:SWE:POIN? (@2)")) == 1024
