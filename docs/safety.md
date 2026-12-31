# Safety

- `connect()` is non-invasive: no reset, no output changes, no protection
  clear, no nonvolatile writes, unless explicitly requested
  (`reset_on_connect=True`, `clear_errors_on_connect=True`).
- Typed setpoint methods (`set_dc_voltage`, `set_dc_current`, ...) never
  enable an output or load input. `enable_output()` / channel
  `.set_input(True)` are separate, explicit calls, so a script cannot
  accidentally energize a channel while only meaning to program it. Some
  `configure_*` methods can also enable, but only when asked to
  (`output=True`, `input_on=True`); the default is off.
- Every typed enable follows one set of rules: `enable_output()`,
  `set_power_outputs()`, `set_load_inputs()`, `set_channel_enabled()`, a
  channel's `output_on()` / `set_output(True)` and `input_on()` /
  `set_input(True)`, the `configure_*` methods below and the Robot keywords
  built on them. They read the SCPI error queue back empty and read the present
  output state, then enable and verify with `*OPC?` and `OUTP?`. If that fails,
  an output that was OFF is switched off again and one that was already ON
  stays ON, and the error says which. With several channels this is decided for
  each one. Raw SCPI is not covered.
- `configure_smu_voltage_priority(output=True)` and
  `configure_smu_current_priority(output=True)` enable the output last, after
  reading the SCPI error queue back empty, and verify it with `*OPC?` and
  `OUTP?`. This holds with `verify=False` and with strict error checking off:
  `verify=False` skips the check only in a call that does not energize. A
  failed setting never switches the output on. If the output was already ON it
  stays ON and the error says so; if enabling an OFF output fails, the driver
  attempts output-off and adds the outcome to the error.
- The electronic-load methods `configure_load_cc`, `configure_load_cv`,
  `configure_load_cr` and `configure_load_cp` follow the same rules with
  `input_on=True`. Their errors call the load input "output", as the instrument
  does. Switch a load that is still ON off yourself, for example in the test
  teardown.
- A load channel's `input_on()`, `input_off()` and `set_input()` switch the
  input through the same verified path (`*OPC?` and `OUTP?`, or `SIM:LOAD:INP?`
  for `SIM_LOAD`); a readback that does not match raises
  `DriverOperationUncertainError` (`LPDS-STA-020`). Switching on first reads the
  error queue back empty and follows the rules above: an OFF input that fails to
  switch on is switched off again, an input that was already ON stays ON and the
  error says so. Switching off sends the input-off before anything else, never
  reads the error queue before it, and does not wait for another thread's call
  on the alias: it goes out at once and is repeated and verified once the alias
  is free.
- These configure-then-enable calls hold the alias from the first setting to
  the enable readback: another thread's setting or output switch on the alias
  waits until they end. An emergency output-off (`shutdown_all()`, `OUTP OFF`,
  a teardown) does not wait and goes out between two commands; the call then
  does not switch the output or input on, switches it off and verifies it (even
  one that was ON before) and raises `DriverInterlockError` (`LPDS-SAF-030`).
- `clear_protection()` holds the alias for the whole call. It switches the
  output off and reads that back before it sends `OUTP:PROT:CLE`, because the
  clear returns an output to its state before the fault. If the OFF cannot be
  confirmed, the latch is not cleared. `restore_output=True` follows the enable
  rules above, including `LPDS-SAF-030` after an emergency output-off.
- Changing a source range while the output is ON may cause a temporary output
  dropout, so every typed source method that takes a range
  (`set_voltage_range`, `set_current_range`, and the `voltage_range=` /
  `current_range=` arguments of `set_voltage_setpoint`, `set_current_limit`
  and `set_current_setpoint`) refuses it with `LPDS-SAF-020` unless
  `allow_output_glitch=True` is passed.
- `disconnect()` / `disconnect_all()` attempt a best-effort shutdown of every
  installed channel first (`shutdown_all()`), unless
  `set_auto_shutdown_on_disconnect(False)` was called — use that only when
  another safety controller (external interlock, a bench manager) already
  owns output state.
- `disconnect()`, `disconnect_all()` and `connect(replace=True)` do not wait with
  outputs ON for a call another thread is making on that alias, such as arming a
  transient. They send `OUTP OFF` at once, between two of its commands, then wait
  and do the normal verified shutdown. Nothing is sent early if the shutdown on
  disconnect is off or a digitizer capture is held. The early output-off is never
  the confirmation: if the shutdown cannot be verified afterwards, a disconnect
  raises and a replacement logs an error. This includes a session that a
  transport fault has already ended: nothing can be sent or read back, so a
  disconnect closes it and raises `DriverOperationUncertainError`
  (`LPDS-SAF-010`); the outputs may still be ON (#132). Only with the shutdown on
  disconnect turned off is nothing reported. `disconnect_all()` closes its sessions
  one after the other, so this applies to each session when its turn comes.
- `connect(replace=True)` touches the existing session only after the new one has
  opened and identified itself. A replacement that cannot open (unreachable host,
  missing PyVISA, busy VISA resource, wrong instrument) sends nothing to the
  existing session: its outputs stay as they are and the alias stays connected.
  A replacement that does open switches the old session's outputs off (unless the
  shutdown on disconnect is off) before the new session is published.
- `n6700ctl` changes only the channels a command targets: closing its session
  does not switch off other channels, even when connecting fails. Only
  `shutdown-all` and `output-off` on all channels (its default) keep the
  shutdown on disconnect.
