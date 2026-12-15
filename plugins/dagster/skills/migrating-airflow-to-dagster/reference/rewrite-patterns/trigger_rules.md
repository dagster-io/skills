# Trigger rules

Between separate assets Dagster applies `all_success` only. Between tasks folded into one asset, the rule is code (the fallback form).

| Airflow rule | Folded into one asset (default) | Separate assets |
|---|---|---|
| `all_success` | call order; an exception stops the rest | automatic |
| `none_failed`, `none_failed_min_one_success`, `one_success` | the join runs after the branches (plain Python has no skip state to confuse it) | same run: a `graph_asset` fan-in `list` join over optional outputs (`branching.py: rejoined`, verified); a regular asset with two inputs is all_success and is skipped if either is. Later run: `AutomationCondition.any_deps_updated()`. A consumer of a SKIPPED sentinel: `skip.py` |
| `all_done` | NATIVE: `@dg.success_hook` + `@dg.failure_hook` on the asset or graph_asset (`hooked_asset`; the asset keeps its true state, the cleanup runs after it either way). FALLBACK: `try/finally` around the upstream work (`cleanup_after`) | closest: one asset with `try/finally`; the step is failed after the cleanup if the work failed, Airflow marks the all_done task success. Say so. |
| `one_failed`, `all_failed` | `except` around the work, then the handler | a run-failure sensor launching a handler job (`trigger_rules.py: on_failure`). It runs after the run, not in it, and the sensor must be on. Tested: the definitions load, the handler job runs, and the sensor function evaluated against a FAILED run record in an ephemeral instance (`build_run_status_sensor_context`) returns the `RunRequest`. That is not a real firing: a daemon with the sensor RUNNING (or `default_status=RUNNING`) polling the event log was not run. |
| setup / teardown tasks | `try/finally` | the same |

Header: the task is `folded into `<asset>`` with the rule named, e.g. `<task>: folded into `<asset>`: trigger_rule all_done becomes try/finally`. Decision record (trigger rules): `preserved`
(in-run code) or `not preserved: <why>` for the failure-sensor form.

## all_done after an UPSTREAM FAILURE: what can and cannot be expressed in the same run (verified)

- **A separate asset or step below a failed one never runs in the same run**: its step is not executed ("Dependencies ... failed") and the run fails. A fan-in join below a failed op in the same graph_asset is not executed either. There is no input form that runs a step after a failed upstream.
- **Can be expressed:** `@dg.success_hook` + `@dg.failure_hook` on the asset or graph_asset (the cleanup runs after the step whatever happened, the asset keeps its true state); `try/finally` (or `except`) around the upstream work inside ONE asset (the cleanup runs, then the step fails if the work did).
- **Closest form that keeps the tail running (tested, `trigger_rules.py: risky_absorbed` / `absorbed_tail`):** the failing upstream catches its own failure after its retries are used up and returns `dg.Output(None, metadata={"airflow/state": "failed", "error": ...})`; the tail is an ordinary asset below it and runs. Declare in the decision record that the Dagster step itself SUCCEEDS (asset materialized, run success), that a failure hook will not fire for it (write the on_failure_callback's effect in the asset), and that the failed state lives in the metadata. Raise while retries are left so the retry policy still applies. Prefer it over a swallowed `try/except` with no metadata.
- **Cannot be expressed:** an all_done task that is its own step with its own `success` state after the failure, in the same run. The closest approximation is a run-failure sensor launching a handler job after the run (a later run, sensor must be running).
- **Skipped upstream, not failed (a task that exits 99 / raises AirflowSkipException, a short circuit's guarded task) with an `all_done` / `none_failed` tail:** do NOT drop the tail's edge to the skipped task and do not say "Dagster would skip it". The tail is a `graph_asset` taking EVERY upstream asset as an input, each wrapped in a pass-through op, into a fan-in `list` (`trigger_rules.py: all_done_tail`, verified: the skipping upstream is an optional-output asset, not materialized; the tail runs with the others; with no upstream materialized it is skipped). Header: `<tail>: replaced by asset `<key>` (all_done: a join over <upstreams>, runs whichever skipped)`.
