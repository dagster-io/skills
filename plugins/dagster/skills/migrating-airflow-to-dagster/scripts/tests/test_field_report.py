"""Regression tests for an outside field report on the converter (synthetic fixtures written here; nothing from the reporter's project). One test group per finding S-01..S-11:
each fails on the behaviour before the fix. Extraction uses real Airflow 2; the converter's output is imported and RUN on Dagster."""
import importlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "parity"))
sys.path.insert(0, str(HERE))
import apply_conversion as AC  # noqa: E402
import convert_ir as C  # noqa: E402
import cutover as CU  # noqa: E402
import plan as PL  # noqa: E402
import validate_defs as VD  # noqa: E402
from test_converter_stage2a_v8 import af_python  # noqa: E402


def extract(tmp, files, major=2, tool="airflow_ir.py", extra=()):
    """Write `files` (relative path -> source) under tmp/proj and extract with real Airflow; NO --pythonpath unless given (the default roots must be enough)."""
    proj = tmp / "proj"
    for rel, src in files.items():
        f = proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(textwrap.dedent(src))
    out = tmp / ("ir.json" if tool == "airflow_ir.py" else "truth.json")
    r = subprocess.run([af_python(major), "-W", "ignore", str(SCRIPTS / tool), str(proj / "dags"), "--out", str(out), *extra], capture_output=True, text=True, timeout=300)
    assert out.exists(), r.stderr[-1500:]
    return out


import hashlib  # noqa: E402


def PK(tmp):
    """a package name of its own per test (modules stay cached in sys.modules across tests)"""
    return "p" + hashlib.md5(str(tmp).encode()).hexdigest()[:8]


def convert(tmp, ir, pkg=None, flags=(), check=True):
    pkg = pkg or PK(tmp)
    r = subprocess.run([sys.executable, str(SCRIPTS / "convert_ir.py"), str(ir), "--out-dir", str(tmp / pkg / "defs"), "--report", str(tmp / "r.json"), *flags], capture_output=True, text=True)
    if check:
        assert r.returncode == 0, r.stderr[-1500:]
    rep = json.loads((tmp / "r.json").read_text()) if (tmp / "r.json").exists() else {}
    return r, rep


def load(tmp, pkg, dag):
    sys.path.insert(0, str(tmp))
    return importlib.import_module(f"{pkg}.defs.{dag}")


SESSION_OP = '''
from airflow.models import BaseOperator, Variable, Connection
from airflow.utils.session import provide_session


class AuditOperator(BaseOperator):
    def __init__(self, tag, **kw):
        super().__init__(**kw)
        self.tag = tag

    @provide_session
    def execute(self, context, session=None):
        v = session.query(Variable).filter(Variable.key == "audit_mode").first()
        c = session.query(Connection).filter(Connection.conn_id == "audit_db").first()
        return [self.tag, v.val if v else None, c.host if c else None]
'''
AUDIT_DAG = '''
from datetime import datetime
from airflow import DAG
from audit_op import AuditOperator

with DAG("audit_dag", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
    AuditOperator(task_id="audit", tag="x")
'''


# ---- S-01: provide_session / session.query(Variable | Connection) in a plugin operator; residual ORM; smoke import ------------------------------------------

def test_s01_plugin_operator_with_provide_session_converts_imports_and_runs(tmp_path, monkeypatch):
    ir = extract(tmp_path, {"plugins/audit_op.py": SESSION_OP, "dags/audit_dag.py": AUDIT_DAG})          # no --pythonpath: dags/ and plugins/ are default roots (S-02)
    r, rep = convert(tmp_path, ir)
    d = rep["dags"]["audit_dag"]
    assert d["status"] == "converted" and d["import_check"]["ok"], d.get("import_check")
    assert "provide_session" in d["shims"] and not [c for c in d["caveats"] if c["kind"] == "stub"]
    monkeypatch.setenv("AIRFLOW_VAR_AUDIT_MODE", "strict")
    monkeypatch.setenv("AIRFLOW_CONN_AUDIT_DB", "postgres://u:p@dbhost/db")
    mod = load(tmp_path, PK(tmp_path), "audit_dag")
    res = dg.materialize([v for v in vars(mod).values() if isinstance(v, dg.AssetsDefinition)], raise_on_error=False)
    assert res.success


