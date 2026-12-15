"""Round 4, item 2: pre_execute / post_execute in graph-backed DAGs, and the order of the hooks around a task.
Airflow order (TaskInstance._execute_task_with_callbacks): pre_execute(context), on_execute_callback, execute, post_execute(context, result), then the outcome callback.
Synthetic DAGs, parsed by real Airflow and converted by convert_ir.py."""
import json
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_converter_stage2a_v8 import extract_and_convert, load_dag, run_assets  # noqa: E402

HOOK_DAG = '''
    import json
    from datetime import datetime
    from airflow import DAG
    from airflow.exceptions import AirflowSkipException
    from airflow.operators.bash import BashOperator
    from airflow.operators.python import PythonOperator

    LOG = "@LOG@"

    def _w(row):
        with open(LOG, "a") as f:
            f.write(json.dumps(row) + "\\n")

    def pre(context):
        _w({"ev": "pre", "task": context["ti"].task_id, "state": context["ti"].state})

    def on_exec(context):
        _w({"ev": "on_execute", "task": context["ti"].task_id})

    def post(context, result):
        _w({"ev": "post", "task": context["ti"].task_id, "result": result})

    def on_ok(context):
        _w({"ev": "success", "task": context["ti"].task_id})

    def on_fail(context):
        _w({"ev": "failure", "task": context["ti"].task_id, "exc": str(context.get("exception"))})

    def work():
        _w({"ev": "body", "task": "work"})
        return 41

    def boom():
        _w({"ev": "body", "task": "boom"})
        return 1

    def bad_post(context, result):
        raise RuntimeError("post failed")

    def skipper():
        raise AirflowSkipException("skip it")

    with DAG("hk", schedule=None, start_date=datetime(2024, 1, 1), catchup=False) as dag:
        # trigger_rule makes the DAG graph-backed
        a = PythonOperator(task_id="work", python_callable=work, pre_execute=pre, post_execute=post, on_execute_callback=on_exec, on_success_callback=on_ok)
        b = BashOperator(task_id="sh", bash_command="echo hello", pre_execute=pre, post_execute=post, on_success_callback=on_ok)
        c = PythonOperator(task_id="boom", python_callable=boom, retries=0, post_execute=bad_post, on_failure_callback=on_fail, on_success_callback=on_ok)
        d = PythonOperator(task_id="skipper", python_callable=skipper, retries=0, pre_execute=pre, post_execute=post)
        e = PythonOperator(task_id="fin", python_callable=work, trigger_rule="all_done")
        [a, b, c, d] >> e
'''


def _rows(log):
    return [json.loads(x) for x in log.read_text().splitlines()]


def test_graph_form_pre_and_post_execute_run_in_airflows_order_with_context_and_result(tmp_path):
    log = tmp_path / "hk.log"
    irs, reps, pkg = extract_and_convert(tmp_path, HOOK_DAG.replace("@LOG@", str(log)), pkg="hk1")
    rep = reps["hk"]
    assert not [c for c in rep["caveats"] if "not converted" in c["reason"]], rep["caveats"]
    text = (pkg / "defs" / "hk.py").read_text()
    assert "from_graph" in text and "af_task_callbacks" in text
    run_assets(load_dag(pkg, "hk"))
    rows = _rows(log)
    work = [r["ev"] for r in rows if r.get("task") == "work" and r["ev"] != "body"] + ["body"]  # noqa: F841
    seq = [r["ev"] for r in rows if r["task"] == "work"]
    assert seq == ["pre", "on_execute", "body", "post", "success"] or seq[:5] == ["pre", "on_execute", "body", "post", "success"], seq
    post = [r for r in rows if r["ev"] == "post" and r["task"] == "work"][0]
    assert post["result"] == 41                                                         # post_execute gets the body's return value
    assert [r for r in rows if r["ev"] == "pre" and r["task"] == "work"][0]["state"] == "running"
    sh = [r for r in rows if r["task"] == "sh"]
    assert [r["ev"] for r in sh] == ["pre", "post", "success"] and "hello" in sh[1]["result"]
    # a post_execute that raises fails the task: the failure callback fires, the success callback does not
    boom = [r["ev"] for r in rows if r["task"] == "boom"]
    assert boom == ["body", "failure"], boom
    assert [r for r in rows if r["ev"] == "failure"][0]["exc"].endswith("post failed")
    # a skipped task: pre_execute ran, post_execute did not
    sk = [r["ev"] for r in rows if r["task"] == "skipper"]
    assert sk == ["pre"], sk


