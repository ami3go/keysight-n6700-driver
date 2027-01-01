# Bench runbook: closing issues #34, #35, #36

Everything here needs a person at the bench. Nothing below runs unless you set
the opt-in variables yourself. Retain all output under `results/bench_<date>/`
and attach it to the matching issue. Do not record a verdict that the evidence
does not support.

## 0. Common setup

Bench: N6700C (ch1 N6775A, ch2 N6791A), Ethernet.

```bash
export N6700_HIL_ENABLED=true
export N6700_RESOURCE=<mainframe IP>
export N6700_CONNECTION_TYPE=ethernet
export RUN=results/bench_$(date +%Y%m%d); mkdir -p $RUN
python scripts/run_hardware_self_check.py --resource "$N6700_RESOURCE" \
    --connection-type ethernet | tee $RUN/self_check.txt
```

Precondition for every section: both outputs OFF, load inputs OFF, no DUT
connected. Pass: self-check reports all checks passed.

## 1. Issue #35: remote/local and `*RST`

Prerequisite: section 0 passes; error queue empty (`SYST:ERR?` returns `0,"No error"`).

1. `*RST` vector:
   ```bash
   N6700_HIL_PROTOCOL_TEST_ENABLED=true N6700_HIL_PROTOCOL_ALLOW_RESET=yes \
     pytest tests/hardware/test_hardware_protocol_conformance.py -k reset-device -v \
     | tee $RUN/reset_vector.txt
   ```
   Pass: vector passes; afterwards both channels OFF and error queue empty.
2. Remote/local: with the front panel visible, exercise `get_remote_state`,
   `set_remote_state`, `remote_lockout` over Ethernet (a short script is fine;
   save it to `$RUN/`). Record, per call, what the instrument accepted, what
   the front panel did, and any `-1xx` errors.
   Pass: either lift the simulator-only gate in the conformance test for the
   behaviour that works, or document the calls as unsupported on real hardware
   (`docs/troubleshooting.md`).
3. Attach `$RUN/` to #35 and open a PR with the gate/doc change.

## 2. Issue #34: SMU (N678xA)

Prerequisite: an N678xA installed; power-cycle the mainframe; section 0 passes
and discovery lists the SMU.

1. Read-only self-check plus full LPDS-019 run:
   ```bash
   N6700_HIL_PROTOCOL_TEST_ENABLED=true \
     pytest tests/hardware/test_hardware_protocol_conformance.py -v | tee $RUN/smu_conformance.txt
   ```
   Pass: `set-smu-mode` and `get-smu-mode` no longer skip and pass.
2. Guarded HIL test for SMU priority-mode switching (does not exist yet: write
   it following the other `tests/hardware/` gates, outputs OFF at start and end).
3. Add the SMU cell to `docs/ARB_CAPABILITY_MATRIX.md`; attach `$RUN/` to #34.

## 3. Issue #36: LPDS-010 Domain J

Prerequisite: #35 done; #34 done or its gap listed.

1. Work the Domain J checklist items one by one; record evidence per item
   (file in `$RUN/`, or "not attempted: reason").
2. Re-run hardware acceptance (`docs/hardware_acceptance_tests.md` §1-§7).
3. Soak and fault injection (`docs/ROADMAP.md` phase 2): hours-long buck run
   plus injected transport faults (`docs/SIMULATOR_FAULT_INJECTION.md` for the
   fault shapes). Pass: no stale lease, safe state after every fault.
4. Decide `stable` (phase 4) and record it in both READMEs, or list the
   remaining gaps. Until all of the above pass, keep the scoped label and
   `untested`.

## 4. Issue #102: does an N679xA capture survive a sweep change?

Prerequisite: section 0 passes; an N679xA load channel; no DUT connected.

