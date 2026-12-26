# Safety

- `connect()` is non-invasive: no reset, no output changes, no protection
  clear, no nonvolatile writes, unless explicitly requested
  (`reset_on_connect=True`, `clear_errors_on_connect=True`).
- Typed setpoint methods (`set_dc_voltage`, `set_dc_current`,
  `configure_smu_voltage_priority`, ...) never enable an output or load
  input. `enable_output()` / channel `.set_input(True)` are separate,
  explicit calls, so a script cannot accidentally energize a channel while
  only meaning to program it.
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