def test_s01_missing_variable_and_connection_read_as_no_row(tmp_path, monkeypatch):
    ir = extract(tmp_path, {"plugins/audit_op.py": SESSION_OP, "dags/audit_dag.py": AUDIT_DAG})
    convert(tmp_path, ir)
    monkeypatch.delenv("AIRFLOW_VAR_AUDIT_MODE", raising=False)
    monkeypatch.delenv("AIRFLOW_CONN_AUDIT_DB", raising=False)
    sys.path.insert(0, str(tmp_path))
    rt = importlib.import_module(PK(tmp_path) + ".runtime")
    s = rt.Session()
    assert s.query(rt.Variable).filter(rt.Variable.key == "nope").first() is None
    assert s.query(rt.Connection).filter(rt.Connection.conn_id == "nope").all() == []
    with pytest.raises(NotImplementedError, match="session.add"):
        s.add(object())
    with pytest.raises(NotImplementedError, match="without a key criterion"):
        s.query(rt.Variable).all()
    with pytest.raises(NotImplementedError, match="DagRun"):
        s.query("DagRun")


def test_s01_residual_orm_is_a_caveat_that_plan_does_not_treat_as_clean(tmp_path):
    op = SESSION_OP.replace('        return [self.tag, v.val if v else None, c.host if c else None]', '        session.execute("delete from x")\n        return [self.tag]')
    ir = extract(tmp_path, {"plugins/audit_op.py": op, "dags/audit_dag.py": AUDIT_DAG})
    r, rep = convert(tmp_path, ir)
    d = rep["dags"]["audit_dag"]
    orm = [c for c in d["caveats"] if c.get("residual") == "orm"]
    assert orm and "session.execute" in orm[0]["reason"] and orm[0]["kind"] == "stub"
    irj = json.loads(ir.read_text())["dags"][0]
    unit = {"id": "A1", "kind": "dag", "dag_id": "audit_dag", "classification": "MECH", "file": "audit_dag.py", "signals": {}, "schedule": {"kind": "manual"}, "status": "pending"}
    row = PL.plan_dag(unit, [], irj, d)
    assert row["stubs"] == 1
    clean = PL.plan_dag(unit, [], irj, {**d, "caveats": []})
    assert clean["stubs"] == 0 and clean["effort_days"] < row["effort_days"]


def test_s01_orm_residue_detector():
    import ast
    src = textwrap.dedent('''
        class Op:
            @provide_session
            def execute(self, context, session=None):
                session.query(Variable).filter(Variable.key == "a").first()
                session.query(Variable).order_by(Variable.key).all()
                session.query(Other).all()
                session.add(1)
                session.commit()
    ''')
    got = C.orm_residue(ast.parse(src).body[0])
    assert got == ["session.add(...)", "session.query(Other)", "session.query(Variable).order_by(...)"]
    assert C.orm_residue(ast.parse("class A:\n    def execute(self, context):\n        s = set()\n        s.add(1)\n").body[0]) == []


def test_s01_smoke_import_reports_a_module_that_raises_on_import(tmp_path):
    pkg = tmp_path / "pk"
    (pkg / "defs").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "defs" / "__init__.py").write_text("")
    (pkg / "runtime.py").write_text("")
    (pkg / "defs" / "bad.py").write_text("from ..runtime import *\n\nclass A:\n    @provide_session\n    def f(self): pass\n")
    (pkg / "defs" / "needs_lib.py").write_text("import some_library_that_is_not_installed_zz\n")
    (pkg / "defs" / "ok.py").write_text("X = 1\n")
    report = {"dags": {n: {"status": "converted", "caveats": []} for n in ("bad", "needs_lib", "ok")}}
    broken = C.smoke_import(pkg / "defs", report)
    assert broken == ["pk.defs.bad"]
    assert report["dags"]["bad"]["import_check"]["kind"] == "import-error" and "NameError" in report["dags"]["bad"]["import_check"]["error"]
    assert report["dags"]["bad"]["caveats"][0]["kind"] == "stub"
    assert report["dags"]["needs_lib"]["import_check"]["kind"] == "missing-library"
    assert report["dags"]["ok"]["import_check"]["ok"]


