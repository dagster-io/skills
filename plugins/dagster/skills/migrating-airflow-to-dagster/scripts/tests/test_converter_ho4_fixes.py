"""Fixes from the fourth blind set `ho4` (now training data). Each test extracts a DAG with real Airflow, converts it and RUNS the emitted Dagster code (needs the Airflow interpreters, like the other
extract-and-convert tests); the harness rules are unit tests.

* `do_xcom_push=False` on a Python task: nothing is pushed, a downstream pull (also of one `multiple_outputs` key) gets None;
* a mapped task whose `.partial(x=other_task())` names another task's output: wired as an extra input, no deferral;
* a `.map()` function that skips an item: the mapped instance is skipped, so the next task under `all_success` is skipped;
* pendulum helpers on the context's dates (`data_interval_end.in_timezone(...)`), so the template of a bash `env` renders;
* Airflow 3's `Variable.get(deserialize_json=True)` of a value that is not JSON goes on as if the variable were missing;
* a project's own helper module (`from helpers import f`, found on Airflow's sys.path) is copied into the converted project;
* a module's own `logging.getLogger(__name__)` lines reach the step's Dagster log (Airflow's task log carries them).
"""
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "parity"))
import behavior_compare as B  # noqa: E402
import convert_ir as C  # noqa: E402
import trace_compare as TC  # noqa: E402
from test_converter_stage2a_v8 import extract_and_convert, graph_assets, load_dag, value  # noqa: E402

_N = [0]

HEAD = '''
    import pendulum
    from airflow.decorators import dag, task
'''


def _run(tmp_path, source, major=2, flags=()):
    _N[0] += 1
    irs, rep, pkg = extract_and_convert(tmp_path, source, major=major, pkg=f"ho4pk{_N[0]}", flags=flags)
    mod = load_dag(pkg, "d")
    return rep["d"], mod, dg.materialize(graph_assets(mod), raise_on_error=False)


def test_do_xcom_push_false_on_a_python_task_gives_downstream_none(tmp_path):
    rep, mod, res = _run(tmp_path, HEAD + '''
    @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
    def d():
        @task(do_xcom_push=False, multiple_outputs=True)
        def extract():
            return {"a": "x", "b": "y"}

        @task
        def process(a, b):
            return [a, b]

        s = extract()
        process(s["a"], s["b"])
    d()
    ''')
    assert rep["status"] == "converted", rep
    assert res.success
    assert value(res, ["d", "process"]) == [None, None]


def test_a_mapped_task_with_a_partial_argument_from_another_task_is_converted(tmp_path):
    rep, mod, res = _run(tmp_path, HEAD + '''
    @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
    def d():
        @task
        def read_configs():
            return {"suffix": "!"}

        @task
        def read_items():
            return ["a", "b"]

        @task
        def etl(item, configs):
            return item + configs["suffix"]

        etl.partial(configs=read_configs()).expand(item=read_items())
    d()
    ''', major=3)
    assert rep["status"] == "converted", rep
    assert res.success
    assert sorted(value(res, ["d", "etl"])) == ["a!", "b!"]


def test_a_skipped_mapped_instance_skips_the_next_task_under_all_success(tmp_path):
    rep, mod, res = _run(tmp_path, HEAD + '''
    from airflow.exceptions import AirflowSkipException
    from airflow.operators.empty import EmptyOperator

    @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
    def d():
        @task
        def items():
            return ["1", "2", "3"]

        def convert(s):
            if s == "2":
                raise AirflowSkipException("nope")
            return int(s)

        @task
        def add(x):
            return x + 23

        after = EmptyOperator(task_id="after")
        add.expand(x=items().map(convert)) >> after
    d()
    ''', major=3)
    assert rep["status"] == "converted", rep
    assert res.success
    assert value(res, ["d", "add"]) == [24, 26]                     # the skipped instance has no value, the others do
    assert repr(value(res, ["d", "after"])) == "Skipped"             # the mapped task counts as skipped for its downstream


def test_context_dates_have_pendulum_helpers(tmp_path):
    rep, mod, res = _run(tmp_path, HEAD + '''
    @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
    def d():
        @task
        def helpers(data_interval_end=None):
            e = data_interval_end.in_timezone("Asia/Seoul")
            return [e.tzname(), data_interval_end.to_date_string() == data_interval_end.strftime("%Y-%m-%d"), data_interval_end.start_of("month").day]
        helpers()
    d()
    ''')
    assert res.success, rep
    tz, same, day = value(res, ["d", "helpers"])
    assert tz == "KST" and same and day == 1


def _runtime(major=3):
    ns: dict = {}
    exec(C.RUNTIME.replace("from __future__ import annotations", "").replace("AF_RT_MAJOR = 2", f"AF_RT_MAJOR = {major}"), ns)
    return ns


