"""Converter fixes from the third blind set `ho3` (now training data): schedules Dagster's cron cannot express.

* a cron string with a seconds field (croniter accepts six fields; Dagster takes five);
* a fixed interval (`timedelta`) that is not a divisor of a day, a day or a week: a sensor fires the run at start_date + n x interval.
"""
import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import convert_ir as C  # noqa: E402
from test_convert_ir import dag, fn, task, strict_by_default  # noqa: E402,F401


def _convert(**tt):
    d = dag([task("t1", callable=fn("double"))], **tt)
    d["start_date"] = "2021-01-01T00:00:00+00:00"
    return C.convert_dag(d, "note", {})


def test_a_cron_with_zero_seconds_is_the_five_field_cron():
    tt, why = C.normalize_cron({"kind": "cron_trigger", "cron": "5 4 * * * 0"})
    assert why is None and tt["cron"] == "5 4 * * *" and tt["kind"] == "cron_trigger"


def test_a_cron_with_other_seconds_has_no_dagster_schedule_and_says_so():
    tt, why = C.normalize_cron({"kind": "cron_data_interval", "cron": "0 0 0 * * *"})
    assert tt["kind"] == "manual" and tt["cron"] is None and "no seconds" in why


def test_an_unschedulable_cron_converts_unscheduled_with_a_caveat(monkeypatch):
    monkeypatch.setattr(C, "CAVEATS", "on")
    code, rep = _convert(kind="cron_trigger", cron="0 0 0 * * *")
    assert "cron_schedule=" not in code and rep["schedule"] is None
    assert any("0 0 0 * * *" in c["reason"] for c in rep["caveats"])


def test_a_non_divisor_interval_is_a_sensor_not_a_deferral():
    code, rep = _convert(kind="delta", interval_seconds=31557600.0, **{"class": "DeltaDataIntervalTimetable"})
    assert "airflow_interval_sensor(" in code and "31557600.0" in code


@dg.job
def j():
    pass


def _runtime():
    spec = importlib.util.spec_from_loader("rt_ho3", loader=None)
    m = importlib.util.module_from_spec(spec)
    exec(C.RUNTIME, m.__dict__)
    return m


