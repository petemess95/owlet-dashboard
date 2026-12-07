# Maintenance measurement baseline (M0)

The baseline ends at `6d68760`. The range `9df93a8..6d68760` contains one commit, as listed by `git rev-list --reverse 9df93a8..6d68760`. The monitoring-loss setting is an earlier feature measured within the bundled commit that introduced it.

| Change | Production files | Production edit sites | Unrelated existing tests edited | Review time |
| --- | ---: | ---: | --- | --- |
| Add `disconnect_notice_minutes` in `c199e07` | 4 | 14 | 0 attributable to the setting | Unknown |
| `6d68760` Simplify redundant error handling and document maintenance priorities | 10 | 40 | 10 existing cases and 3 additional helpers or fixtures, in 3 files | Unknown |

## How to repeat the measurement

1. Pin the endpoints. Enumerate the commits with `git rev-list --reverse <base>..<tip>`; if a commit has multiple parents, use its first parent for comparison. For a named feature from a bundled commit, locate the introduction with `git log -S <feature-symbol>` and inspect the diff to attribute changes to it.
2. Run `git diff --no-ext-diff --diff-algorithm=myers --no-indent-heuristic --inter-hunk-context=0 --unified=0 <parent> <commit>`. Count each changed shipping source or runtime configuration path once, and each zero-context hunk in those files as one edit site. Exclude docs, build outputs, tests and fixtures, including test-only hunks in production files such as Rust `#[cfg(test)]` modules. If a hunk mixes scopes, count it once when it contains an in-scope production edit. A hunk is a reproducible proxy for an edit site. Record the per-file tally so it can be audited.
3. Inspect changed test hunks in context. Count existing test cases whose setup or mocks had to change even though the behavior they assert is outside the change's intent. List additional edited shared helpers or fixtures separately and count each only once. Count a parameterized test definition once. Exclude new tests, direct coverage of the changed behavior, and tests changed for other features in a bundle. State the scope judgment where it affects the count.
4. Record actual review duration when available. Neither baseline diff nor its Git notes supplies one. Use “Unknown” when there is no record.

## Per-file tally and test attribution

### Monitoring-loss setting in `c199e07`

- `app/shell.py` (1), Settings control markup.
- `app/static/pages/shell-desktop-settings.js` (3), default, option rendering, and save binding.
- `desktop/src-tauri/src/settings.rs` (6), field, default, key count, key list, validation, and JSON serialization.
- `desktop/src-tauri/src/alert_loop.rs` (4), map import, notice tracker, tracker initialization, and dispatch. The tracker consumes alert-state fields already available in the parent. The separate held-alert severity changes in this file belong to the broader remediation.

Direct test edits cover the desktop settings template and default in `tests/test_settings_page.py`, Rust settings serialization and range validation, and the new Rust notice tracker. The bundled changes to alert severity, polling, and historical data tests are independent of the setting.

### Simplification commit `6d68760`

- Python (31), `app/main.py` (12), `app/owlet_client.py` (2), `app/poller.py` (15), and `app/store.py` (2).
- Browser (7), `app/static/pages/night.js` (2), `app/static/pages/now.js` (2), `app/static/pages/rhythms.js` (2), and `app/static/theme.css` (1).
- Rust (2), `desktop/src-tauri/src/main.rs` (1) and `desktop/src-tauri/src/settings.rs` (1).

The unrelated existing cases kept their assertions. Two in `tests/test_alerts.py` changed poller stubs while covering collection and alert resilience. Eight in `tests/test_collector.py` changed poll results, sock or poller stubs while covering retry, timeout, reauthentication, rediscovery, alert-state scoping, or recording faults. The three additional helpers or fixtures were `_run_poller` in `tests/test_collector.py` and `fake_owlet_clients` and `env_pollers` in `tests/test_api.py`. The edits to the existing page asset order test support the changed page scope calls. The new request-scope and atomic deletion cases directly cover the production changes.