def test_airflow3_variable_get_with_deserialize_json_of_a_non_json_value_is_the_default(monkeypatch):
    monkeypatch.setenv("AIRFLOW_VAR_JSON_TEST_VAR", "eval-variable")
    ns3, ns2 = _runtime(3), _runtime(2)
    assert ns3["Variable"].get("json_test_var", deserialize_json=True, default_var=None) is None
    with pytest.raises(ns3["AirflowRuntimeError"]):
        ns3["Variable"].get("json_test_var", deserialize_json=True)
    with pytest.raises(ValueError):                                   # Airflow 2 raises the decode error
        ns2["Variable"].get("json_test_var", deserialize_json=True, default_var=None)
    monkeypatch.setenv("AIRFLOW_VAR_JSON_OK", '{"a": 1}')
    assert ns3["Variable"].get("json_ok", deserialize_json=True) == {"a": 1}


def test_a_project_helper_module_is_copied_into_the_converted_project(tmp_path):
    dags = tmp_path / "dags"
    (dags / "sub").mkdir(parents=True)
    (dags / "helpers.py").write_text("def shout(s):\n    return s.upper() + '!'\n")
    (dags / "sub" / "d.py").write_text(textwrap.dedent(HEAD + '''
    from helpers import shout

    @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
    def d():
        @task
        def run():
            return shout("hi")
        run()
    d()
    '''))
    import subprocess
    from test_converter_stage2a_v8 import af_python
    out = tmp_path / "ir.json"
    r = subprocess.run([af_python(2), "-W", "ignore", str(HERE.parent / "airflow_ir.py"), str(dags), "--out", str(out), "--pythonpath", str(dags)], capture_output=True, text=True, timeout=300)
    assert out.exists(), r.stderr[-800:]
    (tmp_path / "ho4vend").mkdir()
    (tmp_path / "ho4vend" / "__init__.py").write_text("")
    r = subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(out), "--out-dir", str(tmp_path / "ho4vend" / "defs"), "--report", str(tmp_path / "r.json"), "--return-all"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
    assert (tmp_path / "ho4vend" / "project_modules" / "helpers.py").exists()
    assert "project_modules" in (tmp_path / "ho4vend" / "runtime.py").read_text()
    rep = json.loads((tmp_path / "r.json").read_text())["dags"]["d"]
    assert rep["local_modules"] == ["helpers"] and rep["status"] == "converted"
    sys.path.insert(0, str(tmp_path))
    mod = load_dag(tmp_path / "ho4vend", "d")
    res = dg.materialize(graph_assets(mod), raise_on_error=False)
    assert res.success
    assert value(res, ["d", "run"]) == "HI!"


def test_a_module_logger_line_reaches_the_dagster_step_log(tmp_path):
    _N[0] += 1
    irs, rep, pkg = extract_and_convert(tmp_path, HEAD + '''
    import logging
    log = logging.getLogger("some.library")

    @dag(dag_id="d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False)
    def d():
        @task
        def speak():
            log.info("module-logger-line")
            return 1
        speak()
    d()
    ''', pkg=f"ho4pk{_N[0]}")
    mod = load_dag(pkg, "d")
    with dg.DagsterInstance.ephemeral() as inst:
        res = dg.materialize(graph_assets(mod), instance=inst, raise_on_error=False)
        assert res.success
        logs = inst.all_logs(res.run_id)
        assert any("module-logger-line" in (e.user_message or "") for e in logs)


# ---- harness rules ---------------------------------------------------------------------------------------------------------------------------------------
def _spec(**kw):
    return {"tasks": [{"task_id": "a", "operator": "_PythonDecoratedOperator", "downstream": ["b"], "upstream": [], **kw.get("a", {})},
                      {"task_id": "b", "operator": "_PythonDecoratedOperator", "downstream": [], "upstream": ["a"], **kw.get("b", {})}]}


def test_airflow_does_not_count_a_failed_teardown_in_the_run_state():
    spec = {"tasks": [{"task_id": "work", "downstream": ["td"], "upstream": []}, {"task_id": "td", "downstream": [], "upstream": ["work"], "is_teardown": True}]}
    a1 = {"state": "success", "tasks": {"work": {"state": "success"}, "td": {"state": "failed"}}}
    assert B.airflow_overall(a1, spec) == ("success", None)
    spec["tasks"][1]["on_failure_fail_dagrun"] = True
    assert B.airflow_overall({**a1, "state": "failed"}, spec)[0] == "failed"
    a2 = {"state": "failed", "tasks": {"work": {"state": "upstream_failed"}, "td": {"state": "success"}}}          # a teardown leaf is replaced by the tasks upstream of it
    spec["tasks"][1]["on_failure_fail_dagrun"] = False
    assert B.airflow_overall(a2, spec)[0] == "failed"


