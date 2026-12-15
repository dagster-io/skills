# ShortCircuit (`ShortCircuitOperator`, `@task.short_circuit`)

**Native (preferred) when the short-circuit task is an Airflow task of its own: the task's asset is ALWAYS yielded and a skippable marker sits next to it in one `multi_asset`** (`short_circuit.py: short_circuit_task`, verified by running). Airflow ends the short-circuit task `success` and skips what is below; a bare optional-output asset (next paragraph) is not materialized when the condition is false, so the task itself reads `skipped`, which is wrong. The guarded tasks use `deps=["<marker>"]`; an `all_done` / `none_failed` task uses `deps=["<task asset>"]` and still runs (it cannot also depend on the skipped tasks: any skipped upstream skips it, so say that its ordering after them is lost).
```
<short_circuit_task>: replaced by asset `<task asset>` (success: always materialized; a skippable marker `<marker>` in the same multi_asset gates the tasks below)
<guarded_task>: replaced by asset `<key>` (skipped when the condition is false: it depends on the marker)
```

**Several short-circuit tasks sharing one callable** (`check_condition.override(task_id=...)(condition=...)`): one gate per task from a factory that CALLS the original callable (`short_circuit.py: make_gate`, call count asserted). A hard-coded `True` / `False` in place of the call drops the call: Airflow calls it once per task. For a task with `ignore_downstream_trigger_rules=False` only the DIRECT downstream skips, the rest follow their own rules: an `all_done` tail keeps its edges to the skipped tasks as `trigger_rules.py: all_done_tail`; do not drop them.

**Optional-output asset or op** (use only when the short-circuit task has no state of its own to report, e.g. folded into the first guarded asset; `short_circuit.py`, verified by running): a generator with `output_required=False` (`Out(is_required=False)` for an op inside a graph asset) that returns
before yielding when the condition is false; everything below is skipped (not materialized, STEP_SKIPPED) and the run succeeds. Here the short-circuit task's own asset is the one not materialized (it reads `skipped`). The function must be a GENERATOR (a `yield`) with `output_required=False` (`Out(is_required=False)` for an op) that `return`s before yielding; in a NON-generator a bare `return` and `return None` both emit None and downstream runs (tested). With `ignore_downstream_trigger_rules=False` the tasks that must
run anyway (`all_done` / `none_failed`) need an input that is not the optional output (a `deps` on an always-materialized asset) or a plain-Python tail.

```
<short_circuit_task>: replaced by asset `<key>` (success: the condition part runs)
<guarded_task>: replaced by asset `<key>` (skipped when the condition is false: its output is not yielded)
```

**Registry `conditional_asset` (0.10.194; run, `scripts/tests/test_rewrite_resource_first.py`).** `mode: short_circuit`, `asset_key: g/gate`: an always-present decision asset (`g/gate_decision`, or `decision_asset_key`; metadata `passed`) materializes every run, the gate `g/gate` only when the callable is truthy. Map the Airflow short-circuit task to the decision asset (`success` either way), guarded tasks depend on the gate. Older than 0.10.194 has no decision asset: `dagster-component info conditional_asset` first. The native form above is the default when the guarded work needs ops or an `all_done` tail.

**Fallback, plain Python: an early `return`** in the asset holding the guarded work, only when nothing below depends on skip semantics, the native form is not verified for the case, or it failed a gate:
```
<short_circuit_task>: folded into `<asset>`
<guarded_task>: folded into `<asset>`: skipped by the short circuit when the condition is false (not executed; no state of its own)
```
Decision record (skip/branch): native `preserved`; fallback `fallback to plain Python: <reason>`. Never mark the short-circuit task itself skipped.