- Typed writes are verified by default (`settings.safety.strict_error_checking`,
  `set_strict_error_checking()`): the driver reads the SCPI error queue after
  each write and raises `DriverCommandRejectedError` if it holds anything. That
  includes an error left by an earlier raw command, so call `check_errors()`
  or `drain_errors()` after `write_scpi()`. The command has already been sent
  when the error is raised, so an output-off still takes effect. Turning the
  check off means a rejected limit or protection setting goes unnoticed; it
  does not turn off the digitizer lease.
- While a digitizer capture is held (from `configure_digitize()` until the fetch
  or `abort_digitize()`), typed calls from any other thread on that connection
  raise `DriverResourceBusyError` before anything is sent. That includes
  `measure_*`, `fetch_*`, setpoint reads and setpoint writes: a `MEASure` query
  would overwrite the captured buffer. Any thread can still switch an output or
  load input off and verify it, abort a transient, run `shutdown_all()`, read
  the output state, operation status and protection status, and drain the error
  queue. The thread that owns the capture keeps its typed access except for
  calls that would destroy the capture: `measure_*`, `wait_for_*_in_range()`
  (both send `MEASure`), `self_test()` (`*TST?` forces a reset) and
  `restore_measurement_defaults()` / `restore_load_measurement_defaults()`
  (they rewrite the `SENS:SWE:*` / `SENS:FUNC:*` sweep settings, on any load
  channel of that connection) raise `DriverResourceConflictError`, with the
  same error code as a refused raw `MEAS`. Fetch or abort the capture first.
  Whether an N679xA keeps a completed, unfetched buffer across a sweep change
  is not documented and has not been bench-checked, so the restore is refused
  to be safe (#102); reading the sweep settings stays allowed.
- `reconnect()` switches no output and resets nothing: whatever was ON or running
  may still be. It drops all channel handles and everything cached about the
  instrument, so check the state and configure profiles again afterwards. It is
  refused while a digitizer capture is held on a working session.
- `shutdown_all()` sends the transient aborts and `OUTP OFF` before it reads the
  error queue. Errors queued earlier are logged, and do not make a shutdown with
  outputs read back OFF fail; an abort the instrument rejects does.
- Paralleled output groups (`SYST:GRO:DEF`, #73). The shutdown behind
  `shutdown_all()`, `safe_shutdown()` and the shutdown on disconnect reads the
  channel set from `SYST:GRO:CAT?` and `SYST:CHAN:COUN?` on every run, so it does
  not rely on a cached discovery. It switches off and reads back each
  addressable output: each group through its lowest channel (the master), as the
  N6705 Programmer's Reference documents, and every channel `1..count` the
  catalog does not mention on its own. Ungrouped, the commands are the same as
  before (`OUTP OFF,(@1:N)`, `OUTP? (@1:N)`), with one `SYST:GRO:CAT?` query
  between them. `OUTP OFF,(@1:N)` always goes out before that query, also on a
  grouped mainframe, where the instrument may refuse it (+312) and the masters
  then get their own `OUTP OFF` (#127). The result lists every physical channel; a member reports its
  master's readback, because the instrument refuses `OUTP?` to a member (+312).
  What the manuals leave open, and how the driver plays it safe:
  - Whether `SYST:CHAN:COUN?` counts physical channels or groups once outputs
    are grouped. The driver uses the union of the catalog and `1..count`, so it
    gets the same set either way.
  - Whether `SYST:GRO:CAT?` reports a group that is defined but not yet in
    effect (a group takes effect only after a reboot). Such a "member" would
    still be an independent output, so the shutdown also sends `OUTP OFF` to each
    member on its own. With the group in effect the instrument refuses that with
    +312 and changes nothing (its master is already off); these +312 errors are
    then in the error queue, and `shutdown_all()` empties the queue and logs
    them with any other queued errors, also with strict error checking off (#138).
  - Whether a mainframe with N678xA SMUs answers `SYST:GRO:CAT?` (grouping does
    not apply to N678xA). If the query fails or its reply cannot be parsed, the
    shutdown relies on the `OUTP OFF,(@1:count)` it has already sent and logs a
    WARNING. If the query gets no reply at all, the session is lost: the outputs
    were commanded off but cannot be read back, so the shutdown raises. Discovery
    then raises the timeout too.
  None of this has been confirmed on a grouped mainframe yet
  (`docs/BENCH_RUNBOOK_BACKLOG.md` section 5).
- Electronic-load SCPI commands are refused for a real module unless its
  model matches `keysight_n6700.module_capabilities.LOAD_PREFIXES`
  (currently `N679x` — N6791A/N6792A, per the official Keysight
  documentation — plus the simulator's `SIM_LOAD`). Do not add a real model
  prefix to that tuple without verifying its command set against the
  manufacturer's programming guide.
- `write_scpi()` / `query_scpi()` bypass every typed safeguard above. Use
  them for diagnostics, not as a way to work around a typed method's
  restriction. `set_raw_scpi_guard(phrase)` can require an explicit
  `enable_raw_scpi(phrase)` before either will run — off by default, so
  existing scripts are unaffected unless a guard is configured.
- Read-only checks, the N679xA electronic-load write path (priority mode,
  level setpoints, input on), and the standalone *guarded output test*
  (`test_guarded_output_enable_measure_disable`) have all now been run
  against real hardware — see [`review/known_risks.md`](../review/known_risks.md)
  for what's still simulator-only (a genuine SMU module, protection
  trip/clear, remote/local control). Treat any first real-hardware
  energizing run of your own as a new-instrument acceptance test: verify
  wiring, polarity, and DUT limits, and keep an operator present for first
  energization.
