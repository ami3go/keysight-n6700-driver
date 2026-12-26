# Merge plan for the open PRs (snapshot 2026-12-26)

> **Status 2026-12-26: executed.** #58, #60, #61, #81, #83, #82, #87, #91, #84, #86, #88, #85, #90, #92, #59,
> #93 (#89), #94 (#72) and #95 (#77) are merged. No PRs remain open.
> The conflict table below records the resolutions that were applied.

Verified by merging all 15 PR branches onto `origin/main` (c054d48) in a scratch tree
(local branch `integration/all-open-prs-local`, not pushed), CHANGELOG.md entries unioned:
**3003 passed, 58 skipped, 8 subtests; ruff, both mypy targets, structure validation clean;
generated artifacts fresh.** Individual PR CI does not cover these interactions.

## Order
1. #58, #60, #61 (independent, CI green)
2. #81 (#64)  ->  #83 (#71, retarget to main)
3. #82 (#62)  ->  #87 (#67, retarget to main)  ->  #91 (#63, retarget to main)
4. #84 (#74), #86 (#68), #88 (#75 part), #85 (#65)
5. #90 (#70)  ->  #92 (#69)
6. #59 (#45)  ->  then fix #89 (blocked on #59)

## Conflicts beyond CHANGELOG.md (whoever merges later must resolve)
| Later PR | Earlier PR | File | Resolution |
|---|---|---|---|
| #85 | #82/#91 | docs/safety.md | keep both paragraphs |
| #90 | #91 | acquisition_lease.py | keep both blocks. **Semantic:** #91's `require_typed_access` must use #70's unit-wise exemption (`_program_message_units` + `_is_exempt`) for non-owner threads, else a typed compound message reopens the #70 bypass |
| #92 | #91 | channel.py `abort_digitize` | take #92's `_claim_digitize_abort`; drop #91's `_refuse_other_threads("ABOR:ACQ")` there (it would block dead-owner recovery; `claim_abort` already refuses a live other thread without marking UNKNOWN) |
| #59 | #91 | channel.py `fetch_digitized_array` | take #59's `_validate_transfer_format`, keep #91's `_refuse_other_threads(FETC...)` after it, and add the same call to `fetch_digitized_arrays` (new in #59) |

Textually clean but worth knowing: #92 and #83/#81 touch driver.py/base.py in different places.

## Needs a human decision before/while merging
- #59: conformance exclusion for `fetch_digitized_arrays` is `pending_independent_review`.
- #82: behavior changes (strict by default: extra SYST:ERR? per typed write; old queued error raises on the next typed write). Bench-check timing and shutdown aborts on modules without transient support.
- #91: `restore_measurement_defaults()` still allowed for the capture owner (unknown buffer effect).
- #92: disconnect closes after an unverified abort; OFF may be ~2 s late if the instrument never reports idle.
- #87: default leaves a running DUT ON on a rejected setting; `off_on_error=True` opts into switch-off.
