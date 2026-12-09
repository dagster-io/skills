"""Fixes from the fifth blind set `ho5` (now training data). Each test extracts a DAG with real Airflow, converts it and RUNS the emitted Dagster code (needs the Airflow interpreters, like the other
extract-and-convert tests); the harness rules are unit tests.

* a helper package that imports its own siblings with a relative import (`from .data_uploader import X` in `utils/main.py`) is copied into project_modules/ and imported by its package name;
* `from airflow.utils import dates` / `days_ago` in a callable (Airflow 2), and `dag.following_schedule(...)` for a cron schedule;
* `dag_run.id` in a template or callable (the Dagster run record's storage id, 1 for the first run of an instance);
* `ti.xcom_pull(key=...)` and `ti.xcom_pull()` with no `task_ids` (Airflow reads the key from any task of the run and returns the value pushed last);
* a callable whose module file the IR does not know (a `@task` object given as `python_callable`) is deferred with that reason instead of a converter error;
* a `bash_command` that is an absolute path ending in `.sh` plus a space is a command, not a template file (a relative name still defers);
* harness rules: the DagRun repr's `externally triggered` flag, and the `airflow/` package of a repository that is Apache Airflow itself, are not DAG behaviour.
"""
import json
import subprocess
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
import call_trace as CT  # noqa: E402
import convert_ir as C  # noqa: E402
import trace_compare as TC  # noqa: E402
from test_converter_stage2a_v8 import af_python, graph_assets, load_dag  # noqa: E402

_N = [0]


def _extract_and_convert(tmp_path, files: dict[str, str], pythonpath: str = "", major: int = 2):
    """Real Airflow parses `<tmp>/proj/dags/d.py` (plus the other files, relative to `<tmp>/proj`); the converter converts what the extractor wrote."""
    _N[0] += 1
    proj = tmp_path / "proj"
    for rel, text in files.items():
        f = proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(textwrap.dedent(text))
    out = tmp_path / "ir.json"
    r = subprocess.run([af_python(major), "-W", "ignore", str(HERE.parent / "airflow_ir.py"), str(proj / "dags"), "--out", str(out), "--pythonpath", str(proj / "dags"), "--pythonpath", str(proj)],
                       capture_output=True, text=True, timeout=300)
    assert out.exists(), r.stderr[-1500:]
    pkg = f"ho5pk{_N[0]}"
    (tmp_path / pkg).mkdir()
    (tmp_path / pkg / "__init__.py").write_text("")
    r = subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(out), "--out-dir", str(tmp_path / pkg / "defs"), "--report", str(tmp_path / "r.json"), "--return-all"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    sys.path.insert(0, str(tmp_path))
    sys.path.insert(0, str(tmp_path / pkg / "project_modules"))
    return json.loads((tmp_path / "r.json").read_text())["dags"], tmp_path / pkg