# ---- S-02: --pythonpath on airflow_truth.py, default import roots ---------------------------------------------------------------------------------------

def test_s02_truth_and_ir_find_plugin_and_include_imports(tmp_path):
    files = {"plugins/audit_op.py": SESSION_OP, "dags/audit_dag.py": AUDIT_DAG.replace("from audit_op", "from include.helper import NAME  # noqa\nfrom audit_op"), "include/helper.py": "NAME = 'n'\n", "include/__init__.py": ""}
    t = extract(tmp_path, files, tool="airflow_truth.py", extra=["--pythonpath", str(tmp_path / "proj")])
    assert json.loads(t.read_text())["dags"].keys() == {"audit_dag"} and not json.loads(t.read_text())["import_errors"]
    # without the project root the include/ import fails, and says so (explicit root is needed; dags/ and plugins/ are automatic)
    t2 = tmp_path / "t2.json"
    subprocess.run([af_python(2), "-W", "ignore", str(SCRIPTS / "airflow_truth.py"), str(tmp_path / "proj" / "dags"), "--out", str(t2)], capture_output=True, text=True, timeout=300)
    assert "include" in json.dumps(json.loads(t2.read_text())["import_errors"])


def test_s02_parity_profile_takes_several_roots(tmp_path):
    from harness_cfg import sandbox_cfg
    spec = {}
    cfg = sandbox_cfg(tmp_path / "root", spec, profile={"pythonpath": ["dags", "include/.."], "plugins": "plugins"}, repo_root=tmp_path / "repo")
    assert cfg["pythonpath"] == [str(tmp_path / "repo" / "dags"), str(tmp_path / "repo" / "include/.."), str(tmp_path / "repo" / "plugins")]
    cfg = sandbox_cfg(tmp_path / "root", spec, profile={"pythonpath": "dags"}, repo_root=tmp_path / "repo")
    assert cfg["pythonpath"] == [str(tmp_path / "repo" / "dags")]


# ---- S-03: pyyaml, README install line, end-of-run next steps -------------------------------------------------------------------------------------------

def test_s03_inventory_without_pyyaml_fails_loudly(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "dags.yml").write_text((HERE / "fixtures" / "factory.yml").read_text())
    (repo / "docker-compose.yml").write_text("services:\n  a:\n    image: x\n")
    code = "import sys; sys.modules['yaml'] = None; sys.path.insert(0, %r); import inventory; raise SystemExit(inventory.main([%r, '--out', %r]))" % (str(SCRIPTS), str(repo), str(tmp_path / "m.json"))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 2 and "pyyaml is not installed" in r.stderr
    units = json.loads((tmp_path / "m.json").read_text())["units"]
    assert [u["file"] for u in units if u["kind"] == "unparsed"] == ["dags.yml"]          # the compose file is not DAG-like: no noise


def test_s03_readme_quick_start_has_the_install_line():
    text = (SCRIPTS.parent / "README.md").read_text()
    quick = text[text.index("## Quick start"):]
    assert "pip install" in quick[:600] and all(p in quick[:600] for p in ("pyyaml", "jinja2", "croniter"))


def test_s03_converter_prints_install_and_local_module_steps(tmp_path):
    ir = extract(tmp_path, {"dags/helpers.py": "import requests\n\ndef shout(s):\n    return requests.__name__ + s.upper()\n", "dags/d.py": '''
        from datetime import datetime
        from airflow import DAG
        from airflow.operators.python import PythonOperator
        import requests
        from helpers import shout
        def go():
            return shout("hi") + requests.__name__
        with DAG("d", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
            PythonOperator(task_id="t", python_callable=go)
    '''})
    r, rep = convert(tmp_path, ir, flags=["--no-smoke-import"])
    assert rep["dags"]["d"]["local_modules"] == ["helpers"]
    assert "pip install -r" in r.stdout and "converted_requirements.txt" in r.stdout
    assert "the project's own module(s) ['helpers']" in r.stdout and "were copied into" in r.stdout


# ---- S-04: sqlparse and pins -----------------------------------------------------------------------------------------------------------------------------

