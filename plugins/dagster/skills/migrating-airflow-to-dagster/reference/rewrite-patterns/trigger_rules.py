"""Pattern: trigger rules. Dagster's dependency rule between assets is all_success only; every other rule is code, placed where the tasks live.

  all_success                 default: a separate asset runs only if its upstream assets succeeded (a failed upstream leaves it not run: Airflow `upstream_failed`)
  none_failed / none_failed_min_one_success / one_success
                              nothing fails by skipping in plain-Python branching, so the join is ordinary code after the branches (see branching.py), or `all_done_consumer` in skip.py
  all_done                    NATIVE: `@dg.success_hook` + `@dg.failure_hook` on the asset (verified to fire on `@dg.asset(hooks=...)` and on `@dg.graph_asset(hooks=...)`, per step): the asset keeps its true state
                              and the cleanup runs after it either way (`cleanup_hook`, `hooked_asset`). FALLBACK: `try/finally` around the upstream work INSIDE one asset (cleanup_after below). Closest honest state: if the work failed
                              the asset (the step) is failed after the cleanup ran, while Airflow marks the all_done task `success`.
  one_failed / all_failed     no in-run counterpart: a run-failure sensor launches the handler job (`on_failure` below). It runs after the run, not inside it, and needs the sensor turned on.
"""
import dagster as dg

CLEANED: list[str] = []


@dg.asset
def cleanup_after() -> str:
    """upstream work + an all_done cleanup task, folded together."""
    try:
        raise_if = False
        if raise_if:
            raise RuntimeError("upstream failed")
        return "ok"
    finally:
        CLEANED.append("cleanup ran")                                   # the all_done task


HOOKED: list[str] = []


@dg.success_hook
def cleanup_ok(context: dg.HookContext):
    HOOKED.append(f"cleanup after success of {context.op.name}")


@dg.failure_hook
def cleanup_failed(context: dg.HookContext):
    HOOKED.append(f"cleanup after failure of {context.op.name}")       # an all_done task runs in both cases


@dg.asset(hooks={cleanup_ok, cleanup_failed})
def hooked_asset() -> str:
    return "ok"


@dg.asset
def risky() -> None:
    raise RuntimeError("boom")


@dg.job
def failure_handler():
    @dg.op
    def handle():
        CLEANED.append("handler ran")
    handle()


@dg.run_failure_sensor(request_job=failure_handler)                    # trigger_rule one_failed / all_failed task
def on_failure(context: dg.RunFailureSensorContext):
    return dg.RunRequest(run_key=context.dagster_run.run_id)


# --- an all_done / none_failed TAIL BELOW A TASK THAT CAN SKIP (exit 99, AirflowSkipException, a short circuit's guarded task): keep its edges to every upstream ------------------------------------
# A plain asset below a skipped upstream is skipped, and dropping the edge loses Airflow's ordering. Make the tail a graph_asset taking every upstream as an input, each through a pass-through op; the fan-in list
# holds the upstreams that materialized (verified). The skipping task is an optional-output generator (skipped = not materialized). Below a FAILED upstream the tail still cannot run in the same run.
SKIPS = {"v": True}


@dg.asset(output_required=False)
def may_skip():
    if SKIPS["v"]:
        return                                                          # exit 99 / AirflowSkipException: not materialized, skipped
    yield dg.Output("done")


@dg.asset
def plain_upstream() -> str:
    return "done"


@dg.op
def passthru(x):
    return x


@dg.op
def tail_op(upstreams: list) -> str:
    return f"ran after {len(upstreams)} upstream(s)"


@dg.graph_asset
def all_done_tail(may_skip: str, plain_upstream: str) -> str:
    return tail_op([passthru(may_skip), passthru(plain_upstream)])      # one pass-through per upstream; every upstream skipped: the tail is skipped


# --- an all_done / none_failed TAIL BELOW A TASK THAT FAILS: absorb the failure in the failing upstream ----------------------------------------------------------------------------------------------
# A step below a FAILED step never runs in the same run. What keeps the tail running (the converter's graph form does the same with `airflow/state`): the failing upstream catches its own failure AFTER its retries are used up
# and returns an output that records the Airflow state `failed` as metadata; the tail is an ordinary asset below it. Declare the trade-off: the Dagster step SUCCEEDS (the asset shows as materialized, the run as success),
# and a failure hook does not fire for it, so the task's on_failure_callback effect is written here. Retries: raise while attempts are left, absorb on the last one.
ABSORB = {"fail": True}
ALERTS: list = []


@dg.asset(retry_policy=dg.RetryPolicy(max_retries=1))
def risky_absorbed(context: dg.AssetExecutionContext) -> dg.Output:
    try:
        if ABSORB["fail"]:
            raise ValueError("this task fails")
        return dg.Output("done", metadata={"airflow/state": "success"})
    except Exception as e:                                              # noqa: BLE001
        if context.retry_number < 1:                                    # attempts left: let the retry policy retry it, as Airflow does
            raise
        ALERTS.append(str(e))                                           # the on_failure_callback's effect, written here (a failure hook would not fire: the step succeeds)
        return dg.Output(None, metadata={"airflow/state": "failed", "error": str(e)})


@dg.asset
def absorbed_tail(risky_absorbed) -> str:                                # all_done: runs whether the upstream failed (None) or succeeded
    return "ran after a failed upstream" if risky_absorbed is None else "ran after a successful upstream"


defs = dg.Definitions(assets=[cleanup_after, risky, may_skip, plain_upstream, all_done_tail, risky_absorbed, absorbed_tail], jobs=[failure_handler], sensors=[on_failure])