HEAD = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.python import PythonOperator
'''


def _run(tmp_path, dag_source, files=None, tags=None):
    reps, pkg = _extract_and_convert(tmp_path, {"dags/d.py": HEAD + dag_source, **(files or {})})
    mod = load_dag(pkg, "d")
    inst = dg.DagsterInstance.ephemeral()
    return reps["d"], mod, dg.materialize(graph_assets(mod), raise_on_error=False, instance=inst, tags=tags)


def _value(res, task):
    return res.asset_value(dg.AssetKey(["d", task]))


# ---- 1. a helper package with relative imports --------------------------------------------------------------------------------------------------------------

def test_a_helper_package_with_relative_imports_is_copied_and_imported_by_its_package_name(tmp_path):
    rep, mod, res = _run(tmp_path, '''
    from utils.main import run

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        PythonOperator(task_id="go", python_callable=run)
    ''', files={
        "utils/__init__.py": "",
        "utils/main.py": '''
            from .helper import greet
            from . import constants

            def run():
                return greet() + constants.SUFFIX
        ''',
        "utils/helper.py": "def greet():\n    return 'hi'\n",
        "utils/constants.py": "SUFFIX = '!'\n",
    })
    assert res.success, [str(e.event_specific_data.error)[:400] for e in res.get_step_failure_events()]
    assert _value(res, "go") == "hi!"
    src = (Path(mod.__file__)).read_text()
    assert "from utils.helper import greet" in src and "from utils import constants" in src and "from .helper" not in src and "from . import" not in src
    assert (Path(mod.__file__).parent.parent / "project_modules" / "utils" / "helper.py").exists()
    assert rep["local_modules"] == ["utils"]


def test_a_relative_import_is_written_absolute_only_inside_a_package(tmp_path):
    pkg = tmp_path / "lib"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "m.py").write_text("from .x import a\nfrom ..up import b\nfrom . import c\n")
    idx = C.ModuleIndex(str(pkg / "m.py"))
    segs = [idx.seg(n) for n in idx.tree.body]
    assert segs[0] == "from lib.x import a" and segs[2] == "from lib import c"
    assert segs[1].startswith("from ..up")                          # one level above the package root: not resolvable, left as written
    loose = tmp_path / "loose.py"                                   # a module that is not inside a package keeps its text
    loose.write_text("from .x import a\n")
    idx2 = C.ModuleIndex(str(loose))
    assert idx2.seg(idx2.tree.body[0]) == "from .x import a"


# ---- 2. airflow.utils.dates and dag.following_schedule ---------------------------------------------------------------------------------------------------------

def test_airflow_utils_dates_days_ago_and_dag_following_schedule(tmp_path):
    rep, mod, res = _run(tmp_path, '''
    from airflow.utils import dates

    CUTOFF = dates.days_ago(1)

    def old(execution_date, **context):
        return execution_date < CUTOFF

    def nxt(execution_date, dag, **_):
        return [dag.following_schedule(execution_date).isoformat(), dag.following_schedule(dag.following_schedule(execution_date)).isoformat()]

    with DAG("d", schedule_interval="@daily", start_date=dates.days_ago(3), catchup=False) as dag:
        PythonOperator(task_id="old", python_callable=old)
        PythonOperator(task_id="nxt", python_callable=nxt)
    ''', tags={"airflow/logical_date": "2024-05-31T00:00:00+00:00"})
    assert res.success, [str(e.event_specific_data.error)[:400] for e in res.get_step_failure_events()]
    assert _value(res, "old") is True
    assert _value(res, "nxt") == ["2024-06-01T00:00:00+00:00", "2024-06-02T00:00:00+00:00"]
    assert "croniter" in rep["requirements"] and "dates" in rep["shims"]


def test_days_ago_is_midnight_utc_n_days_back_with_the_time_of_day_set():
    import datetime as dt
    ns = {}
    code = C.RUNTIME
    start = code.index("def days_ago")
    end = code.index("dates = types.SimpleNamespace")
    exec("import datetime as _dt\nimport types\nclass _P(_dt.datetime):\n    pass\ndef _iso(x):\n    return x\n" + code[start:end], ns)
    d = ns["days_ago"](2)
    assert d.tzinfo is not None and (d.hour, d.minute, d.second, d.microsecond) == (0, 0, 0, 0)
    assert abs((dt.datetime.now(dt.timezone.utc) - d).total_seconds() - (2 * 86400 + (dt.datetime.now(dt.timezone.utc) - dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds())) < 5
    assert ns["days_ago"](0, hour=6).hour == 6


# ---- 3. dag_run.id ----------------------------------------------------------------------------------------------------------------------------------------------------

def test_dag_run_id_is_the_run_records_storage_id(tmp_path):
    rep, mod, res = _run(tmp_path, '''
    def f(dag_run, **_):
        return dag_run.id

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        PythonOperator(task_id="f", python_callable=f)
    ''')
    assert res.success, [str(e.event_specific_data.error)[:400] for e in res.get_step_failure_events()]
    assert _value(res, "f") == 1                                    # the first run of a fresh instance, as the first DagRun of a fresh Airflow database


# ---- 4. xcom_pull without task_ids ----------------------------------------------------------------------------------------------------------------------------

XCOM = '''
    def push(ti):
        ti.xcom_push(key="name", value="Ada")
        return "pushed"

    def pull(ti):
        return [ti.xcom_pull(key="name"), ti.xcom_pull(), ti.xcom_pull(key="missing")]

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        a = PythonOperator(task_id="push", python_callable=push)
        b = PythonOperator(task_id="pull", python_callable=pull)
        a >> b