def test_s04_pins_use_the_versions_the_ir_recorded_and_say_what_is_unpinned():
    ir = {"package_versions": {"packages": {"PyYAML": "6.0.1", "requests": "2.31.0"}, "module_dists": {"yaml": "PyYAML", "requests": "requests"}}}
    lines, pinned, loose = C.pin_requirements(["yaml", "requests", "sqlparse", "dagster-aws", "jinja2>=3"], ir)
    assert lines == ["PyYAML==6.0.1", "requests==2.31.0", "sqlparse", "dagster-aws", "jinja2>=3"] and loose == ["sqlparse"] and len(pinned) == 2
    assert C.pin_requirements(["requests"], {})[0] == ["requests"]


def test_s04_split_statements_adds_sqlparse_and_the_file_pins_or_says_it_cannot(tmp_path):
    ir = extract(tmp_path, {"dags/d.py": '''
        from datetime import datetime
        from airflow import DAG
        from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
        with DAG("d", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
            SQLExecuteQueryOperator(task_id="q", conn_id="warehouse_db", sql="select 1; select 2", split_statements=True)
    '''})
    irj = json.loads(ir.read_text())
    assert irj["package_versions"]["packages"] and irj["source_roots"]
    r, rep = convert(tmp_path, ir, flags=["--no-smoke-import"])
    assert rep["dags"]["d"]["status"] == "converted"
    text = (tmp_path / PK(tmp_path) / "converted_requirements.txt").read_text()
    assert "sqlparse==" in text and text.startswith("# pinned")
    irj.pop("package_versions")
    (tmp_path / "old.json").write_text(json.dumps(irj))
    convert(tmp_path, tmp_path / "old.json", pkg="y", flags=["--no-smoke-import"])
    t2 = (tmp_path / "y" / "converted_requirements.txt").read_text()
    assert "sqlparse" in t2 and "NOT pinned" in t2.splitlines()[0] and "==" not in t2


# ---- S-05: one Connection, two variables ----------------------------------------------------------------------------------------------------------------

def _provider_ns():
    import provider_ops as P
    ns = {"os": os, "json": json, "dg": dg}
    exec(C.RUNTIME.split("# ---- provider operators")[0][:0] + "import os, json, inspect\nimport dagster as dg\n" + P.PROVIDER_RUNTIME, ns)
    return ns


def test_s05_sql_url_and_airflow_conn_must_agree(monkeypatch):
    ns = _provider_ns()
    monkeypatch.setenv("AIRFLOW_CONN_WH", "postgres://u:pw@dbhost:5432/sales")
    monkeypatch.delenv("WH_URL", raising=False)
    assert ns["_sql_url"]("wh") == "postgresql://u:pw@dbhost:5432/sales"                       # one source of truth: built from AIRFLOW_CONN_WH
    monkeypatch.setenv("WH_URL", "postgresql+psycopg2://u:pw@dbhost:5432/sales")
    assert ns["_sql_url"]("wh").startswith("postgresql+psycopg2://")                           # both set and equal: fine
    monkeypatch.setenv("WH_URL", "postgresql+psycopg2://u:pw@otherhost:5432/sales")
    with pytest.raises(dg.Failure) as e:
        ns["_sql_url"]("wh")
    assert "['host']" in str(e.value.description) and "pw" not in str(e.value.description)
    monkeypatch.delenv("AIRFLOW_CONN_WH")
    assert ns["_sql_url"]("wh").endswith("otherhost:5432/sales")                               # URL alone: as before
    monkeypatch.delenv("WH_URL")
    monkeypatch.setenv("AIRFLOW_CONN_LITE", json.dumps({"conn_type": "sqlite", "host": "/tmp/some/file.db"}))      # a SQLite file lives in the connection's host
    assert ns["_sql_url"]("lite") == "sqlite:////tmp/some/file.db"


# ---- S-06: parity comparison ------------------------------------------------------------------------------------------------------------------------------

