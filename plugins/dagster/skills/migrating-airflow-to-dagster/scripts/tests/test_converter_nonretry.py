"""Airflow's non-retryable exceptions in every converted form (sixth pass). Airflow 2.11 `taskinstance.py`:
  AirflowFailException, AirflowSensorTimeout  -> handle_failure(force_fail=True): failed at once, retries are not used
  AirflowSkipException                         -> skipped, one attempt
  AirflowTaskTimeout, any other exception      -> normal failure: retried
The same synthetic DAGs run under real Airflow (`dag.test()`, retries=2) and, converted, on Dagster; the attempts per task must be equal, in the asset form (`--granularity product` and `task`),
in graph steps (mapped, branch, short-circuit) and in the failure-aware graph form (a trigger rule that reads failures)."""
import collections
import importlib
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_converter_stage2a_v8 import af_python, extract_and_convert, graph_assets  # noqa: E402
from test_converter_patterns import runtime_module  # noqa: E402

SOURCE = '''
    import os
    from datetime import datetime, timedelta
    from airflow import DAG
    from airflow.decorators import task
    from airflow.exceptions import AirflowFailException, AirflowSensorTimeout, AirflowSkipException
    from airflow.operators.python import BranchPythonOperator, PythonOperator, ShortCircuitOperator

    OUT = os.environ.get("AF_OUT", "/tmp/af_out_unused")

    def hit(name):
        with open(OUT, "a") as f:
            f.write(name + "\\n")

    def plain():
        hit("plain"); raise RuntimeError("x")

    def fail():
        hit("fail"); raise AirflowFailException("x")

    def sensor_timeout():
        hit("sensor_timeout"); raise AirflowSensorTimeout("x")

    def skip():
        hit("skip"); raise AirflowSkipException("x")

    def branch_fail():
        hit("branch_fail"); raise AirflowFailException("x")

    def branch_plain():
        hit("branch_plain"); raise RuntimeError("x")

    def short_fail():
        hit("short_fail"); raise AirflowFailException("x")

    def short_plain():
        hit("short_plain"); raise RuntimeError("x")

    default = dict(retries=2, retry_delay=timedelta(seconds=0))

    with DAG("d", schedule=None, start_date=datetime(2024, 1, 1), catchup=False, default_args=default) as dag:
        PythonOperator(task_id="plain", python_callable=plain)
        PythonOperator(task_id="fail", python_callable=fail)
        PythonOperator(task_id="sensor_timeout", python_callable=sensor_timeout)
        PythonOperator(task_id="skip", python_callable=skip)

    with DAG("g", schedule=None, start_date=datetime(2024, 1, 1), catchup=False, default_args=default) as gdag:
        @task
        def mapped(x):
            hit(f"mapped_fail{x}")
            if x == 1:
                raise AirflowFailException("x")

        @task
        def mapped_plain(x):
            hit(f"mapped_plain{x}"); raise RuntimeError("x")

        @task
        def mapped_skip(x):
            hit(f"mapped_skip{x}"); raise AirflowSkipException("x")

        mapped.expand(x=[0, 1])
        mapped_plain.expand(x=[0])
        mapped_skip.expand(x=[0])
        BranchPythonOperator(task_id="branch_fail", python_callable=branch_fail)
        BranchPythonOperator(task_id="branch_plain", python_callable=branch_plain)
        ShortCircuitOperator(task_id="short_fail", python_callable=short_fail)
        ShortCircuitOperator(task_id="short_plain", python_callable=short_plain)

    def h_fail():
        hit("h_fail"); raise AirflowFailException("x")

    def h_plain():
        hit("h_plain"); raise RuntimeError("x")

    def h_after():
        hit("h_after")

    with DAG("h", schedule=None, start_date=datetime(2024, 1, 1), catchup=False, default_args=default) as hdag:
        a = PythonOperator(task_id="h_fail", python_callable=h_fail)
        b = PythonOperator(task_id="h_plain", python_callable=h_plain)
        PythonOperator(task_id="h_after", python_callable=h_after, trigger_rule="all_done") << [a, b]
'''


def _counts(path):
    return dict(collections.Counter(Path(path).read_text().split())) if Path(path).exists() else {}


@pytest.fixture(scope="module")
def airflow_attempts(tmp_path_factory):
    """Attempts per callable under real Airflow (dag.test(), retries=2)."""
    t = tmp_path_factory.mktemp("af")
    (t / "dags").mkdir()
    (t / "dags" / "d.py").write_text(textwrap.dedent(SOURCE))
    out = t / "af_out"
    (t / "run.py").write_text("import sys\nsys.path.insert(0, 'dags')\nfrom airflow.utils.db import initdb\ninitdb()\nimport d\n"
                              "for x in (d.dag, d.gdag, d.hdag):\n    x.test()\n")
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH")}
    env.update({"AIRFLOW_HOME": str(t / "home"), "AIRFLOW__CORE__LOAD_EXAMPLES": "False", "AIRFLOW__CORE__DAGS_FOLDER": str(t / "dags"), "AF_OUT": str(out)})
    subprocess.run([af_python(2), "-W", "ignore", "run.py"], env=env, cwd=str(t), capture_output=True, text=True, timeout=600)
    return _counts(out)


EXPECTED = {"plain": 3, "fail": 1, "sensor_timeout": 1, "skip": 1,
            "mapped_fail0": 1, "mapped_fail1": 1, "mapped_plain0": 3, "mapped_skip0": 1,
            "branch_fail": 1, "branch_plain": 3, "short_fail": 1, "short_plain": 3,
            "h_fail": 1, "h_plain": 3, "h_after": 1}


def test_real_airflow_attempts_for_each_exception_class(airflow_attempts):
    """the reference: force-fail (AirflowFailException, AirflowSensorTimeout) runs once and skip runs once, every other failure is attempted 1 + retries (2) times."""
    assert airflow_attempts == EXPECTED


@pytest.mark.parametrize("flags", [(), ("--granularity", "task")], ids=["product", "task"])
def test_converted_dagster_attempts_equal_airflow(tmp_path, monkeypatch, airflow_attempts, flags):
    irs, reps, pkg = extract_and_convert(tmp_path, SOURCE, pkg="nr_" + ("task" if flags else "product"), flags=flags)
    assert all(r["status"] == "converted" and not [c for c in r["caveats"] if c["kind"] == "stub"] for r in reps.values()), reps
    out = tmp_path / "dg_out"
    monkeypatch.setenv("AF_OUT", str(out))
    for d in ("d", "g", "h"):
        mod = importlib.import_module(f"{pkg.name}.defs.{d}")
        dg.materialize(graph_assets(mod), raise_on_error=False, instance=dg.DagsterInstance.ephemeral())
    assert _counts(out) == airflow_attempts


def test_the_runtime_exception_classes(tmp_path):
    rt = runtime_module(tmp_path)
    for cls in (rt.AirflowFailException, rt.AirflowSensorTimeout):
        e = cls("boom")
        assert isinstance(e, rt.AirflowException) and isinstance(e, dg.Failure) and e.allow_retries is False and str(e) == "boom"
        assert rt.af_no_retry(e)
    assert not rt.af_no_retry(RuntimeError("x")) and not rt.af_no_retry(rt.AirflowTaskTimeout("x")) and not rt.af_no_retry(rt.AirflowSkipException("x"))      # a task timeout is retried, as in Airflow