@pytest.mark.parametrize("semantics,first_n", [("data_interval", 1), ("trigger", 0)])
def test_the_interval_sensor_requests_the_latest_boundary_once_with_logical_date_tags(semantics, first_n):
    rt = _runtime()
    start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10, hours=1)).replace(microsecond=0)
    step = 4 * 86400.0 + 3600
    sensor = rt.airflow_interval_sensor("s", j, step, start.isoformat(), semantics)
    ctx = dg.build_sensor_context()
    res = sensor(ctx)
    n = int((dt.datetime.now(dt.timezone.utc) - start) // dt.timedelta(seconds=step))
    boundary = start + dt.timedelta(seconds=step) * n
    assert res.run_key == boundary.isoformat()
    logical = boundary - dt.timedelta(seconds=step) if semantics == "data_interval" else boundary
    assert res.tags["airflow/logical_date"] == logical.isoformat()
    assert res.tags["airflow/data_interval_end"] == boundary.isoformat()
    ctx2 = dg.build_sensor_context(cursor=boundary.isoformat())
    assert isinstance(sensor(ctx2), dg.SkipReason)


def test_the_interval_sensor_waits_for_the_first_interval_to_end():
    rt = _runtime()
    start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    sensor = rt.airflow_interval_sensor("s", j, 86400.0 * 3, start.isoformat(), "data_interval")
    assert isinstance(sensor(dg.build_sensor_context()), dg.SkipReason)


# ---- converted callables: real Airflow parses the DAG, the emitted Dagster code runs ---------------------------------------------------------------------------
import os  # noqa: E402

from test_converter_stage2a_v8 import extract_and_convert, graph_assets, load_dag, value  # noqa: E402

_N = [0]


def _run(tmp_path, source, flags=()):
    _N[0] += 1
    irs, rep, pkg = extract_and_convert(tmp_path, source, pkg=f"ho3pk{_N[0]}", flags=flags)
    mod = load_dag(pkg, "d")
    return rep["d"], mod, dg.materialize(graph_assets(mod), raise_on_error=False)


def test_ti_id_is_a_stable_uuid_string(tmp_path):
    rep, mod, res = _run(tmp_path, '''
        import pendulum
        from airflow.decorators import dag, task

        @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
        def d():
            @task
            def who(ti=None):
                return str(ti.id)
            who()
        d()
    ''')
    assert rep["status"] == "converted", rep
    assert res.success
    import uuid
    uuid.UUID(value(res, ["d", "who"]))


def test_module_level_paths_built_from_file_point_at_the_dag_file(tmp_path):
    rep, mod, res = _run(tmp_path, '''
        import os
        import pendulum
        from airflow.decorators import dag, task

        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tests_dir = os.path.join(root_dir, "tests")

        @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
        def d():
            @task
            def where():
                return tests_dir
            where()
        d()
    ''')
    assert res.success, rep
    assert value(res, ["d", "where"]) == os.path.join(str(tmp_path), "tests")


def test_a_bashoperator_built_and_executed_inside_a_task_runs_its_command(tmp_path):
    rep, mod, res = _run(tmp_path, '''
        import pendulum
        from airflow.decorators import dag, task
        from airflow.operators.bash import BashOperator

        @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
        def d():
            @task
            def run(**kwargs):
                return BashOperator(task_id="inner", bash_command="echo first; echo hello-$X", env={"X": "7"}).execute(context=kwargs)

            @task
            def fails(**kwargs):
                BashOperator(task_id="inner2", bash_command="exit 3").execute(context=kwargs)
            run()
            fails()
        d()
    ''')
    assert rep["status"] == "converted" and not any(c["kind"] == "stub" for c in rep["caveats"]), rep
    assert value(res, ["d", "run"]) == "hello-7"
    steps = {e.step_key: e.event_type_value for e in res.all_events if e.event_type_value in ("STEP_SUCCESS", "STEP_FAILURE")}
    assert steps.get("d__fails") == "STEP_FAILURE" or any(v == "STEP_FAILURE" for v in steps.values())


def test_jinja_set_inside_an_if_is_visible_after_it():
    t = "{% if dag_run.run_type == 'scheduled' %}{% set r = 'a' %}{% else %}{% set r = 'b' %}{% endif %}x={{ r }} {% for i in range(2) %}{{ i }}{% endfor %}"
    names, problem = C.jinja_vars(t)
    assert problem is None, problem


def test_a_dagparam_argument_reaches_the_task_as_the_value_not_its_string(tmp_path):
    rep, mod, res = _run(tmp_path, '''
        from datetime import datetime, timedelta
        from airflow.decorators import dag, task
        from airflow.models.param import Param

        @task
        def kind(val):
            return type(val).__name__

        @dag(start_date=datetime(2021, 1, 1), schedule=timedelta(days=365, hours=6), params={"a": Param({"b": [1]}, type="object")}, catchup=False)
        def d(dictionary, nothing):
            kind(dictionary)

        dag = d({"b": 1, "d": 2}, None)
    ''')
    assert rep["status"] == "converted", rep
    assert res.success and value(res, ["d", "kind"]) == "dict"


def test_an_operators_params_are_recorded_as_a_plain_dict(tmp_path):
    from test_converter_stage2a_v8 import af_python
    import json, subprocess, textwrap
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "d.py").write_text(textwrap.dedent('''
        from datetime import datetime
        from airflow import DAG
        from airflow.operators.bash import BashOperator
        with DAG("d", start_date=datetime(2024, 1, 1), schedule=None) as dag:
            BashOperator(task_id="t", bash_command="true", params={"id": 1, "name": "x"})
    '''))
    out = tmp_path / "ir.json"
    subprocess.run([af_python(2), "-W", "ignore", str(HERE.parent / "airflow_ir.py"), str(dags), "--out", str(out), "--pythonpath", str(dags)], capture_output=True, text=True, timeout=300)
    t = json.loads(out.read_text())["dags"][0]["tasks"][0]
    assert not any(isinstance(x, dict) and "repr" in x for x in C._walk_values(t.get("args") or {})), t.get("args")


def test_a_custom_operator_with_template_fields_as_a_bare_string_renders_that_field(tmp_path):
    rt = _runtime()

    class Op(rt.BaseOperator):
        template_fields = ("sql")

        def __init__(self, *, sql, **kw):
            super().__init__(**kw)
            self.sql = sql

        def execute(self, context):
            return self.sql
    op = Op(task_id="t", sql="select {{ params.x }}")
    assert rt.run_operator(op, {"params": {"x": 5}}) == "select 5"


def test_the_airflow_2_dag_run_prints_like_a_dagrun():
    rt = _runtime()
    rt.AF_RT_MAJOR = 2
    r = rt._DagRunView(state="running", run_id="manual__x", dag_id="d", logical_date="2026-01-01 00:00:00+00:00", run_type="manual", queued_at="q", external_trigger=False)
    assert repr(r) == "<DagRun d @ 2026-01-01 00:00:00+00:00: manual__x, state:running, queued_at: None. externally triggered: False>"
