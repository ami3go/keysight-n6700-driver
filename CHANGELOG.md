# Changelog

All notable changes to this project are documented here. See
[`history/`](history/) for the detailed per-release record.

## Unreleased

### Added

Guarded hardware test for protection trip and clear (`tests/hardware/test_hardware_protection_trip.py`, off by default). It trips OVP, OCP and a coupled load trip at 5 V and 0.2 A, and checks that the output stays OFF after `clear_protection()`. Not run on hardware yet; the driver is unchanged.

### Fixed

A surplus reply line on a TCP connection is no longer read as the answer to the next query (ami3go/power_supply_test#1138). Every later reading was then one reply behind, without an error. **Behavior change:** data that is already waiting when a query is about to be sent faults the session, as a timeout does, and the query is not sent. Commands without a reply, such as `OUTP OFF`, are still sent. VISA connections are not covered. Tested on loopback only; it is not known whether a real N6700 ever sends a surplus line.

## v0.11.0rc1 — 2027-01-01 (pre-release)

Release candidate: safety, locking and digitizer fixes since v0.10.0, tested on the simulator only.
**Not yet run on real hardware.** Many calls behave differently; read
[`history/v0.11.0rc1.md`](history/v0.11.0rc1.md) before upgrading. Distribution version 0.11.0rc1
(display/archive 26.29).

### Fixed

`disconnect()` after a transport fault no longer looks like a safe shutdown (#132). It closed the dead session and returned normally although the outputs were never confirmed OFF, and `get_last_shutdown_result()` could still report an older success. **Behavior change:** `disconnect()` and `disconnect_all()` still close the session, then raise `DriverOperationUncertainError` (`LPDS-SAF-010`; `disconnect_all()` reports it in its `LPDS-CON-010`). `connect(replace=True)` logs it and goes on. Nothing is reported if the shutdown on disconnect is turned off. The hardware self-check script records it as a failed check and still writes its report.

A shutdown of a mainframe with paralleled output groups leaves no +312 behind (#138). With strict error checking off, the refusals of the output-offs sent to group members stayed in the error queue, and the next checked enable failed on them. **Behavior change:** such a shutdown now empties the queue after the outputs have been read back and logs what it held, as it already did with strict checking on. Without groups the queue is left alone.

A new thread that happens to get the ID of an exited capture owner no longer has the owner's access to typed calls (#137). It is refused like any other thread, and the error now says that `abort_digitize()` recovers the abandoned capture.

The guard against a range change on an energized output (`LPDS-SAF-020`) can no longer be raced (#136). Another thread could enable the output after the guard had read it as OFF and before the range was written. All source and SMU methods that take a range now hold the alias from the check to the write; the commands are the same.

`reconnect()` no longer trusts anything cached from the old connection (#134). Channel groups, module limits and configured LIST/ARB profiles survived it, also after a reboot or a power cycle; a channel could then be refused as a member of a group that no longer existed. **Behavior change:** existing channel handles become stale, so get new ones from the driver, and profiles must be configured again. `reconnect()` is refused with `DriverResourceBusyError` while a digitizer capture is held on a working session, as `disconnect()` is. It still switches no output.

The digitizer can no longer be re-armed on settings the instrument has lost (#135). After a fetch, `restore_measurement_defaults()`, `reset()` and `self_test()` changed the sweep but kept the cached timing, so the next capture could be returned with the wrong time base. **Behavior change:** after any of them `arm_digitize()`, `configure_digitize_trigger()` and a repeated fetch are refused until `configure_digitize()` has run again. After a reset, `abort_digitize()` no longer writes the sweep settings from before the capture back.

Simulator: `*TST?` now resets the instrument as `*RST` does, and the sweep defaults to 1024 points instead of 1, both as documented in the Programmer's Reference (#139).

An emergency output-off no longer waits for a LIST/ARB configuration (#133). The source and load profile configurations and `configure_digitize_verified()` held the core client lock for all their commands, so `shutdown_all()` or an `OUTP OFF` from another thread went out only after the last one, although `docs/architecture.md` promises that it goes out between two commands. They now hold only the alias lock, which still keeps the commands of two typed calls apart.

Supervision of a running transient no longer ends as `superseded` when nothing stopped the run (#131). Rediscovery, and a transport fault in another thread's call, revoke the channel handles. `supervise_voltage_transient()` took that for an abort by someone else and returned a normal result, with an unbounded profile still running and the output ON. **Behavior change:** it now raises `DriverOperationUncertainError` with the cleanup outcome when the handle is lost, as do the source and load `wait_*_transient_*()` calls, which used to say "aborted or reconfigured". `discover_modules()` is refused with `DriverPreconditionError`, before any I/O, while a source or load transient is armed or running; wait for completion or abort first. `superseded` is still reported after a real abort, re-arm or shutdown.

Every typed enable now follows the same rules (#130). `enable_output()`, `set_power_outputs()`, `set_load_inputs()`, `set_channel_enabled()`, `output_on()`/`set_output(True)` and the Robot keywords `Set N6700 Output`, `Turn On N6700 Output` and `Set N6700 Outputs` switched on over an error that was already queued, then raised with the output left ON, or returned normally with strict error checking off. **Behavior change:** they read the error queue and the output state first and raise `DriverCommandRejectedError` without enabling if an error is queued, also with strict checking off. If the enable itself fails, the outputs that were OFF are switched off again; those that were already ON stay ON and the error says so. `output_on()` now also verifies with `*OPC?` and `OUTP?`. All of them are refused with `LPDS-SAF-030` after an emergency output-off. Switching off still sends the output-off first. For a simulated load, `set_channel_enabled()` reads the input back.

`clear_protection()` can no longer undo another thread's shutdown (#129). It read the output state, cleared the latch and re-enabled without holding the alias, so with `restore_output=True` it could switch an output back ON after a verified `shutdown_all()`. **Behavior change:** the call is now one sequence. It reads the output back as OFF before it sends `OUTP:PROT:CLE` and does not clear the latch otherwise. The restore follows the rules of the configure-then-enable calls: it is refused over a queued SCPI error, switched off again if it fails, and refused with `LPDS-SAF-030` after an emergency output-off.

`get_last_shutdown_result()` no longer reports an old success (#128). When `shutdown_all()` raised, or when `disconnect()` ran with the automatic shutdown turned off, the result of an earlier, successful shutdown stayed in place although outputs could be ON. **Behavior change:** a shutdown that raises now leaves a result whose `success` is `False`, and a disconnect without a shutdown clears the result (`None`).

The safety shutdown sends `OUTP OFF` before it reads the group catalog (#127). Since #73 it asked `SYST:GRO:CAT?` first. An instrument that does not answer that query (it is not documented for N678xA SMUs) loses the session through the timeout, so the intended fallback to `1..count` could not send anything and the outputs stayed ON. **Behavior change:** `OUTP OFF,(@1:N)` now goes out right after `SYST:CHAN:COUN?`; on a grouped mainframe the group masters then get their own `OUTP OFF`. Discovery reports the timeout itself instead of a later state error.

The safety shutdown and channel discovery now handle paralleled output groups (`SYST:GRO`, #73). They took the channel set to be `1..SYST:CHAN:COUN?`, so on a grouped mainframe (for example 1+2 and 3+4 grouped) the shutdown behind `shutdown_all()`, `safe_shutdown()` and the shutdown on disconnect could leave the 3+4 group ON or address group members, which the instrument refuses (+312); in the simulator the whole `OUTP OFF` was refused and every output stayed ON. The channel set now comes from `SYST:GRO:CAT?`, which the N6705 Programmer's Reference documents as listing every channel with each group in one entry, joined with `1..SYST:CHAN:COUN?` so that no channel is dropped whichever way the count treats groups (the manuals do not say). A group is addressed through its lowest channel, as documented. **Behavior change:** the shutdown queries `SYST:GRO:CAT?` after `SYST:CHAN:COUN?` on every run and then sends `OUTP OFF` and `OUTP?` to the addressable outputs: on an ungrouped mainframe that is the same `OUTP OFF,(@1:N)` and `OUTP? (@1:N)` as before and the result is identical. On a grouped one it uses an explicit list (`OUTP OFF,(@1,3)`), then also sends `OUTP OFF` to each group member on its own, because the manuals do not say whether the catalog reports a group that is defined but not yet in effect (that takes a reboot) and such a channel would still be an independent output; with the group in effect the instrument refuses this with +312, which `shutdown_all()` logs with the other queued errors. The result lists every physical channel, a member with its group master's readback. If `SYST:GRO:CAT?` fails or cannot be parsed (it is not documented for N678xA SMUs), the shutdown logs a WARNING and uses `1..count` as before. **Behavior change:** `list_channels()`, `discover_modules()` and `channels` now list only addressable channels (each group's master) on a grouped mainframe; the new `channel_groups()` maps each of them to the physical channels it drives (`{1: (1, 2), 3: (3, 4)}`; ungrouped `{1: (1,), 2: (2,), ...}`). `channel()`, `power_supply()`, `load()` and the other typed calls refuse a group member with `DriverArgumentValueError` naming the master, once discovery has read the catalog, and accept a master above `SYST:CHAN:COUN?`. Discovery sends one extra `SYST:GRO:CAT?` per session (treated as ungrouped, with a WARNING, if it fails); ungrouped, everything else it sends and returns is unchanged. The ARB HIL preflight, the scope HIL suite and the digitizer shared-memory check now visit the same addressable channels. The simulator models `SYST:GRO:DEF`, `SYST:GRO:DEL`, `SYST:GRO:DEL:ALL`, `SYST:GRO:CAT?` and `SYST:REB` (definitions take effect on reboot); a channel command to a member in effect is refused with +312, and the new simulator-only `connect()` options `channel_groups` and `grouped_channel_count` (`"physical"`/`"groups"`) set up a grouped mainframe. Without groups the simulator behaves as before, except that `SYST:GRO:CAT?` and `SYST:REB` are now answered instead of queuing -113. Not yet confirmed on a grouped mainframe (`docs/BENCH_RUNBOOK_BACKLOG.md` section 5).

`restore_measurement_defaults()` (`ElectronicLoadChannel`) and `restore_load_measurement_defaults()` are now refused for the thread that holds a digitizer capture until the capture is fetched or aborted (#102). They rewrite the sweep settings (`SENS:SWE:*`, `SENS:FUNC:*`), and the manuals do not say whether an N679xA keeps a completed, unfetched buffer across that; in the simulator the following fetch returned 1024 points instead of the captured ones. **Behavior change:** the owner of a held capture now gets `DriverResourceConflictError` (the same error code as a refused raw `MEAS`, message "... fetch or abort it first") before anything is sent, also when it calls the restore for another load channel on the same connection, and the capture stays `COMPLETE` and fetchable. A capture that is still configured or armed on the same channel is refused with `DriverPreconditionError`, as before. Other threads were refused before and still are, with `DriverResourceBusyError`; the check now runs before the first command instead of at it (nothing was sent then either). After the fetch or abort the restore works as before; other connections are not affected, and reading the sweep settings is still allowed. No other typed method writes `SENS:SWE:*` or `SENS:FUNC:*` outside the capture's own configure, trigger, fetch and abort. A bench check of whether the buffer survives a sweep change could later relax this.

Six documented configuration settings that nothing read now either take effect or say that they do not (#104). With the packaged default configuration nothing changes. **Behavior change:** `settings.transport.connection_type` and `settings.transport.port` are now the `connection_type` and `port` that `connect()` uses when the call does not pass them, and `settings.device.discover_modules_on_connect` the `discover`; an explicit argument always wins. With `discover_modules_on_connect: false`, discovery runs on the first `channel()` access instead. When `connect()` takes `simulated` from the configuration it logs a WARNING every time and refuses a `resource` argument with `DriverArgumentValueError`, so the configuration never swaps real hardware for the simulator silently. **Behavior change:** `settings.device.supported_manufacturers` is now the identity check on connect: a manufacturer missing from the list is refused with `DriverCommandRejectedError` (`LPDS-DEV-005`), whose message now also names the accepted list. The list can only narrow the built-in one (Keysight, Agilent, Hewlett-Packard); any other name is ignored with a WARNING when the configuration is applied, and an empty list refuses every instrument. `settings.retry.automatic_retry` and `settings.simulation.enabled` are reserved, not implemented: they stay in the schema (now marked `x-lpds-reserved`) so that saved files keep loading, and applying a configuration that sets either to `true` logs one WARNING and changes nothing. All of these are recomputed from the document on every apply. `N6700.connect_visa()`/`connect_usb()`/`connect_ethernet()`/`connect_simulated()` and the Robot `Connect To N6700...` keywords pass their transport explicitly and are not affected. The schema now describes each of these settings.

A `connect(replace=True)` whose new session cannot be opened now leaves the existing session alone (#101). With valid arguments but an unreachable host, a missing PyVISA install, a busy or locked VISA resource or a rejected `*IDN?`, the old session used to be shut down and closed first, so its outputs were switched off and the alias was left disconnected. **Behavior change:** the new session is now opened and identified first, and only then is the old one shut down (unless the shutdown on disconnect is off), closed and replaced. If the open fails, nothing is sent to the old session: same session, alias, selection, channel discovery and handles, outputs and setpoints, no `OUTP OFF`; the new transport is closed and the open error is raised. **Behavior change:** the new transport opens without holding the alias, so other threads keep using the old session meanwhile, and both sessions are open to the instrument until the old one is closed (an N6700 accepts several LAN connections). An exclusive VISA resource that cannot be opened a second time is not retried after closing the old session, because a second failure would lose it: such a replacement fails with the old session intact; `disconnect()` first, then `connect()`. A digitizer capture held on the old session is refused before the new transport opens, so nothing is sent to either session; a capture that starts during the open still refuses the replacement under the alias lock, and the new transport is closed. The early output-off of #108 for a busy alias now goes out only after the new session has opened. If the shutdown of the old session cannot be verified, the replacement still logs it and publishes the new session, as before; a failure before publication closes the new session, so it is never half published. A failure in the reset, error clearing or discovery after the replacement still disconnects the alias, as before.

`configure_voltage_priority()`, `configure_current_priority()` (SMU), `configure_cc()`/`cv()`/`cr()`/`cp()` with `input_on=True`, `set_input(True)`/`input_on()` (loads) and the top-level and Robot wrappers of these now run their configure, error-queue check and enable as one sequence on the alias (#118). The alias lock was taken per command, so another thread could change a setting or switch the output between the check and the `OUTP ON`, and the check no longer described what was energized. **Behavior change:** another thread's call on the same alias now waits until the whole sequence, including the enable readback, has ended. Emergency output-off still does not wait: `shutdown_all()`, a typed output-off (`OUTP OFF`) and a teardown send it early, between two commands, as before. **Behavior change:** once such an output-off has gone out, the sequence does not switch the output or input on. It raises `DriverInterlockError` (`LPDS-SAF-030`), switches the channel off and verifies it, even one that was ON before the call, and says so in the error. If the output-off follows the enable instead, the call also fails with the output OFF. The refusal applies to any early output-off on the alias, also one for another channel, until that output-off has taken the alias lock. Nothing else changes: the failure handling of #106/#111/#116/#121, the digitizer lease and the strict error checking work as before. `SIM:LOAD:INP OFF` is still not sent early, so on `SIM_LOAD` it waits for the sequence.

`input_on()`, `input_off()` and `set_input()` on `ElectronicLoadChannel`, and the Robot keywords `Set N6700 Load Input`, `Turn On N6700 Load Input` and `Turn Off N6700 Load Input`, now verify that the load input switched (#119). They sent a bare `OUTP ON|OFF` (`SIM:LOAD:INP ON|OFF` on `SIM_LOAD`) and never read it back, so an ignored or rejected switch went unnoticed. They now use the verified path of `configure_load_cc(input_on=True)` from #116: `*OPC?` and `OUTP?` after the command, or `SIM:LOAD:INP?` on `SIM_LOAD`; a mismatch raises `DriverOperationUncertainError` (`LPDS-STA-020`). **Behavior change:** switching on first reads the SCPI error queue, whatever strict error checking or `strict_errors` says, so it can raise `DriverCommandRejectedError` for an error left by an earlier command, and then leaves an OFF input OFF. If enabling an OFF input fails, the driver switches it off again (verified) and adds the outcome to the error. If the input was already ON it stays ON and the error says `channel N output is STILL ON`, or `UNKNOWN and may still be ON`. Switching on sends one `SYST:ERR?` and one `OUTP?` (`SIM:LOAD:INP?`) before the command, and the readback and one more error-queue check after it. **Behavior change:** switching off sends the same first command as before, with no error-queue read before it, and then the readback. An `N679xA` input-off still goes out at once when another thread is using the alias (#108); only the readback waits for the alias. `set_load_inputs()` now also reads `SIM:LOAD:INP?` back on `SIM_LOAD`. `clear_protection()` still switches the input off without a readback.

`disconnect_all()` no longer drops an alias's channel discovery when the disconnect was refused because a digitizer capture is live (#115). Afterwards `load(n)` raised `discover_modules is blocked`, so the capture's owner could only fetch or abort through a handle it already held, and a later disconnect could not abort the capture if its owner thread had exited. Discovery is now dropped only together with the session and under the alias lock, so `disconnect_all()` also no longer drops the discovery of a session that another thread connects on the same alias right after it was closed. The refusal itself, its error and the shutdown of the other aliases are unchanged.

`configure_load_cc()`, `configure_load_cv()`, `configure_load_cr()` and `configure_load_cp()` with `input_on=True`, the `ElectronicLoadChannel` methods behind them and the Robot keyword `Configure N6700 Load CC` now verify before and after they switch the load input on (#109), as the SMU methods do since #100. The input was switched on with a bare command, and `verify=False` (Robot `strict_errors=False`) with strict checking off skipped every check, so a rejected setting went unnoticed. The input is now enabled through the verified path (`*OPC?` and `OUTP?` readback). **Behavior change:** `verify=False` no longer skips the SCPI error-queue check in a call with `input_on=True`, so such a call can now raise `DriverCommandRejectedError`, including for an error left by an earlier command, and leaves an OFF input OFF. If the input was already ON it stays ON and the error says `channel N output is STILL ON`, or `UNKNOWN and may still be ON` when it cannot be read. If enabling an OFF input fails, the driver attempts input-off and adds the outcome to the error. A call with `input_on=True` sends one extra `OUTP?` before enabling, and `*OPC?` and `OUTP?` after it. Calls with `input_on=False` send the same commands on success and read `OUTP?` only after a failure.

`disconnect()`, `disconnect_all()` and `connect(replace=True)` no longer wait with outputs ON for a transient call in progress on the alias (#108). **Behavior change:** if another thread is using the alias they send `OUTP OFF` at once, between two of its commands, and repeat and verify it when the alias is free; the other call can then fail because its output is OFF. Nothing is sent early when the shutdown on disconnect is disabled, a digitizer capture is held, or the arguments of the replacement are invalid. **Behavior change:** a capture that another thread tries to start while such a teardown is waiting is refused with `DriverResourceBusyError`; it used to get the teardown refused. If the early output-off fails and the session is lost with it, `disconnect()` raises `DriverOperationUncertainError` (`LPDS-SAF-010`). `connect()` now checks its arguments before it waits for a busy alias.

A LIST/ARB/STEP call no longer deadlocks with `disconnect()`, `disconnect_all()`, `connect(replace=True)`, `discover_modules()` or a transport fault seen on another channel (#108). Transient calls took the channel's lock and then the alias lock; the others took them in the opposite order, and both threads hung for good. This affected sources, SMUs and electronic loads. The order is now always alias lock, then channel lock. **Behavior change:** configuring, arming, triggering, aborting and the final check of a completion wait now hold the alias for the whole call instead of per command, so other threads' calls on that alias, including `disconnect()`, wait for it to end. Waiting for ready or completion and `supervise_voltage_transient()` still hold no lock between polls. **Behavior change:** `shutdown_all()` and a typed output-off do not wait with outputs ON: if another thread is using the alias they send `OUTP OFF` at once, between two of its commands, and repeat and verify it when the alias is free. The other call can then fail because its output is OFF.

`connect()` is now one transaction on its alias (#99). It used to release the alias between opening the session and the reset, error clearing and discovery. Another thread could replace the session in that gap; the first `connect()` then sent its `*RST` to the other thread's session, or disconnected it when one of its own steps failed. **Behavior change:** calls on the same alias from other threads, including `disconnect()` and `shutdown_all()`, now wait until the whole `connect()` has finished; other aliases are not affected. Connecting one alias from inside an operation that holds another (possible from a trace observer or private API) raises `DriverPreconditionError` (`LPDS-STA-009`) before anything is touched, because it could deadlock. Disconnecting is never refused for that reason.
`configure_smu_voltage_priority(output=True)` and `configure_smu_current_priority(output=True)`, the `SMUChannel` methods behind them and the Robot SMU keywords now verify before and after they energize (#100). The output was switched on with a bare `OUTP ON`, and `verify=False` (Robot `strict_errors=False`) with strict checking off skipped every check, so a rejected setpoint or protection level went unnoticed. The output is now enabled through the verified path (`*OPC?` and `OUTP?` readback). **Behavior change:** `verify=False` no longer skips the SCPI error-queue check in a call with `output=True`, so such a call can now raise `DriverCommandRejectedError`, including for an error left by an earlier command, and leaves an OFF output OFF. If the output was already ON it stays ON and the error says so. If enabling an OFF output fails, the driver attempts output-off and adds the outcome to the error. Calls with `output=False` send the same commands as before.

The configuration profile directory no longer follows the working directory (#75). `config/profiles` is now resolved to an absolute path when `N6700` is constructed, so a later `os.chdir()` does not change where `save_driver_configuration()` and `load_driver_configuration()` look. The new optional `N6700(profile_dir=...)` argument selects another directory; a relative one is resolved the same way. **Behavior change:** `save_driver_configuration()` now returns an absolute path, and code that changed directory after construction to switch profile sets must pass `profile_dir` instead.

`get_driver_configuration(scope="explicit")` and `export_driver_configuration(scope="explicit")` now return only the settings that differ from the packaged default (#75). **Behavior change:** `scope` used to be ignored, so `"explicit"` returned the whole document. The result is a valid document that reproduces the effective configuration when imported with `mode="merge"` into a driver with the default configuration. Any other `scope` value now raises `DriverConfigurationError` (`LPDS-CFG-006`). `"effective"`, the default, is unchanged.

**Behavior change:** applied settings now depend only on the configuration document, not on what was configured before (#75). A document that omits `strict_error_checking`, `auto_shutdown_on_disconnect` or `communication_timeout_s` gives that setting its packaged default (`true`, `true`, 5 s); it used to keep the previous value, so strict checking or the shutdown on disconnect could stay off unnoticed. This also replaces an earlier `set_strict_error_checking()` or `set_auto_shutdown_on_disconnect()` call, as a document that contains the key already did: call the setter after applying the configuration. A `merge` still keeps configured values the import omits, and `N6700(audit_log_path=...)` still wins. A document the driver refuses while applying it (a timeout below 1e-9 s or not finite) now leaves the previous configuration in effect instead of being stored and partly applied.

`*RST` and a priority-mode switch no longer leave a stale LIST/ARB/STEP profile in the driver (#77). Both erase the profile in the instrument, but `get_voltage_transient_status()` / `get_load_transient_status()` still reported `configured` and the next arm failed with a SCPI rejection. `reset()`, `reset_device()`, `self_test()` (`*TST?` forces an `*RST`), `set_smu_mode()` and `set_load_mode()` now drop the cached profile: its state becomes `unknown`, tokens already handed out are stale, and arming raises `DriverPreconditionError` until a profile is configured again. Selecting the mode the profile was configured in keeps it. A raw `*RST` or `FUNC` sent with `write_scpi()` is not tracked.

**Behavior change:** the simulator now models what the manual documents for a priority-mode change (#77). `FUNC` to a *different* mode on an N678xA SMU or N679xA load turns that output/input OFF and returns its settings (levels, limits, ranges, slew, OCP, delays, LIST/ARB/STEP) to their `*RST` values, so select the mode first, then program and enable. Repeating the current mode changes nothing. A latched protection trip and the digitizer settings are kept. `INIT:TRAN` with every quantity in FIX now queues `+309` instead of `-230`. `*RST` now also resets those settings, the load priority mode, the digitizer sweep and the transient/ARB trigger sources; it still leaves `VOLT:PROT` alone. A simulated N679xA now powers on with its voltage and current ranges at maximum instead of 20 V and 1 A.

An unrelated SCPI error already in the queue no longer costs a finished digitizer capture (#89). With strict error checking on, a REAL32 fetch blamed the old error on its own `FORM:BORD SWAP`, raised `DriverCommandRejectedError`, marked the capture `UNKNOWN` and left the instrument byte order at `SWAP`. **Behavior change:** `fetch_digitized_array()` and `fetch_digitized_arrays()` now empty the error queue before their first format write and log what was in it as a warning, so those errors are no longer raised or returned by a later `drain_errors()`. If the queue cannot be read, the fetch raises and the capture stays fetchable. A fetch that writes nothing (plain ASCII), or strict checking off, leaves the queue alone. An error caused by the fetch itself still raises. The array format and the byte order are now restored independently and also after a rejected format write; a failed restore is logged and listed in `details["format_restore_failures"]`, and no longer replaces the transfer error that came first.

A digitizer lease whose owner thread has exited no longer blocks the session for good (#69). `abort_digitize()` now works from any thread in that case, and `disconnect()`, `disconnect_all()` and `connect(replace=True)` abort the abandoned capture themselves; if that abort cannot be verified they log a warning and close anyway. A live owner still cannot be displaced, and a refused `abort_digitize()` from another thread no longer marks the owner's capture `UNKNOWN`. Ownership follows the thread itself, so a new thread that happens to reuse the old thread id does not inherit it.

While a digitizer capture holds the session, every `;`-separated unit of a raw SCPI message is checked against the lease (#70). `ABOR:TRAN (@1);:ABOR:ACQ (@3)` and `OUTP OFF,(@1);*RST` used to pass because only the first command was looked at. One refused unit rejects the whole message, so nothing of it is sent, including an `OUTP OFF` in it: send an emergency OFF on its own. A message that cannot be split reliably (unbalanced quotes, `#` block data, control characters) is refused as well.
`n6700ctl` changes only the channels the command targets (#65). `output-off --channels 1` used to switch off every
channel when the session closed, and a read-only command (`idn`, `discover`, `measure`, `errors`, `capabilities`)
switched off every output if connecting failed part way. The shutdown on disconnect is now decided before the first
I/O and is kept only for `shutdown-all` and `output-off` on all channels (its default). `output-off` naming a channel
that is not installed now reports it and exits 2 instead of skipping it silently, and an empty or malformed
`--channels` list is refused before connecting. The library default is unchanged: `N6700` still shuts down on
disconnect.
`set_voltage_setpoint(voltage_range=...)`, `set_current_limit(current_range=...)` and `SMUChannel.set_current_setpoint(current_range=...)` now apply the same energized-output range guard as `set_voltage_range()` / `set_current_range()` (#68). A call that would change the range while the output is ON raises `DriverUnsafeOperationError` (`LPDS-SAF-020`) and sends neither the range nor the setpoint. Pass the new `allow_output_glitch=True` keyword to accept the possible output dropout. Calls without a range, with the output OFF, or with the range already in effect still work.
Robot keyword `Configure N6700 Power Supply Channel` no longer energizes the output before its settings are verified (#67). It reads the SCPI error queue after the setpoint, limit and protection writes, even with `strict_errors=False`, and only then enables the output through the verified path (`OUTP?` readback). A rejected setting leaves an OFF output OFF. If enabling fails, the keyword attempts output-off and notes the outcome on the error. OVP is written before the voltage, unless the voltage is being lowered. With `output=False` the output is switched off first, before the settings are written. All arguments are checked before anything is sent.

If a setting of that keyword fails while the output is already ON, the output still stays ON by default, and the error now says so and lists from readback which settings are applied, not applied or unknown, including OVP and OCP. The new optional argument `off_on_error=True` switches the output off instead and adds the outcome to the error (#67).

**Behavior change:** that keyword now also leaves an output that was already ON on when *enabling* it fails (follow-up to #87, same policy as the SMU methods in #106). It used to switch the output off, cutting off a running DUT. The error says `channel N output is STILL ON`, or `UNKNOWN and may still be ON` when it cannot be read. An output that was OFF is still switched off again after a failed enable, and `off_on_error=True` still switches off in both cases. To decide, the keyword reads `OUTP?` once before enabling, unless `off_on_error=True`; if that read fails, it raises without enabling.

**Behavior change:** strict error checking is now really on by default (#62). The packaged configuration set `settings.safety.strict_error_checking` to `false`, overriding the constructor, so typed writes never read the SCPI error queue. A typed write now raises `DriverCommandRejectedError` when the queue holds an error, including one left by an earlier raw command, and costs at least one extra `SYST:ERR?` round trip. Saved configuration files that contain `false` still turn it off: change them to `true`, or call `set_strict_error_checking(True)`.

The digitizer lease now applies to typed writes even with strict error checking off. An error already in the queue can no longer keep `ABOR:TRAN` from being sent, delay `OUTP OFF` during shutdown, or make a shutdown with outputs verified OFF fail. `connect()` with both `reset_on_connect` and `clear_errors_on_connect` clears old errors before the reset as well.
`connect(replace=True)` with invalid arguments (port, resource, connection type, timeout, simulator options, unwritable trace path) is now rejected before the existing session is touched (#71). It used to switch every output off and drop the alias first. A replacement that passes validation but then fails to open still leaves the alias disconnected with its outputs off (fixed later by #101).

`connect(replace=True)` racing `disconnect()`/`disconnect_all()` on the same alias no longer deadlocks (#64). The lock order is now alias lock, then registry lock, and the registry lock is never held across instrument I/O, so a slow or unreachable instrument no longer blocks connecting, disconnecting or listing other aliases. An alias is listed only once its session has opened and its identity was accepted; until then calls on it raise `DriverPreconditionError`. `shutdown_all()` and `reconnect()` calls that waited out a replacement now act on the new session instead of the closed one.

**Behavior change:** the digitizer lease now covers the whole typed API, not only raw SCPI and typed writes (#63). While one thread holds a capture, `measure_*`, `fetch_*`, setpoint reads, `operation_complete()`, `clear_status()` and other typed calls from another thread raise `DriverResourceBusyError` before anything is sent; `MEAS` could silently overwrite the captured buffer. Code that polls readings from a second thread during a capture must handle that error. Still allowed from any thread: output-off with its readback, transient aborts, `shutdown_all()`, output/operation/protection status reads and error-queue drains. The owner thread is refused only what would destroy its own capture: `measure_*`, `wait_for_*_in_range()` and `self_test()` raise `DriverResourceConflictError`, like raw `MEAS`, until the capture is fetched or aborted. A refused fetch, trigger, trigger configuration or abort from another thread no longer marks the owner's capture `UNKNOWN`.

The simulator queues a SCPI error for a bad command instead of raising a Python exception (#72). An uninstalled channel is `-222`, a malformed channel list `-102`, a missing parameter `-109` and an unparsable number `-222`. Each rejects the whole message with no side effects (`OUTP ON,(@1:3)` with two channels used to switch on channels 1 and 2 first), and the session stays usable. An unexpected exception in the simulator or in a measurement coupling is logged and reported as `-200`. `n6700-simserver` no longer drops the client in these cases; a failed query is answered with an empty line.

**Behavior change:** a simulator `models` map must number its channels `1..N` without gaps, `N` at most 4. `{1: ..., 3: ...}` now raises `ValueError` at construction; it used to fail later in discovery with `KeyError` (#72). The `run_arb_hil.py` dry run now works for a plan on a channel other than 1.

An `*IDN?` answered with a SCPI error tuple is reported as that error, never parsed as an identity. The virtual N6700's busy denial to a second client (`-380,"Simulator busy"`) is now a retryable `DriverDeviceBusyError` (`LPDS-DEV-007`, `Retryable=yes`, `Recovery=RETRY_ALLOWED`). It used to be `unsupported manufacturer in *IDN? response: '-380'` (`LPDS-DEV-005`, not retryable). Any other error tuple is a `DriverIdentityError` (`LPDS-DEV-003`) that names the error. A physical N6700 accepts up to six simultaneous LAN connections and does not answer a second client this way.

With a measurement coupling set, an electronic-load channel whose input is OFF now reports the coupled terminal voltage (the DUT's open-circuit output) for `MEAS:VOLT?` instead of 0 V; its current and power stay 0. A powered DUT with the load off was previously unreadable, which made test bodies that check the output before enabling the load fail.

### Added

`configure_digitize(..., function="both")` captures voltage and current in one acquisition on modules with `supports_simultaneous_vi` (N679xA loads). `fetch_digitized_arrays()` returns `(voltage, current)` with shared interval and offset; the single-function fetch is refused after `"both"` so a non-atomic pair cannot be built by accident. Voltage and current share the mainframe's 524288-point memory, so `"both"` is limited to 262144 points and a larger request is refused before any instrument write. Not yet verified on hardware.

Optional measurement coupling for the virtual N6700 simulator (`keysight_n6700.sim_coupling`,
`SimN6700Instrument.set_coupling()`). An external model can supply the *measured* values of one
source channel and one electronic-load channel for `MEAS`/`FETC`, from typed snapshots of the
programmed state, instead of the built-in approximations. A coupling that cannot represent the
programmed state raises `CouplingError`; the simulator reports SCPI error -221 and returns no value
(never an invented number). Other channels, setpoint queries and status are unchanged, and nothing
changes when no coupling is set. Simulation only; no physical I/O.

A coupling that also implements `DynamicMeasurementCoupling` is time-aware: the simulator tells it when
the programmed state of its two channels changes (`state_changed`, also once when attached), stores the
`TRIG:ACQ` source/level/slope settings, and routes `INIT:ACQ`, `TRIG:ACQ`, `ABOR:ACQ`, the operation-status
bits and `FETC:ARR:VOLT?`/`FETC:ARR:CURR?` of the coupled channels through it, so a captured waveform and its
trigger/completion status can come from a time-dependent model. Other channels and static couplings keep the
legacy behaviour (bus trigger completes at once, constant arrays).

## v0.10.0 — 2026-11-06

Adds the electronic-load voltage-on setter that CP profiles need. Distribution version 0.10.0
(display/archive 26.28).

### Added

`ElectronicLoadChannel.set_load_voltage_on()` / `get_load_voltage_on()` (#42) for
`VOLT:INH:VON`, so CP profiles (worst-case sinking current `maximum_level / VON`) can be admitted.
The setter validates, checks the SCPI error queue and compares a readback, failing closed on a
mismatch. Verified on a real N6791A (set, readback, restore). Switching the load mode to CP resets
VON, so program VON after `set_load_mode("cp")`.

## v0.9.0 — 2026-10-29

Fixes the N679xA post-capture SENSe leak that slowed every later load DC reading to the capture
window, and adds the supervised source runs (ARB-R04), golden SCPI vectors (ARB-R05), the guarded
source Arb HIL runner (ARB-R06), the ARB-R02 capability matrix and the guarded buck-converter HIL.
Distribution version 0.9.0 (display/archive 26.27).

### Fixed

N679xA digitizer no longer leaves its sweep behind. `configure_digitize()` overwrote
`SENS:FUNC:VOLT/CURR`, `SENS:SWE:TINT`, `SENS:SWE:POIN` and `SENS:SWE:OFFS:POIN` but saved only
`FORM`. Because `MEASure` integrates over the sweep (default 1024 x 20.48 us), every later DC reading
on the load took the whole capture window: 515 ms instead of 27 ms after a 48830 x 10.24 us capture
on an N6791A. The first pre-capture state is now snapshotted and restored with readback on
`abort_digitize()`. A fetched capture can still be re-fetched or re-armed until then. A failed
restore does not fail the verified abort; it is reported by `measurement_restore_status`, logged,
and the snapshot is kept.

### Added

`ElectronicLoadChannel.restore_measurement_defaults()` and
`N6700.restore_load_measurement_defaults(channel)`: program and verify 1024 points x 20.48 us,
zero offset, voltage (+current where simultaneous) for instruments already left polluted by an
earlier release. `scripts/measure_digitize_sense_leak.py` measures the leak non-energizing; bench
evidence in `results/digitize_sense_leak_20261029/`.

### Added

Guarded source Arb HIL runner and evidence contract (ARB-R06, [docs/ARB_HIL_RUNNER.md](docs/ARB_HIL_RUNNER.md)):
`keysight_n6700.arb_hil` and `scripts/run_arb_hil.py`. Dry run by default; a real run needs an
approved plan bound to its SHA-256 and to the exact instrument, both environment signals, and, to
energize, a per-case acknowledgement in the plan and in `N6700_ARB_HIL_ENERGIZE_CASES`. Per-case
watchdog, atomic hash-listed evidence, and `PASS`/`FAIL`/`INCONCLUSIVE`/`NOT_RUN` verdicts where a
simulator or unrun case can never pass. Finding: the N6700C takes `TRIG:ARB:SOUR` without a
channel list, so energized source cases fail closed there (dialect not changed).

### Tests

ARB-R05 ([docs/ARB_PROTOCOL_COVERAGE.md](docs/ARB_PROTOCOL_COVERAGE.md)): 27 replayable golden
SCPI vectors covering every source ARB/LIST family, an independent check that every emitted
command header exists in the N6705 Programmer's Reference tree, a vendor-derived boundary
matrix, and a generated readback/fault matrix (malformed, mismatching and timed-out readbacks
must abort cleanly and never energize). Hardware-only combinations are reported as skips.
No driver code change.

### Added

Supervised source runs (ARB-R04, [docs/SUPERVISED_RUNS.md](docs/SUPERVISED_RUNS.md)):
`supervise_voltage_transient()` runs an `'infinite'` or continuous source
profile under a mandatory maximum runtime (at most 3600 s). It stops on
deadline, caller abort, protection fault, output drop-out, or a superseding
abort; aborts the transient; switches the output OFF and verifies it for
deadline, protection and drop-out; and on a transport fault sends one
best-effort abort and output-OFF, marks the channel `unknown` and re-raises.
The ordinary completion wait still refuses unbounded runs. New
`SupervisedTransientResult` type. Source side only; load profiles have no
supervisor yet.

### Tests

ARB-R02: vendor-verified capability matrix
([docs/ARB_CAPABILITY_MATRIX.md](docs/ARB_CAPABILITY_MATRIX.md)) with 535
tests covering every optioned/precision/SMU module, unreviewed mainframes,
firmware and option-inventory failures, and zero-mutation denial for all 14
ARB entry points. Confirms issue #21 is fixed by v0.7.9-0.7.10; no code change.

### Added

Guarded buck-converter HIL (`tests/hardware/test_hardware_buck_regulation.py`,
[docs §7](docs/hardware_acceptance_tests.md)): a supply channel feeds a DUT
buck's VIN while an N679xA load sinks its VOUT, covering start-up, load and
line regulation, efficiency, and a CC LIST step captured as both current and
VOUT. Every DUT rating is explicit and the run needs the
`RUN_REVIEWED_BUCK` confirmation. Passed twice against a 3.3 V buck on the
N6700C bench, giving the first real-current evidence for the load LIST path.

The driver is now labelled *fully tested for the N6775A + N6791A path*
([README](README.md), [review/known_risks.md](review/known_risks.md)): a
scoped claim for one N6700C with that supply/load pair. Overall LPDS-001 §9
status stays `untested`; SMUs, other modules and mainframes, protection
trip/clear and remote/local control are explicitly outside the claim.

## v0.8.0 — 2026-10-22

Consolidates the post-v0.7.10 work: N679xA electronic-load LIST/ARB, terminal
transport-fault lease recovery, exact-depth digitizer configuration, the v0.6.0
deep-review hardening, and the remaining ARB task/qualification documentation.
Distribution version 0.8.0 (display/archive 26.26).

### Added

N679xA electronic-load LIST and ARB profiles
([docs/LOAD_LIST_ARB.md](docs/LOAD_LIST_ARB.md)): current, voltage, resistance
and power LIST, user-defined ARB and constant-dwell ARB, with a guarded
arm/trigger/wait/abort lifecycle. Configuration requires the input OFF and the
matching priority mode, verifies every readback, and bounds the worst-case
sinking current in CV/CP/CR mode (`CURR:LIM`, `maximum_level/VOLT:INH:VON`,
`VOLT:RANG/minimum_level`). Load ARB uses a new `mainframe_global` trigger
dialect, because the N6700C ARB start trigger has no channel list and its `IMM`
default starts an ARB at `INIT:TRAN`; arming is refused while it reads `IMM`.
Aborts now wait for the transient system to be idle. `shutdown_all` aborts load
transients before switching the input OFF. Pure LIST/ARB codec helpers moved
into a shared `_ProfileCodec` base without behaviour change.

Exact-depth, lease-protected digitizer configuration
(`configure_digitize_verified`) records the configured sweep depth and fails
closed when a caller asks for unverified free memory
(`get_verified_digitize_available_points`). It is a configured-depth receipt
only; free-capacity support remains pending independent review.

A basic Tk GUI example for the ARB generator (`examples/arb-gui`), the
post-v0.7.10 remaining-work task specification, and the ARB qualification
roadmap (ARB-R01 through R08) round out the release documentation.

### Fixed

- DRV-14: terminal transport faults now invalidate only the affected digitizer
  lease. Replacement-lease validation is atomic with teardown, acquisition
  owners are isolated, and shutdown precedes state teardown.
- Deep-review hardening from the v0.6.0 line: transactional session lifecycle
  and fault classification, verified writes/shutdown/output/measurement,
  truthful SMU limits and protection status, SCPI parameter validation and
  safe REAL-block parsing, a complete dynamic exception contract, bounded
  datalog cadence, and non-invasive read-only CLI sessions.
- Simulator: `VOLT:LIM` / `VOLT:INH:VON` writes no longer fall through into a
  later header loop and report a bogus `LIST:TOUT:EOST` undefined-header error.
  Added `RES:RANG` / `POW:RANG` handling, realistic N6751A/N6781A/N679xA
  envelopes, and corrected the N679xA current-limit priority check.

### Qualification

Protocol HIL passed 4/4 on an N6700C (E.02.09.3271) with an N6791A and no
source connected. This is not sinking-accuracy or timing qualification. The
driver remains simulator/software tested overall; the new APIs are marked in
the conformance exclusions with their review scope.

Known gap found on the same bench, not fixed here: source-module ARBs use
channel-scoped `TRIG:ARB:SOUR`, which this N6700C rejects (`-108`), so source
ARB triggering on N6700C fails closed.

### Changed

- `shutdown_all` still aborts transient activity first, but now issues one
  guarded `OUTP OFF` for the discovered channel list and verifies every
  reported output state.
- Generated capability, conformance-inventory, AI-contract, and lock artifacts
  were refreshed for the merged APIs.

## v0.7.11 — 2026-10-16

Documentation/planning-only release. Added `task/README.md` and two
implementation-ready post-v0.7.10 task specifications:
`task/N6700_ARB_REMAINING_WORK_TASK.md` (RW-00 through RW-09 plus optional
RW-10: residual safety review, bounded Arb runtime, faulted digitizer lease
recovery, authorized HIL/independent DSO qualification, evidence schema,
downstream integration and optional composite waveform planning) and
`task/N6700_ARB_REMAINING_QUALIFICATION_TASK.md` (ARB-R01 through R08:
transport-fault lease recovery #14, capability/core reconciliation #21/#15,
supervised waveform lifecycle, full protocol conformance, guarded HIL/DSO
evidence and downstream release gates).

The original A–H work is already software-implemented; no real-hardware tests
or new source-output functionality are claimed. Updated documentation
navigation and synchronized package/AI contract/manifest release metadata.
Source control behavior and the reviewed SCPI core pin are unchanged.

## v0.7.10 — 2026-10-16

ARB trigger-source selection now uses a typed, capability-approved dialect:
LIST/STEP profiles retain channel-scoped `TRIG:TRAN:SOUR`, while ARB profiles
use channel-scoped `TRIG:ARB:SOUR`. Unknown ARB trigger dialects fail closed,
and ordinary single-channel runs never emit mainframe-global `*TRG`.

All timing fields of the seven finite parametric ARB shapes now enforce the
documented 262.144 s ceiling at shape construction. The distinct N678xA
268.435 s limit remains confined to UDEF dwell values, and every timing field
has an explicit boundary regression test.

Current transients now carry an explicit programming role: ordinary supplies
modulate a non-negative current limit, priority-capable N678xA modules program
a source current, and N6783A remains a non-negative application-specific path.
Reviewed two-quadrant SMUs may use negative-current ARBs only in current
priority. Configuration validates absolute current range, the live SMU voltage
compliance (using `VOLT:LIM`, not OVP), the fixed-voltage operating point for
supply current limits, and protection state before and after programming.

Constant-dwell ARB uploads now preflight the complete ASCII command against a
64 KiB encoded-command bound before the first mutation. The driver explicitly
does not split a vector or use the still-unqualified binary-input grammar. It
also queries the effective CDW point count and rejects mismatches, with tests
for point/dwell boundaries, quantization, oversized transfers, malformed
readback, and transfer-failure cleanup.

ARB sequences now budget the vendor-generated points for STEP, PULSE,
STAIRCASE, UDEF, and smooth shapes before resetting sequence memory. They
require finite sequence counts and dwell pacing in the normal completion API,
enforce the 511-point budget at minimum quality, query `ARB:SEQ:QUAL?`, and
record the effective 16–100 quality and generated-point count in the returned
configuration. Step repeat counts are accepted only for trigger-paced steps,
which require a future API with an explicit finite trigger schedule.

The normal and `[visa]` dependencies now share the immutable reviewed
`scpi-driver-core` pin `9c5dd50a03031f65e1aa5cf13832db7372f043b9`
(core v0.1.0.dev11). Compatibility coverage includes source LIST/ARB,
digitizer ASCII/REAL32 framing, tracing, timeouts, session serialization,
exception translation, and byte-exact outbound IEEE-488.2 blocks.

Source profile configuration now holds the alias and core-client operation
locks across the complete prepare/program/readback transaction, preventing
another channel from interleaving SCPI commands. Configuration cleanup is
best effort and records secondary failures without replacing the original
exception; uncertain cleanup leaves the transient state unknown. Threaded
two-channel and cleanup-fault tests cover the lock order and failure path.

Voltage-transient lifecycle review fixes: an abort from another thread, a
protection trip, or output OFF during a run is no longer reported as
`complete` (every abort bumps the token generation; completion also checks
`STAT:QUES:COND?` and output state). The completion timeout now defaults to
the profile duration plus margin. External-trigger readiness tolerates an
edge landing between polls. Arming reads the trigger source from the
instrument, and LIST `step_mode="once"` requires the external source.
`safe_shutdown()` sends `INIT:CONT:TRAN OFF` followed by `ABOR:TRAN`; both
remain available under another thread's digitizer lease. Profiles must stay 5 % below OVP, and SMU channels
must be in voltage priority. N678xA dwell may be up to 268.435 s.
`CURR:MODE FIX` replaces the unused `LIST:CURR`. SCPI -113/-241 map to
`DriverUnsupportedOperationError`. The simulator now models TRAN_active
while initiated, multi-poll runs and step-once pacing.

Completed the waveform-generator review: ARB capabilities are now combined
with the discovered mainframe model, module, firmware, and installed options;
unknown or unsupported combinations are rejected before mutation. LIST/STEP
remain independently capability-gated. N6784A voltage
profiles accept explicit bipolar safety envelopes while all unipolar modules
continue to reject negative levels. ARB sequence setup probes and caches
whether installed firmware numbers steps from 0 or 1, resolving the conflict
between Keysight's guide example and parameter table. The simulator and unit
suite exercise both numbering conventions and N6700C/N6705C capability paths.

## v0.7.9 — 2026-10-15

DRV-ARB-A: source LIST/UDEF Arb capability detection now uses an exact Keysight
module-model matrix together with discovered mainframe ID, firmware and options.
For N6700C, N673xB/N674xB/N675xA/N677xA require Option 054; N676xA,
supported N678xA and N6705C are handled separately. Unknown hardware identities
fail closed for source LIST/Arb. Channel rediscovery/disconnect revokes stale
handles and transient tokens. The simulator identifies as N6705C, matching its
integrated Arb behavior. New negative tests reject unsupported source LIST/Arb
before any SCPI mutation. No physical waveform has been qualified.

## v0.7.8 — 2026-10-15

Maintenance-only correction for generated AI-contract metadata: update
`ai_contract.lock` SHA-256 to match the committed contract and release version.
The mismatch was causing the existing `main` CI to fail before and during
the SCPI core Arb compatibility comparison. No SCPI command implementation,
hardware behavior, transport dependency pin or Arb functionality is changed.

## v0.7.7 — 2026-10-15

Documentation-only: created
[ARB_DRIVER_IMPLEMENTATION_TASK.md](docs/ARB_DRIVER_IMPLEMENTATION_TASK.md),
with nine phased PR packages: Option 054/mainframe capability fixes,
error-preserving cleanup/session serialization, trigger-command verification,
finite standard voltage/current Arbs, CDW, indexed sequences, pinned core
integration and separately authorized DSO HIL. Includes source-based findings,
code sketches, test matrices and explicit acceptance criteria; references the
cross-repository [scpi-driver-core hardening task](https://github.com/ami3go/scpi-driver-core/blob/main/task/N6700_ARB_CORE_HARDENING_TASK.md).
**No runtime changes or hardware operation; existing core pin unchanged.**

## v0.7.6 — 2026-10-15

Documentation-only Arb example expansion: added
[ARB_WORKED_CODE_EXAMPLES.md](docs/ARB_WORKED_CODE_EXAMPLES.md), based on
Keysight guides and reviewed SweepMe, pyVirtualLab, KK_Lab, VoltFraud,
EIS_keysight and C++ sources. Includes a simulator-only example using the
existing public voltage UDEF API; original offline PULSE, frequency/duty,
Option 054 capability, current CDW, sequence and trigger planners;
negative pytest examples; source mapping, limitations and review gates.
All non-UDEF waveform features are explicitly marked as not implemented;
no hardware control code changed, and no hardware was operated.

## v0.7.5 — 2026-10-15

Documentation-only source review: published
[ARB_SOURCE_CODE_ANALYSIS.md](docs/ARB_SOURCE_CODE_ANALYSIS.md) with
line-targeted comparisons of ten N6700/N6705 third-party examples, five
current-driver static findings, confirmed Option 054/trigger/pulse SCPI
semantics, reference implementation patterns, and 14 proposed
simulator/HIL regression gates. Notably identified missing Option 054
gating for N6700C N673x/N674x/N675x/N677x source LIST/ARB capability;
this is recorded for a future code PR, **not fixed** by this release.
No runtime code changed and no hardware operated.

## v0.7.4 — 2026-10-15

Documentation-only third-party software code review: inspected SweepMe N6705
signal/SMU drivers, pyVirtualLab N6705C signal objects, KK_Lab N6705C, and
other N67xx/C++ examples. Added 12 source-level portability/safety findings,
recommended fixes, architectural patterns, typed planning example, and
prioritized offline/HIL gates to
[ARB_WAVEFORM_REFERENCE.md](docs/ARB_WAVEFORM_REFERENCE.md).
Cross-checked that ARB:VOLT:PULS:FREQ is documented and coupled to pulse
timing, and that ABOR:TRAN is a command (not a query). No driver code or
hardware behavior changed.

## v0.7.3 — 2026-10-15

Documentation-only: added Stack Overflow and NI Community N6700/N6705
discussions and Keysight engineering articles to
[ARB_WAVEFORM_REFERENCE.md](docs/ARB_WAVEFORM_REFERENCE.md), with
source-specific uncertainty notes, seven recurring engineering patterns,
safety implications, and proposed simulator/HIL tests. Flagged the
N6705C `TRIG:ARB:SOUR` versus existing `TRIG:TRAN:SOUR` command-path
difference for model-specific verification. No runtime changes or
physical hardware qualification.

## v0.7.2 — 2026-10-15

Documentation-only reference update: reviewed public N670x Arb Python source examples (PULSE, UDEF, CDW, sequencing and triggering), relevant SCPI transport projects and official Keysight documentation. Added pinned links, applicability qualifiers and explicit safety warnings to [ARB_WAVEFORM_REFERENCE.md](docs/ARB_WAVEFORM_REFERENCE.md). No verified GitLab Arb implementation found. No driver runtime or hardware qualification changes.

## v0.7.1 — 2026-10-15

Documentation-only: added [N6700 Arb waveform and SCPI function reference](docs/ARB_WAVEFORM_REFERENCE.md), covering supported shapes, type and model/Option 054 restrictions, step and sequence command inventory, distinct point/repeat limits, existing driver coverage, safety requirements and HIL gates. Linked it from the docs index and README. No driver functionality changed or was hardware-qualified.

## v0.7.0 — 2026-10-14

Added bounded source-voltage transient generation for power-supply/SMU
channels: voltage slew, finite LIST and user-defined ARB profiles, BUS or
external trigger setup, generation-token arm/ready/trigger/complete/abort
lifecycle, readback validation, timeout cleanup, simulator support, Robot
Framework keywords, and a guarded N6775A HIL test. Analog timing and waveform
quality remain pending independent oscilloscope qualification; no hardware
was energized for this release.

## v0.6.13 — 2026-10-12

Fixed a real-hardware hang found while running a live DUT load-transient
scope capture against a mainframe with a non-digitizing power-supply channel
(N6775A) alongside a digitizing load channel (N6791A). `configure_digitize`'s
shared-512K-point-budget check queried `SENS:SWE:POIN?` on every channel
reporting an enabled `SENS:FUNC:VOLT?/CURR?` flag; a plain power-supply
channel answers that flag but never replies at all to `SENS:SWE:POIN?` --
no SCPI error, a silent socket-level hang, the same failure mode already
known for `FUNC:MODE?` on N679xA (see `review/known_risks.md`). The budget
loop now only queries channels discovery has classified as digitizing-
capable. Adds `scripts/run_load_transient_test.py`, a guarded real-hardware
harness that energizes a source channel and a load channel together, steps
the load current through a trigger level, and captures the resulting
voltage transient via the load's digitizer -- used to find and confirm this
fix on a real N6700C (channel 1 N6775A, channel 2 N6791A, external DUT power
supply between them). Captured edge landed at sample 511 of an expected 512.

## v0.6.12 — 2026-10-10

Automated operator-gated, real-hardware N6791A/N6792A scope protocol HIL suite. Adds case matrix runner and CLI with exact identity checks, separate real Ethernet/VISA connection, BUS voltage/current acquisitions, pretrigger, ASCII/REAL32, abort and missing-trigger recovery, verified load-OFF safe states, per-waveform SHA256, incremental summary.json/JUnit artifacts, bounded runs, and simulator-only orchestration tests. Hardware runs remain explicitly operator-authorized; NO physical DSO/metrology acceptance is claimed.

## v0.6.11 — 2026-10-10

Final scope software audit: version and capability consistency, human-reviewed qualification evidence checks, and repeated simulated capture regression. The driver is not yet physically qualified for unattended operation; reference DSO testing and extended hardware soak remain required.

## v0.6.10 — 2026-10-10

PR08 reproducible scope qualification tooling (F12/F13 implementation, HIL execution still pending): add guarded passive BUS-trigger capture CLI, signed-off profile requirement, structured CSV/JSON evidence with SHA256/IDN/OFF verification; add independent DSO comparison with shared physical time origin, k=2 sampling uncertainty, resolution-floor NOT_RESOLVED and PASS/FAIL/INCONCLUSIVE classifications, tests and qualification procedure. **No physical N6791A/N6792A or DSO connected or qualified by this release.**

## v0.6.9 — 2026-10-10

PR07 F11: bounded IEEE-488.2 REAL32 digitizer transfer through scpi-driver-core, explicit FORM:BORD SWAP little endian and restore, exact finite float32 validation, SHA-256 evidence hash and optional auto/ASCII/REAL32 transfers (automatic REAL32 for captures of >=4096 samples). Bound transport to requested 4*N bytes and redact large plain-text waveform responses from control audit; pinned core protocol tracing already caps individual event payloads at 4096 bytes. New negative tests and version metadata. Real hardware performance/trace behavior remains to be qualified.

## v0.6.8 — 2026-10-10

PR06 capability and model truthfulness (F09/F10/F14): recognize only N6791A and N6792A as electronic loads with declared digitizing and array support; distinguish vendor-declared capability from hardware qualification. Register all eight acquisition methods with accurate mutation/risk and precondition metadata. Runtime driver metadata uses canonical package version. Generated capability/AI contract/conformance artifacts updated, CI tests added.

## v0.6.7 — 2026-10-10

PR05 digitizer integrity (F06–F08): explicit ASCII array transport negotiation/restoration, readbacks of enabled voltage/current functions and global 512K sample allocation, detection of rejected SCPI configuration, and strict exactly-N finite waveform parsing. Disable unrequested measurement function; reject wrong-function fetch. Adds fault-injection/unit tests. Binary transfer and large-array efficiency are tracked for PR07; no real-hardware claims.

## v0.6.6 — 2026-10-10

PR04 acquisition transaction protection (F05): alias-scoped lease tracks acquisition owner from configuration through verified fetch/abort; raw SCPI rejects MEAS/RESET and unknown buffer-risking calls while acquisition is owned. Conflicting threads and channel rediscovery/disconnect are blocked, emergency OUTP OFF remains permitted. Adds negative concurrency/alias tests. **Does not protect against a separate external SCPI controller or guarantee atomic multiprocess exclusion.**

## v0.6.5 — 2026-10-10

Documentation-only update: added a Keysight-sourced scope/digitizer availability
table to the README, highlighting that N6705C includes digitizing without Option
054, documenting N6700C/N6775A and N676xA/N678xA differences, and
distinguishing the real N6700C/N6791A bench result from the vendor's published
N6705C-only load compatibility statement. Clarified that the driver currently
exposes digitizing only for electronic-load channels. No runtime changes.

## v0.6.4 — 2026-10-10

PR03 of N679xA scope remediation (F01/F03): verifies effective sweep interval, sample count and offset with SCPI readbacks; waveform interval metadata now reflects instrument-quantized timing. `wait_digitize_armed` waits for WTG_meas **plus** negative-offset pretrigger fill and a configurable guard within one readiness timeout, with cooperative cancellation, status reconfirmation and PR02 abort/recovery on error. Simulated rounding and deterministic fake-clock tests cover relevant conditions. Real-hardware qualification remains pending; no additional source/load output controls were changed.

## v0.6.3 — 2026-10-10

PR02 of the N679xA scope remediation (F02): readiness/completion polling failure or timeout now initiates best-effort abort and status-verified idle recovery; unacknowledged recovery leaves acquisition UNKNOWN. Preserve original errors with cleanup metadata; reject invalid/indefinite polling timeouts. Added simulator fault tests. No hardware qualification included.

## v0.6.2 — 2026-10-10

Implemented first stage of the N679xA scope remediation plan (PR01, F04): driver-observed acquisition lifecycle and generation tracking, safer precondition checks for arm/trigger/fetch, simulator waiting/completed/aborted transitions, and deterministic stale-buffer tests. Missed fast transitions, concurrent controllers, timeouts, error recovery, SCPI readbacks, and waveform integrity remain tracked for PR02–PR09. No live bench testing in this release.

## v0.6.1 — 2026-10-10

Planning-only documentation release. Added the detailed [N679xA electronic-load scope remediation plan](docs/N679XA_SCOPE_REMEDIATION_PLAN.md), with all 14 findings, code sketches, acceptance criteria, hardware qualification and ordered review/PR gates. **No scope runtime defect is fixed by this release**, and production qualification remains NO-GO. Synced package/manifest/AI-contract version to 0.6.1; the pre-existing runtime metadata version mismatch remains tracked as F14 for the implementation sequence. See [history/v0.6.1.md](history/v0.6.1.md).

## v0.6.0 — 2026-10-09

Added digitized/buffered measurement (`SENS:SWEep` + `TRIGger:ACQuire` +
`FETC:ARRay`) to `ElectronicLoadChannel`, for the N679xA family: the
Keysight N6705C manual's "Load Model Differences" table marks "SCPI command
array readback" and "SCPI command programmable sample rate" available for
N6791A/N6792A over the remote interface (which is exactly how N6700 talks
to it), at a minimum 10.24 µs/sample for 1-2 parameters, up to 512K points,
with pre/post-trigger offset and a voltage/current level trigger.

- Added: `configure_digitize`, `configure_digitize_trigger`, `arm_digitize`,
  `wait_digitize_armed`, `trigger_digitize`, `wait_digitize_complete`,
  `abort_digitize`, `fetch_digitized_array` on `ElectronicLoadChannel`, with
  thin `N6700` convenience wrappers of the same names.
- Added: `ChannelCapabilities.supports_digitizing` /
  `digitize_min_interval_s`, set for the `N679xA` load family only — the
  manual says the SMU/power-supply families can do this too, but they are
  not classified for it yet (see `review/known_risks.md`). This is the
  first bool+numeric-limit pairing in `ChannelCapabilities`.
- Completed `types.ArrayMeasurement`'s evident original intent (defined,
  exported, never used before this release) by adding `interval_s` and
  trigger-relative `offset_points`, rather than introducing a new type.
- Like `set_load_current_limit`, this is real-hardware-only: `SIM_LOAD`
  raises `DriverUnsupportedOperationError` rather than gaining a
  `SIM:LOAD:*` shadow branch, since there is no meaningful simulated-
  waveform twin. Tested by pointing a channel built with
  `classify_module("N6791A")` directly at the simulator's shared command
  surface, the same way `test_electronic_load_channel.py` already covers
  the other real-load commands.
- Run against the real N6700C at 192.168.0.6 (channel 2, N6791A): the
  software-triggered 256-point smoke test passed, followed by a six-case
  current-level-triggered DUT matrix at 8/13.5/18 V and 0.5↔2.5 A. All
  edges landed at sample 511–512 of 1024, worst VOUT deviation was
  3.357%, and both channels were confirmed off with an empty error queue.
  Raw evidence is retained under
  `results/load_transient/20261009_n6791a_internal_buffer/`.
- Documented two real-firmware sequencing requirements: select CC mode
  before arming (firmware rejects `FUNC CURR` while acquisition is active),
  and fetch the array before any `MEASure` query overwrites the buffer.

## v0.5.0 — 2026-09-14

LPDS-001 §9 defines `stable` status as "LPDS-019 conformance passes against
real hardware" — the simulator-based suite couldn't itself prove that,
since it asserts exact outbound SCPI text via a simulator-only transport
feature. Added `tests/hardware/test_hardware_protocol_conformance.py`,
which realizes the same `protocol_vectors.yaml` vectors against real
hardware using LPDS-008 protocol tracing as the source of outbound history
instead. Run against a real N6700C: 18/24 vectors passed (19 including
`enable-output`, gated behind its own confirmation); the rest are
permanently simulator-only, need a real SMU module, or (`*RST`) are
deliberately opt-in and weren't exercised. Surfaced two vector-specific,
non-driver findings along the way: the real manufacturer string's casing
differs from the simulator's, and `channel_count()`'s expected value is the
simulator's fixed fixture topology, not a real property. Extracted
`tests/conformance/checks.py` so the simulator and real-hardware suites
share the same pass/fail logic. No driver source changed.

## v0.4.0 — 2026-09-14

Reading the official Keysight N6705C User's Guide / Programmer's Reference
(user-provided, `Keysight_documents/`) corrected v0.3.1's real-hardware
finding about `N6791A`:

- Fixed: `N6791A`/`N6792A` (`N679xA`) are genuine Electronic Load Modules
  (100W/200W) with four priority modes (voltage/current/resistance/power),
  not power supplies as v0.3.1 concluded from empirical probing alone.
  `module_capabilities.classify_module()` now returns `electronic_load` for
  this family.
- Fixed: the real priority-mode command is plain `FUNCtion` (`FUNC
  CURRent|VOLTage|RESistance|POWer`), never `FUNC:MODE` — the earlier
  transport hang was because `FUNC:MODE` isn't a valid command for *any*
  module family, not because it was specifically forbidden for loads. Fixed
  in both `ElectronicLoadChannel` and `SMUChannel` (the SMU had the same
  bug, undetected because no real SMU has been hardware-tested yet).
- Added: `ElectronicLoadChannel` now implements the real N679xA command set
  — priority mode, per-mode level setpoints, `OUTP`-based input on/off (the
  manual confirms the load's input is called "Output" throughout), and a
  current limit for non-current-priority modes — plus `configure_cv`/
  `configure_cr`/`configure_cp` convenience methods.
- Known limitation still open: the electronic-load *write* path and the
  guarded output test have not been run against real hardware; only
  read-only load queries have real-hardware evidence so far. See
  [`review/known_risks.md`](review/known_risks.md).

## v0.3.1 — 2026-09-14

First real-hardware run: `scripts/run_hardware_self_check.py`'s read-only
checks passed 43/43 against a real N6700C mainframe. Two real findings
from that run, both fixed:

- Fixed: the script's/`tests/hardware`'s default communication timeout was
  5s (the transport's own default), too short for `*TST?` on real hardware
  (~5.4s here). Both now default to 15s (`--timeout-s`/`N6700_TIMEOUT_S`).
- Fixed: `module_capabilities.classify_module()` didn't recognize the
  `N679x` module family. Confirmed against real hardware that `N6791A`
  answers `VOLT?`/`CURR?`/`MEAS:VOLT?`/`MEAS:CURR?`/`OUTP?` correctly but
  never replies to `FUNC:MODE?` (times out and faults the connection
  instead of erroring) — classified as `power_supply`, not `smu`, so that
  query is never sent to this family.
- Known limitation still open: the guarded output test has not been run
  against real hardware yet, and no run so far has included a genuine SMU
  or electronic-load module. See [`review/known_risks.md`](review/known_risks.md).

## v0.3.0 — 2026-09-14

- Added: `scripts/run_hardware_self_check.py` — a standalone script that
  exercises the driver's full read-only API against a real N6700 and
  writes a JSON/Markdown report, plus one opt-in guarded output test
  (enable/measure/disable one channel) requiring four explicit,
  no-default parameters and a typed confirmation.
- Added: `tests/hardware/` — the same coverage as individually-reported
  pytest tests, gated behind `N6700_HIL_ENABLED`/`N6700_RESOURCE` (and five
  separate explicit signals for the guarded output test). Skipped by
  default; never falls back to the simulator.
- Added: `docs/hardware_acceptance_tests.md` and
  `tests/unit/test_hardware_self_check_script.py` (verifies the script's
  logic against the simulator, since no real hardware was available to
  test it against directly).
- Known limitations: neither tool has actually been run against real
  hardware yet — see [`review/known_risks.md`](review/known_risks.md).

## v0.2.0 — 2026-09-13

- Added: real LPDS-008 protocol tracing via `connect(protocol_trace=...)`,
  built on `scpi_driver_core.tracing` (`InstrumentedTransport`, `Tracer`,
  `JsonlTraceSink`/`RecordingTraceObserver`, optional `Redactor`).
- Added: `wait_for_voltage_in_range`/`wait_for_current_in_range`, bounded
  polling built on `scpi_driver_core.execution.polling.poll_until`.
- Added: optional retry for idempotent raw queries —
  `query_scpi(..., retry_attempts=, retry_delay_s=)`, built on
  `scpi_driver_core.execution.retry`.
- Added: `set_raw_scpi_guard`/`enable_raw_scpi`/`disable_raw_scpi`, an opt-in
  confirmation guard (`scpi_driver_core.execution.guards.ConfirmationGuard`)
  in front of `write_scpi`/`query_scpi`. Off by default; existing raw-SCPI
  behavior is unchanged unless a guard is explicitly set.
- Changed: the Robot Framework adapter's `Wait Until N6700 Voltage Is In
  Range` keyword now delegates to the driver's `wait_for_voltage_in_range`
  instead of its own polling loop; added `Set/Enable/Disable N6700 Raw SCPI
  Guard` keywords.
- All additions are backward compatible; no existing method's default
  behavior changed.

## v0.1.0 — 2026-09-13

- Added: Python-first `keysight_n6700` driver with an optional Robot
  Framework adapter, per the Lab pyDrivers Standard.
- Added: LPDS-013 capability model, LPDS-014 configuration model, LPDS-017 AI
  contract, LPDS-019 call/protocol conformance suite.
- Added: multi-session support (`alias=`) in one driver instance.
- Changed: rebuilt on `scpi-driver-core` for transport/SCPI-client plumbing;
  replaced the previous ad hoc exception hierarchy with LPDS-007's
  `DriverError` hierarchy.
- Packaging: moved to `src/` layout; Robot Framework library moved to
  `adapters/robotframework/`.
- Known limitations: no real-hardware run yet; see
  [`review/known_risks.md`](review/known_risks.md).

See [`history/v0.1.0.md`](history/v0.1.0.md) for the full record.
