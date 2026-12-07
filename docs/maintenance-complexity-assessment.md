# Maintenance complexity assessment and consolidation plan

- **Date:** 2026-12-06 (reviewed and revised the same day)
- **Baseline:** commit `6d68760` ("Simplify redundant error handling and document maintenance priorities") on `release-0.2.2`. All line links below refer to that commit; they will drift as work lands.

The largest remaining maintenance cost is **the same decisions being owned in several places**: which account/device is active, how requests fail, how historical readings become usable data, and how runtime state reaches desktop consumers.

This assessment follows the instructions in `CLAUDE.md` and treats the cleanup in `docs/error-handling-simplification-plan.md` (now committed in the baseline) as the starting point. It is based on code and call-site tracing; the test suites were not rerun for this review. Its factual claims were spot-checked against the baseline in review.

The main concentrations are:

- Python's [main.py](../app/main.py#L171) combines collector lifecycle, authorization/scoping, query preparation, caching, and widget calculations. [store.py](../app/store.py#L122) combines migrations, persistence, payload reconstruction, and summaries.
- Browser complexity is concentrated in Data, Today, and the shell: approximately 2,779, 2,054, and 1,522 lines respectively. Their size matters because responsibilities overlap, rather than because they exceed a useful file-size limit.
- Rust is already reasonably divided by native responsibility. Its larger opportunity is explicit data contracts, rather than further file splitting.
- Tests contain valuable safety and tenancy coverage, but some browser tests also freeze exact implementation text.

## Part 1: Orchestration brief

This part is the task list for an orchestrator. Each work item below is one PR for one worker. **Part 1 is authoritative.** Part 2 (from "Ranked improvements" on) is the reference: each item names the Part 2 sections its worker must read. Workers follow the `CLAUDE.md` token rules and read only their spec sections and listed files.

### Difficulty tiers

- **High:** needs judgment, crosses languages, touches the alert or low-oxygen path, changes stored-data or upgrade behavior, or rewires several pages. Assign to the strongest worker.
- **Low:** mechanical and exactly specified, with a small blast radius. Assign to a fast worker.

### Scheduling rules

1. An item may start when every item in its **Depends on** list is merged.
2. Items that list the same **production file** must not run at the same time, even if their dependencies allow it. Test files may be edited concurrently; resolve test-file conflicts on rebase.
3. The **Wave** column is a schedule that satisfies rules 1 and 2. Items in the same wave can run in parallel.
4. Each item branches from the current integration branch tip, makes one PR titled `<ID>: <title>`, and stages only the files it changed.

### Global rules for every worker

- **Safety:** never weaken the low-oxygen alert path (`CLAUDE.md`). Existing alert tests (`test_alerts.py`, alert tests in `test_api.py`, `widget_alerts.test.cjs`, Rust alert tests) must keep passing unchanged unless the item's spec explicitly changes them.
- **Stored data:** never drop a table or delete stored rows. Migrations only add or fill in.
- **Repo map:** if an item adds, moves, or removes a module or page, update the table in `CLAUDE.md`.
- **Stop and report, don't guess,** if the spec is ambiguous, if the change would alter alert behavior beyond the spec, if the gate fails outside the item's files, or if a decision is needed that isn't in the decisions table below.

### Completion gate (every item)

```
.venv/Scripts/python -m pytest -q          # if WinError 5: add -p no:cacheprovider --basetemp=.pytest-tmp
.venv/Scripts/python -m ruff check app tests desktop scripts
node --test tests/*.test.cjs               # after H1, also the harness tests it registers
cd desktop/src-tauri && cargo test
```

### Owner decisions (resolved)

Workers use these values. The owner may override a "default" before the named item starts.

| ID | Decision | Value |
|---|---|---|
| D1 | Share link | Retire (R4) |
| D2 | Oxygen challenges | Retire the feature (R5b). **Default:** keep the read-only statistics exclusion and close open challenges by migration. Full removal of the exclusion only if the owner accepts it before R5b starts. |
| D3 | Desktop remote-server mode | Retire; the desktop is local-only (R2) |
| D4 | Data page | Retire (R4); CSV export moves to Settings (R3) |
| D5 | CSV export ranges | **Default:** last 24 hours, last 7 days, all |
| D6 | CSV export over large ranges | Stream the whole range in bounded batches; no silent truncation |
| D7 | Browser test harness | **Default:** jsdom as a dev-only dependency in a new `package.json`; never shipped or loaded by the app |
| D8 | Sleep definitions (Today vs Tonight) | Unchanged; out of scope |

### Work items

| ID | Title | Difficulty | Depends on | Wave |
|---|---|---|---|---|
| M0 | Record the measurement baseline | Low | none | 1 |
| H1 | Browser behavior-test harness | High | none | 1 |
| R1 | Remove Tonight's older-server fallbacks | Low | none | 1 |
| R5a | Move shared time and period helpers out of `oxygen_challenges.py` | Low | none | 1 |
| K5b | Derive desktop settings serialization in Rust | High | none | 1 |
| B1 | Fix Today's poll-interval propagation | High | H1 | 2 |
| R2 | Remove remote-server desktop mode | High | none | 2 |
| R3 | Streaming CSV export in Settings | High | none | 3 |
| Q2 | Move `nightWindowFrom` into `insights.js` | Low | R1, B1 | 3 |
| K5a | Typed alert-state contract in Rust with shared fixtures | High | R2 | 3 |
| R4 | Remove the Data page and the share link | High | R3, Q2 | 4 |
| R5b | Remove oxygen challenges | High | R4, R5a | 5 |
| W1a | Behavioral tests for shell, Today, Tonight, Rhythms | High | H1, B1, Q2, R4 | 5 |
| Q3 | Remove the double read in `_widget_payload` | High | R5b | 6 |
| W1b | One browser runtime for context and requests | High | W1a | 6 |
| Q4 | Make the alert monitor application-owned | High | R2, Q3 | 7 |
| W1c | Remove displaced source-spelling tests | Low | W1b | 7 |
| K4 | One collector registry per account | High | R2, Q4 | 8 |
| K3 | One historical query preparation path | High | R4, R5b, Q3, K4 | 9 |
| M1 | Record the after-figures | Low | all others | 10 |

