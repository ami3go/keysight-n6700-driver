# Configuration (LPDS-014)

```python
from keysight_n6700 import N6700

driver = N6700()
schema = driver.get_driver_configuration_schema()   # JSON Schema, Draft 2020-12
default = driver.get_driver_default_configuration()
driver.validate_driver_configuration(default)        # {"valid": True, "errors": []}
driver.import_driver_configuration(default, apply=True)
driver.export_driver_configuration("effective.json")
driver.export_driver_configuration("changes.json", scope="explicit")
driver.save_driver_configuration("bench_a")           # <profile directory>/bench_a.json
driver.load_driver_configuration("bench_a", apply=True)
driver.reset_driver_configuration()
```

The schema is mirrored at [`config/schema.json`](../config/schema.json); a
default document lives at [`config/default.json`](../config/default.json),
and an annotated example at [`config/example.json`](../config/example.json).

## Profile directory

`save_driver_configuration()` and `load_driver_configuration()` use one
directory per driver instance, fixed when the driver is constructed:

| `N6700(profile_dir=...)` | Directory |
|---|---|
| omitted or `None` | `config/profiles` under the working directory at construction |
| relative path | that path under the working directory at construction |
| absolute path | used as given |

A later `os.chdir()` does not move it. Pass an absolute `profile_dir` when the
working directory of the test runner is not under your control. The directory is
created on the first save, and `save_driver_configuration()` returns the
absolute path of the file it wrote.

## Scope

`get_driver_configuration()` and `export_driver_configuration()` take a `scope`:

- `"effective"` (default): the whole configuration document.
- `"explicit"`: only the settings that differ from the packaged default, plus
  the required `lpds014_version`, `schema_version`, `driver` and `settings`
  keys. With nothing changed, `settings` is `{}`. A list that differs is
  included whole.

Import an explicit document with `mode="merge"`, into a driver that still has
the default configuration (a new one, or after `reset_driver_configuration()`),
to get the same effective configuration back. The merge does not restore
defaults over settings the target has already changed. A setting that the
effective document omits is not listed; it has its default value either way.

Any other `scope` raises `DriverConfigurationError` (`LPDS-CFG-006`). Settings
fixed by constructor arguments, such as `N6700(audit_log_path=...)`, are not
part of the configuration document in either scope.

## Precedence

Package default → config file → constructor arguments → explicit call-time
arguments. There are no approved environment-variable overrides yet (LPDS-014
§9's third tier); that tier is skipped rather than faked until a real need
for one is documented.

## Applying a configuration

Each time a configuration is applied (`import_driver_configuration(...,
apply=True)`, `load_driver_configuration(..., apply=True)` or
`reset_driver_configuration()`), the driver recomputes its session timeout,
shutdown on disconnect, strict error checking, audit log path, connect()
defaults (connection type, port, discovery) and accepted manufacturers from the
configuration document:

- A setting the document omits takes the packaged default, not the value that
  was in effect before. `get_driver_configuration()` still returns the document
  as imported, without the defaults filled in.
- With `mode="merge"`, the document is the current one with the imported keys
  laid over it, so a key the import omits keeps its configured value.
- `set_strict_error_checking()` and `set_auto_shutdown_on_disconnect()` change
  the running driver, not the document. Applying any configuration, including a
  merge of an unrelated key, replaces what they set; call them again afterwards.
- `N6700(audit_log_path=...)` keeps overriding the document.
- If the driver refuses a value, the previous document and settings stay in
  effect.

## Fields

| Path | Meaning |
|---|---|
| `settings.transport.connection_type` | `visa` / `usb` / `ethernet` / `socket` / `simulated`: the `connection_type` that `connect()` uses when the call does not pass one (default `visa`). See [Connect defaults](#connect-defaults) |
| `settings.transport.port` | the raw-TCP `port` that `connect()` uses for `ethernet`/`socket` when the call does not pass one (default 5025) |
| `settings.timeouts.communication_timeout_s` | default session timeout |
| `settings.retry.automatic_retry` | **reserved, not implemented.** The driver never re-sends a command by itself. Accepted so that existing files load; `true` logs a WARNING and has no effect |
| `settings.simulation.enabled` | **reserved, not implemented.** Never selects the simulator; use `transport.connection_type` or `connect(connection_type="simulated")`. Accepted so that existing files load; `true` logs a WARNING and has no effect |
| `settings.safety.auto_shutdown_on_disconnect` | best-effort shutdown before disconnect |
| `settings.safety.strict_error_checking` | default `true`: read the SCPI error queue after every typed write and raise `DriverCommandRejectedError` if it holds an error. `false` skips that check only; the digitizer lease applies either way. See [Safety](safety.md) |
| `settings.device.supported_manufacturers` | `*IDN?` manufacturers accepted on connect (default `KEYSIGHT TECHNOLOGIES`, `AGILENT TECHNOLOGIES`, `HEWLETT-PACKARD`). Compared case-insensitively with whitespace collapsed. The list can only narrow that default: any other name is ignored with a WARNING when the configuration is applied. An empty list refuses every instrument. A refused identity raises `DriverCommandRejectedError` (`LPDS-DEV-005`) |
| `settings.device.discover_modules_on_connect` | the `discover` that `connect()` uses when the call does not pass one (default `true`). With `false`, `connect()` does not run `discover_modules()`; it runs on the first `channel()`/`power_supply()`/`smu()`/`load()` access instead, and `channels` is empty until then |

### Connect defaults

`connect()` arguments follow the precedence above: a `connection_type`,
`port` or `discover` passed to the call always wins; otherwise the configured
value is used. The class constructors `connect_visa()`, `connect_usb()`,
`connect_ethernet()` and `connect_simulated()` build a driver with the
packaged default and pass their transport explicitly, and the Robot Framework
`Connect To N6700...` keywords pass `connection_type`, `port` and `discover`
explicitly, so neither is affected by these settings.

The configuration never swaps real hardware for the simulator silently. When
`connect()` takes `simulated` from `settings.transport.connection_type`, it
logs a WARNING on every such connect, and it refuses a `resource` argument with
`DriverArgumentValueError`, since a resource names real hardware: pass
`connection_type` explicitly to connect it.

### Reserved settings

`settings.retry.automatic_retry` and `settings.simulation.enabled` are kept in
the schema (marked `"x-lpds-reserved": true`) so that saved configuration files
still validate and load. Their meaning is not implemented: automatic re-sending
of commands to a power system and switching to the simulator are not things a
configuration file should do implicitly. Applying a configuration that sets
either to a value other than `false` logs one WARNING naming them; nothing else
happens.

`settings.logging.audit_log_path` is annotated `x-lpds-sensitive: false` since
it is a path, not a secret; nothing in this schema currently carries a secret.