- Complete a short digitizer capture (e.g. 100 points, bus trigger), then,
  before `FETC:ARR`, send the sweep defaults by raw SCPI (`SENS:SWE:OFFS:POIN 0`,
  `SENS:SWE:POIN 1024`, `SENS:SWE:TINT 2.048e-05`, `SENS:FUNC:VOLT ON` for the
  channel) and then fetch. Record the point count and values returned, the
  operation status and any `SYST:ERR?` entries, in `$RUN/sweep_change_buffer.txt`.
  Pass for relaxing #102: the fetch returns the original 100 points unchanged
  and no error is queued. Until then the driver keeps refusing
  `restore_measurement_defaults()` during a held capture.

## 5. Issue #73: paralleled output groups (`SYST:GRO`)

Prerequisite: section 0 passes; two identical, non-SMU modules (e.g. two
N6775A, or two N6791A) whose output and sense terminals are wired in parallel
as the user's guide describes; no DUT connected. Restore the grouping
afterwards (`SYST:GRO:DEL:ALL`, `SYST:REB`) and remove the parallel wiring.

1. Before grouping, record `SYST:CHAN:COUN?` and `SYST:GRO:CAT?`.
2. `SYST:GRO:DEF (@1,2)` (adjust to the paralleled channels). Without rebooting,
   record `SYST:GRO:CAT?`, `SYST:CHAN:COUN?`, and whether `OUTP ON,(@2)` /
   `OUTP OFF,(@2)` are accepted (`SYST:ERR?`). This answers whether the catalog
   reports a group that is not yet in effect.
3. `SYST:REB`, reconnect, then record `SYST:CHAN:COUN?` (physical channels or
   groups?), `SYST:GRO:CAT?`, `SYST:CHAN:MOD? (@1:N)`, and the replies and
   `SYST:ERR?` entries for `OUTP? (@2)`, `OUTP OFF,(@2)` and `OUTP OFF,(@1:N)`
   (does one member in a channel list reject the whole command, or only that
   channel?). Note whether `OUTP? (@2)` answers at all or times out.
4. With the group in effect: `OUTP ON,(@1)` at 0 V, then `shutdown_all()`;
   save the protocol trace and the returned result. Pass: every channel,
   including the member, is reported, the outputs are OFF on the front panel,
   and the trace shows `OUTP OFF` and `OUTP?` to the masters only (plus the
   member `OUTP OFF` that the instrument refuses with +312).
5. Run `discover_modules()` and `list_channels()`; pass: only the masters
   are listed and `channel_groups()` matches `SYST:GRO:CAT?`.
6. If an N678xA is installed, record whether `SYST:GRO:CAT?` answers on that
   mainframe and what it returns: a reply, only a `SYST:ERR?` entry, or nothing
   until the timeout. With no reply the driver loses the session: discovery
   fails and a shutdown cannot be verified (#127).

Record everything in `$RUN/channel_groups.txt` and attach it to #73. Any
answer that differs from the driver's assumptions in `docs/safety.md`
("Paralleled output groups") needs a driver change.

## 6. Issue #129: `OUTP:PROT:CLE` after an output-off

The Programmer's Reference says the clear restores the output "to the state it was
in before the fault condition occurred". The driver relies on an `OUTP OFF` sent
while the channel is tripped to change that state. Run the guarded test, with no DUT
connected; the variables are in `docs/hardware_acceptance_tests.md` section 8:

```bash
pytest tests/hardware/test_hardware_protection_trip.py -v | tee $RUN/protection_trip.txt
```

Attach the JSON files from `results/hardware_protection_trip/` as well. The test does
the following for an OVP, a coupled and an OCP trip; by hand, for OVP:

1. Output ON, trip it (for example lower the OVP below the setpoint). Record
   `OUTP? (@1)` while it is tripped. If it reads 0, `restore_output=True` never
   restores the output.
2. Remove the cause, send `OUTP OFF,(@1)`, then `OUTP:PROT:CLE (@1)`; pass:
   `OUTP? (@1)` reads 0 and the output voltage stays at zero.

## What I can do afterwards

Hand me the `results/bench_<date>/` logs and I will write the gate/doc changes,
the SMU HIL test, and the README/known_risks updates from them.