'''


def test_xcom_pull_without_task_ids_reads_the_key_from_the_tasks_that_ran_before(tmp_path):
    rep, mod, res = _run(tmp_path, XCOM)
    assert res.success, [str(e.event_specific_data.error)[:400] for e in res.get_step_failure_events()]
    assert _value(res, "pull") == ["Ada", "pushed", None]


def test_xcom_pull_without_task_ids_is_loud_when_two_tasks_returned_a_value(tmp_path):
    rep, mod, res = _run(tmp_path, '''
    def one():
        return 1

    def two():
        return 2

    def pull(ti):
        return ti.xcom_pull()

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        a = PythonOperator(task_id="one", python_callable=one)
        b = PythonOperator(task_id="two", python_callable=two)
        c = PythonOperator(task_id="pull", python_callable=pull)
        [a, b] >> c
    ''')
    assert not res.success
    assert "several upstream tasks returned a value" in str([e.event_specific_data.error for e in res.get_step_failure_events()])


# ---- 5. deferral reasons --------------------------------------------------------------------------------------------------------------------------------------

def test_a_callable_whose_file_the_ir_does_not_know_is_deferred_with_that_reason():
    with pytest.raises(C.Defer) as e:
        C.resolve_callable({"name": "?", "module": "airflow.decorators.base", "source": "@task(task_id='t')\ndef t(x):\n    return x\n", "source_error": "TypeError: module, class, method, function, traceback, frame, or code object was expected, got _TaskDecorator"})
    assert "module file is unknown" in str(e.value) and "_TaskDecorator" in str(e.value)


def _bash(command, **kw):
    from test_convert_ir import dag, task
    return dag([task("a", ty="BashOperator", template_fields={"bash_command": command, "cwd": None, "env": None}, args={"bash_command": command}, **kw)], kind="once")


def test_a_command_ending_in_sh_and_a_space_is_a_command_not_a_template_file(monkeypatch):
    monkeypatch.setattr(C, "CAVEATS", "off")
    out, _ = C.convert_dag(_bash("/opt/scripts/deploy.sh "), "note", {})
    assert "run_shell(" in out and "/opt/scripts/deploy.sh " in out
    for command in ("/opt/scripts/deploy.sh", "deploy.sh "):          # without the space Airflow looks for a template file of that name (not found here); a relative name is looked up in a directory the IR does not know
        with pytest.raises(C.Defer) as e:
            C.convert_dag(_bash(command), "note", {})
        assert "names a script file" in str(e.value)


# ---- 6. harness rules -------------------------------------------------------------------------------------------------------------------------------------------

def test_the_dagrun_reprs_externally_triggered_flag_is_not_a_difference():
    a = 'echo "dag_run=<DagRun d @ 2026-01-01 00:00:00+00:00: manual__2026-01-01T00:00:00+00:00, state:running, queued_at: None. externally triggered: False>"'
    b = a.replace("externally triggered: False", "externally triggered: True")
    assert TC._cmd_norm(a, None) == TC._cmd_norm(b, None)
    assert B.mask_volatile(a) == B.mask_volatile(b)
    assert TC._cmd_norm(a, None) != TC._cmd_norm(a.replace("state:running", "state:failed"), None)       # everything else in the repr still counts


def test_the_airflow_package_of_a_repository_that_is_airflow_is_not_dag_code(tmp_path):
    airflow_repo = tmp_path / "airflow_fork"
    (airflow_repo / "airflow" / "models").mkdir(parents=True)
    (airflow_repo / "airflow" / "__init__.py").write_text("")
    (airflow_repo / "airflow" / "models" / "dag.py").write_text("def test():\n    return 1\n")
    (airflow_repo / "dags").mkdir()
    (airflow_repo / "dags" / "d.py").write_text("def mine():\n    return 1\n")
    own = tmp_path / "project"                                          # a project folder that is merely called `airflow` is DAG code
    (own / "airflow" / "dags").mkdir(parents=True)
    assert CT.framework_source_dirs([str(airflow_repo)]) == [str(airflow_repo / "airflow")]
    assert CT.framework_source_dirs([str(own)]) == []
    t = CT.Tracer([str(airflow_repo)])
    code_fw = compile("def test():\n    return 1\n", str(airflow_repo / "airflow" / "models" / "dag.py"), "exec").co_consts[0]
    code_user = compile("def mine():\n    return 1\n", str(airflow_repo / "dags" / "d.py"), "exec").co_consts[0]
    assert t._user(code_fw) is False and t._user(code_user) is True
