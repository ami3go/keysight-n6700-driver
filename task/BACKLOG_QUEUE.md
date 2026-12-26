# Backlog burn-down queue

> **Status 2026-12-26.** Done and merged: Q0.1-Q0.3, Q1.1-Q1.4 (#62, #64, #71, #89), Q2.1-Q2.3 (#68, #65, #67),
> Q3.1-Q3.3 (#63, #70, #69), Q4.1 (#74), Q4.3 (#72), plus #57 and #45. Q4.2 (#75) is partly done (#88).
> Q4.4 (#77, PR #95) merged. Left: #73 (needs hardware), #75 profile dir and `scope` (design decision),
> Q5.1 bench tasks #34/#35/#36 (human).

Ordered by implementation dependency, then safety severity. Snapshot 2026-12-26 (main @ 07ed0f1).
Rule: one branch + one PR per item, tests first, no item may weaken a safety guard.
Hardware-only items (#34/#35/#36) are never run by an agent: no physical output is authorized.

Executor tier: **A** = strong model (safety / concurrency / design), **B** = cheaper model (mechanical, well-scoped), **H** = human (bench).

## Phase 0: unblock open PRs (merge hygiene)
| # | Item | Tier | Notes |
|---|---|---|---|
| Q0.1 | PR #58 (fixes #57) | B | CI fails: ruff F811, `test_port_in_use_raises_bind_error_not_attribute_error` is defined twice in the sim_server test. Delete the duplicate, re-run CI. |
| Q0.2 | PR #59 (closes #45) | A | CI fails on py3.10/3.13. Read the log, fix, re-run. Review the shared-memory digitize logic. |
| Q0.3 | PR #60, #61 (docs) | B | CI green. Review and merge. |

## Phase 1: foundations (later items depend on these)
| # | Issue | Tier | Why here |
|---|---|---|---|
| Q1.1 | #62 strict error checking defaults off | A | Root cause. #63, #67 and the `write_checked` semantics depend on it. Decide the default: constructor says True, config says false. Fix the contradiction and add a regression test. |
| Q1.2 | #64 lock-order deadlock | A | Fix before touching any other `base.py` or `driver.py` session code, so the later edits don't conflict. Pick one global order (registry lock, then alias lock). |
| Q1.3 | #71 `connect(replace=True)` validates after teardown | A | Same `_connect_session` code as #64. Build the transport first, then swap. Do it right after #64. |

### Added 2026-12-26
| # | Item | Tier | Notes |
|---|---|---|---|
| Q1.4 | #89 old queued error loses a REAL32 capture under strict checking | A | **Blocked until PR #59 merges** (it moves this code into `_transfer_digitize_array`); land before #82 is released. Move format writes into the `try/finally`, restore byte order even if `FORM ASC` fails, decide how to treat a pre-existing queued error. Failing regression test first. |

## Phase 2: safety guards
| # | Issue | Tier | Notes |
|---|---|---|---|
| Q2.1 | #68 range guard bypass via compound setters | A | Route `voltage_range=` and `current_range=` through `_guard_range_change()`. Covers PS and SMU setters. |
| Q2.2 | #65 `n6700ctl` shuts down untargeted channels | A | Disable auto-shutdown before connect for targeted commands. Only touch the requested channels. |
| Q2.3 | #67 Robot adapter turns output ON before checks | A | Needs Q1.1. Check the error queue before `OUTP ON`. Use the verified enable path. |

## Phase 3: acquisition lease (one coherent series, same file)
| # | Issue | Tier | Notes |
|---|---|---|---|
| Q3.1 | #63 lease not enforced on typed API | A | Needs Q1.1. Route channel I/O through the coordinator. |
| Q3.2 | #70 compound SCPI bypass | A | Split on `;` and classify every unit. Add a fuzz-style table test. |
| Q3.3 | #69 lease owned by a dead thread | A | Add owner liveness or a force-release path for disconnect. |

## Phase 4: robustness and correctness (mostly independent, parallelizable)
| # | Issue | Tier | Notes |
|---|---|---|---|
| Q4.1 | #74 timeout not honored by raw and REAL32 paths | B | Pass `timeout_s=self._io_timeout(key)` explicitly at 3 call sites. |
| Q4.2 | #75 config re-apply is one-way | B | Make the config the source of truth for `audit_log_path`. Resolve the profile dir absolutely. |
| Q4.3 | #72 simulator raises Python exceptions | B | Map to SCPI errors (-222, -113 and so on). Make `OUTP ON,(@1:3)` atomic. Test against the TCP harness. |
| Q4.4 | #77 simulator priority-mode side effects | B | Per the manual: output off and settings revert on `FUNC` switch. Also invalidate the driver cache. Needs Q4.3 (same file). |
| Q4.5 | #73 channel set from `SYST:CHAN:COUN?` | A | Needs hardware confirmation. Implement discovery of the actual channel set, with a simulator test. Mark as hardware-verify. |

## Phase 5: human / bench (not agent-executable)
| # | Issue | Owner |
|---|---|---|
| Q5.1 | #34, #35, #36 hardware verification | H, using the bench runbook in PR #60 |

## Per-item protocol for agents
1. Branch `fix/<issue>-<slug>` from fresh `main`. Never push to `main`.
2. Write the failing regression test from the issue's repro first, then fix.
3. Run `ruff check` and the full pytest suite locally. Report real output.
4. Open a PR with `Fixes #N`. Do not merge. A human or the Tier A reviewer merges.
5. Safety items (Phase 1-3) need a second-pass review (`/code-review high`) before merge.
