"""Regression tests for the second pass on the outside field report (synthetic fixtures written here; nothing from the reporter's project): the parity environment (Variables and Connections in the
Airflow metadata DB, env vars on the Dagster side, a data folder per side), `--copy-local-modules`, source text embedded in the IR, the SQL step on SQLAlchemy 1.4, the SQL hook shim's precedence, and
the generated tests (a JSON Variable placeholder, the two-variables-agree check)."""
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
import convert_ir as C  # noqa: E402
import environment as PE  # noqa: E402
import gen_tests as GT  # noqa: E402
from test_converter_stage2a_v8 import af_python  # noqa: E402
from test_field_report import PK, convert, extract, load  # noqa: E402

HELPER_DAG = '''
import pendulum
from airflow import DAG
from airflow.operators.python import PythonOperator
from shoplib.util import double

def go():
    return double(21)

with DAG("uses_shoplib", schedule=None, start_date=pendulum.datetime(2025, 1, 1, tz="UTC")) as dag:
    PythonOperator(task_id="go", python_callable=go)
'''
HELPER_FILES = {
    "dags/uses_shoplib.py": HELPER_DAG,
    "dags/shoplib/__init__.py": "",
    "dags/shoplib/util.py": "def double(x):\n    return x * 2\n",
    "dags/shoplib/needs_airflow.py": "from airflow.models import Variable\n\ndef cfg():\n    return Variable.get('k')\n",
}


def test_copy_local_modules_copies_the_plain_files_of_a_mixed_package(tmp_path):
    ir = extract(tmp_path, HELPER_FILES)
    pkg = PK(tmp_path)
    r, rep = convert(tmp_path, ir, pkg=pkg, flags=["--no-smoke-import"])
    assert not (tmp_path / pkg / "project_modules").exists()                                       # default: a package with an Airflow-importing file is not copied
    assert "shoplib" in " ".join(rep["dags"]["uses_shoplib"].get("local_modules") or [])
    pkg2 = pkg + "b"
    (tmp_path / "r.json").unlink()
    r, rep = convert(tmp_path, ir, pkg=pkg2, flags=["--no-smoke-import", "--copy-local-modules"])
    pm = tmp_path / pkg2 / "project_modules" / "shoplib"
    assert (pm / "util.py").is_file() and (pm / "__init__.py").is_file()
    assert not (pm / "needs_airflow.py").exists()                                                  # the file that imports Airflow is left out and listed
    assert any(x.endswith("needs_airflow.py") for x in rep["local_modules_left_out"])
    assert "needs_airflow.py" in r.stdout
    # the converted DAG runs with the vendored copy only (the Airflow project is not on the path)
    mod = load(tmp_path, pkg2, "uses_shoplib")
    assert any(isinstance(v, dg.AssetsDefinition) for v in vars(mod).values())


def test_ir_embeds_the_source_text_so_conversion_works_without_the_source_tree(tmp_path):
    ir = extract(tmp_path, HELPER_FILES)
    data = json.loads(ir.read_text())
    emb = data["source_files"]
    assert any(k.endswith("uses_shoplib.py") for k in emb) and any(k.endswith("shoplib/util.py") for k in emb)
    (tmp_path / "proj").rename(tmp_path / "moved")                                                 # extraction ran at a path that does not exist where the converter runs
    pkg = PK(tmp_path)
    r, rep = convert(tmp_path, ir, pkg=pkg, flags=["--no-smoke-import", "--copy-local-modules"])
    assert rep["dags"]["uses_shoplib"]["status"] == "converted"
    assert "rebuilt from the text the IR embeds" in r.stderr
    assert (tmp_path / pkg / "project_modules" / "shoplib" / "util.py").is_file()
    # --source-root still overrides: pointing at the real tree needs no rebuild
    (tmp_path / "r.json").unlink()
    r2, rep2 = convert(tmp_path, ir, pkg=pkg + "c", flags=["--no-smoke-import", "--source-root", f"{tmp_path / 'proj'}={tmp_path / 'moved'}"])
    assert rep2["dags"]["uses_shoplib"]["status"] == "converted" and "rebuilt from the text" not in r2.stderr
    # without the embedded text the same move is the loud error it was
    data.pop("source_files")
    (tmp_path / "ir_plain.json").write_text(json.dumps(data))
    (tmp_path / "r.json").unlink()
    r3, _ = convert(tmp_path, tmp_path / "ir_plain.json", pkg=pkg + "d", flags=["--no-smoke-import"], check=False)
    assert r3.returncode == 2


def test_parity_environment_resolves_per_side_and_sets_dagster_variables(monkeypatch, tmp_path):
    env = {"dirs": ["landing"], "variables": {"landing_dir": "{data}/landing", "regions": ["eu", "us"], "n": "20000"},
           "connections": {"wh": {"conn_type": "generic", "host": "{data}/wh.duckdb"}, "land": {"conn_type": "fs", "extra": {"path": "{data}/landing"}}}}
    a, b = PE.resolve(env, str(tmp_path / "af")), PE.resolve(env, str(tmp_path / "dg"))
    assert a["variables"]["landing_dir"] == f"{tmp_path}/af/landing" and b["variables"]["landing_dir"] == f"{tmp_path}/dg/landing"        # a data folder of its own per side
    for k in ("AIRFLOW_VAR_LANDING_DIR", "AIRFLOW_VAR_REGIONS", "AIRFLOW_CONN_WH"):
        monkeypatch.delenv(k, raising=False)
    PE.apply_dagster(b)
    assert os.environ["AIRFLOW_VAR_REGIONS"] == '["eu", "us"]'
    assert json.loads(os.environ["AIRFLOW_CONN_WH"])["host"] == f"{tmp_path}/dg/wh.duckdb"
    assert (tmp_path / "dg" / "landing").is_dir()
    monkeypatch.delenv("AIRFLOW_VAR_LANDING_DIR"), monkeypatch.delenv("AIRFLOW_VAR_REGIONS"), monkeypatch.delenv("AIRFLOW_VAR_N"), monkeypatch.delenv("AIRFLOW_CONN_WH"), monkeypatch.delenv("AIRFLOW_CONN_LAND")


