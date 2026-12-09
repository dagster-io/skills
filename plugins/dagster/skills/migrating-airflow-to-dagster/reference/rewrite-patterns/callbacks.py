"""Pattern: Airflow task and DAG callbacks (on_failure_callback, on_success_callback, on_retry_callback, on_skipped_callback, on_execute_callback, a list of them, default_args callbacks, DAG-level callbacks).

An Airflow callback is called with ONE argument, the context dict: `context["ti"]` / `["task_instance"]` (task_id, dag_id, run_id, state, try_number), `["dag"]`, `["dag_run"]`, `["exception"]`,
`["run_id"]`, `["ds"]`, `["task"]`. Keep the callback BODY as written and build that dict from what Dagster knows:

  on_failure_callback   NATIVE: `@dg.failure_hook` (fires after the step's LAST attempt, like Airflow's on_failure; on `@dg.asset(hooks=...)`, on `@dg.graph_asset(hooks=...)` for every op in it, and on `.with_hooks` of an op)
  on_success_callback   NATIVE: `@dg.success_hook`
  on_retry_callback     in the step: a failed attempt with attempts left (`context.retry_number < max_retries`) calls the callback, then raises `dg.RetryRequested` (hooks do not fire on a retry)
  on_skipped_callback   in the step: where the task skips (AirflowSkipException / the SKIPPED sentinel), call the callback before returning the skip
  on_execute_callback   the first lines of the step
  a list                call every function, in order; one that raises is logged and does not change the task's state (as in Airflow)
  default_args callback every task of the DAG gets it: attach the same hook to each asset (or one `hooks=` set applied to all)
  DAG-level             `@dg.run_status_sensor(run_status=DagsterRunStatus.FAILURE | SUCCESS, request_job=None)` on the job: it runs AFTER the run, needs the sensor daemon, and has no task context
                        (Airflow 2 builds a DAG callback's context from the run's first task instance; build a namespace for the task you want or drop `ti` from the body)
Everything a callback reads must exist in the dict; `ti.state` is 'failed' / 'success' / 'up_for_retry' / 'skipped' as the hook defines it.
"""
import json
import types

import dagster as dg

LOG: list[dict] = []


def airflow_context(dag_id: str, task_id: str, run_id: str, state: str, try_number: int = 1, exception: BaseException | None = None, ds: str = "1970-01-01") -> dict:
    """The context dict a task callback reads (keys beyond these: add them from the run's tags if the body needs them)."""
    ti = types.SimpleNamespace(dag_id=dag_id, task_id=task_id, run_id=run_id, state=state, try_number=try_number, map_index=-1)
    return {"ti": ti, "task_instance": ti, "dag": types.SimpleNamespace(dag_id=dag_id), "task": types.SimpleNamespace(task_id=task_id, dag_id=dag_id),
            "dag_run": types.SimpleNamespace(dag_id=dag_id, run_id=run_id, state=state), "run_id": run_id, "ds": ds, "exception": exception, "try_number": try_number}


def record_failure(context):
    """the Airflow callback, unchanged: it reads context['task_instance'] and context.get('exception')"""
    ti = context["task_instance"]
    LOG.append({"cb": "failure", "dag_id": ti.dag_id, "task_id": ti.task_id, "run_id": ti.run_id, "error": str(context.get("exception"))})


def note_success(context):
    LOG.append({"cb": "success", "task_id": context["ti"].task_id, "state": context["ti"].state})


def note_retry(context):
    LOG.append({"cb": "retry", "task_id": context["ti"].task_id, "try": context["ti"].try_number, "error": str(context["exception"])})


def note_skipped(context):
    LOG.append({"cb": "skipped", "task_id": context["ti"].task_id})


def call_all(fns, ctx):
    for fn in fns:                                                      # a LIST of callbacks: every one is called
        try:
            fn(ctx)
        except Exception as e:                                          # noqa: BLE001  Airflow logs a failing callback and carries on
            LOG.append({"cb": "callback-raised", "error": str(e)})


