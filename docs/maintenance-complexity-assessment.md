The largest remaining maintenance cost is **the same decisions being owned in several places**: which account/device is active, how requests fail, how historical readings become usable data, and how runtime state reaches desktop consumers.

This assessment follows the instructions in `CLAUDE.md` and treats the implemented cleanup in `docs/error-handling-simplification-plan.md`, including the uncommitted code, as the baseline. It is based on code and call-site tracing; the test suites were not rerun for this review. No application code or existing working-tree changes were modified.

The main concentrations are:

- Python's [main.py](../app/main.py#L171) combines collector lifecycle, authorization/scoping, query preparation, caching, and widget calculations. [store.py](../app/store.py#L122) combines migrations, persistence, payload reconstruction, and summaries.
- Browser complexity is concentrated in Data, Today, and the shell: approximately 2,779, 2,054, and 1,522 lines respectively. Their size matters because responsibilities overlap, rather than because they exceed a useful file-size limit.
- Rust is already reasonably divided by native responsibility. Its larger opportunity is explicit data contracts, rather than further file splitting.
- Tests contain valuable safety and tenancy coverage, but some browser tests also freeze exact implementation text.

The improvements below are ranked by expected maintenance benefit, relative effort, and risk.

| Rank | Improvement | Maintenance benefit | Relative effort | Risk |
|---|---|---|---|---|
| 1 | One browser owner for account/device context and request lifecycle | Very high; removes repeated coordination across five clients | Medium | Medium |
| 2 | Replace source-spelling tests with behavior checks at the boundaries being changed | High; makes ordinary refactoring substantially cheaper | Medium, incremental | Low–medium |
| 3 | Reuse scoped historical query preparation and reading projections | High; fewer places to update filtering and interpretation rules | High | Medium–high |
| 4 | Give each account one collector lifecycle owner | High; simplifies startup, relinking, disconnect, shutdown, and status | Medium | Medium–high |
| 5 | Make desktop wire contracts explicit and test them across languages | Medium–high; catches drift and removes repeated contract bookkeeping | Medium | Medium |

