"""Round 4, item 3: depends_on_past and wait_for_downstream.
Airflow WAITS for the previous run's instance; Dagster has no waiting dependency, so the step FAILS when the earlier step failed (a first run, or one after a success, goes ahead). Asset form, graph form and
wait_for_downstream are enforced and tested on a persistent instance; a mapped task and a partitioned asset are a flagged caveat that names the Dagster equivalent."""
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_converter_stage2a_v8 import extract_and_convert, graph_assets, load_dag  # noqa: E402

DAG = '''
    import os
    from datetime import datetime
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    FLAG = "@FLAG@"

    def maybe_fail():
        if os.path.exists(FLAG):
            raise ValueError("this run fails")
        return 1

    def ok():
        return 2

    with DAG("dp", schedule=None, start_date=datetime(2024, 1, 1), catchup=False) as dag:
        a = PythonOperator(task_id="a", python_callable=maybe_fail, depends_on_past=True@RULE@)
        b = PythonOperator(task_id="b", python_callable=ok, trigger_rule="all_done")
        a >> b
'''


def _messages(res):
    """every failure message of a run: step failures, and the error metadata of a graph op that failed (a successful step with airflow/state failed)."""
    msgs = [str(e.event_specific_data.error.message) for e in res.get_step_failure_events() if e.event_specific_data.error]
    for e in res.all_events:
        md = getattr(getattr(e.event_specific_data, "materialization", None), "metadata", None) or {}
        if "error" in md:
            msgs.append(str(md["error"].value))
    return " ".join(msgs)


def _runs(mod, flag):
    """run 1 fails task a (flag file present); run 2 has the flag removed: a must not run because its previous run failed; remove the failure history by a success run of a (via a fresh instance) is not possible, so only the block is asserted."""
    from dagster import DagsterInstance
    out = {}
    with DagsterInstance.ephemeral() as inst:
        flag.write_text("x")
        r1 = dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst)
        flag.unlink()
        r2 = dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst)
        out["r1"], out["r2"] = r1, r2
        out["r2_msg"] = _messages(r2)
    return out


def test_asset_form_blocks_a_run_after_a_failed_run_and_the_first_run_goes_ahead(tmp_path):
    flag = tmp_path / "fail.flag"
    src = DAG.replace("@FLAG@", str(flag)).replace("@RULE@", "").replace(', trigger_rule="all_done"', "")
    irs, reps, pkg = extract_and_convert(tmp_path, src, pkg="dpa", flags=("--granularity", "task"))
    text = (pkg / "defs" / "dp.py").read_text()
    assert "af_depends_on_past(context)" in text and "graph=True" not in text
    out = _runs(load_dag(pkg, "dp"), flag)
    assert not out["r1"].success                                         # run 1: a fails by itself
    assert not out["r2"].success and "depends_on_past" in out["r2_msg"]  # run 2: a would succeed now, but its previous run failed


def test_graph_form_enforces_depends_on_past_with_the_steps_own_history(tmp_path):
    flag = tmp_path / "fail.flag"
    src = DAG.replace("@FLAG@", str(flag)).replace("@RULE@", "")
    irs, reps, pkg = extract_and_convert(tmp_path, src, pkg="dpg")
    rep = reps["dp"]
    text = (pkg / "defs" / "dp.py").read_text()
    assert "from_graph" in text and "af_depends_on_past(context, graph=True)" in text
    reasons = " ".join(c["reason"] for c in rep["caveats"])
    assert "depends_on_past is checked by failing the step" in reasons and "NOT enforced" not in reasons, rep["caveats"]
    out = _runs(load_dag(pkg, "dp"), flag)
    assert "depends_on_past" in out["r2_msg"], out["r2_msg"]            # the second run's step a is blocked by the first run's failure


