# Callbacks (task and DAG level)

Airflow calls `on_failure_callback`, `on_success_callback`, `on_retry_callback`, `on_skipped_callback` and `on_execute_callback` (each a function, a notifier instance, or a LIST of them; also set through `default_args`) with ONE
argument: the context dict. The callback body often does the real work of an alert (write a row, call Slack, page someone), so a rewrite that drops it changes behaviour. **Keep the body as written; build the dict it reads.**

| Airflow | Dagster form | Notes |
|---|---|---|
| `on_failure_callback` | `@dg.failure_hook` on the asset / `@dg.graph_asset(hooks=...)` | fires once, after the step's LAST attempt (verified); the hook gets `context.op_exception` |
| `on_success_callback` | `@dg.success_hook` | |
| `on_retry_callback` | inside the step: on a failed attempt with attempts left call it, then raise `dg.RetryRequested` | hooks do not fire on a retry (verified); `context.retry_number` counts attempts |
| `on_skipped_callback` | inside the step, where it skips | |
| `on_execute_callback` | first lines of the step | every attempt |
| a list of callbacks | call each in order | a callback that raises is logged, the task's state is unchanged (as Airflow) |
| `default_args={"on_failure_callback": f}` | the same hook on every asset of the DAG | |
| DAG-level `on_failure_callback` / `on_success_callback` | `@dg.run_status_sensor(run_status=FAILURE/SUCCESS, monitored_jobs=[job])` | runs AFTER the run, needs the sensor daemon (a `default_status=RUNNING` or a started sensor), no task context; Airflow 2 passes the first task's `ti`, Airflow 3 passes none |
| `sla_miss_callback` | none at run level: freshness checks or an alert policy | say so |

The context dict: `ti` and `task_instance` (the same object: `task_id`, `dag_id`, `run_id`, `state`, `try_number`, `map_index`), `dag` (`dag_id`), `task`, `dag_run`, `run_id`, `ds`, `exception` (on failure / retry), `try_number`.
`airflow_context(...)` in the code builds them; extend it if the body reads more (`logical_date`, `params`, `conf`: take them from the run's tags). `ti.state` must be what the callback expects ('failed', 'success', 'up_for_retry', 'skipped').

Header: the callback is `folded into `<asset>`: failure hook` (or `replaced by run-status sensor <name>`). Decision record (`callbacks`): `preserved` when every callback kind the spec lists is wired, `not preserved: <why>` for
`sla_miss_callback` or a DAG callback that needs the `ti`. Two things the spec shows you: `callback_sources` per task (the function source: read what it uses) and `dag_callbacks`.

A converter-produced project does this already for graph-backed DAGs (`af_task_callbacks`) and ordinary assets (`@on_hooks`); in the hybrid route, check that it did and leave it.