1. **Centralize browser context and request lifecycle.**

   Account/device initialization currently happens in the [shell](../app/static/pages/shell.js#L471), [Today](../app/static/pages/now.js#L1981), [Tonight](../app/static/pages/night.js#L578), [Rhythms](../app/static/pages/rhythms.js#L712), and [Data](../app/static/pages/data.js#L961). The shared helpers introduced previously reduce duplication inside these flows, but each flow still fetches or retains its own context.

   Data also owns the same account picker through `__pageOwnsAccountSelect`, maintains its own account cache, and uses URL selection where the modern pages use persisted selection. Shell and Data both render profile information and save preferences.

   A concrete maintenance trace is changing poll-interval behavior:

   - The [shell setting handler](../app/static/pages/shell.js#L528) saves the preference.
   - [Python](../app/main.py#L582) updates both storage and live pollers.
   - Server calculations separately resolve intervals for history caps, alert-state reporting, and widget sleep.
   - Today schedules its refresh interval [once during boot](../app/static/pages/now.js#L2031); its preference-change handler does not update `pollSeconds`.
   - [Rust](../desktop/src-tauri/src/armed.rs#L110) independently consumes the reported interval for its slow-poll warning.

   The result is several places to audit even for a small settings change.

   Introduce a small browser runtime that owns account/device loading, the current context, successful preference updates, checked JSON requests, and refresh cancellation/coalescing. Pages should own their presentation and data windows. Extend the existing plain-JavaScript approach; a frontend framework would add migration cost without addressing this ownership problem.

   Preserve explicit differences: events are account-scoped, readings are device-scoped, Data has URL/deep-link semantics, and share pages must work without authenticated shell initialization. Likewise, the shell's one-hour widget query and Today's 24-hour query should remain distinct.

2. **Replace tests that require particular implementation spellings.**

   The clearest example is [test_dashboard_endpoint_serves_html](../tests/test_api.py#L686): roughly 300 lines assert identifiers, expressions, callbacks, and rendering internals. Moving a correct function or changing an equivalent expression can require extensive test edits.

   [test_page_polling.py](../tests/test_page_polling.py#L24) checks exact helper calls and slices source between function names. The account-scoping harness in [test_settings_page.py](../tests/test_settings_page.py#L253) extracts shell helper definitions using a regular expression. That makes the source layout part of the effective interface.

   Replace these assertions **as their areas are changed**, with checks such as:

   - Failed requests retain the last successful data and mark it non-live.
   - Requests carry the selected account and appropriate device.
   - Delayed responses cannot overwrite a newer selection.
   - Failed saves do not publish successful preference changes.
   - User-controlled names render as text.
   - Shared pages issue no authenticated writes.

   Keep meaningful structural checks: asset availability, script order, public asset access, and desktop-only controls remaining inert in hosted mode. The existing [widget behavior tests](../tests/widget_alerts.test.cjs#L118) are worth preserving; loading code from a Python string does not itself make their behavioral assertions bad.

   This work may increase test code. Its benefit is fewer irrelevant failures and stronger evidence about actual behavior.

3. **Create one historical query preparation path, with narrowly shared transformations.**

   There are ten anonymous API counterparts to authenticated endpoints. Several repeat substantial workflows. For example, authenticated and shared insights both load readings, exclude challenges, resolve duration caps, and compute insights. The [rollup pair](../app/main.py#L989) repeats the same preparation but already differs in threshold resolution and caching.

   There is repeated work inside a single request too: [_widget_payload](../app/main.py#L1629) loads analysis readings, calls `get_summary()`—which loads them again—and separately excludes challenge readings for insights.

   A representative offline-data change crosses:

   - Payload normalization and [quality classification](../app/quality.py#L9).
   - Raw storage and legacy aliases.
   - [Full and analysis reading reconstruction](../app/store.py#L1980).
   - Separate flag projections for SpO₂ series and sleep history.
   - [HTTP display serialization](../app/main.py#L153), which zeroes offline vitals.
   - Browser consumers that recognize those display values.

   These paths serve different performance needs, but they should derive their flag interpretation and query constraints from common definitions.

   Start with a narrow prepared-history operation: authorized account scope, device, time window, raw readings, challenge-excluded readings, and duration policy. Reuse it for summaries, insights, rollups, and widget statistics. Share only the repeated SQL predicates/projection definitions; a general repository framework or ORM migration is unnecessary.

   Preserve these existing distinctions explicitly:

   - `account_ids=[]` means no accessible accounts; `None` currently permits unrestricted internal reads.
   - Raw chart history includes challenge readings; normal statistics exclude them.
   - Battery statistics include rows whose physiological measurements are invalid.
   - Historical windows have existing latest-reading anchoring and row-limit behavior.

   There are also useful small browser consolidations: `nightWindowFrom()` is repeated in three pages. Extend [insights.js](../app/static/insights.js#L27) for genuinely common rules. Do not force Today's raw sleep runs, Tonight's bucket classification, the widget timer, and readiness notifications into one definition: their current meanings differ.

4. **Replace parallel collector lists with one account-keyed runtime owner.**

   [Startup](../app/main.py#L208), [relinking](../app/main.py#L663), [account shutdown](../app/main.py#L648), and application shutdown coordinate pollers and clients through separate mutable lists. Pollers also retain their clients, making the relationship represented twice.

   Reporting code repeatedly searches those lists. `_collector_summary()` reaches into `Poller._task`, and interval resolution is repeated in several helpers. Meanwhile, the alert monitor is a [module-global instance](../app/alerts.py#L865) shared by separately created applications, which explains the reset choreography in tests.

   Introduce one application-owned registry keyed by account ID. Each entry owns its poller/client pair and exposes status and effective interval. Start, replace, disconnect, and stop should pass through that owner. Make the alert monitor application-owned and pass it to collectors.

   The value is an enforceable invariant—**one collector per account**—rather than moving startup functions into another file.

   Preserve bounded shutdown, cancellation, token recovery, partial sock failures, and the current ordering in which [alerts receive readings before persistence](../app/poller.py#L274). Moving readiness notifications into another module alone would provide little benefit unless shared calculations or lifecycle dependencies are actually removed.

5. **Define narrow desktop contracts and reuse fixtures across languages.**

   Python constructs alert dictionaries in [alerts.py](../app/alerts.py#L816), adds collector fields in [main.py](../app/main.py#L1394), and Rust repeatedly reads string keys through `serde_json::Value` in [alert_loop.rs](../desktop/src-tauri/src/alert_loop.rs#L205) and `armed.rs`. The widget interprets the same fields again.

   Desktop settings show similar bookkeeping. Adding `disconnect_notice_minutes` required a Rust field, default, key list, setter, serializer, browser default, rendering, event handling, and markup. Much of that is necessary, but manually repeating serialization keys and contract defaults is avoidable.

   Use typed Rust boundary structures and shared producer/consumer fixtures for alert payloads, including optional and legacy fields. Derive settings serialization while retaining custom validation and per-field load recovery. Expose defaults or limits from their owner where doing so eliminates a second maintained list.

   **Keep the independent safety state machines.** Rust's [outage and restart hold](../desktop/src-tauri/src/alert_loop.rs#L409) must survive Python failure. Browser timers and the widget's last-known state serve another independent failure boundary. Contract consolidation should not make native alerting depend on a webview or remove snooze-generation protection.

The recommended **first phase focuses on the shell, Today, Tonight, and Rhythms**:

1. Add behavioral coverage for their context loading, request failures, and scope propagation.
2. Give those four clients one context-loading owner and one checked request implementation.
3. Reuse initialization and device-discovery retry logic while retaining each page's existing refresh cadence and data windows.
4. Remove the displaced implementations and source-spelling assertions.

Keep Data's selection behavior, database formats, server endpoints, analytics definitions, and Rust alert logic outside that phase. Data can adopt the same runtime next, with its URL and standalone-share behavior covered explicitly.

Regression checks should cover:

- Two accounts, two devices, removed selections, encoded serials, and failed device discovery without widening scope.
- Account-level events versus device-level readings.
- Delayed, failed, and hanging requests; retry recovery; stale display behavior.
- Hosted authentication and standalone read-only sharing.
- Existing oxygen safeguards: distinct-sample entry/exit, stale/frozen vitals, alerts during database failure, snooze/acknowledge breakthrough, and native outage/restart holds.

Use the full Python suite, both Node suites, Rust tests, and Ruff as the completion gate.

Several changes deserve **separate behavior or compatibility decisions**:

- **Refresh/preference propagation:** correcting Today's retained cadence or making Tonight/Rhythms react immediately to settings changes alters update timing. Worth considering, but separate from ownership refactoring.
- **Historical semantics:** unifying sleep classifiers, averages, timezone handling, or signed-in/shared threshold behavior can change displayed results. Fixed analytical thresholds and alert thresholds should not be merged merely because both concern oxygen.
- **Older-server fallbacks:** Tonight estimates missing `measured_seconds` and low-oxygen duration fields. Removing those paths requires a supported-version policy; otherwise older responses can lose coverage or exposure information.
- **Feature retirement:** Data carries raw exploration, export, and challenge functionality; anonymous sharing and remote desktop viewing are advertised features. Removing them could eliminate substantial branches, but repository inspection provides no usage evidence to justify that loss. Data's unreferenced `addAccountFromPrompt`, `closeProfileMenu`, and `toggleProfileMenu` are much smaller cleanup candidates.
- **Stored-data compatibility:** keep migrations, legacy payload interpretation, and credential recovery. Their removal offers poor value relative to the risk to existing installations.

The realistic benefit is **fewer independent decisions per change**, with modest net line reduction. Browser scope/request changes could move from five initialization paths to one owner plus consumer tests. Historical filtering changes could move from paired route workflows and repeated projections to one preparation policy. Collector lifecycle changes could have one place that maintains ownership.

Benefits overlap and should not be added together. A reasonable planning hypothesis is a modest double-digit reduction in overall maintenance effort, with substantially larger savings on recurring dashboard/scoping changes; native audio, HID, and upstream Owlet failures would remain expensive. Measure changed production sites, unrelated test repairs, and review time on the next few ordinary changes—not lines deleted.
