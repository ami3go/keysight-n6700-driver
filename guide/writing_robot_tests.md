# Writing Robot Framework tests

```robotframework
*** Settings ***
Library    keysight_n6700_robotframework_adapter.KeysightN6700Library    auto_shutdown=True    strict_errors=True
Suite Teardown    Disconnect All N6700

*** Test Cases ***
Configure One Channel
    Connect To Simulated N6700
    Set N6700 Voltage    1    5V
    Set N6700 Current Limit    1    500mA
    Turn On N6700 Output    1
    N6700 Voltage Should Be    1    5V    tolerance=0.01V
    Turn Off N6700 Output    1
```

- Values accept engineering notation (`"5V"`, `"250mA"`, `"2.2k"`).
- Every keyword accepts an optional `alias=` argument to address a specific
  session — see `Connect To N6700` / `Select N6700` / `Get Connected N6700
  Aliases`.
- `auto_shutdown=True` (default) makes `Disconnect N6700` / `Disconnect All
  N6700` / suite teardown attempt a best-effort shutdown first.
- `strict_errors=True` (default) makes mutating keywords check the SCPI
  error queue afterward and fail the keyword if the instrument reported one.
  `strict_errors=False` turns off only this extra check: the driver still
  verifies its own typed writes (`settings.safety.strict_error_checking`).
- `Configure N6700 Power Supply Channel` with `output=True` enables the output
  only after the error queue is read back empty, whatever `strict_errors` says.
  A rejected setting leaves an OFF output OFF. If enabling an OFF output fails,
  the keyword attempts to switch it off and adds the outcome to the error.
- If a setting, or enabling the output again, fails while that output is already
  ON, the keyword fails but the output **stays ON**, so a running DUT is not cut
  off. The error says `channel N output is STILL ON`, or `UNKNOWN and may still
  be ON` when it cannot be read. For a failed setting it also lists which
  settings are applied, not applied or unknown, including OVP and OCP. Your test
  teardown must therefore switch the output off itself. Pass `off_on_error=True`
  to switch the output off in the keyword instead:

  ```robotframework
  Configure N6700 Power Supply Channel    1    12V    1A    output=True    ovp=15V    off_on_error=True
  ```
- `Configure N6700 Load CC` with `input_on=True` also enables the load input only
  after the error queue is read back empty, whatever `strict_errors` says. A
  load input that was already ON stays ON when the keyword fails, with the same
  `STILL ON` / `UNKNOWN` text in the error. It has no `off_on_error` argument, so
  switch the input off in the test teardown.
- `Set N6700 Load Input`, `Turn On N6700 Load Input` and `Turn Off N6700 Load
  Input` verify the input state after switching it, and fail if it does not
  match. Switching on follows the same rules as `Configure N6700 Load CC` with
  `input_on=True`, including the error-queue check whatever `strict_errors`
  says. Switching off sends the input-off before anything else; `strict_errors`
  only decides whether the keyword also reads the error queue afterwards.
- The adapter has no device logic: every keyword is a thin translation of a
  `keysight_n6700.N6700` public method — see
  [`adapters/robotframework/keysight_n6700_robotframework_adapter/adapter.py`](../adapters/robotframework/keysight_n6700_robotframework_adapter/adapter.py)
  for the exact mapping, or call the driver directly from a Python keyword
  library if you need something not yet exposed as a keyword.

More: [`examples/robot/`](../examples/robot/).
