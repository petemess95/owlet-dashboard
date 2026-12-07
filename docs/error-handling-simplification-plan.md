# Simplify redundant edge-case handling

## Summary

Apply a conservative cleanup across Python, browser JavaScript, and Rust. Remove branches made unnecessary by existing contracts while preserving supported behavior, data compatibility, and alert safeguards.

Baseline verification passed: 473 Python tests, 83 JavaScript tests, 192 Rust tests, and lint; one Rust test is ignored.

## Implementation changes

- **Account deletion:** Remove the blanket exception handler around child-table deletions. Initialization already creates those tables, including for old databases. Let real database failures abort the transaction instead of silently leaving orphaned data.
- **Collector inputs:** Require `PollResult` throughout the polling interface. Remove support for callbacks returning individual readings or lists, and update test fixtures accordingly. Remove the unused single-sock compatibility property; use the existing sock collection.
- **Internal object contracts:** Replace defensive attribute lookups for guaranteed poller fields with direct access. Update incomplete test doubles instead of accommodating them in production. Preserve legitimate nullable fields and stopped-task handling.
- **Cancellation:** Remove handlers that only catch `asyncio.CancelledError` and immediately re-raise before `except Exception`. Python 3.11+ already propagates cancellation. Keep shutdown handlers that consume cancellation or perform additional work.
- **Browser dependencies:** Call the shell's account-selection and query-scoping helpers directly from Today, Tonight, and Rhythms. Their script order is guaranteed. Preserve the standalone share page's oxygen-helper fallback.
- **Rust settings:** Remove per-field trial clones during settings loading because each setter validates before assignment. Preserve per-key defaults and diagnostics. Replace the impossible version-string serialization fallback with direct JSON string-value formatting.

## Interfaces and compatibility

- The internal polling callback becomes `Awaitable[PollResult]`.
- HTTP endpoints, response formats, configuration defaults, and stored-data formats remain unchanged.
- Keep database migrations, supported Owlet payload formats, network retries, authentication recovery, stale-reading detection, audio fallbacks, and alert crash isolation.
- Leave the existing changes to `theme.css` untouched.

## Validation

- Extend account-deletion coverage to verify all dependent records are removed, other accounts remain intact, and a database failure rolls back earlier deletions.
- Retain collector coverage for single and multiple socks, partial failures, rediscovery, cancellation, and alerts during database failures.
- Verify shell-before-page script ordering, selected-account/device scoping, and standalone share-page operation.
- Reuse settings tests for invalid values, valid neighboring fields, defaults, and failed saves.
- Run the full Python suite, JavaScript tests, Rust tests, and Ruff checks. Record the baseline dependency and background-thread warnings separately from any new failures.