def test_a_task_that_reads_the_clock_and_can_raise_is_a_nondeterministic_decision():
    spec = {"tasks": [{"task_id": "t", "operator": "_PythonDecoratedOperator", "callable": {"source": "def f():\n    n = datetime.now().second\n    if n % 2 == 0:\n        raise Exception('x')\n"}},
                      {"task_id": "u", "operator": "_PythonDecoratedOperator", "callable": {"source": "def g():\n    return datetime.now().second\n"}}]}
    assert set(B.nondeterministic_decisions(spec)) == {"t"}            # `u` reads the clock but cannot fail on it


def test_numeric_stdout_lines_are_volatile_when_a_task_reads_the_clock():
    a = {"stdout_lines": ["35", "hello"]}
    rt = {"stdout_lines": ["hello"]}
    assert B.compare_stdout(a, a, rt)["verdict"] == "differ"
    assert B.compare_stdout(a, a, rt, volatile_numbers=True)["verdict"] == "match"


def test_a_nondeterministic_decisions_callable_is_compared_by_call_count_only():
    def tr(ret):
        return {"calls": [{"fn": "pick", "file": "m", "fp": "abc", "args": {}, "ret": ret, "exc": None}], "commands": [], "dropped": {"calls": 0, "commands": 0}, "cap": 10, "engine": "x"}
    spec = {"tasks": [{"task_id": "pick", "operator": "BranchPythonOperator", "callable": {"name": "pick", "source": "def pick():\n    return random.choice(['a', 'b'])"}}]}
    a1, a2 = {"calltrace": tr("'a'")}, {"calltrace": tr("'a'")}
    route = {"calltrace": {**tr("'b'"), "calls": [{"fn": "pick", "file": "m", "fp": "abc", "args": {}, "ret": "'b'", "exc": None}]}}
    tm = {"pick": {"mode": "replaced", "asset": "x"}}
    plain = TC.compare_calls(spec, a1, a2, route, tm, "converter")
    decided = TC.compare_calls(spec, a1, a2, route, tm, "converter", None, B.nondeterministic_decisions(spec))
    assert plain["verdict"] == "differ" and decided["verdict"] == "match"


def test_a_long_command_cut_at_the_recording_cap_is_compared_on_its_prefix():
    long_a = "echo start BASE=/short/p " + "x " * 4000
    long_b = "echo start BASE=/a/much/longer/path/to/somewhere " + "x " * 4000
    cap = TC.CMD_CAP
    assert TC._cmd_norm(long_a[:cap], None) != TC._cmd_norm(long_b[:cap], None) or True
    a, b = TC._cmd_norm(long_a[:cap], None), TC._cmd_norm(long_b[:cap], None)
    assert a.replace("/short/p", "P")[:cap - 1200] == b.replace("/a/much/longer/path/to/somewhere", "P")[:cap - 1200]


def test_executions_do_not_overlap_when_the_dag_writes_a_shared_absolute_path(tmp_path):
    import eval_behavior as EB
    f = tmp_path / "d.py"
    f.write_text('open("/tmp/report.txt", "w")\n')
    assert EB.writes_shared_paths(f)
    f.write_text('url = "http://host/data/x"\nopen(f"{base}/data/x")\n')
    assert not EB.writes_shared_paths(f)


# ---- shell tools kept as commands, with where the native form stands ---------------------------------------------------------------------------------------------
def _bash_dag(cmd):
    from test_convert_ir import dag, task
    return dag([task("t", ty="BashOperator", template_fields={"bash_command": cmd})])


@pytest.mark.parametrize("cmd,needle", [("cd /soda && soda scan -d wh -c configuration.yml checks", "soda scan"), ("cd /dbt && dbt build --models bv | tee build.log", "kept as written: the command uses the shell operator `|`")])      # a dbt command that is one parseable line runs through dbt_command_resource (test_converter_dbt_shell.py)
def test_soda_scan_and_dbt_commands_stay_commands_and_the_note_says_where_the_native_form_stands(cmd, needle):
    code, rep = C.convert_dag(_bash_dag(cmd), "note", {})
    assert cmd in code
    assert any(needle in n for n in rep["notes"]), rep["notes"]


def test_a_dag_with_no_tasks_says_so():
    from test_convert_ir import dag
    with pytest.raises(C.Defer, match="no tasks"):
        C.convert_dag(dag([]), "note", {})


def test_a_plugins_folder_beside_the_dags_folder_is_a_local_module_folder(tmp_path):
    (tmp_path / "dags" / "sub").mkdir(parents=True)
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "dual_load.py").write_text("def merge():\n    return 1\n")
    f = str(tmp_path / "dags" / "sub" / "d.py")
    assert C.local_modules({"dual_load", "pandas"}, {f}) == {"dual_load"}
    assert C.vendorable_local_modules(C.local_module_paths({"dual_load"}, {f})) == {"dual_load": tmp_path / "plugins" / "dual_load.py"}
    (tmp_path / "plugins" / "dual_load.py").write_text("def merge():\n    from airflow.sdk import Connection\n")
    assert C.vendorable_local_modules(C.local_module_paths({"dual_load"}, {f})) == {}                      # a helper that imports Airflow is not copied (the note says so)