def test_parity_environment_seeds_the_airflow_metadata_database_not_env_vars(tmp_path):
    """A DAG that reads the metadata DB (`session.query(Variable)`) never sees environment variables: the Airflow side writes rows, as `airflow variables set` / `airflow connections add` do."""
    af = af_python(2)
    env = PE.resolve({"variables": {"threshold": "20000", "regions": ["eu"]}, "connections": {"wh": {"conn_type": "generic", "host": "{data}/wh.duckdb", "extra": {"k": 1}}}}, str(tmp_path / "data"))
    script = textwrap.dedent(f'''
        import json, os, sys, warnings
        warnings.filterwarnings("ignore")
        os.environ["AIRFLOW_HOME"] = {str(tmp_path / "home")!r}
        sys.path.insert(0, {str(SCRIPTS / "parity")!r})
        from airflow.utils.db import initdb; initdb()
        import environment as pe
        pe.apply_airflow(json.loads({json.dumps(env)!r}))
        from airflow.models import Connection, Variable
        from airflow.utils.session import create_session
        with create_session() as s:
            v = s.query(Variable).filter(Variable.key == "threshold").one().val
            c = s.query(Connection).filter(Connection.conn_id == "wh").one()
            print(json.dumps([v, c.host, c.extra_dejson, Variable.get("regions", deserialize_json=True), os.environ.get("AIRFLOW_VAR_THRESHOLD"), os.environ.get("AIRFLOW_CONN_WH")]))
    ''')
    r = subprocess.run([af, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=300, env={k: v for k, v in os.environ.items() if not k.startswith(("AIRFLOW_VAR_", "AIRFLOW_CONN_"))})
    assert r.returncode == 0, r.stderr[-1500:]
    assert json.loads(r.stdout.strip().splitlines()[-1]) == ["20000", f"{tmp_path}/data/wh.duckdb", {"k": 1}, ["eu"], None, None]


def _runtime_ns():
    import provider_ops as P
    ns = {"os": os, "json": json, "dg": dg}
    exec("import os, json, inspect\nimport dagster as dg\n" + P.PROVIDER_RUNTIME, ns)
    return ns


def test_sql_step_commits_without_connection_commit(tmp_path, monkeypatch):
    """SQLAlchemy 1.4 (what the Airflow environment pins) has no `Connection.commit()`: the step uses an explicit transaction, which both 1.4 and 2 have."""
    import sqlite3
    import provider_ops as P
    assert "conn.commit()" not in P.PROVIDER_RUNTIME.split("def sql_run")[1].split("\ndef ")[0]
    ns = _runtime_ns()
    db = tmp_path / "t.db"
    monkeypatch.setenv("T_URL", f"sqlite:///{db}")
    monkeypatch.delenv("AIRFLOW_CONN_T", raising=False)

    class Ctx:
        class log:
            info = staticmethod(lambda *_a, **_k: None)

    ns["sql_run"](Ctx, "t", ["create table x (a int)", "insert into x values (1)", "insert into x values (2)"])
    ns["sql_run"](Ctx, "t", ["insert into x values (3)"], autocommit=True)
    assert sqlite3.connect(db).execute("select count(*) from x").fetchone()[0] == 3
    with pytest.raises(Exception):
        ns["sql_run"](Ctx, "t", ["insert into x values (4)", "insert into nope values (1)"])    # a failing statement rolls the transaction back
    assert sqlite3.connect(db).execute("select count(*) from x").fetchone()[0] == 3


def test_sql_hook_shim_uses_the_same_url_precedence_as_the_sql_steps():
    assert "url = _sql_url(self.conn_id)" in C.RUNTIME and "_need_env(_envname(self.conn_id) + \"_URL\"" not in C.RUNTIME


def test_generated_tests_have_a_json_variable_placeholder_and_the_sql_agreement_check():
    t = GT.render({"dag_id": "d", "module": "p.defs.d", "assets": {}, "variables": ["regions", "n"], "json_variables": ["regions"], "sql_connections": ["wh"]})
    compile(t, "t", "exec")
    assert "JSON_VARIABLES = ['regions']" in t and '"[]" if name in JSON_VARIABLES' in t and "test_sql_connection_variables_agree" in t and "SQL_CONNECTIONS = ['wh']" in t
    assert "test_sql_connection_variables_agree" not in GT.render({"dag_id": "d", "module": "p.defs.d", "assets": {}})            # a DAG with no SQL connection gets no such test


JSON_VAR_DAG = '''
import pendulum
from airflow import DAG
from airflow.models import Variable
from airflow.operators.python import PythonOperator

def regions():
    return Variable.get("regions", deserialize_json=True)

with DAG("jsonvar", schedule=None, start_date=pendulum.datetime(2025, 1, 1, tz="UTC")) as dag:
    PythonOperator(task_id="regions", python_callable=regions)
'''


def test_converted_dag_with_a_json_variable_gets_a_test_that_materializes(tmp_path):
    ir = extract(tmp_path, {"dags/jsonvar.py": JSON_VAR_DAG})
    pkg = PK(tmp_path)
    convert(tmp_path, ir, pkg=pkg, flags=["--no-smoke-import"])
    test_file = tmp_path / "tests" / "test_jsonvar.py"
    assert test_file.exists()
    assert "JSON_VARIABLES = ['regions']" in test_file.read_text()