def test_a_graph_run_with_no_history_or_a_success_before_goes_ahead(tmp_path):
    flag = tmp_path / "never.flag"
    src = DAG.replace("@FLAG@", str(flag)).replace("@RULE@", "")
    irs, reps, pkg = extract_and_convert(tmp_path, src, pkg="dpg2")
    mod = load_dag(pkg, "dp")
    from dagster import DagsterInstance
    with DagsterInstance.ephemeral() as inst:
        assert dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst).success
        assert dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst).success      # a succeeded before: the next run goes ahead


WFD_DAG = '''
    import os
    from datetime import datetime
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    FLAG = "@FLAG@"

    def first():
        return 1

    def second():
        if os.path.exists(FLAG):
            raise ValueError("downstream fails")
        return 2

    with DAG("wf", schedule=None, start_date=datetime(2024, 1, 1), catchup=False) as dag:
        a = PythonOperator(task_id="a", python_callable=first, wait_for_downstream=True)
        b = PythonOperator(task_id="b", python_callable=second)
        a >> b
'''


def test_wait_for_downstream_blocks_when_the_previous_runs_downstream_task_failed(tmp_path):
    flag = tmp_path / "fail.flag"
    irs, reps, pkg = extract_and_convert(tmp_path, WFD_DAG.replace("@FLAG@", str(flag)), pkg="wfd", flags=("--granularity", "task"))
    assert irs["wf"]["tasks"][0]["wait_for_downstream"] and irs["wf"]["tasks"][0]["depends_on_past"]      # Airflow forces depends_on_past
    reasons = " ".join(c["reason"] for c in reps["wf"]["caveats"])
    assert "wait_for_downstream" in reasons and "NOT enforced" not in reasons
    mod = load_dag(pkg, "wf")
    from dagster import DagsterInstance
    with DagsterInstance.ephemeral() as inst:
        flag.write_text("x")
        assert not dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst).success      # b fails; a succeeded
        flag.unlink()
        r2 = dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst)
    msgs = _messages(r2)
    assert "wait_for_downstream" in msgs and "b" in msgs, msgs                       # a waits for b of the previous run


MAPPED_DAG = '''
    from datetime import datetime
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    def fn(x):
        return x

    with DAG("mp", schedule=None, start_date=datetime(2024, 1, 1), catchup=False) as dag:
        PythonOperator.partial(task_id="m", python_callable=fn, depends_on_past=True).expand(op_args=[[1], [2]])
'''


def test_a_mapped_task_keeps_a_flagged_caveat_that_names_the_dagster_equivalent(tmp_path):
    irs, reps, pkg = extract_and_convert(tmp_path, MAPPED_DAG, pkg="dpm")
    reasons = [c["reason"] for c in reps["mp"]["caveats"] if "depends_on_past" in c["reason"]]
    assert reasons and "NOT enforced" in reasons[0] and "Dagster equivalent" in reasons[0] and "run queue" in reasons[0], reps["mp"]["caveats"]


def test_failure_absorbing_upstream_keeps_an_all_done_tail_running_after_the_retries(monkeypatch):
    """Item 6 follow-up (UNMEASURED by a worker): the pattern a cold worker invented for warehouse_audit, now in the library: the failing upstream absorbs its failure on the last attempt, the tail runs."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("trigger_rules_pat", HERE.parent.parent / "reference" / "rewrite-patterns" / "trigger_rules.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.ABSORB["fail"] = True
    m.ALERTS.clear()
    r = dg.materialize([m.risky_absorbed, m.absorbed_tail], raise_on_error=False)
    assert r.success
    mats = {e.asset_key.to_user_string(): e for e in r.get_asset_materialization_events()}
    assert set(mats) == {"risky_absorbed", "absorbed_tail"}
    assert mats["risky_absorbed"].materialization.metadata["airflow/state"].value == "failed"
    assert r.output_for_node("absorbed_tail") == "ran after a failed upstream"
    assert m.ALERTS == ["this task fails"]                                      # exactly once: the first attempt raised (retry), the last absorbed
    m.ABSORB["fail"] = False
    r2 = dg.materialize([m.risky_absorbed, m.absorbed_tail])
    assert r2.output_for_node("absorbed_tail") == "ran after a successful upstream"