def test_s06_both_failed_is_not_identical_and_non_coverage_is_printed(tmp_path, capsys):
    import compare
    st = tmp_path / "st"
    st.mkdir()
    af = {"ok": {"state": "success", "tasks": {"t": {"state": "success", "value": "1"}}}, "bad": {"state": "failed", "tasks": {"t": {"state": "failed", "value": "None"}}}}
    dgr = {"ok": {"state": "success", "tasks": {"t": {"state": "success", "value": "1"}}}, "bad": {"state": "failure", "tasks": {"t": {"state": "failure", "value": "None"}}}}
    (st / "af_r.json").write_text(json.dumps(af))
    (st / "dg_r.json").write_text(json.dumps(dgr))
    rep = {"dags": {n: {"status": "converted", "task_keys": {"t": "k"}, "caveats": ([{"task": "", "kind": "degraded", "reason": "DAG-level callbacks ['on_failure_callback'] were not converted"}] if n == "ok" else [])} for n in af}}
    (tmp_path / "rep.json").write_text(json.dumps(rep))
    (st / "reports.json").write_text(json.dumps({"r": str(tmp_path / "rep.json")}))
    compare.main(str(st))
    out = capsys.readouterr().out
    assert "'identical outcome': 1" in out and "both failed (not a parity result)': 1" in out
    assert "NOT COMPARED" in out and "files the tasks write" in out and "on_failure_callback" in out and "scheduled" in out.lower()


# ---- S-07: plan agrees with the loaded definitions; structural units; no SyntaxWarning ---------------------------------------------------------------------

GRAPH_DAGS = '''
    from datetime import datetime
    from airflow import DAG, Dataset
    from airflow.decorators import task
    from airflow.operators.python import BranchPythonOperator
    orders = Dataset("s3://bkt/orders")
    with DAG("ingest_orders", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
        @task(outlets=[orders])
        def pull():
            return 1
        pull()
    with DAG("announce_load", schedule=[orders], start_date=datetime(2024, 1, 1), catchup=False):
        b = BranchPythonOperator(task_id="pick", python_callable=lambda: "a")
        @task
        def a():
            return 1
        @task
        def c():
            return 2
        b >> [a(), c()]
'''


def _defs_json(mod_names):
    assets = []
    for n in mod_names:
        for v in vars(n).values():
            if isinstance(v, dg.AssetsDefinition):
                for k in v.keys:
                    assets.append({"asset_key": k.to_user_string(), "dependency_keys": sorted(d.to_user_string() for d in v.asset_deps[k])})
    return {"assets": assets, "jobs": [{"name": v.name} for n in mod_names for v in vars(n).values() if type(v).__name__ == "UnresolvedAssetJobDefinition"], "schedules": []}


def test_s07_validate_gate_passes_on_the_converters_own_output_for_graph_backed_assets(tmp_path):
    ir = extract(tmp_path, {"dags/d.py": GRAPH_DAGS})
    r, rep = convert(tmp_path, ir, flags=["--no-smoke-import"])
    irj = json.loads(ir.read_text())
    man = {"units": []}
    n = 0
    for d in irj["dags"]:
        n += 1
        man["units"].append({"id": f"D{n}", "kind": "dag", "dag_id": d["dag_id"], "classification": "MECH", "status": "pending", "target": {}})
        for t in d["tasks"]:
            n += 1
            man["units"].append({"id": f"T{n}", "kind": "task", "dag_id": d["dag_id"], "task_id": t["task_id"], "classification": "MECH", "status": "pending", "target": {}})
    man["units"].append({"id": "L1", "kind": "dagfactory_loader", "dag_id": "", "classification": "JUDG", "status": "pending", "target": {}})
    man["units"].append({"id": "F1", "kind": "dag_family", "dag_id": "", "members": ["announce_load"], "classification": "REDESIGN", "status": "pending", "target": {}})
    stats = AC.apply(man, irj, rep)
    mods = [load(tmp_path, PK(tmp_path), "ingest_orders"), load(tmp_path, PK(tmp_path), "announce_load")]
    passed, unplanned, problems = VD.check(man, _defs_json(mods))
    assert problems == [] and unplanned == [], (problems, unplanned)
    assert VD.advance_passed(man, passed) >= 2
    import status as ST
    for u in man["units"]:
        if u["status"] == "pending":
            ST.defer(man, u["id"], "settled for the test")
    by = {u["id"]: u for u in man["units"]}
    assert by["L1"]["target"]["none"] and by["F1"]["target"]["none"]