Totals: 14 High, 6 Low.

#### M0. Record the measurement baseline
- **Difficulty:** Low · **Depends on:** none · **Production files:** none
- **Spec:** "Measuring the result".
- **Do:** from git history, record for `disconnect_notice_minutes` and each commit since `9df93a8`: production files and sites touched, and unrelated tests edited. Write the figures to `docs/maintenance-baseline.md`.
- **Done when:** the file exists with one row per change and the method stated, so M1 can repeat it.

#### H1. Browser behavior-test harness
- **Difficulty:** High · **Depends on:** none · **Production files:** none (adds `package.json`, `tests/harness/`)
- **Spec:** "Prerequisite: browser test harness"; decision D7.
- **Do:** add jsdom as a dev dependency. Build a loader that serves a page's HTML plus its linked `app/static/pages/*` files the way `with_page_assets()` does, with fake `fetch` (scripted responses, delays, failures, hangs), fake timers, and `localStorage`. Add one smoke test per page (shell, Today, Tonight, Rhythms) that boots it against a fake API. Register the tests under `node --test` and update the commands in `CLAUDE.md`.
- **Done when:** the smoke tests pass in the gate; a test can assert on requests made, DOM text, and behavior after advancing timers.
- **Out of scope:** behavioral coverage itself (W1a).

#### R1. Remove Tonight's older-server fallbacks
- **Difficulty:** Low · **Depends on:** none · **Production files:** `app/static/pages/night.js`
- **Spec:** Part 2 "R1. Tonight's older-server fallbacks".
- **Done when:** the `measured_seconds` and `low_oxygen_seconds` fallbacks are gone and `night_narrative.test.cjs` passes (fixtures updated to include those fields if needed).

#### R5a. Move shared time and period helpers out of `oxygen_challenges.py`
- **Difficulty:** Low · **Depends on:** none · **Production files:** `app/oxygen_challenges.py`, `app/store.py`, `app/main.py` (imports only), new `app/timeutil.py`
- **Spec:** Part 2 "R5a. Relocate the shared helpers before deleting anything".
- **Do:** move `parse_time` (and `serialize_time` if used) to `app/timeutil.py`; move `reading_in_period` / `reading_in_any_period` next to the exclusion in `store.py` (or into `quality.py`). Repoint imports. `oxygen_challenges.py` keeps only challenge-specific code. No behavior change.
- **Done when:** nothing outside `oxygen_challenges.py` imports from it except challenge code; a test covers naive-to-UTC and offset-to-UTC parsing; `CLAUDE.md` map lists `timeutil.py`.

#### K5b. Derive desktop settings serialization in Rust
- **Difficulty:** High · **Depends on:** none · **Production files:** `desktop/src-tauri/src/settings.rs` (and `commands.rs` only if setter signatures change)
- **Spec:** Part 2 "5. Define narrow desktop contracts" (settings paragraph).
- **Do:** replace hand-written key lists and serializers with serde derive, keeping custom validation and per-field load recovery (one bad field falls back to its own default; the rest load).
- **Done when:** existing settings tests pass; new tests load a file with one invalid field and one unknown field and keep every other value; saved JSON keys are unchanged, so existing settings files still load.

#### B1. Fix Today's poll-interval propagation
- **Difficulty:** High · **Depends on:** H1 · **Production files:** `app/static/pages/now.js`
- **Spec:** Part 2 "Bug: Today keeps its boot-time poll interval".
- **Do:** in the `owlet:prefs-changed` handler, read `poll_interval_seconds` from the event's account detail, update `pollSeconds`, and replace the refresh timer.
- **Done when:** harness tests show that after an interval change, refresh runs at the new cadence and `staleMs`/`gapMs` follow the new interval without a reload.

#### R2. Remove remote-server desktop mode
- **Difficulty:** High · **Depends on:** none · **Production files:** `app/main.py`, `app/alerts.py`, `app/auth_pages.py`, `app/shell.py`, `app/static/pages/shell.js`, `app/widget_page.py`, `desktop/src-tauri/src/main.rs`, `armed.rs`, `tray.rs`, `desktop/README.md`
- **Spec:** Part 2 "R2. Remote-server desktop mode" (removal list, replacement flow, checks).
- **Done when:** every check in the spec passes, including the upgrade from a saved remote `backend` and a second account that keeps collecting after another logs out. The PR description notes the logout behavior change.

#### R3. Streaming CSV export in Settings
- **Difficulty:** High · **Depends on:** none · **Production files:** `app/main.py`, `app/store.py`, `app/shell.py`, `app/static/pages/shell.js`
- **Spec:** Part 2 "R3. Move CSV export out of Data"; decisions D5, D6.
- **Do:** add an account- and device-scoped streaming CSV endpoint using keyset pagination, and an Export control in Settings offering the D5 ranges.
- **Done when:** the spec's tests pass, including 150,000 seeded rows exported complete, in order, with no duplicates at batch boundaries, and scope isolation between accounts.

#### Q2. Move `nightWindowFrom` into `insights.js`
- **Difficulty:** Low · **Depends on:** R1, B1 · **Production files:** `app/static/insights.js`, `now.js`, `night.js`, `rhythms.js`
- **Spec:** Part 2 "Quick wins", item 2.
- **Do:** first confirm the three copies are identical. If they differ, stop and report the differences.
- **Done when:** one definition in `insights.js`, three callers use it, and the Node suites pass.

#### K5a. Typed alert-state contract in Rust with shared fixtures
- **Difficulty:** High · **Depends on:** R2 · **Production files:** `desktop/src-tauri/src/alert_loop.rs`, `armed.rs`, `tray.rs`
- **Spec:** Part 2 "5. Define narrow desktop contracts" (all requirements, especially missing versus false).
- **Do:** add JSON fixtures under `tests/fixtures/alert_state/`, produced by a pytest from the real `alerts.py`/`main.py` payload builders and read by Rust tests. Replace `Value` indexing with typed `Option` fields.
- **Done when:** fixtures cover missing, explicit-false, mistyped, and unknown fields, and Rust tests assert the same armed verdicts and alert-loop transitions (including entering and leaving the outage/restart hold) as the `Value` code they replace.

