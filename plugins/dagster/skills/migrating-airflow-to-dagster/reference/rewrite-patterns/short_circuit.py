"""Pattern: ShortCircuitOperator / @task.short_circuit. NATIVE: decision + marker multi_asset (`short_circuit_task`), or an optional-output asset/op; FALLBACK: an early `return` in the asset (`guarded`).
Airflow: the short-circuit task ends `success`, downstream tasks `skipped` (with ignore_downstream_trigger_rules=False only the direct ones; the rest follow their trigger rules)."""
import dagster as dg


def condition() -> bool:
    return False


@dg.asset
def guarded(context: dg.AssetExecutionContext) -> dict:
    out: dict = {"short_circuit": "success", "downstream_ran": []}     # the short-circuit task itself succeeded
    if condition():
        out["downstream_ran"] += ["task_a", "task_b"]                   # the guarded downstream work
    else:
        context.log.info("short circuit: downstream tasks task_a, task_b are not executed")
    out["downstream_ran"].append("all_done_task")                       # trigger_rule all_done (or ignore_downstream_trigger_rules=False): still runs
    return out


# --- DECISION + MARKER form (PREFERRED): the task's asset is ALWAYS yielded (Airflow: `success`), a skippable marker beside it gates the tasks below (they depend on the MARKER). Verified: condition false -> `sc_task` materialized, `sc_go` not, `below_marker` skipped.
SC = {"v": False}


@dg.multi_asset(specs=[dg.AssetSpec("sc_task"), dg.AssetSpec("sc_go", skippable=True, deps=["sc_task"])], name="short_circuit_task")
def short_circuit_task():
    yield dg.MaterializeResult(asset_key="sc_task")                    # the short-circuit task itself: always success
    if SC["v"]:
        yield dg.MaterializeResult(asset_key="sc_go")                  # not yielded when the condition is false: everything that depends on sc_go is skipped


@dg.asset(deps=["sc_go"])
def below_marker() -> None:
    """a guarded downstream task: skipped when the condition is false"""


@dg.asset(deps=["sc_task"])
def all_done_after_short_circuit() -> None:
    """trigger_rule all_done / none_failed: depends on the task, not the marker, so it runs whatever the condition (its ordering after the skipped tasks cannot be an edge: a skipped upstream skips it)"""


# --- optional-output form (only when the task has no state of its own): a GENERATOR asset with output_required=False that returns before yielding is not materialized, everything below skips. A bare `return` in a non-generator does NOT skip.
CONDITION = {"v": False}


@dg.asset(output_required=False)
def short_circuit_asset():
    if not CONDITION["v"]:
        return                                                          # nothing yielded: not materialized, the assets below are skipped
    yield dg.Output("go")


@dg.asset
def below_short_circuit(short_circuit_asset: str) -> str:
    return short_circuit_asset + "!"


@dg.op(out=dg.Out(is_required=False))
def short_circuit_op():
    if not CONDITION["v"]:
        return
    yield dg.Output("go")


@dg.op
def guarded_op(x: str) -> str:
    return x


@dg.graph_asset
def guarded_graph() -> str:
    return guarded_op(short_circuit_op())                               # skipped, with its asset, when the condition is false


# --- SEVERAL short-circuit tasks from ONE callable (`check_condition.override(task_id=...)(condition=...)`): a factory that CALLS the original callable once per task --------------------------------
# Never replace a gate by the constant the call gives: Airflow calls the callable once per task. The all_done tail is `trigger_rules.py: all_done_tail`. (Registry `conditional_asset` 0.10.194: three `short_circuit` instances load and run, one call each; an older copy failed with `conflicting node definitions ... _conditional`.)
CALLS: list = []


def check_condition(condition):                                            # the original callable, verbatim
    CALLS.append(condition)
    return condition


def make_gate(task: str, condition: bool, upstream: list[str] | None = None):
    @dg.multi_asset(specs=[dg.AssetSpec(task, deps=upstream or []), dg.AssetSpec(f"{task}_go", skippable=True, deps=[task])], name=f"gate_{task}")
    def _gate():
        yield dg.MaterializeResult(asset_key=task)                          # the short-circuit task: success
        if check_condition(condition=condition):                            # called once per gate
            yield dg.MaterializeResult(asset_key=f"{task}_go")
    return _gate


gate_true, gate_false = make_gate("cond_true", True), make_gate("cond_false", False)


@dg.asset(deps=["cond_true_go"])
def after_true() -> None: ...


@dg.asset(deps=["cond_false_go"])
def after_false() -> None: ...


defs = dg.Definitions(assets=[gate_true, gate_false, after_true, after_false, guarded, short_circuit_asset, below_short_circuit, guarded_graph, short_circuit_task, below_marker, all_done_after_short_circuit])