def test_s07_no_syntax_warning_in_the_scripts_or_the_generated_runtime(tmp_path):
    import warnings
    ir = tmp_path / "ir.json"
    ir.write_text(json.dumps({"airflow_version": "2.10.0", "dags": []}))
    convert(tmp_path, ir)
    files = [*SCRIPTS.glob("*.py"), *(SCRIPTS / "parity").glob("*.py"), tmp_path / PK(tmp_path) / "runtime.py"]
    for f in files:
        with warnings.catch_warnings():
            warnings.simplefilter("error", SyntaxWarning)
            compile(f.read_text(), str(f), "exec")


# ---- S-08: generated tests -------------------------------------------------------------------------------------------------------------------------------

def test_s08_generated_tests_pass_on_graph_backed_assets_and_set_variables(tmp_path):
    ir = extract(tmp_path, {"dags/d.py": GRAPH_DAGS + '''
    with DAG("reads_var", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
        @task
        def needs():
            from airflow.models import Variable
            return Variable.get("report_mode")
        needs()
    '''})
    r, rep = convert(tmp_path, ir, flags=["--no-smoke-import"])
    assert "report_mode" in (tmp_path / "tests" / "test_reads_var.py").read_text()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("AIRFLOW_VAR_REPORT_MODE", None)
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", str(tmp_path / "tests")], capture_output=True, text=True, cwd=str(tmp_path), env=env)
    assert p.returncode == 0, p.stdout[-2500:]
    assert "reads assets that no converted DAG produces" not in p.stdout
    gen = (tmp_path / "tests" / "test_announce_load.py").read_text()
    assert "node_def" in gen


# ---- S-09: schedule header --------------------------------------------------------------------------------------------------------------------------------

def test_s09_header_matches_the_generated_schedule(tmp_path):
    ir = extract(tmp_path, {"dags/d.py": '''
        from datetime import datetime
        from airflow import DAG
        from airflow.decorators import task
        with DAG("uses_ds", schedule="0 3 * * *", start_date=datetime(2024, 1, 1), catchup=False):
            @task
            def a(ds=None):
                return ds
            a()
        with DAG("plain", schedule="0 3 * * *", start_date=datetime(2024, 1, 1), catchup=False):
            @task
            def b():
                return 1
            b()
    '''})
    convert(tmp_path, ir, flags=["--no-smoke-import"])
    ds = (tmp_path / PK(tmp_path) / "defs" / "uses_ds.py").read_text()
    plain = (tmp_path / PK(tmp_path) / "defs" / "plain.py").read_text()
    assert "airflow_schedule(" in ds and "use no date values" not in ds and "read the run context" in ds.split('"""')[1]
    assert "use no date values" in plain.split('"""')[1]


# ---- S-10: cutover for asset-triggered DAGs ----------------------------------------------------------------------------------------------------------------

def test_s10_asset_triggered_cutover_has_no_schedule_stop_and_names_the_automation_sensor():
    man = {"version": 1, "root": ".", "units": [{"id": "U1", "kind": "dag", "dag_id": "announce", "file": "a.py", "status": "complete", "reason": "", "classification": "MECH", "signals": {}}]}
    rep = {"status": "converted", "assets": 1, "schedule": None, "timezone": None, "keys": [["announce", "a"]], "notes": [], "caveats": [], "pools": {}, "resources": [], "snowflake_resources": [],
           "provider_connections": {}, "cosmos": [], "max_active_runs": None, "triggers": ["s3://bkt/orders"]}
    text, cmds = CU.build_checklist("announce", man, rep, {"dags": {"announce": rep}}, None, None, "airflow", "dagster")
    assert "schedule stop" not in text
    assert text.count("default_automation_condition_sensor") >= 3 and "off by default" in text
    assert "dagster sensor stop default_automation_condition_sensor" in cmds
    plain_rep = {**rep, "triggers": []}
    t2, c2 = CU.build_checklist("announce", man, plain_rep, {"dags": {"announce": plain_rep}}, None, None, "airflow", "dagster")
    assert "schedule stop" not in t2 and not any("schedule stop" in c for c in c2)


# ---- S-11: extraction in one place, conversion in another ---------------------------------------------------------------------------------------------------