#### R4. Remove the Data page and the share link
- **Difficulty:** High · **Depends on:** R3, Q2 · **Production files:** `app/main.py`, `app/config.py`, `app/dashboard.py` (delete), `app/shell.py`, `app/static/pages/{shell,now,night,rhythms}.js`, `app/static/pages/data.{js,css}` (delete), `app/static/vendor/` (delete), `.env.example`, `README.md`, `CLAUDE.md`
- **Spec:** Part 2 "R4. Data page and share link together".
- **Done when:** every bullet in the spec is done; `/data` redirects to `/`; `/share/...` returns 404; deep links open the focus modal; no file references `data.js`, `SHARE_MODE`, the vendored chart libraries, or the share settings.

#### R5b. Remove oxygen challenges
- **Difficulty:** High · **Depends on:** R4, R5a · **Production files:** `app/main.py`, `app/store.py`, `app/oxygen_challenges.py` (delete), `app/static/pages/rhythms.js`, `app/rhythms_page.py`, `CLAUDE.md`
- **Spec:** Part 2 "R5b. Delete the feature and settle statistics compatibility"; decision D2.
- **Done when:** the challenge routes and UI are gone; with the default D2, the read-only exclusion stays, the open-challenge migration exists, and the spec's four tests pass; the table and its data are untouched.

#### W1a. Behavioral tests for shell, Today, Tonight, Rhythms
- **Difficulty:** High · **Depends on:** H1, B1, Q2, R4 · **Production files:** none (tests only)
- **Spec:** Part 2 "2. Replace tests that require particular implementation spellings" (checklist) and "First browser phase", step 1.
- **Done when:** for each of the four pages, harness tests cover: requests carry the selected account and device; failed requests keep the last good data and mark it non-live; a delayed response cannot overwrite a newer selection; failed saves don't publish preference changes; user-controlled names render as text. All pass against current code.

#### Q3. Remove the double read in `_widget_payload`
- **Difficulty:** High · **Depends on:** R5b · **Production files:** `app/main.py` (and `app/store.py` if a summary-from-readings helper is added)
- **Spec:** Part 2 "Quick wins", item 3.
- **Done when:** readings are loaded once per request, and a test on a seeded database shows the `/api/widget` JSON is identical before and after.

#### W1b. One browser runtime for context and requests
- **Difficulty:** High · **Depends on:** W1a · **Production files:** new `app/static/pages/runtime.js`, `shell.js`, `now.js`, `night.js`, `rhythms.js`, page modules that add the script tag (`shell.py`, `now_page.py`, `night_page.py`, `rhythms_page.py`)
- **Spec:** Part 2 "1. Centralize browser context and request lifecycle" and "First browser phase", steps 2–3.
- **Done when:** the four pages get account/device context and checked requests from the runtime; each page keeps its own refresh cadence and data windows; W1a tests pass unchanged; `CLAUDE.md` map lists `runtime.js`.

#### Q4. Make the alert monitor application-owned
- **Difficulty:** High · **Depends on:** R2, Q3 · **Production files:** `app/alerts.py`, `app/main.py`, `app/poller.py`
- **Spec:** Part 2 "Quick wins", item 4.
- **Done when:** no module-global `ALERTS`; each app instance creates its own monitor and passes it to collectors and routes; tests no longer call `ALERTS.reset()`; alert tests pass with assertions unchanged.

#### W1c. Remove displaced source-spelling tests
- **Difficulty:** Low · **Depends on:** W1b · **Production files:** none (`tests/test_api.py`, `test_page_polling.py`, `test_settings_page.py`)
- **Spec:** Part 2 "2. Replace tests that require particular implementation spellings".
- **Do:** delete assertions on identifiers, expressions, and source slices for the four pages where a W1a behavioral test now covers the behavior. Keep structural checks (asset availability, script order, public asset access, desktop-only controls inert in hosted mode).
- **Done when:** each deleted assertion is listed in the PR with the W1a test that replaces it.

#### K4. One collector registry per account
- **Difficulty:** High · **Depends on:** R2, Q4 · **Production files:** `app/main.py`, `app/poller.py`
- **Spec:** Part 2 "4. Replace parallel collector lists with one account-keyed runtime owner".
- **Done when:** one registry keyed by account ID owns each poller/client pair and exposes status and effective interval; `state["pollers"]`/`state["clients"]` are gone; nothing reads `Poller._task` from outside; tests cover start, relink, disconnect of one account while another keeps collecting, and bounded shutdown.

#### K3. One historical query preparation path
- **Difficulty:** High · **Depends on:** R4, R5b, Q3, K4 · **Production files:** `app/main.py`, `app/store.py`, `app/analytics.py`
- **Spec:** Part 2 "3. Create one historical query preparation path" (including the distinctions to preserve).
- **Do:** first re-estimate the remaining duplication after R4/R5b and report it in the PR description.
- **Done when:** summaries, insights, rollups, and widget statistics use one prepared-history operation; tests pin each preserved distinction (`account_ids=[]` versus `None`, raw versus statistics readings, battery rows, anchoring and row limits); API JSON is unchanged on a seeded database.

#### M1. Record the after-figures
- **Difficulty:** Low · **Depends on:** all other items · **Production files:** none
- **Do:** repeat M0's method on the next few ordinary changes after the plan lands and add the figures to `docs/maintenance-baseline.md`.

---

## Part 2: Reference

The sections below are the specs and analysis that Part 1's work items point to.

Rank 2 (test replacement) is not a separate item: it happens inside W1a and W1c, and inside any item that touches tests in its area.

## Ranked improvements

The improvements below are ranked by expected maintenance benefit, relative effort, and risk.