DAG_ID = "warehouse_audit"


def make_failure_hook(task_id: str, fns):
    @dg.failure_hook(name=f"on_failure_{task_id}")
    def hook(context: dg.HookContext):
        call_all(fns, airflow_context(DAG_ID, task_id, context.run_id, "failed", exception=context.op_exception))
    return hook


def make_success_hook(task_id: str, fns):
    @dg.success_hook(name=f"on_success_{task_id}")
    def hook(context: dg.HookContext):
        call_all(fns, airflow_context(DAG_ID, task_id, context.run_id, "success"))
    return hook


@dg.asset(hooks={make_failure_hook("probe", [record_failure]), make_success_hook("probe", [note_success])}, retry_policy=dg.RetryPolicy(max_retries=0))
def probe_feed(context: dg.AssetExecutionContext) -> str:
    raise RuntimeError("partner feed not delivered")                    # on_failure_callback fires once, after the last attempt


@dg.asset(hooks={make_failure_hook("count", [record_failure, note_success]), make_success_hook("count", [note_success])})
def count_orders() -> int:
    return 250                                                          # on_success_callback fires, on_failure does not


@dg.asset(retry_policy=dg.RetryPolicy(max_retries=1, delay=0), hooks={make_failure_hook("flaky", [record_failure])})
def flaky(context: dg.AssetExecutionContext) -> str:
    """on_retry_callback: called by the step itself on a failed attempt that will be retried."""
    try:
        raise ValueError("boom")
    except ValueError as e:
        if context.retry_number < 1:                                    # attempts left: Airflow's up_for_retry
            call_all([note_retry], airflow_context(DAG_ID, "flaky", context.run.run_id, "up_for_retry", try_number=context.retry_number + 1, exception=e))
            raise dg.RetryRequested(max_retries=1, seconds_to_wait=0) from e
        raise                                                           # the last attempt: the failure hook fires


@dg.asset
def maybe_skipped(context: dg.AssetExecutionContext) -> str | None:
    """on_skipped_callback: called where the task skips; the asset then records the skip (see skip.py)."""
    call_all([note_skipped], airflow_context(DAG_ID, "maybe_skipped", context.run.run_id, "skipped"))
    context.add_output_metadata({"airflow/state": "skipped"})
    return None


@dg.op
def op_boom() -> str:
    raise RuntimeError("op failed")


@dg.graph_asset(hooks={make_failure_hook("graph_step", [record_failure])})
def graph_asset_with_hooks() -> str:
    """a graph-backed asset: the hook set on the graph_asset applies to every op in it (verified in trigger_rules.py, and here)"""
    return op_boom()


def dag_level_callback(context):
    """a DAG-level on_failure_callback body: `dag_run` and `reason`; Airflow 2 also passes `ti` for the first task, Airflow 3 does not"""
    LOG.append({"cb": "dag", "dag_id": context["dag"].dag_id, "state": context["dag_run"].state, "reason": context["reason"]})


failing_job = dg.define_asset_job("failing_job", selection=[probe_feed])


@dg.run_status_sensor(run_status=dg.DagsterRunStatus.FAILURE, monitored_jobs=[failing_job], name="warehouse_audit_on_failure_callback")
def dag_on_failure(context: dg.RunStatusSensorContext):
    ctx = {"dag": types.SimpleNamespace(dag_id=DAG_ID), "dag_run": types.SimpleNamespace(dag_id=DAG_ID, run_id=context.dagster_run.run_id, state="failed"),
           "run_id": context.dagster_run.run_id, "reason": "task_failure", "exception": getattr(context.dagster_event, "message", None)}
    call_all([dag_level_callback], ctx)
    return dg.SkipReason("callbacks ran")


defs = dg.Definitions(assets=[probe_feed, count_orders, flaky, maybe_skipped, graph_asset_with_hooks], jobs=[failing_job], sensors=[dag_on_failure])
