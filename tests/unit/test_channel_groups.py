"""Paralleled output groups (SYST:GRO) and the real channel set (issue #73).

What the N6705 Programmer's Reference (Keysight_documents/N6775A.pdf.md)
documents, and what these tests rely on:

* ``SYST:GRO:CAT?`` lists every channel, grouped ones together in one quoted
  entry: ``"1","2","3","4"`` with nothing grouped, ``"1,2","3,4"`` with 1+2 and
  3+4 grouped (L14677-14697).
* A group is addressed through the LOWEST channel in it (L14711-14713); a
  command sent to another member is refused with +312 (L16937-16938).
* Group definitions take effect only after a reboot (L14723-14724).

The manuals do not say whether ``SYST:CHAN:COUN?`` counts physical channels or
groups once outputs are grouped, so the simulator can do either and the driver
must work with both.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from scpi_driver_core.tracing.observer import RecordingTraceObserver

from keysight_n6700 import N6700, DriverArgumentValueError, DriverError, DriverTimeoutError
from keysight_n6700.arb_hil import _preflight_outputs
from keysight_n6700.channel import ElectronicLoadChannel
from keysight_n6700.simulator import SimN6700Instrument

FOUR_SUPPLIES = {1: "N6751A", 2: "N6751A", 3: "N6751A", 4: "N6751A"}
COUNT_MODES = ("physical", "groups")


def _sim(driver: N6700, alias: str | None = None) -> SimN6700Instrument:
    transport = driver._session(alias).transport
    return getattr(transport, "instrument", None) or transport._inner.instrument


def _tx(observer: RecordingTraceObserver) -> list[str]:
    return [
        event.data.decode().strip()
        for event in observer.events
        if event.direction.value == "tx"
    ]


def _grouped(
    groups: list[tuple[int, ...]],
    count_mode: str = "physical",
    models: dict[int, str] | None = None,
    **options: object,
) -> N6700:
    return N6700.connect_simulated(
        models=dict(models or FOUR_SUPPLIES),
        channel_groups=groups,
        grouped_channel_count=count_mode,
        **options,
    )


# --- simulator --------------------------------------------------------------------------------


def test_simulator_catalog_lists_every_channel_when_nothing_is_grouped() -> None:
    sim = SimN6700Instrument(dict(FOUR_SUPPLIES))
    assert sim.execute("SYST:GRO:CAT?") == '"1","2","3","4"'
    assert sim.execute("SYST:CHAN:COUN?") == "4"
    assert sim.errors == []


@pytest.mark.parametrize(
    ("groups", "catalog", "groups_count"),
    [
        ([(1, 2), (3, 4)], '"1,2","3,4"', "2"),
        ([(1, 2, 3)], '"1,2,3","4"', "2"),
        ([(2, 3, 4)], '"1","2,3,4"', "2"),
        ([(1, 4)], '"1,4","2","3"', "3"),
    ],
)
def test_simulator_catalog_and_count_for_power_on_groups(groups, catalog, groups_count) -> None:
    physical = SimN6700Instrument(dict(FOUR_SUPPLIES), channel_groups=groups)
    assert physical.execute("SYST:GRO:CAT?") == catalog
    assert physical.execute("SYST:CHAN:COUN?") == "4"
    by_group = SimN6700Instrument(
        dict(FOUR_SUPPLIES), channel_groups=groups, grouped_channel_count="groups"
    )
    assert by_group.execute("SYST:GRO:CAT?") == catalog
    assert by_group.execute("SYST:CHAN:COUN?") == groups_count


def test_simulator_refuses_a_command_to_a_group_member_with_312() -> None:
    sim = SimN6700Instrument(dict(FOUR_SUPPLIES), channel_groups=[(1, 2), (3, 4)])
    assert sim.execute("OUTP ON,(@2)") is None
    assert [code for code, _ in sim.errors] == [312]
    assert not any(state.enabled for state in sim.channels.values())
    sim.errors.clear()
    # A range that spans a member is refused as a whole, like an uninstalled channel.
    assert sim.execute("OUTP ON,(@1:3)") is None
    assert [code for code, _ in sim.errors] == [312]
    assert not any(state.enabled for state in sim.channels.values())
    sim.errors.clear()
    assert sim.execute("OUTP? (@4)") == ""
    assert [code for code, _ in sim.errors] == [312]


def test_simulator_group_master_drives_the_whole_group() -> None:
    sim = SimN6700Instrument(dict(FOUR_SUPPLIES), channel_groups=[(1, 2), (3, 4)])
    sim.execute("OUTP ON,(@1,3)")
    assert sim.errors == []
    assert [sim.channels[n].enabled for n in (1, 2, 3, 4)] == [True, True, True, True]
    assert sim.execute("OUTP? (@1,3)") == "1,1"
    sim.execute("OUTP OFF,(@3)")
    assert [sim.channels[n].enabled for n in (1, 2, 3, 4)] == [True, True, False, False]


def test_simulator_define_delete_take_effect_only_after_reboot() -> None:
    sim = SimN6700Instrument(dict(FOUR_SUPPLIES))
    sim.execute("SYST:GRO:DEF (@1,2)")
    sim.execute("SYST:GRO:DEF (@3:4)")
    assert sim.errors == []
    assert sim.execute("SYST:GRO:CAT?") == '"1,2","3,4"'
    # Not rebooted yet: every channel still works on its own.
    sim.execute("OUTP ON,(@2)")
    assert sim.errors == []
    assert sim.channels[2].enabled is True
    sim.execute("SYST:REB")
    assert not any(state.enabled for state in sim.channels.values())
    sim.execute("OUTP ON,(@2)")
    assert [code for code, _ in sim.errors] == [312]
    sim.errors.clear()
    sim.execute("SYST:GRO:DEL 4")
    assert sim.execute("SYST:GRO:CAT?") == '"1,2","3","4"'
    sim.execute("SYST:GRO:DEL:ALL")
    assert sim.execute("SYST:GRO:CAT?") == '"1","2","3","4"'
    assert sim.errors == []
    sim.execute("SYSTEM:REBOOT")
    sim.execute("OUTP ON,(@2)")
    assert sim.errors == []


@pytest.mark.parametrize(
    ("models", "command", "code"),
    [
        ({1: "N6751A", 2: "N6752A"}, "SYST:GRO:DEF (@1,2)", 311),
        ({1: "N6751A", 2: "N6751A"}, "SYST:GRO:DEF (@1)", -222),
        ({1: "N6781A", 2: "N6781A"}, "SYST:GRO:DEF (@1,2)", 310),
    ],
)
def test_simulator_rejects_invalid_group_definitions(models, command, code) -> None:
    sim = SimN6700Instrument(models)
    sim.execute(command)
    assert [item for item, _ in sim.errors] == [code]
    assert sim.execute("SYST:GRO:CAT?") == ",".join(f'"{n}"' for n in models)


def test_simulator_rejects_invalid_power_on_groups() -> None:
    with pytest.raises(ValueError):
        SimN6700Instrument({1: "N6751A", 2: "N6752A"}, channel_groups=[(1, 2)])
    with pytest.raises(ValueError):
        SimN6700Instrument(dict(FOUR_SUPPLIES), channel_groups=[(1, 2), (2, 3)])
    with pytest.raises(ValueError):
        SimN6700Instrument(dict(FOUR_SUPPLIES), grouped_channel_count="slots")


# --- safety shutdown --------------------------------------------------------------------------


@pytest.mark.parametrize("count_mode", COUNT_MODES)
def test_grouped_shutdown_turns_off_and_verifies_every_output(count_mode: str) -> None:
    observer = RecordingTraceObserver()
    driver = _grouped([(1, 2), (3, 4)], count_mode, protocol_trace=observer)
    sim = _sim(driver)
    try:
        driver.write_scpi("OUTP ON,(@1,3)")
        assert all(state.enabled for state in sim.channels.values())
        start = len(_tx(observer))
        result = driver.shutdown_all()
        sent = _tx(observer)[start:]
        assert not any(state.enabled for state in sim.channels.values())
        assert result.success is True
        assert [item.channel for item in result.results] == [1, 2, 3, 4]
        assert all(item.attempted and item.success for item in result.results)
        assert "OUTP OFF,(@1,3)" in sent
        assert "OUTP? (@1,3)" in sent
        # Group members are never queried: the instrument refuses that with +312.
        assert not [command for command in sent if command.startswith("OUTP? (@2")]
        assert not [command for command in sent if command.startswith("OUTP? (@4")]
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


@pytest.mark.parametrize("count_mode", COUNT_MODES)
def test_grouped_shutdown_with_an_ungrouped_channel(count_mode: str) -> None:
    driver = _grouped([(1, 2, 3)], count_mode)
    sim = _sim(driver)
    try:
        driver.write_scpi("OUTP ON,(@1,4)")
        result = driver.safe_shutdown()
        assert result["success"] is True
        assert [item["channel"] for item in result["channels"]] == [1, 2, 3, 4]
        assert not any(state.enabled for state in sim.channels.values())
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


def test_grouped_shutdown_reports_a_group_that_stays_on() -> None:
    driver = _grouped([(1, 2), (3, 4)], "groups")
    sim = _sim(driver)
    try:
        driver.write_scpi("OUTP ON,(@3)")
        original = sim.execute

        def stuck(message: str):
            reply = original(message)
            if message.startswith("OUTP OFF"):
                sim.channels[3].enabled = True
                sim.channels[4].enabled = True
            return reply

        sim.execute = stuck
        result = driver.shutdown_all()
        assert result.success is False
        by_channel = {item.channel: item for item in result.results}
        assert by_channel[1].success is True and by_channel[2].success is True
        assert by_channel[3].success is False and by_channel[4].success is False
        assert "3" in (by_channel[4].error or "")
    finally:
        sim.execute = original
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


def test_shutdown_switches_off_a_channel_whose_group_is_not_yet_in_effect() -> None:
    """The manuals do not say whether SYST:GRO:CAT? reports a group defined but not
    yet rebooted into effect. Then channel 2 is still independent and must go off."""
    driver = N6700.connect_simulated(models=dict(FOUR_SUPPLIES))
    sim = _sim(driver)
    try:
        driver.write_scpi("SYST:GRO:DEF (@1,2)")
        driver.write_scpi("OUTP ON,(@2,3)")
        assert sim.channels[2].enabled and sim.channels[3].enabled
        result = driver.shutdown_all()
        assert not any(state.enabled for state in sim.channels.values())
        assert result.success is True
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


def test_shutdown_falls_back_to_every_counted_channel_without_a_catalog() -> None:
    observer = RecordingTraceObserver()
    driver = N6700.connect_simulated(protocol_trace=observer)
    sim = _sim(driver)
    original = sim.execute

    def no_catalog(message: str):
        if message.strip().upper().startswith("SYST:GRO:CAT?"):
            sim.errors.append((-113, "Undefined header"))
            return ""
        return original(message)

    sim.execute = no_catalog
    try:
        driver.write_scpi("OUTP ON,(@1)")
        start = len(_tx(observer))
        result = driver.shutdown_all()
        assert result.success is True
        assert "OUTP OFF,(@1:4)" in _tx(observer)[start:]
        assert "OUTP? (@1:4)" in _tx(observer)[start:]
        assert sim.channels[1].enabled is False
    finally:
        sim.execute = original
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


def _leave_catalog_unanswered(sim: SimN6700Instrument) -> list[str]:
    """No reply at all, so the query times out and faults the transport, as over TCP and VISA."""
    sent: list[str] = []
    original = sim.execute

    def silent(message: str):
        sent.append(message.strip())
        if message.strip().upper().startswith("SYST:GRO:CAT?"):
            return None
        return original(message)

    sim.execute = silent
    return sent


@pytest.mark.parametrize("action", ["shutdown_all", "disconnect"])
def test_unanswered_catalog_query_does_not_keep_the_outputs_on(action: str) -> None:
    driver = N6700.connect_simulated(models=dict(FOUR_SUPPLIES), timeout_s=0.2)
    sim = _sim(driver)
    driver.write_scpi("OUTP ON,(@1,4)")
    sent = _leave_catalog_unanswered(sim)
    with pytest.raises(DriverError):  # OFF was sent but could not be read back
        getattr(driver, action)()
    assert sent.index("OUTP OFF,(@1:4)") < sent.index("SYST:GRO:CAT?")
    assert not any(state.enabled for state in sim.channels.values())


def test_unanswered_catalog_query_during_discovery_reports_the_timeout() -> None:
    driver = N6700.connect_simulated(
        models=dict(FOUR_SUPPLIES), timeout_s=0.2, discover=False
    )
    _leave_catalog_unanswered(_sim(driver))
    with pytest.raises(DriverTimeoutError):
        driver.discover_modules()


def test_ungrouped_shutdown_sends_and_returns_what_it_did_before() -> None:
    observer = RecordingTraceObserver()
    driver = N6700.connect_simulated(protocol_trace=observer)
    try:
        driver.write_scpi("OUTP ON,(@1,4)")
        start = len(_tx(observer))
        result = driver._shutdown_session("default", driver._session(None))
        sent = _tx(observer)[start:]
        # The one addition is the group catalog query, after the outputs are off (#127).
        assert sent == [
            "SYST:CHAN:COUN?",
            "OUTP OFF,(@1:4)",
            "SYST:GRO:CAT?",
            "*OPC?",
            "OUTP? (@1:4)",
        ]
        assert [(item.channel, item.attempted, item.success, item.error) for item in result.results] == [
            (1, True, True, None),
            (2, True, True, None),
            (3, True, True, None),
            (4, True, True, None),
        ]
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


# --- discovery ----------------------------------------------------------------------------------


@pytest.mark.parametrize("count_mode", COUNT_MODES)
def test_discovery_reports_group_masters_and_members(count_mode: str) -> None:
    driver = _grouped([(1, 2), (3, 4)], count_mode)
    try:
        assert driver.list_channels() == [1, 3]
        assert driver.channel_groups() == {1: (1, 2), 3: (3, 4)}
        assert sorted(driver.discover_modules()) == [1, 3]
        assert sorted(driver.channels) == [1, 3]
        assert driver.power_supply(3).channel == 3
        with pytest.raises(DriverArgumentValueError, match="channel 1"):
            driver.channel(2)
        with pytest.raises(DriverArgumentValueError, match="channel 3"):
            driver.power_supply(4)
        assert driver.validate_channel(4) is False
        assert driver.validate_channel(3) is True
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


def test_discovery_of_an_ungrouped_mainframe_is_unchanged() -> None:
    driver = N6700.connect_simulated()
    try:
        assert driver.list_channels() == [1, 2, 3, 4]
        assert driver.channel_groups() == {1: (1,), 2: (2,), 3: (3,), 4: (4,)}
        assert sorted(driver.discover_modules()) == [1, 2, 3, 4]
        assert driver.channel_count() == 4
    finally:
        driver.disconnect()


# --- other users of the channel set ----------------------------------------------------------


def test_arb_hil_preflight_reads_only_addressable_outputs() -> None:
    observer = RecordingTraceObserver()
    driver = _grouped([(1, 2), (3, 4)], "groups", protocol_trace=observer)
    try:
        start = len(_tx(observer))
        _preflight_outputs(driver, SimpleNamespace(channel=1))
        queries = [command for command in _tx(observer)[start:] if command.startswith("OUTP?")]
        assert queries == ["OUTP? (@1)", "OUTP? (@3)"]
        assert _sim(driver).errors == []
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()


def test_digitize_memory_check_visits_group_masters_only() -> None:
    observer = RecordingTraceObserver()
    loads = {1: "N6791A", 2: "N6791A", 3: "N6791A"}
    driver = _grouped([(1, 2)], "groups", models=loads, protocol_trace=observer)
    try:
        load = driver.load(3)
        assert isinstance(load, ElectronicLoadChannel)
        driver.write_scpi("SENS:FUNC:VOLT ON,(@1)")
        start = len(_tx(observer))
        load._verify_digitize_shared_memory()
        sent = _tx(observer)[start:]
        assert "SENS:FUNC:VOLT? (@1)" in sent
        assert not [command for command in sent if "(@2)" in command]
        assert _sim(driver).errors == []
    finally:
        driver.set_auto_shutdown_on_disconnect(False)
        driver.disconnect()



@pytest.mark.parametrize("discover", [False, True])
def test_invalid_channel_errors_are_unchanged_without_groups(discover: bool) -> None:
    driver = N6700.connect_simulated(models={1: "N6751A", 2: "N6751A"}, discover=discover)
    try:
        for channel in (0, 3, 5):
            with pytest.raises(DriverArgumentValueError, match=f"invalid channel {channel}; installed count is 2"):
                driver.channel_model(channel)
    finally:
        driver.disconnect()


# -- #138: the driver's own refused member output-offs ------------------------------


def _grouped_with_load() -> N6700:
    return _grouped([(1, 2)], "physical", models={1: "N6751A", 2: "N6751A", 3: "N6791A"})


@pytest.mark.parametrize("strict", [True, False])
def test_grouped_shutdown_leaves_no_error_behind(
    strict: bool, caplog: pytest.LogCaptureFixture
) -> None:
    driver = _grouped_with_load()
    try:
        driver.set_strict_error_checking(strict)
        _sim(driver)._push_error(-222, "older error")
        assert driver.shutdown_all().success
        assert _sim(driver).errors == []
        assert "older error" in caplog.text  # drained errors are logged, not lost
        driver.load(3).set_input(True)
        assert driver.load(3).get_input() is True
    finally:
        driver.disconnect()


def test_ungrouped_shutdown_leaves_the_queue_alone_without_strict_checking() -> None:
    driver = N6700.connect_simulated(models={1: "N6751A", 2: "N6751A"})
    try:
        driver.set_strict_error_checking(False)
        _sim(driver)._push_error(-222, "older error")
        assert driver.shutdown_all().success
        assert [code for code, _ in _sim(driver).errors] == [-222]
    finally:
        driver.disconnect()


def test_unreadable_queue_does_not_fail_a_verified_grouped_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _grouped_with_load()
    try:
        driver.set_strict_error_checking(False)
        sim = _sim(driver)
        original = sim.execute
        monkeypatch.setattr(
            sim, "execute", lambda m: "garbage" if m.startswith("SYST:ERR") else original(m)
        )
        assert driver.shutdown_all().success
    finally:
        driver.disconnect()