| Rank | Improvement | Maintenance benefit | Relative effort | Risk |
|---|---|---|---|---|
| 1 | One browser owner for account/device context and request lifecycle | Very high; removes repeated coordination across four clients (five before Data's retirement) | Medium (plus the test harness) | Medium |
| 2 | Replace source-spelling tests with behavior checks at the boundaries being changed | High; makes ordinary refactoring substantially cheaper | Medium, incremental | Low–medium |
| 3 | Reuse scoped historical query preparation and reading projections | High; fewer places to update filtering and interpretation rules | High | Medium–high |
| 4 | Give each account one collector lifecycle owner | High; simplifies startup, relinking, disconnect, shutdown, and status | Medium | Medium–high |
| 5 | Make desktop wire contracts explicit and test them across languages | Medium–high; catches drift and removes repeated contract bookkeeping | Medium | Medium |

### 1. Centralize browser context and request lifecycle

Account/device initialization currently happens in the [shell](../app/static/pages/shell.js#L471), [Today](../app/static/pages/now.js#L1981), [Tonight](../app/static/pages/night.js#L578), and [Rhythms](../app/static/pages/rhythms.js#L712). (At the baseline, [Data](../app/static/pages/data.js#L961) was a fifth, with its own account cache and picker handshake; it is retired in [R4](#retirement-plan) before this work starts.) The shared helpers introduced previously reduce duplication inside these flows, but each flow still fetches or retains its own context.

A concrete maintenance trace is changing poll-interval behavior:

- The [shell setting handler](../app/static/pages/shell.js#L528) saves the preference.
- [Python](../app/main.py#L582) updates both storage and live pollers.
- Server calculations separately resolve intervals for history caps, alert-state reporting, and widget sleep.
- Today schedules its refresh interval [once during boot](../app/static/pages/now.js#L2031); its preference-change handler does not update `pollSeconds` (see the [bug below](#bug-today-keeps-its-boot-time-poll-interval)).
- [Rust](../desktop/src-tauri/src/armed.rs#L110) independently consumes the reported interval for its slow-poll warning.

The result is several places to audit even for a small settings change.

Introduce a small browser runtime that owns account/device loading, the current context, successful preference updates, checked JSON requests, and refresh cancellation/coalescing. Pages should own their presentation and data windows. Extend the existing plain-JavaScript approach; a frontend framework would add migration cost without addressing this ownership problem.

Preserve explicit differences: events are account-scoped and readings are device-scoped. Likewise, the shell's one-hour widget query and Today's 24-hour query should remain distinct. The `/data?focus=` deep links become focus-modal links in R4; keep that modal working.

**Dependency on R4.** With Data gone, the shell is the account picker's only owner and the `__pageOwnsAccountSelect` handshake disappears. If R4 were ever postponed, this work would again need to preserve Data's URL selection, the share page's shell-less loading, and the handshake, each with a named regression test.

### 2. Replace tests that require particular implementation spellings

The clearest example is [test_dashboard_endpoint_serves_html](../tests/test_api.py#L686): roughly 300 lines (686–985) assert identifiers, expressions, callbacks, and rendering internals. Moving a correct function or changing an equivalent expression can require extensive test edits.

[test_page_polling.py](../tests/test_page_polling.py#L24) checks exact helper calls and slices source between function names. The account-scoping harness in [test_settings_page.py](../tests/test_settings_page.py#L253) extracts shell helper definitions using a regular expression. That makes the source layout part of the effective interface.

Replace these assertions **as their areas are changed**, with checks such as:

- Failed requests retain the last successful data and mark it non-live.
- Requests carry the selected account and appropriate device.
- Delayed responses cannot overwrite a newer selection.
- Failed saves do not publish successful preference changes.
- User-controlled names render as text.

Keep meaningful structural checks: asset availability, script order, public asset access, and desktop-only controls remaining inert in hosted mode. The existing [widget behavior tests](../tests/widget_alerts.test.cjs#L118) are worth preserving; loading code from a Python string does not itself make their behavioral assertions bad.

This work may increase test code. Its benefit is fewer irrelevant failures and stronger evidence about actual behavior. Most of the checks above need the [browser test harness](#prerequisite-browser-test-harness).

### 3. Create one historical query preparation path, with narrowly shared transformations

*Re-estimate this item after R4 and R5. At the baseline, ten anonymous `/share/{token}/api/*` routes repeated the authenticated workflows (load readings, exclude challenges, resolve duration caps, compute); R4 deletes them. What remains is duplication between authenticated routes and inside single requests.*

Several authenticated routes repeat the same preparation: summaries, insights, and [rollups](../app/main.py#L989) each load readings, exclude challenge periods (if R5b keeps the exclusion), resolve duration caps, and compute.

There is repeated work inside a single request too: [_widget_payload](../app/main.py#L1629) loads analysis readings, calls `get_summary()` (which loads them again), and separately excludes challenge readings for insights. Removing that double load is a [quick win](#quick-wins) and does not need to wait for this item.

A representative offline-data change crosses:

- Payload normalization and [quality classification](../app/quality.py#L9).
- Raw storage and legacy aliases.
- [Full and analysis reading reconstruction](../app/store.py#L1980).
- Separate flag projections for SpO₂ series and sleep history.
- [HTTP display serialization](../app/main.py#L153), which zeroes offline vitals.
- Browser consumers that recognize those display values.

These paths serve different performance needs, but they should derive their flag interpretation and query constraints from common definitions.

Start with a narrow prepared-history operation: authorized account scope, device, time window, raw readings, challenge-excluded readings (only if R5b keeps the exclusion), and duration policy. Reuse it for summaries, insights, rollups, and widget statistics. Share only the repeated SQL predicates/projection definitions; a general repository framework or ORM migration is unnecessary.

Preserve these existing distinctions explicitly:

- `account_ids=[]` means no accessible accounts; `None` currently permits unrestricted internal reads. (Before any user exists, the share link was one source of `None`; after R4, check whether any caller still needs it.)
- If R5b keeps the exclusion: raw history includes challenge readings; normal statistics exclude them.
- Battery statistics include rows whose physiological measurements are invalid.
- Historical windows have existing latest-reading anchoring and row-limit behavior.

Do not force Today's raw sleep runs, Tonight's bucket classification, the widget timer, and readiness notifications into one definition: their current meanings differ.

### 4. Replace parallel collector lists with one account-keyed runtime owner

[Startup](../app/main.py#L208), [relinking](../app/main.py#L663), [account shutdown](../app/main.py#L648), and application shutdown coordinate pollers and clients through separate mutable lists (`state["pollers"]`, `state["clients"]`). Pollers also retain their clients, so the relationship is represented twice.

Reporting code repeatedly searches those lists. `_collector_summary()` reaches into `Poller._task`, and interval resolution is repeated in several helpers (`_poll_interval_seconds`, `_account_interval`, the history-cap helper).

Introduce one application-owned registry keyed by account ID. Each entry owns its poller/client pair and exposes status and effective interval. Start, replace, disconnect, and stop should pass through that owner.

The value is an enforceable invariant, **one collector per account**, rather than moving startup functions into another file.

Preserve bounded shutdown, cancellation, token recovery, partial sock failures, and the current ordering in which [alerts receive readings before persistence](../app/poller.py#L274). Moving readiness notifications into another module alone would provide little benefit unless shared calculations or lifecycle dependencies are actually removed.

Making the alert monitor application-owned was originally part of this item; it is now a separate [quick win](#quick-wins).

### 5. Define narrow desktop contracts and reuse fixtures across languages

Python constructs alert dictionaries in [alerts.py](../app/alerts.py#L816), adds collector fields in [main.py](../app/main.py#L1394), and Rust repeatedly indexes an untyped `serde_json::Value` (`state["devices"]`, `d["sock_reporting"].as_bool()`, ...) in [alert_loop.rs](../desktop/src-tauri/src/alert_loop.rs#L113) and `armed.rs`. The widget interprets the same fields again.

Desktop settings show similar bookkeeping. Adding `disconnect_notice_minutes` required a Rust field, default, key list, setter, serializer, browser default, rendering, event handling, and markup. Much of that is necessary, but manually repeating serialization keys and contract defaults is avoidable.

Use typed Rust boundary structures and shared producer/consumer fixtures for alert payloads, including optional and legacy fields. Derive settings serialization while retaining custom validation and per-field load recovery. Expose defaults or limits from their owner where doing so eliminates a second maintained list.

**Typed parsing must not be stricter than today.** Today, a missing or mistyped field degrades on its own (`as_bool()` returns `None`). A strict struct would reject the whole payload on one bad field, which would push the alert loop into its outage hold, or worse, silently drop a real alert. Requirements:

- **Missing is not the same as false.** The current code compares against `Some(true)` / `Some(false)`, so an absent field and an explicit `false` behave differently. For example, the restart hold treats an explicit `stale: false` as evidence of fresh data ([alert_loop.rs](../desktop/src-tauri/src/alert_loop.rs#L435)), while an absent `stale` gives no such evidence. The same pattern applies to `sock_reporting`, `charging`, and `collecting`. So every field is `Option<T>` by default. Use `#[serde(default)]` only where every consumer has been checked and missing and the default really are equivalent; record that check in a comment.
- No `deny_unknown_fields`.
- A mistyped field becomes `None` (as if missing), not a default value, and does not fail the whole parse (for example via a lenient deserializer for that field).
- Fixture tests cover payloads with fields missing, fields explicitly `false`, fields of the wrong type, and unknown extra fields. They assert the same results the current `Value` code produces for **both** the armed verdict (`armed.rs`) and the alert-loop transitions, including entering and leaving the outage/restart hold.

**Keep the independent safety state machines.** Rust's [outage and restart hold](../desktop/src-tauri/src/alert_loop.rs#L409) must survive Python failure. Browser timers and the widget's last-known state serve another independent failure boundary. Contract consolidation should not make native alerting depend on a webview or remove snooze-generation protection.

## Quick wins

Small, low-risk, independent changes. Each should be its own PR, and each is a good warm-up before rank 1. In Part 1 they are items Q2, Q3 and Q4.

1. ~~**Delete Data's dead functions.**~~ Superseded: `data.js` is deleted whole in [R4](#retirement-plan).
2. **Move `nightWindowFrom()` into [insights.js](../app/static/insights.js#L27).** It is currently copied in [night.js](../app/static/pages/night.js#L26), [now.js](../app/static/pages/now.js#L897), and [rhythms.js](../app/static/pages/rhythms.js#L173). Confirm the three copies are identical first; if they differ, record why before merging them.
3. **Remove the double read in `_widget_payload`.** Compute the summary from the readings already loaded instead of calling `get_summary()`, which reloads them. The widget feeds the desktop alert path, so compare the JSON output before and after on the same database. Do this after R5b, which may remove the challenge exclusion from the same function.
4. **Make the alert monitor application-owned.** Replace the module-global `ALERTS = AlertMonitor()` ([alerts.py](../app/alerts.py#L865)) with an instance created in `create_app` and passed to collectors and routes. This removes the roughly 50 `ALERTS`/`ALERTS.reset()` references the tests use to isolate separately created apps. It touches the alert path, so run `test_alerts.py`, `test_api.py`, and the Node widget tests before and after.

## Bug: Today keeps its boot-time poll interval

This is a defect, not a consolidation item, and it should be fixed before the browser refactor rather than left as an optional behavior decision.

Today reads `pollSeconds` once during boot ([now.js](../app/static/pages/now.js#L2004)) and starts its refresh timer with it ([now.js](../app/static/pages/now.js#L2031)). The `owlet:prefs-changed` handler ([now.js](../app/static/pages/now.js#L2037)) never updates it. `pollSeconds` also feeds:

- the stale-vitals threshold `staleMs` ([now.js](../app/static/pages/now.js#L1535)), and
- the gap detection `gapMs` ([now.js](../app/static/pages/now.js#L60)).

So after a large interval change, Today refreshes at the old cadence and marks vitals stale (or not) against the old interval until the page is reloaded. `CLAUDE.md` asks that the low-oxygen display path never be weakened silently, so this gets its own fix and test:

- When the poll interval changes, update `pollSeconds` and reschedule the refresh timer.
- Add a test showing that the stale threshold follows the new interval without a reload.

Whether Tonight and Rhythms should also react immediately is still a separate timing decision (see [below](#decisions-outside-this-plan)).

## Prerequisite: browser test harness

The behavioral checks in rank 2 (delayed responses, failed saves, scope propagation, stale display) need fake `fetch` responses, a DOM, and timer control. The current Node tests (`widget_alerts.test.cjs`, `night_narrative.test.cjs`) only run extracted scripts. The repository has no `package.json` and no DOM library.

Building this harness is a decision of its own, and probably most of the effort in the first step of the browser phase. Resolved as decision D7 in Part 1 (default: jsdom); the options were:

- **jsdom** (adds the repo's first `package.json` and a dev dependency) versus **a hand-written stub** of the few DOM and `fetch` calls the pages use (no dependencies, but must be maintained).
- How page scripts are loaded: as served files, matching what `with_page_assets()` does for the Python tests.
- Fake timers for refresh cadence and stale thresholds.

It must run under `node --test`, alongside the existing suites.

## First browser phase

This phase **focuses on the shell, Today, Tonight, and Rhythms**:

1. Using the harness, add behavioral coverage for their context loading, request failures, and scope propagation.
2. Give those four clients one context-loading owner and one checked request implementation.
3. Reuse initialization and device-discovery retry logic while retaining each page's existing refresh cadence and data windows.
4. Remove the displaced implementations and source-spelling assertions.

Keep database formats, server endpoints, analytics definitions, and Rust alert logic outside this phase. (Data and the share page are retired before this phase, so they are no longer in scope.)

## Regression checks

Each check names the suite that covers it. A browser-only refactor does not exercise the pytest or Rust suites on its own, so run all of them for every work item.

| Check | Covered by |
|---|---|
| Two accounts, two devices, removed selections, encoded serials, failed device discovery without widening scope | Browser harness; `test_tenancy.py`, `test_settings_page.py` |
| Account-level events versus device-level readings | Browser harness; `test_api.py` |
| Delayed, failed, and hanging requests; retry recovery; stale display behavior | Browser harness |
| Hosted authentication | `test_auth*.py`, `test_api.py` |
| `/share/...` and old `/data` URLs after retirement (404 / redirect) | `test_api.py` |
| Distinct-sample entry/exit, stale/frozen vitals | `test_alerts.py`; `widget_alerts.test.cjs` |
| Alerts during database failure | `test_alerts.py`, `test_api.py` |
| Snooze/acknowledge breakthrough, snooze generations | `test_alerts.py`; `widget_alerts.test.cjs`; `cargo test` |
| Native outage/restart holds | `cargo test` only |
| Alert payload contract (missing/mistyped/extra fields) | `cargo test` fixtures, once rank 5 lands |

The completion gate is in Part 1.

## Decisions outside this plan

These changes deserve **separate behavior or compatibility decisions**:

- **Refresh/preference propagation on Tonight and Rhythms:** making them react immediately to settings changes alters update timing. Worth considering, but separate from ownership refactoring. (Today's case is a [bug](#bug-today-keeps-its-boot-time-poll-interval) and is not deferred.)
- **Historical semantics:** unifying sleep classifiers, averages, timezone handling, or signed-in/shared threshold behavior can change displayed results. Fixed analytical thresholds and alert thresholds should not be merged merely because both concern oxygen.
- **Feature retirement and older-server fallbacks:** sized below in [Retirement candidates](#retirement-candidates-and-their-size).
- **Stored-data compatibility:** keep migrations, legacy payload interpretation, and credential recovery. Their removal offers poor value relative to the risk to existing installations.

## Retirement candidates and their size

The consolidation work above mostly reduces *decisions per change*; it removes little code. Retiring features is where large reductions are. Repository inspection can measure what each removal deletes, but not how much each feature is used: that is the owner's call.

Figures are measured at the baseline. Python and store sizes are whole functions (decorators included); JavaScript, HTML, and CSS sizes are estimates from function and section boundaries. Test figures count tests dedicated to the feature; more tests contain incidental assertions that would also need editing.

| Candidate | Production code removed | Tests removed | Other effects | What users lose |
|---|---|---|---|---|
| **A. Anonymous share link** (`/share/<token>`) | ~165 lines in `main.py`: 11 routes, `share_guard` middleware, `_share_scope`, two token helpers. About 15 `SHARE_MODE` branches in `data.js`. Two settings (`OWLET_SHARE_TOKEN`, `OWLET_SHARE_USER_EMAIL`) and their `.env.example` text. | 8 dedicated tests (4 in `test_api.py`, 4 in `test_tenancy.py`) | Removes the only unauthenticated data surface. Removes most of rank 3's paired routes. Drops rank 1's "share pages work without the shell" constraint, and the share page's own `owletO2` loading without `shell.js` (P0-10). | A read-only link for people without a login (e.g. family or a clinician). They would need their own login, which in turn needs a way to give a second user read-only access to an account. |
| **B. Oxygen challenges** | ~950 lines: `store.py` ~290 (12 functions incl. 2 migrations), `main.py` ~130 (7 routes), `oxygen_challenges.py` 167, `data.js` ~250–300, Data markup ~50, `data.css` ~30. | ~240 lines (`test_api.py` ~220, `test_store.py` ~20) | `exclude_challenge_readings` / `get_oxygen_challenge_intervals` are called from 7 server sites, so statistics currently leave out challenge periods. **Recommendation if retired:** keep that exclusion for existing records (read-only, ~100 lines) so historical low-oxygen and average figures don't change; remove only the creating, editing, and detail UI. That saves about 750 lines. | Recording challenge periods, and challenge bands and detail charts on Data and Rhythms. |
| **C. Data workbench as a whole** (`/data`) | ~3,300 lines: `data.js` 2,778, `data.css` 270, `dashboard.py` 276. | `test_dashboard_endpoint_serves_html` (~300 lines) plus Data assertions elsewhere | Data is also the share page and the only place to manage challenges and export CSV, so retiring it means retiring A and B too, or moving their UI elsewhere. Removes the `__pageOwnsAccountSelect` handshake and the "Data adopts the runtime" phase. | Raw-reading exploration and table, CSV export (only ~10 lines in itself, easy to move), challenge management, the share view. |
| **D. Remote-server desktop mode** | ~100–150 lines across both languages: `desktop_connect` and the redirect/URL helpers in Python, `remote_mode` fields in the alert payload, the native "Instance → Switch server…" menu in `main.rs`, `remote_mode` text in `armed.rs`, `tray.rs`, and the widget. | A few Rust and Python tests | Removes the documented footgun of a desktop and a server signing each other out of the same Owlet login. Removes one state from the armed verdict. The launcher's local/remote choice could then go too. | Opening a Docker/server instance in the desktop app window. A normal browser still works for that. |
| **E. Tonight's older-server fallbacks** | ~5 lines (`night.js` lines 89–93 and 133) | None | Page assets and the API are served by the same server, so a mismatch should only happen briefly across an upgrade. If D is retired, it cannot happen at all. | Probably nothing. Verify that no supported setup serves Tonight against an older API, then delete. No version policy is needed for 5 lines. |
| **F. One sleep definition** | ~30–50 lines (Today's `computeSleepRuns`, about 40 lines, versus `insights.js`/Tonight's classifier) | Small | Changes the sleep figures shown on Today. | Today's current, finer-grained sleep runs. **Not recommended:** small gain for a visible change in results. |

Suggested order before the owner decided (kept for the record; the [retirement plan](#retirement-plan) below supersedes it), by code removed per user-facing loss:

1. **E** whenever convenient. It's a near-free deletion.
2. **A**, if nobody relies on the share link. It's the best ratio: modest code but a whole security surface, and it shrinks ranks 1 and 3.
3. **B** with the exclusion kept, if challenges are no longer recorded.
4. **D**, if the desktop is only used in "Collect on this PC" mode.
5. **C** only after A and B are decided. On its own it removes the most code, but it also takes CSV export and challenge management with it unless they're moved.

### Decisions (2026-12-06)

| Question | Owner's answer | Result |
|---|---|---|
| Does anyone use the share link? | Not needed | **Retire A** |
| Are oxygen challenges still recorded? | Remove them | **Retire B** |
| Is the desktop ever pointed at a server instance? | No | **Retire D**, and therefore E |
| Is Data used beyond CSV export and challenges? | No | **Retire C**; move CSV export |
| One sleep definition (F) | Not asked; not recommended | Keep |

Combined, this removes roughly **4,300 production lines of the ~29,400 measured** (about 15%; overlaps between A, B and C counted once), about **1,000 test lines of ~9,400**, and the three vendored chart libraries (Chart.js, its zoom plugin, Hammer.js, ~250 KB). Only the Data page loads Chart.js, so the `vendor_asset` route and its pinned-version maintenance go too.

### Retirement plan

Each step is its own PR, gated by the full suite (Python, Node, `cargo test`, Ruff). Retired code is deleted, not commented out. Stored data is never dropped: unused tables stay in existing databases.

#### R1. Tonight's older-server fallbacks

Delete the `measured_seconds` and `low_oxygen_seconds` fallbacks in `night.js` (lines 89–93 and 133). Keep `night_narrative.test.cjs` passing; adjust any fixture that relies on the missing fields.

#### R2. Remote-server desktop mode

The desktop app becomes local-only, so the launcher (the "how do you want to use this app?" chooser) has nothing left to choose.

What to remove:
- Server: `POST /desktop/connect`, `desktop_redirect_page`, the `backend` branch of `/`, and the launcher page (`GET /desktop`, `desktop_launcher_page`). Remove `is_http_url` if nothing else uses it.
- Browser: the shell's "Switch server…" profile-menu button (`switchServer` in `shell.py` / `shell.js`), which navigates to the launcher.
- Native: the "Instance → Switch server…" menu item in `main.rs` (keep "Reload" if wanted).
- Payload: `remote_mode` in the alert payload (`alerts.py`, `main.py`), and the "Viewing a remote server" texts in `armed.rs`, `tray.rs`, and the widget, with their tests.
- Docs: the "Remote server vs. Collect on this PC" note in `desktop/README.md`.

The replacement flow:
- **First launch:** no chooser. Desktop mode is always local: `/` goes straight to sign-in/onboarding, and collectors start for linked accounts as they do today in local mode. `POST /desktop/use-local` and the `mode` key become unnecessary; remove them, or keep `use-local` as a no-op redirect for one release if anything else calls it.
- **Saved remote configuration on upgrade:** an existing install whose desktop config holds a `backend` URL (or `mode: "remote"`) must start in local mode and collect, not fail or show an error page. Ignore and clear the stored `backend`.
- **Logout:** the shell's Log out currently disconnects the selected account, then calls `POST /desktop/reset`, which clears the config **and stops every collector**, then navigates to the launcher. After R2, Log out only disconnects the selected account and returns to `/`. `/desktop/reset` is removed. Other linked accounts keep collecting. (Today, logging out of one account also stops the others until the launcher's "use local" restarts them; R2 fixes that as a side effect, so note it in the PR as a behavior change.)
- **Relink:** signing back in to a disconnected account restarts its collector without restarting the app.

Checks (pytest, plus `cargo test` for the native texts):
- First launch with no desktop config: `/` shows sign-in/onboarding, not a launcher.
- Upgrade with a saved remote `backend`: starts local, collectors run for linked accounts, and the stored `backend` is cleared.
- Two linked accounts, log out of one: the other's collector keeps running and its alerts still reach the desktop.
- Log out then relink: collection resumes for that account.
- `/desktop`, `/desktop/connect`, and `/desktop/reset` return 404, or redirect to `/`.

#### R3. Move CSV export out of Data

Recommended: a small server endpoint (e.g. `GET /api/readings.csv?hours=…`, account- and device-scoped like `/api/readings`) linked from Settings. This keeps export testable without browser code. Decide the offered ranges (e.g. 24 h, 7 days, all), since there is no longer a visible chart window to export. Must land before R4.

**Completeness is part of the contract.** `/api/readings` defaults to 5,000 rows and caps at 100,000 ([main.py](../app/main.py#L871)). At 5-second sampling a single day is about 17,000 rows and seven days about 121,000, so an export built on that route would be silently truncated. The export must either:
- **stream the whole range** by reading it in bounded batches (keyset pagination on timestamp) and writing rows as it goes, so memory stays flat; or
- **refuse or label an over-limit range explicitly** (an error response, or a final line or header saying the export was cut off and where).

Silent truncation is not acceptable. Streaming is preferred.

Tests: scope (account and device), columns, and a range larger than both the 5,000 default and the 100,000 cap (e.g. 150,000 seeded rows), asserting every row is present in order with no duplicates at batch boundaries. If the limit option is chosen instead, assert that the limit is reported.

#### R4. Data page and share link together

They are one step because the share page *is* the Data page.
- Delete `data.js`, `data.css`, `dashboard.py`, the `/data` route, the Data nav tab, and `/data` in the shell's prefetch list.
- Delete the vendored chart libraries, `_VENDOR_FILES`, the `vendor_asset` route, and `static/vendor/`.
- Delete all `/share/{token}` routes, `share_guard`, `_share_scope`, `_require_share_token`, `_share_path_is_authorized`, `valid_share_token`, the two share settings, and their `.env.example` text. Leftover `OWLET_SHARE_TOKEN` values in existing `.env` files are harmless: settings use `extra="ignore"`.
- **Deep links into Data:** Today ("inspect →", "Open in the Data workbench →", "The raw data →" card), Tonight ("Raw trace →"), Rhythms heatmap cells, and notification links all point at `/data?focus=…`. The shell's focus modal already intercepts these and shows the moment itself. Keep the modal; change the links to a form that does not name `/data`, and remove the "Open in the Data workbench" links and the "raw data" card.
- Remove the Data-only chart preferences `challenge_bands` and `sleep_highlight` (`main.py`).
- Redirect `/data` to `/` so old bookmarks still land somewhere; `/share/...` returns 404.
- Tests: delete the share tests (4 in `test_api.py`, 4 in `test_tenancy.py`) and the Data parts of `test_dashboard_endpoint_serves_html`, keeping its home-page assertions that still matter. Delete `test_data_and_share_pages_load_vendored_chart_libraries_without_a_session` and `test_share_page_has_owlet_o2_without_shell_js`. Add tests for the redirect and the 404.
- Update `README.md` and the `CLAUDE.md` repo map (remove the Data and vendor rows).

#### R5. Oxygen challenges

Challenge creation, editing, and display go. Whether the statistics exclusion goes too is a compatibility decision, and the default is to keep it.

##### R5a. Relocate the shared helpers before deleting anything

`oxygen_challenges.py` is not challenge-only:
- `parse_time()` is the store's UTC conversion. `_utc_iso()` in `store.py` is built on it, and it serves care events (`store.py` ~L1423), reading windows, sleep history, and reading persistence. Move `parse_time` (and `serialize_time` if still used) to a neutral module, e.g. `app/timeutil.py`, and repoint `store.py` and `main.py`. Keep or add a test that a naive timestamp is read as UTC and an offset timestamp is converted to UTC.
- `reading_in_period()` / `reading_in_any_period()` are needed by the exclusion if it is kept (Step 3). Move them next to the exclusion in `store.py` or into `quality.py`.
- Only then (in R5b) delete `oxygen_challenges.py`. What remains there is challenge-only: `period_summary`, `compare_summaries`, `challenge_analysis`, `_state_durations`, and the `CRITICAL_OXYGEN_SAMPLE_THRESHOLD` used only by challenge summaries. Delete `test_two_socks_challenge_durations_are_per_device` in `test_analytics.py`, or move it if per-device duration accounting is not covered elsewhere.

##### R5b. Delete the feature and settle statistics compatibility

**Delete the feature.** The challenge routes (create, list, get, patch, delete), `_challenge_time` in `main.py`, the store's create/update/delete/get functions, Rhythms' challenge ledger (`renderChallengeLedger` and its fetch), and their tests.

**Statistics compatibility: keep a read-only exclusion by default.** Existing challenge records keep their periods out of averages and low-oxygen counts. Finding no records in the databases inspected today does not prove that older installations or restored backups have none, so read compatibility stays unless the owner explicitly accepts losing it.
- Keep `exclude_challenge_readings` and `get_oxygen_challenge_intervals` (about 100 lines with the relocated helpers) and their 7 call sites.
- **Open challenges:** a record with no `end_time` currently extends to the latest reading, so with no way left to end it, it would exclude every future reading forever. Fix this with a one-time migration in `ReadingStore.init` that sets each open challenge's `end_time` to the latest reading timestamp for that account at upgrade time, and logs how many it closed. That is the end those challenges effectively have now, so current statistics don't change, and readings from the upgrade on are included. A challenge restored later from an older backup with no end time is closed by the same migration on next start.
- Keep the `oxygen_challenges` table, its data, and its existing migrations. Never drop it.
- Tests: a closed challenge's readings stay excluded; an open challenge is closed at the latest reading on upgrade; readings after the upgrade are included; a database with no `oxygen_challenges` rows behaves as if none existed.

**Full removal (only with explicit owner acceptance):** also remove the exclusion and its 7 call sites. Then any challenge periods in older installs or backups count in the statistics, which changes historical averages and low-oxygen counts. The table and its data still stay. The ~100 lines saved are probably not worth that.

**Wording.** Remove the "O₂ challenge samples excluded" wording from the UI if the exclusion is removed. If it is kept, reword it to say that historical challenge periods are excluded.

## Measuring the result

The realistic benefit is **fewer independent decisions per change**, with modest net line reduction. Browser scope/request changes could move from five initialization paths at the baseline (four after Data's retirement) to one owner plus consumer tests. Historical filtering changes could move from repeated route workflows and projections to one preparation policy. Collector lifecycle changes could have one place that maintains ownership. On top of that, the retirements remove about 15% of production code outright.

Benefits overlap and should not be added together. Native audio, HID, and upstream Owlet failures will remain expensive regardless.

Measure rather than estimate. **Before any other work (item M0)**, record a baseline from the last few ordinary changes (for example, the `disconnect_notice_minutes` addition and the commits since `9df93a8`):

- production files and sites touched per change,
- unrelated tests that had to be edited,
- review time, where known.

Record the same figures for the next few ordinary changes after the plan lands (item M1). Lines deleted is not the measure.