def test_s11_source_root_remaps_an_ir_extracted_elsewhere(tmp_path):
    ir = extract(tmp_path, {"dags/d.py": '''
        from datetime import datetime
        from airflow import DAG
        from airflow.decorators import task
        with DAG("d", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
            @task
            def t():
                return 1
            t()
    '''})
    real = str((tmp_path / "proj" / "dags").resolve())
    moved = tmp_path / "moved.json"
    mj = json.loads(ir.read_text().replace(real, "/opt/airflow/dags"))
    mj.pop("source_files")                                                         # an IR without the embedded text (older, or over the cap): the loud error and the remap are what is left (the embedded route is in test_field_report_round2.py)
    moved.write_text(json.dumps(mj))
    r, rep = convert(tmp_path, moved, check=False)
    assert r.returncode == 2 and "--source-root" in r.stderr and not rep.get("dags")
    r, rep = convert(tmp_path, moved, pkg="z", flags=["--source-root", f"/opt/airflow/dags={real}"])
    assert rep["dags"]["d"]["status"] == "converted"
    r, rep = convert(tmp_path, moved, pkg="w", flags=["--source-root", real])                 # bare NEW: the IR records one root
    assert rep["dags"]["d"]["status"] == "converted"
    two = tmp_path / "two.json"
    j = json.loads(moved.read_text())
    j["source_roots"] = ["/opt/airflow/dags", "/opt/airflow/plugins"]
    two.write_text(json.dumps(j))
    r = subprocess.run([sys.executable, str(SCRIPTS / "convert_ir.py"), str(two), "--out-dir", str(tmp_path / "v" / "defs"), "--report", str(tmp_path / "r2.json"), "--source-root", real], capture_output=True, text=True)
    assert r.returncode != 0 and "no OLD= part" in (r.stderr + r.stdout)        # a bare NEW is ambiguous when the IR records several roots


def test_s07_task_that_pulls_an_xcom_from_a_grandparent_is_planned_with_that_dep(tmp_path):
    """the generated asset takes every ancestor it may xcom_pull from as an input; the plan must list the same deps (found on a real project: ingest_orders/announce_load)"""
    ir = extract(tmp_path, {"dags/d.py": '''
        from datetime import datetime
        from airflow import DAG
        from airflow.operators.python import PythonOperator
        def one():
            return 1
        def two():
            return 2
        def three(ti=None):
            return ti.xcom_pull(task_ids="a")
        with DAG("chain", schedule=None, start_date=datetime(2024, 1, 1), catchup=False):
            a = PythonOperator(task_id="a", python_callable=one)
            b = PythonOperator(task_id="b", python_callable=two)
            c = PythonOperator(task_id="c", python_callable=three)
            a >> b >> c
    '''})
    r, rep = convert(tmp_path, ir, flags=["--granularity", "task", "--no-smoke-import"])
    irj = json.loads(ir.read_text())
    man = {"units": [{"id": "D", "kind": "dag", "dag_id": "chain", "classification": "MECH", "status": "pending", "target": {}}] +
                    [{"id": "T" + t["task_id"], "kind": "task", "dag_id": "chain", "task_id": t["task_id"], "classification": "MECH", "status": "pending", "target": {}} for t in irj["dags"][0]["tasks"]]}
    AC.apply(man, irj, rep)
    mod = load(tmp_path, PK(tmp_path), "chain")
    passed, unplanned, problems = VD.check(man, _defs_json([mod]))
    assert problems == [], problems
    c = next(u for u in man["units"] if u.get("task_id") == "c")
    assert sorted(next(iter(c["target"]["deps"].values()))) == ["chain/a", "chain/b"]


def test_s01_settings_shim_answers_introspection_as_a_plain_miss(tmp_path):
    """`inspect.getmembers` over a module (the component loader scan) asks every star-imported object for dunder attributes: the shim must not raise NotImplementedError for them"""
    ir = tmp_path / "ir.json"
    ir.write_text(json.dumps({"airflow_version": "2.10.0", "dags": []}))
    convert(tmp_path, ir)
    sys.path.insert(0, str(tmp_path))
    rt = importlib.import_module(PK(tmp_path) + ".runtime")
    assert getattr(rt.settings, "__dagster_component_loader_fn", False) is False
    with pytest.raises(NotImplementedError, match="SQL_ALCHEMY_CONN"):
        rt.settings.SQL_ALCHEMY_CONN
