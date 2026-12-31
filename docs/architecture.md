# Architecture

```text
adapters/robotframework/   Robot Framework keyword library (optional, thin)
        │  imports only the public API below
        ▼
src/keysight_n6700/
  driver.py          N6700 — the one public driver class
  base.py            BaseInstrument — LPDS-003 session lifecycle/state machine
  channel.py          import point of the typed per-channel API; its parts:
    channel_base.py     BaseChannel, profile codec, checked enable
    transient_lifecycle.py  transient state shared by sources and loads
    source_channel.py   PowerSupplyChannel, SMUChannel
    load_channel.py     ElectronicLoadChannel, load profiles
    load_digitizer.py   its digitizer (buffered measurements)
  module_capabilities.py   module-family classification
  capability_model.py      LPDS-013 capability discovery (@capability decorator)
  configuration.py         LPDS-014 configuration model
  exceptions.py             LPDS-007 public exception hierarchy
  _translate.py             scpi_driver_core exceptions -> LPDS-007 exceptions
  scpi.py                    N6700-specific SCPI formatting/parsing
  simulator.py               no-hardware simulator (ScriptedScpiTransport-based)
        │
        ▼
scpi_driver_core          Transport (VISA/TCP/simulated) + ScpiClient + ScpiSession
```

## Layers

- **`base.BaseInstrument`** owns session/alias registration, the LPDS-003
  9-state connection state machine, and `_execute_operation`, the one choke
  point every state-changing call passes through (state validation, the
  operation lock, exception translation). It knows nothing about SCPI text.
- **`driver.N6700`** is the only subclass. It builds the right
  `scpi_driver_core` transport for a `connection_type`, translates `*IDN?`
  manufacturer acceptance, and implements every public method — both the
  LPDS-002 canonical names (`set_dc_voltage`, `enable_output`, ...) and the
  richer typed accessors (`power_supply(channel)`, `smu(channel)`, ...).
- **`channel.py`** and the modules it re-exports hold per-module-type command construction
  (`PowerSupplyChannel`, `SMUChannel`, `ElectronicLoadChannel`). It talks to
  the driver only through a small `_DriverProtocol` (`query_scpi`/
  `write_scpi`/...), so it never depends on session/alias plumbing directly.
- **`capability_model.py`** and **`configuration.py`** are mixins `N6700`
  composes. Nothing device-specific lives in either; they are reusable
  patterns any LPDS driver could adopt.
- **`adapters/robotframework/`** holds one `N6700()` instance and translates
  Robot argument strings (`"5V"`, `"yes"`, `"1,2,4"`) and results
  (dataclasses -> plain dicts) around calls into the driver's public API.
  Session/alias/safety semantics all come from the driver, not the adapter.

## Lock order

There is one global order: alias lock, then a channel lock, then the core client
lock. `_registry_lock` is a leaf that may be taken at any point.

- **Alias lock**: one reentrant lock per alias name, shared by every session that
  name ever refers to. It serializes connect, replace, disconnect and all SCPI
  operations on that alias, and may be held across instrument I/O. Never hold the
  locks of two aliases at once: `connect()` refuses it (`LPDS-STA-009`).
  Disconnect and shutdown do not check, because refusing would leave outputs on.
- **Channel locks** (`_transient_lock` on source, SMU and load channels): guard
  a channel's LIST/ARB/STEP state. A block that performs I/O must use
  `_channel_transaction()`, which takes the alias lock first. Taking the channel
  lock alone is only allowed for a block that performs no I/O. Teardown,
  rediscovery and terminal faults take the channel locks while they hold the
  alias lock, so the opposite order deadlocks.
- **`_registry_lock`**: a leaf lock guarding the alias maps. Never take an alias
  lock or perform instrument I/O while holding it, so one slow or unreachable
  instrument cannot block another alias.