ASSET_ORDER_DAG = HOOK_DAG.split("with DAG(")[0] + '''
    with DAG("ho", schedule=None, start_date=datetime(2024, 1, 1), catchup=False) as dag:
        PythonOperator(task_id="work", python_callable=work, pre_execute=pre, post_execute=post, on_execute_callback=on_exec, on_success_callback=on_ok)
'''


def _airflow_sequence(tmp_path, source, dag_id, task_id):
    """what real Airflow writes for one task of the DAG (dag.test() in the Airflow interpreter)."""
    import os
    import subprocess
    import textwrap
    py = os.environ.get("EVAL_AIRFLOW_PYTHON")
    if not py:
        pytest.skip("EVAL_AIRFLOW_PYTHON not set")
    f = tmp_path / "af_dag.py"
    f.write_text(textwrap.dedent(source))
    runner = tmp_path / "run_af.py"
    runner.write_text(f"import os, sys, tempfile\nos.environ['AIRFLOW_HOME']=tempfile.mkdtemp()\nos.environ['AIRFLOW__CORE__LOAD_EXAMPLES']='False'\n"
                      f"sys.path.insert(0, {str(tmp_path)!r})\nfrom airflow.utils.db import initdb\ninitdb()\nimport af_dag\naf_dag.dag.test()\n")
    subprocess.run([py, str(runner)], capture_output=True, text=True, timeout=300, env={**os.environ, "AIRFLOW__CORE__EXECUTE_TASKS_NEW_PYTHON_INTERPRETER": "False"})


def test_the_order_matches_real_airflow_for_an_ordinary_task_and_a_graph_task(tmp_path):
    # ground truth: real Airflow, same DAG text
    af_log = tmp_path / "af.log"
    _airflow_sequence(tmp_path, ASSET_ORDER_DAG.replace("@LOG@", str(af_log)), "ho", "work")
    truth = [r["ev"] for r in _rows(af_log)]
    assert truth == ["pre", "on_execute", "body", "post", "success"], truth                 # Airflow: pre_execute, on_execute_callback, execute, post_execute, success
    # asset form
    log = tmp_path / "dg.log"
    (tmp_path / "a").mkdir()
    irs, reps, pkg = extract_and_convert(tmp_path / "a", ASSET_ORDER_DAG.replace("@LOG@", str(log)), pkg="ho1")
    run_assets(load_dag(pkg, "ho"))
    assert [r["ev"] for r in _rows(log)] == truth
    # graph form: every task of the graph-backed DAG writes the same events, in the same order, as real Airflow
    af2 = tmp_path / "af2"
    af2.mkdir()
    af_log2 = tmp_path / "af2.log"
    _airflow_sequence(af2, HOOK_DAG.replace("@LOG@", str(af_log2)), "hk", "work")
    log2 = tmp_path / "dg2.log"
    (tmp_path / "b").mkdir()
    irs, reps, pkg = extract_and_convert(tmp_path / "b", HOOK_DAG.replace("@LOG@", str(log2)), pkg="hk2")
    run_assets(load_dag(pkg, "hk"))

    def per_task(rows):
        out = {}
        for r in rows:
            out.setdefault(r["task"], []).append((r["ev"], r.get("result")))
        return out
    a, d = per_task(_rows(af_log2)), per_task(_rows(log2))
    for task in ("work", "sh", "boom", "skipper"):
        assert d[task] == a[task], (task, a[task], d[task])
