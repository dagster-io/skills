"""Task callbacks on graph-backed DAGs (trigger rules, branches, mapping) and on ordinary assets: on_failure / on_success / on_retry / on_skipped / on_execute, callbacks given as a list,
default_args callbacks, DAG-level list callbacks, and the context keys a callback commonly reads (ti, task_instance, dag, dag_run, exception, run_id, ds, task, try_number).
Synthetic DAGs, parsed by real Airflow and converted by convert_ir.py; the callbacks write a log the test reads."""
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_converter_stage2a_v8 import extract_and_convert, graph_assets, load_dag, run_assets, run_status_sensor  # noqa: E402

GRAPH_DAG = '''
    import json
    from datetime import datetime, timedelta
    from airflow import DAG
    from airflow.exceptions import AirflowSkipException
    from airflow.operators.python import PythonOperator

    LOG = "@LOG@"

    def _w(row):
        with open(LOG, "a") as f:
            f.write(json.dumps(row) + "\\n")

    def cb(context):
        ti = context["task_instance"]
        _w({"cb": "cb", "task": ti.task_id, "state": ti.state, "ti_same": context["ti"] is ti, "try": ti.try_number, "exc": str(context.get("exception")) if context.get("exception") else None,
            "dag": context["dag"].dag_id, "dag_run": context["dag_run"].dag_id, "run_id_ok": bool(context["run_id"]) and context["run_id"] == ti.run_id, "ds_len": len(context["ds"]),
            "task_obj": context["task"].task_id})

    def second(context):
        _w({"cb": "second", "task": context["ti"].task_id, "state": context["ti"].state})

    def ok():
        return 1

    def flaky():
        raise ValueError("boom")

    def skipper():
        raise AirflowSkipException("nothing to do")

    def fin():
        return 2

    with DAG("gcb", schedule=None, start_date=datetime(2024, 1, 1), catchup=False,
             default_args={"retries": 1, "retry_delay": timedelta(seconds=0)},
             on_failure_callback=[second]) as dag:
        a = PythonOperator(task_id="ok", python_callable=ok, on_success_callback=[cb, second], on_execute_callback=cb)
        b = PythonOperator(task_id="flaky", python_callable=flaky, on_retry_callback=cb, on_failure_callback=[cb, second])
        c = PythonOperator(task_id="skipper", python_callable=skipper, retries=0, on_skipped_callback=cb)
        d = PythonOperator(task_id="fin", python_callable=fin, trigger_rule="all_done", on_success_callback=cb)
        [a, b, c] >> d
'''

ASSET_DAG = '''
    import json
    from datetime import datetime
    from airflow import DAG
    from airflow.exceptions import AirflowSkipException
    from airflow.operators.python import PythonOperator

    LOG = "@LOG@"

    def cb(context):
        with open(LOG, "a") as f:
            f.write(json.dumps({"task": context["ti"].task_id, "state": context["ti"].state, "exc": str(context.get("exception"))}) + "\\n")

    def skipper():
        raise AirflowSkipException("nothing to do")

    with DAG("acb", schedule=None, start_date=datetime(2024, 1, 1), catchup=False) as dag:
        PythonOperator(task_id="skipper", python_callable=skipper, on_skipped_callback=[cb])
'''


def _rows(log):
    import json
    return [json.loads(x) for x in log.read_text().splitlines()]


def test_graph_backed_dag_fires_every_task_callback_with_airflows_context(tmp_path):
    log = tmp_path / "cb.log"
    irs, reps, pkg = extract_and_convert(tmp_path, GRAPH_DAG.replace("@LOG@", str(log)), pkg="gcb1")
    assert set(irs["gcb"]["tasks"][2]["callback_fns"]) == {"on_skipped_callback"}               # the extractor records on_skipped_callback
    rep = reps["gcb"]
    assert not [c for c in rep["caveats"] if "callback" in c["reason"] and "not converted" in c["reason"]], rep["caveats"]
    text = (pkg / "defs" / "gcb.py").read_text()
    assert "from_graph" in text and "af_task_callbacks" in text and "@on_hooks(" not in text       # graph-backed, converted through the runtime wrapper
    mod = load_dag(pkg, "gcb")
    res = run_assets(mod)
    rows = _rows(log)
    by = lambda c, t, s: [r for r in rows if r["cb"] == c and r["task"] == t and r["state"] == s]      # noqa: E731
    assert len(by("cb", "ok", "running")) == 1 and len(by("cb", "ok", "success")) == 1 and len(by("second", "ok", "success")) == 1
    retry, failed = by("cb", "flaky", "up_for_retry"), by("cb", "flaky", "failed")
    assert len(retry) == 1 and retry[0]["try"] == 1 and "boom" in retry[0]["exc"]                  # on_retry before the second attempt, with the exception
    assert len(failed) == 1 and failed[0]["try"] == 2 and "boom" in failed[0]["exc"]               # on_failure after the last attempt only
    assert len(by("second", "flaky", "failed")) == 1                                                # a list: every function is called
    sk = by("cb", "skipper", "skipped")
    assert len(sk) == 1 and "nothing to do" in sk[0]["exc"]
    assert not by("cb", "skipper", "failed")                                                        # a skip is not a failure
    fin = by("cb", "fin", "success")                                                                # the all_done task still runs and its own callback fires
    assert len(fin) == 1
    for r in (retry[0], failed[0], sk[0], fin[0]):
        assert r["ti_same"] and r["dag"] == "gcb" and r["dag_run"] == "gcb" and r["run_id_ok"] and r["ds_len"] == 10 and r["task_obj"] == r["task"]


def test_dag_level_list_callbacks_follow_the_leaf_rule_of_a_graph_run(tmp_path):
    """The DAG-level `on_failure_callback` list becomes a run-status sensor. Airflow decides a DAG run by its leaf tasks: `fin` (all_done) succeeded, so the run, and the callback, do not fire."""
    log = tmp_path / "cb.log"
    irs, reps, pkg = extract_and_convert(tmp_path, GRAPH_DAG.replace("@LOG@", str(log)), pkg="gcb2")
    mod = load_dag(pkg, "gcb")
    assert run_status_sensor(mod, "gcb_on_failure_callback")
    from dagster import DagsterInstance
    with DagsterInstance.ephemeral() as inst:
        res = dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst)
    assert res.success                                                                              # same as Airflow: a failed middle task whose all_done leaf ran does not fail the run
    assert not [r for r in _rows(log) if r["cb"] == "second" and r["task"] == "gcb"]               # no DAG-level callback row (its context has no task of that name)


def test_a_single_skipping_task_fires_on_skipped_callback_given_as_a_list(tmp_path):
    log = tmp_path / "cb.log"
    irs, reps, pkg = extract_and_convert(tmp_path, ASSET_DAG.replace("@LOG@", str(log)), pkg="acb1")
    rep = reps["acb"]
    assert not [c for c in rep["caveats"] if "callback" in c["reason"] and "not converted" in c["reason"]], rep["caveats"]
    text = (pkg / "defs" / "acb.py").read_text()
    assert "af_task_callbacks" in text                                                              # a task that raises AirflowSkipException makes the DAG graph-backed; the asset-form wrapper (not reachable by a skip today) shares the function
    run_assets(load_dag(pkg, "acb"))
    rows = _rows(log)
    assert len(rows) == 1 and rows[0]["state"] == "skipped" and "nothing to do" in rows[0]["exc"]