`connect(replace=True)` builds the new, unopened session before it waits for the alias, so invalid
arguments are rejected with the old session untouched. A digitizer capture held on the old session
is then refused without I/O (`_precheck_session_replacement()`), before the new transport opens.
Next the new session is opened and its identity checked, still without the alias lock and without
publishing it, so the old session stays usable meanwhile. If that open fails (unreachable host,
missing PyVISA, busy or locked VISA resource, rejected `*IDN?`) the new transport is closed and the
old session is left published and untouched: nothing was sent to it (#101). Only after a successful
open does the replacement wait for the alias (`_teardown_lock()`), repeat the capture check under
the lock, shut down and close the old session and publish the new one. A capture that starts during
the open still refuses the replacement there, and the new transport is closed. Until the old
session is closed, both sessions are open to the instrument; an N6700 accepts several LAN
connections. An exclusive VISA resource that cannot be opened twice is not retried after closing
the old session, because a second failure would lose it: such a replacement fails with the old
session intact, and the caller has to `disconnect()` first. If the old teardown fails after the new
open, it is logged and the new session is published anyway; any other failure before publication
closes the new session, so it is never half published.

A session is published under its alias only after it has opened and its identity
was accepted.

`connect()` holds the alias lock from before the open until reset, error clearing
and discovery are done, and through the cleanup if one of them fails. No other
thread can replace the session in between, so the reset and the cleanup only ever
reach the session that `connect()` opened.

`shutdown_all()` and the shutdown on disconnect never take a channel lock before
the outputs are off. A typed call may hold the alias lock for many commands, so
`shutdown_all()` and a typed output-off do not wait for it with outputs ON: if the
alias is busy they first send `OUTP OFF` under the core client lock only, between two
commands of the other call. They then take the alias lock and do the normal, verified
output-off. The early one is best effort and never replaces it.

`disconnect()`, `disconnect_all()` and `connect(replace=True)` do the same through
`_teardown_lock()`, but only when the teardown is certain to go ahead: the shutdown on
disconnect is enabled, no capture holds the digitizer lease and, for a replacement, the
arguments were accepted and the new session has opened. From that check until the teardown holds the alias lock, new
captures on the alias are refused, because one could otherwise get the teardown refused
after its outputs were switched off. If the early output-off fails and the session does
not survive it, or was already lost to a transport fault, the teardown reports `LPDS-SAF-010` (a
replacement logs it).

A configure-then-enable call (SMU `configure_*_priority()`, load `configure_*()`) and every plain
typed enable (`enable_output()`, `set_input(True)`, ...) run through `configure_then_enable()`. It
holds the alias lock from its first setting through the error-queue check, the enable and its
readback, so no other thread's call on the alias can come between the check and the enable. It
takes no channel lock for the sequence and holds the core client lock only per command, so the
early output-off above still goes out between two of its commands. An early output-off counts as
waiting from the moment it is sent, under the client lock, until its thread holds the alias lock.
While one is waiting, the sequence refuses to start the enable, and the enable command itself is
refused under the client lock just before it would be written (`_refusing_enables()`), so it either
goes out before the output-off or not at all. Either way the call fails with `LPDS-SAF-030` and
switches the channel off (verified); the waiting output-off then repeats and verifies its own.

## Beyond the transport/session layer

The driver also composes `scpi_driver_core.execution`/`tracing` directly,
rather than reimplementing them:

- **Tracing** — `connect(protocol_trace=...)` wraps the built transport in
  `InstrumentedTransport`, which emits one `Tracer` event per write/read/
  open/close. `N6700._build_transport` returns a `TransportBuild` carrying the
  tracer, handed to `ScpiSession` for context, and a `release` callback that
  closes an owned `JsonlTraceSink` when that session ends.
- **Polling** — `wait_for_voltage_in_range`/`wait_for_current_in_range` call
  `scpi_driver_core.execution.polling.poll_until` rather than a hand-rolled
  loop; this is also why the Robot Framework adapter no longer contains its
  own polling loop for the equivalent keyword.
- **Retry** — `query_scpi(..., retry_attempts=)` passes a `RetryPolicy` and
  `ReplayPolicy.SAFE` straight through to `ScpiClient.query`; the driver
  adds nothing beyond exposing the option.
- **Guard** — `set_raw_scpi_guard`/`enable_raw_scpi`/`disable_raw_scpi` wrap
  one `scpi_driver_core.execution.guards.ConfirmationGuard` per driver
  instance, checked inside `write_scpi`/`query_scpi`.

## Why `scpi-driver-core` instead of a hand-rolled transport

Earlier drivers in this ecosystem (see the predecessor RFDS-standard
`rf_keysight_n6700` project) each wrote their own `Transport` protocol,
VISA/TCP backends, and SCPI client. `scpi-driver-core` extracts that into one
shared, framework-independent package (LPDS-004's transport layer), so this
driver only implements what is genuinely N6700-specific: channel-list syntax,
module classification, and instrument semantics.

## What this driver does *not* provide (see `review/known_risks.md`)

There is no shared `lpds-core` package yet for the LPDS-003 `BaseInstrument`
layer (session registry, state machine, diagnostics export) — only the
transport/SCPI-client layer is shared. `base.py` implements LPDS-003 locally,
built on `scpi-driver-core`'s primitives, as a documented, honest stand-in.
