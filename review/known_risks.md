# Known risks and deliberate scope decisions — v0.8.0

This driver targets **software-verifiable full LPDS conformance**: every
requirement checkable without real hardware or organization-scale tooling is
implemented and tested for real, not stubbed. What real hardware or a larger
team would add is listed here explicitly, per LPDS-001 §32's allowance for a
solo/small-team project to document a gap honestly rather than fake
compliance or silently drop it.

**Reviewed against v0.8.0, 2026-10-22.** Dated "Update"/"Closed"/"Open" entries
below keep their original dates; the summary here is the current picture.

**Update 2027-01-01 (v0.11.0rc1):** all hardware evidence below predates this
release candidate. The shutdown, protection-clear, enable and discovery command
sequences have changed since and have run on the simulator only. Until the
acceptance suite is repeated, treat the "pass" entries as evidence for v0.10.0
and earlier. What to run is listed in `history/v0.11.0rc1.md`.

| Area | State at v0.8.0 | Evidence |
| --- | --- | --- |
| N6775A + N6791A path on one N6700C | Hardware acceptance §1-§7 pass; README label "fully tested for the N6775A + N6791A path" (scoped) | `docs/hardware_acceptance_tests.md`, `results/` |
| Overall LPDS-001 §9 status | `untested` | README |
| Source LIST/ARB capability matrix (issue #21) | Fail-closed, vendor-verified; the bench N6775A has no Option 054 and is correctly denied | `docs/ARB_CAPABILITY_MATRIX.md` |
| Source LIST/ARB on real hardware | **Not run**: no Option 054 module on the bench | `results/scope_hil/20261016-n6775a-transient-pytest.log` |
| Load LIST/ARB on real hardware | Passed with real current (buck run) | `results/hardware_buck_regulation/` |
| Transport-fault lease recovery (issue #14), core pin (issue #15) | Closed | PR #28, issue comments |
| SMU (N678xA), protection trip/clear, remote/local, `*RST` | Not exercised on hardware | `docs/ROADMAP.md` phases 2-3 |
| LPDS-010 Domain J, soak/fault injection | Not attempted | `docs/ROADMAP.md` phase 2/4 |

## Real hardware: one read-only run done, most of the surface still untouched

Updated 2026-09-14: `scripts/run_hardware_self_check.py`'s read-only checks
have now actually been run against a real N6700C mainframe (192.168.0.6,
firmware E.02.09.3271, channel 1 a power-supply-family module, channel 2 an
`N6791A`) — 43/43 passed. This is the first real-hardware contact this
driver has had. It immediately found two real things the simulator could
not have:

1. The default communication timeout (5s, the transport's own default) is
   too short for `*TST?` on real hardware (~5.4s here), which faulted the
   connection and cascaded into every later check failing. Fixed: both the
   script's `--timeout-s` and `tests/hardware`'s `N6700_TIMEOUT_S` now
   default to 15s instead of the transport default.
2. `N6791A` (channel 2) answers `VOLT?`/`CURR?`/`MEAS:VOLT?`/`MEAS:CURR?`/
   `OUTP?` correctly but never replies at all to `FUNC:MODE?` — it times
   out and faults the connection rather than erroring.

**Update 2026-09-14 (later the same day):** reading the official Keysight
N6705C User's Guide / Programmer's Reference (see `Keysight_documents/`)
resolved finding 2 correctly: `N6791A`/`N6792A` (`N679xA`) are genuine
**Electronic Load Modules** (100W/200W), not power supplies — `FUNC:MODE?`
hung not because it's forbidden for this family specifically, but because
it was never a valid N6700 command for *any* module family. The real
command is plain `FUNCtion` (`FUNC CURRent|VOLTage`, two modes, for the
N678xA SMU; `FUNC CURRent|VOLTage|RESistance|POWer`, four modes, for
N679xA), and the load's input terminals are switched with the ordinary
`OUTP` command (the manual explicitly notes the load's input is called
"Output" throughout). Both `module_capabilities.classify_module()` (now
`electronic_load`, not `power_supply`) and `SMUChannel.set_smu_mode`/
`get_smu_mode` (now `FUNC`, not `FUNC:MODE` — the same bug, just never
noticed for the SMU because no real SMU has been tested yet) were fixed.
See `tests/unit/test_module_capabilities.py` and
`tests/unit/test_electronic_load_channel.py`.

The real N679xA command set (priority mode, level setpoints, input on/off)
is now implemented in `ElectronicLoadChannel`, verified against the
official documentation and, for read-only queries
(`FUNC?`/`VOLT?`/`CURR?`/`OUTP?`), against real hardware.

**Update 2026-09-14 (write path verified):** the write path has now also
been run against real hardware, wired for a real closed-loop test — channel
1 (`N6775A`, power supply) physically connected to channel 2 (`N6791A`
load) by the user, both channels explicitly confirmed by the user
beforehand. Channel 1 set to 12V/1A limit; channel 2 set to current
priority at 1.0A (`FUNC CURR,(@2)` then `CURR 1,(@2)`), both readback-
verified before either channel was enabled. With channel 1 enabled and
channel 2's input still off, channel 1 read ~12V/~0A (open circuit, as
expected). With channel 2's input then turned on (`OUTP ON,(@2)`), channel
1 measured 11.98V/0.9996A and channel 2 measured 11.98V/0.9998A — the load
sank the commanded 1A, matching the supply's delivered current. No SCPI
errors at any point; both channels confirmed OFF after shutdown. This
confirms the entire real N679xA command path this release added: `FUNC`
(priority mode), `CURR` (level), and `OUTP` (input on/off).

**Update 2026-09-14 (100-point CV/CC/CR/load-CV sweep):** a much more
thorough real-hardware run followed the single-point write-path check
above, still with channel 1 (`N6775A`) wired into channel 2 (`N6791A`)'s
load input, capped by a hard 20V/2A safety envelope (independent of any
per-phase expectation — an immediate abort-and-shutdown trigger, never
reached). 100 points across 4 phases, 25 each:

1. **PS CV region** — load held at a fixed 0.2A while the supply's voltage
   setpoint was swept 2V→20V. Supply voltage tracked its setpoint to within
   millivolts at every point; load current stayed at 0.2A throughout.
2. **PS CC crossover** — supply fixed at 20V/1.0A limit, load's current
   setpoint swept 0.2A→1.8A. Below 1.0A: bus held at 20V, current tracked
   the load's setpoint exactly (CV region). At/above 1.0A: supply current
   pinned at 1.000–1.002A and its voltage collapsed to ~0.07V — a sharp,
   correct CC crossover exactly at the programmed limit.
3. **Load CR mode** — fixed 20Ω, supply voltage swept 2V→20V. Measured load
   current matched V/R (Ohm's law) to within ~0.3% at every point.
4. **Load CV (voltage-priority) mode** — supply fixed at 15V/1.0A limit,
   load's own `CURR:LIM` set to 1.0A, load's voltage target swept
   20V→2V. Load stayed inactive (~0A) for every target at or above the bus
   voltage, and clamped at its 1.0A `CURR:LIM` the instant the target
   dropped below it — since the load's `CURR:LIM` and the supply's own
   current limit were both 1.0A, the two loops coupled and the bus voltage
   tracked the falling target rather than settling on a plateau (correct,
   expected behavior given equal limits on both sides, not a bug).

All 100 points passed with zero envelope violations and zero SCPI errors;
both channels confirmed OFF after every phase's guaranteed shutdown. This
is the strongest real-hardware evidence so far for the entire N679xA write
path plus the supply's CV/CC crossover behavior. Implemented as
`tests/hardware/test_hardware_load_sweep.py`
(`test_ps_to_load_cv_cc_cr_sweep`), gated behind its own explicit signals —
see [`docs/hardware_acceptance_tests.md`](../docs/hardware_acceptance_tests.md).

**Update 2026-09-14 (standalone guarded output test run):**
`test_guarded_output_enable_measure_disable` — the actual pytest test, not
an ad hoc script — has now been run for real too, on channel 1 at the same
12V/1A already reviewed for the earlier tests in this file: passed, output
disabled and `safe_shutdown()` verified afterward. The same run also
exercised `test_every_electronic_load_channel_reports_mode_and_measurements`
(added when the N679xA read-only checks were implemented, but not
previously confirmed against real hardware) — all 12 tests in
`tests/hardware/test_hardware_acceptance.py` passed. Final state confirmed
independently afterward: both channels off, error queue empty.

**Update 2026-09-14 (LPDS-019 conformance realized against real hardware):**
LPDS-001 §9 defines `stable` status specifically as "LPDS-019 conformance
passes against real hardware." Until now that was structurally impossible
to satisfy: `tests/conformance/test_driver_call_protocol_conformance.py`
asserts the exact outbound SCPI text via `ScriptedScpiTransport.history`, a
simulator-only recording feature no real VISA/TCP transport exposes.
`tests/hardware/test_hardware_protocol_conformance.py` closes this by
realizing the same `protocol_vectors.yaml` vectors against real hardware
using `connect(protocol_trace=RecordingTraceObserver())` — the LPDS-008
tracing mechanism — as the source of outbound history instead. Run against
the real N6700C: **18 of 24 vectors passed** (and a 19th, `enable-output`,
passes when its explicit output-energizing confirmation is given). The
remaining 5: 2 are permanently simulator-only by design (`connect-simulated`,
and `set-load-mode`'s `SIM:LOAD:*` placeholder syntax — real N679xA load
conformance is covered by `test_hardware_load_sweep.py` instead), 2 need a
real SMU module this mainframe doesn't have, and 1 (`reset-device`, `*RST`)
is gated behind its own explicit signal and was not exercised this run —
resetting the whole instrument wasn't asked for, so it wasn't done.

This run also surfaced two real, vector-specific findings, both fixed in
the real-hardware test rather than the driver (neither is a driver bug):
`get_identity()`'s manufacturer string is `"Keysight Technologies"` (title
case) on real hardware vs. the simulator's `"KEYSIGHT TECHNOLOGIES"`
(uppercase) — the driver's own manufacturer check already normalizes case
(`driver.py`'s `_validate_identity`), so the real-hardware test now does
too. And `channel_count()`'s vector expects `4` (the simulator's fixed
fixture topology) but a real mainframe reports however many modules are
actually installed (`2`, here) — checked for type/positivity on real
hardware, not exact equality.

**Scoped label, 2026-10-22:** the driver is marked *fully tested for the
N6775A + N6791A path* — one N6700C (firmware E.02.09.3271), channel 1 an
N6775A, channel 2 an N6791A. That claim covers exactly the hardware
acceptance modules in `docs/hardware_acceptance_tests.md` §1-§7 passing on
that combination, and nothing else: no SMU, no other load or supply model,
no other mainframe or firmware, no protection trip/clear, no remote/local
control, no `*RST` vector. It is a label for that combination, not a
change to the overall status below.

Driver status remains `untested` (LPDS-001 §9), not `stable` — real LPDS-019
conformance evidence now exists for the power-supply/electronic-load path,
but not yet for a real SMU, and the remaining items below are still open.
Before calling it `stable`:

- Repeat the read-only run *and* the LPDS-019 conformance run against a
  mainframe with a genuine SMU module (`N678x`) installed — the one run so
  far had none, so `get_smu_mode`/SMU priority-mode switching remain
  simulator-only for the write path, and 2 of the 24 vectors stay skipped.
- Verify `get_remote_state`/`set_remote_state`/`remote_lockout`, which are
  currently gated to the simulator transport only (see `docs/troubleshooting.md`)
  because real N6700 remote/local SCPI behavior has not been checked.
- **Closed 2026-10-09:** `tests/hardware/test_hardware_load_digitize.py`
  passed against N6700C `MY56320259` at 192.168.0.6, channel 2 (N6791A),
  then the complete downstream six-case DUT transient matrix passed using
  a 1.5 A current-level trigger, 1024 points, 20.48 µs/sample, and 512
  pre-trigger points. All edges were centered at sample 511–512; both
  channels were independently confirmed off afterward with no protection
  flags and an empty error queue. Evidence is retained under
  `results/load_transient/20261009_n6791a_internal_buffer/`. Remaining
  qualification risk is broader trigger/topology coverage, not whether the
  N6791A current-level trigger and pre-trigger buffer work at all.
- **Closed 2026-10-12:** a live DUT load-transient scope capture against the
  same N6700C, now with channel 1 (N6775A, plain power supply) energized
  alongside channel 2 (N6791A) rather than idle, hung on `configure_digitize`
  every time. Protocol tracing isolated the exact stuck command:
  `SENS:SWE:POIN? (@1)` — channel 1 answers `SENS:FUNC:VOLT?/CURR?` (ordinary
  measurement enables) but never replies at all to `SENS:SWE:POIN?`, the
  same silent-hang-instead-of-SCPI-error failure mode already known for
  `FUNC:MODE?` on N679xA. `_verify_digitize_shared_memory()`'s shared-512K-
  point-budget loop queried every channel reporting an enabled measurement
  function, assuming that implied a real SWEep subsystem; a plain power
  supply can report the former without having the latter at all. Fixed by
  gating the loop on discovery-time `supports_digitizing` classification
  instead. Confirmed working on real hardware afterward:
  `scripts/run_load_transient_test.py` energized both channels, stepped the
  load current 100 mA → 2.5 A through a 0.5 A trigger, and captured the
  voltage transient with the edge landing at sample 511 of an expected 512.
  Both channels were independently confirmed off afterward with an empty
  error queue. Evidence is retained under
  `results/load_transient/20261012T082457Z_dut_scope_test/`.
- Complete the full LPDS-010 review checklist's Domain J (hardware
  qualification, performance, compatibility), which is entirely
  hardware-dependent and not attempted here.

**Open 2026-10-22 — N6700C source Arb trigger dialect:** on N6700C firmware E.02.09 the ARB
start trigger is mainframe-wide (`TRIG:ARB:SOUR` takes no channel list; the channel-scoped form
returns `-108`), confirmed on hardware for the N6791A load (`docs/LOAD_LIST_ARB.md`). The driver
still classifies *source* Arb on an N6700C as `channel_scoped`, so `configure_voltage_transient_trigger()`
fails there. The guarded Arb HIL runner (`docs/ARB_HIL_RUNNER.md`) fails such a case closed before
enabling the output. Not fixed: it needs evidence from an Option 054 source module, which this
bench does not have.

**Open 2026-10-14 — source-voltage transient physical qualification:**
finite voltage LIST/UDEF ARB, `VOLT:SLEW`, trigger readiness, completion,
abort, and safe-shutdown recovery are implemented and verified against the
simulator and exact outbound SCPI history. A confirmation-gated N6775A HIL
test is included, but was not run for v0.7.0. No claim is made yet for real
amplitude, dwell, transition time, overshoot/undershoot, trigger latency, or
jitter. Those require the independent oscilloscope matrix and retained
evidence in `docs/VOLTAGE_TRANSIENT_IMPLEMENTATION.md`; unattended production
use remains out of scope until those gates and fault/soak tests pass.

**Update 2026-10-15 — waveform-generator review remediated in software:**
continuous initiation is disabled before every abort/shutdown; external-trigger
readiness uses the operation event latch; the expanded shapes, current
profiles, sequences/files, constant-dwell and STEP APIs have deterministic
coverage. Discovery now exposes ARB only on N6705 mainframes, N6784A alone is
classified for bipolar voltage envelopes, and sequence programming probes the
installed firmware's 0-based or 1-based step convention. These changes close
the code-review findings, but not the hardware evidence gap: external trigger,
continuous abort, both observed step-number conventions, N6784A bipolar output
and each ARB family still require guarded real-hardware/DSO qualification.

## No `lpds-core` shared package exists yet

LPDS-003 (`BaseInstrument`) describes a shared package most drivers in this
ecosystem would build on; LPDS-005 §8.4 states a driver "shall" declare a
compatible `lpds-core` version. No such package has been published yet —
only the transport/SCPI-client layer (`scpi-driver-core`, satisfying LPDS-004)
exists. `src/keysight_n6700/base.py` implements the LPDS-003 contract
(9-state machine, session registry, `_execute_operation` wrapper, exception
translation, a reduced diagnostics export) **locally**, composing
`scpi-driver-core`'s `ScpiSession`/`SessionRegistry`/`ScpiClient` underneath.
If `lpds-core` is published later, migrating this driver to depend on it
instead of its local `base.py` is the natural next step — the hook surface
(`_build_transport`, `_validate_identity`, `_on_connected`,
`_apply_safe_state`) was written to make that swap plausible, but it has not
been attempted or proven.

## LPDS-008 evidence/logging is a software-verifiable subset

As of the `scpi-driver-core` integration pass, `connect(..., protocol_trace=...)`
wraps the transport in `InstrumentedTransport` and gives it a real
`Tracer`, so every write/read/open/close at the transport boundary is
recorded with sequence numbers, both clocks, and session/generation context
— to a `JsonlTraceSink` (path), a `RecordingTraceObserver` (in-memory, for
tests), or any custom `TraceObserver`. An optional `Redactor`
(`protocol_trace_redactor=`) can scrub sensitive payloads before they are
recorded. This is real LPDS-008 protocol-level evidence, not a
driver-specific approximation.

What is still not implemented is the full LPDS-008 §11 *results-directory*
tree (`events.jsonl` correlated against `measurements.csv`,
`evidence_manifest.json`, coverage/, attachments/, ...) — that is
infrastructure a *test harness* running against this driver would produce
by consuming the trace above and this driver's return values, not something
the driver itself should hard-code the shape of before a harness exists to
consume it. `export_diagnostics()` (driver/session summary) and
`N6700(audit_log_path=...)`'s higher-level JSONL audit trail remain the
other software-verifiable evidence pieces shipped directly by the driver.

## LPDS-019 conformance: 29 realized vectors, 64 documented exclusions

`tests/conformance/data/protocol_vectors.yaml` covers connection lifecycle,
identity, the error queue, voltage/current setpoints, output control,
measurement, SMU/load mode selection, source-transient slew/status/abort,
and one protocol-error path — a
representative slice across every conditional capability group, each a real
transport-boundary assertion. The remaining 64 device-facing methods are in
`exclusions.yaml`, each with a specific, reviewed reason (most: "same
protocol shape as an already-vectored method," a few: "planned for the next
conformance pass"). `test_every_device_facing_method_has_a_vector_or_exclusion`
enforces that this list cannot silently rot — a newly added device-facing
method fails CI until it gets a vector or an exclusion entry.

The original 24 vectors are also realized against real hardware by
`tests/hardware/test_hardware_protocol_conformance.py` (see the hardware
section above). The five new source-transient vectors skip there because the
dedicated N6775A HIL test has the required output-off, electrical-envelope,
confirmation, and cleanup gates. The two suites share their pass/fail logic
(`tests/conformance/checks.py`) so "what it means for a vector to pass"
cannot silently diverge between the simulator and real-hardware runs.

## LPDS-015 plugin/adapter packaging: one distribution, not two

LPDS-015 §8.2 says an adapter "should be packaged as its own independent
distribution." This repository ships the driver and the Robot Framework
adapter from **one** `pyproject.toml`/distribution
(`keysight-n6700-driver`), with the adapter as an optional extra
(`pip install ".[robotframework]"`) rather than a second PyPI package. This
matches the hub's own top-level `CONTRIBUTING.md` guidance (`adapters/` as a
subfolder of one driver repo) and this ecosystem's solo/small-team scale.
Both `lpds.drivers` and `lpds.adapters` entry points are still declared and
discoverable independently; installing the driver's core dependencies never
pulls in `robotframework`. Splitting the adapter into its own repository and
distribution remains straightforward if a second adapter (pytest, CLI, ...)
is added later and the coupling becomes awkward.

## LPDS-011 release process: no SBOM, no signed release yet

`release/` and a full `make_release.py`-equivalent build/sign/publish
pipeline are not implemented in v0.1.0. `version.py` is the single
authoritative version source; `CHANGELOG.md`/`history/v0.1.0.md` are
maintained by hand. Automating the full LPDS-011 §15 11-step release build
(SBOM, detached checksums, GitHub release automation) is deferred until this
driver has external consumers who need that level of assurance, per
LPDS-005's own explicit "add rigor once you need it" philosophy.

## Review checklist: not run item-by-item across all 8 LPDS-010 domains

Domains A (release identity), B (install/import), D (public API), E
(transport/protocol), F (errors), G (safety/resources), and K (AI
contracts) are substantively covered by what is built and tested here.
Domain C (architecture) is covered by this document and `docs/architecture.md`.
Domain J (hardware qualification) cannot be attempted without hardware (see
above). A full line-by-line pass through LPDS-010's ~150 checklist items has
not been performed and documented as such; treat this file as the honest
summary in its place for v0.1.0.
