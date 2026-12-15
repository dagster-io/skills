"""The three DAGs `ho5` left as loud stubs, now converted (each test extracts the DAG with real Airflow, runs the ORIGINAL under real Airflow (`dag.test()`) and the converted code on Dagster, and compares what both wrote):

* `task.python_callable` (ejjordan `get_source`: `inspect.getsource(kwargs['task'].python_callable)`): the converted step's function carries the original source (`af_keep_source`), so `getsource`,
  `getsourcelines`, `co_filename`, `co_firstlineno` and `__name__` answer as the original's;
* a user operator on the common-sql provider's `BaseSQLOperator` / `SQLExecuteQueryOperator` (radiant `RadiantStarRocksOperator`: a subclass chain, a fixed `conn_id`, a `render_template_fields` that adds
  template names, `skip_if`): the runtime's shim classes run it, `get_db_hook()` is the registry's `sql_url_resource` class; compared on SQLite (the only SQL server available here);
* the amazon `SecretsManagerBackend` (akshaykumarsalunke `secret_test`): a shim over dagster-aws's `SecretsManagerResource`; both sides talk to one moto server (the `moto` venv, not modified).

Needs the Airflow 2 interpreter (and, for the SQL and secrets tests, the registry 0.10.207 package on EVAL_REGISTRY_207 / PYTHONPATH and moto_server), skipped otherwise.
"""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import convert_ir as C  # noqa: E402
from test_converter_ho5_fixes import HEAD, _extract_and_convert  # noqa: E402
from test_converter_stage2a_v8 import SCRATCH, af_python, graph_assets, load_dag  # noqa: E402


def _airflow_run(tmp_path, env):
    """Run the original DAG file under real Airflow (`dag.test()`), in its own AIRFLOW_HOME."""
    proj = tmp_path / "proj"
    script = tmp_path / "run_af.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(proj / 'dags')!r})\nfrom airflow.utils.db import initdb\ninitdb()\nimport d\nd.dag.test()\n")
    e = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH")}
    e.update({"AIRFLOW_HOME": str(tmp_path / "afhome"), "AIRFLOW__CORE__LOAD_EXAMPLES": "False", "AIRFLOW__CORE__DAGS_FOLDER": str(proj / "dags"), **env})
    r = subprocess.run([af_python(2), "-W", "ignore", str(script)], env=e, capture_output=True, text=True, timeout=300, cwd=str(tmp_path))
    return r


def _dagster_run(pkg, monkeypatch, env, dag_id="d"):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    mod = load_dag(pkg, dag_id)
    res = dg.materialize(graph_assets(mod), raise_on_error=False, instance=dg.DagsterInstance.ephemeral())
    return mod, res


def _failures(res):
    out = []
    for e in res.get_step_failure_events():
        err, msgs = e.event_specific_data.error, []
        while err is not None:
            msgs.append(f"{err.cls_name}: {err.message}")
            err = err.cause
        out.append(" <- ".join(msgs)[:1200])
    return out


# ---- 1. task.python_callable ---------------------------------------------------------------------------------------------------------------------------------

GET_SOURCE = '''
    import inspect
    import json
    import os
    from airflow.decorators import task

    OUT = os.environ.get("AF_OUT", "/tmp/af_out_unused")

    def _facts(fn):
        return {"src": inspect.getsource(fn), "lines": inspect.getsourcelines(fn), "file": fn.__code__.co_filename, "first": fn.__code__.co_firstlineno, "name": fn.__name__}

    @task
    def print_source(**kwargs):
        json.dump(_facts(kwargs["task"].python_callable), open(OUT + ".decorated", "w"))

    def plain(task, ti):
        json.dump(_facts(task.python_callable), open(OUT + ".plain", "w"))

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        print_source() >> PythonOperator(task_id="plain", python_callable=plain)

    if __name__ == "__main__":
        dag.test()
'''


def test_task_python_callable_answers_inspect_like_the_original(tmp_path, monkeypatch):
    reps, pkg = _extract_and_convert(tmp_path, {"dags/d.py": HEAD + GET_SOURCE})
    assert not [c for c in reps["d"]["caveats"] if c["kind"] == "stub"], reps["d"]["caveats"]
    af_out, dg_out = tmp_path / "af_out", tmp_path / "dg_out"
    r = _airflow_run(tmp_path, {"AF_OUT": str(af_out)})
    assert (tmp_path / "af_out.decorated").exists(), r.stderr[-1500:]
    _, res = _dagster_run(pkg, monkeypatch, {"AF_OUT": str(dg_out)})
    assert res.success, _failures(res)
    for kind in ("decorated", "plain"):
        want = json.loads((tmp_path / f"af_out.{kind}").read_text())
        got = json.loads((tmp_path / f"dg_out.{kind}").read_text())
        assert got == want, kind
    assert json.loads((tmp_path / "dg_out.decorated").read_text())["src"].startswith("@task\ndef print_source(")     # the decorator line is part of the answer, as in Airflow


def test_python_callable_is_a_function_carrying_the_original_source_and_does_not_disturb_other_callables():
    def conv(x):
        return x + 1
    new = C_runtime().af_keep_source(conv, "orig", "def orig(x):\n    return x + 1\n", "/nowhere/dag.py", 10)
    import inspect
    assert new(1) == 2 and new.__name__ == "orig"
    assert inspect.getsource(new) == "def orig(x):\n    return x + 1\n"
    assert inspect.getsourcelines(new)[1] == 10 and new.__code__.co_filename == "/nowhere/dag.py"
    assert new._af_callable is new


def C_runtime():
    import types
    mod = types.ModuleType("rt_probe")
    mod.__dict__["dg"] = dg
    exec(compile(C.RUNTIME, "rt_probe", "exec"), mod.__dict__)         # the generated runtime module, standalone
    return mod


# ---- 2. a user operator on BaseSQLOperator / SQLExecuteQueryOperator ------------------------------------------------------------------------------------------

SQL_DAG = '''
    import json
    import os
    from airflow.exceptions import AirflowSkipException
    from airflow.providers.common.sql.operators.sql import BaseSQLOperator, SQLExecuteQueryOperator

    OUT = os.environ.get("AF_OUT", "/tmp/af_out_unused")


    class BaseOp(BaseSQLOperator):
        def __init__(self, *, tenant=None, **kwargs):
            super().__init__(conn_id="mysqlite", **kwargs)
            self.tenant = tenant

        def render_template_fields(self, context, jinja_env=None):
            super().render_template_fields({**context, "tables": {"t": "people"}}, jinja_env)


    class Op(BaseOp, SQLExecuteQueryOperator):
        template_fields = SQLExecuteQueryOperator.template_fields + ("skip_if",)

        def __init__(self, skip_if=None, **kwargs):
            super().__init__(**kwargs)
            self.skip_if = skip_if

        def execute(self, context):
            if self.skip_if:
                raise AirflowSkipException("skipped")
            out = super().execute(context)
            with open(OUT, "a") as f:
                f.write(json.dumps({"task": self.task_id, "out": out}) + "\\n")
            return out


    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        create = Op(task_id="create", sql="CREATE TABLE {{ tables.t }} (id INTEGER, name TEXT)")
        ins = Op(task_id="ins", sql="INSERT INTO {{ tables.t }} VALUES (1, 'a'), (2, 'b')")
        ins2 = Op(task_id="ins2", sql="INSERT INTO {{ tables.t }} VALUES (?, ?)", parameters=(3, "c"))
        sel = Op(task_id="sel", sql="SELECT id, name FROM {{ tables.t }} ORDER BY id")
        skip = Op(task_id="skip", sql="DROP TABLE {{ tables.t }}", skip_if="{{ 'true' }}")
        create >> ins >> ins2 >> sel >> skip

    if __name__ == "__main__":
        dag.test()
'''


def _need_registry():
    from test_registry_resources import _reg207_pkg
    if _reg207_pkg() is None:
        pytest.skip("registry 0.10.207 is not installed (set EVAL_REGISTRY_207)")
    try:
        import dagster_community_components.resources.sql_url_resource.component  # noqa: F401
    except ImportError:
        pytest.skip("dagster_community_components 0.10.207 is not importable (put it on PYTHONPATH, as the other registry tests do)")


def test_user_operator_on_the_sql_base_classes_runs_on_the_registry_sql_resource_like_airflow(tmp_path, monkeypatch):
    _need_registry()
    reps, pkg = _extract_and_convert(tmp_path, {"dags/d.py": HEAD + SQL_DAG})
    rep = reps["d"]
    assert not [c for c in rep["caveats"] if c["kind"] == "stub"], rep["caveats"]
    assert {"BaseSQLOperator", "SQLExecuteQueryOperator"} <= set(rep["shims"]) and any(r.startswith("dagster-community-components") for r in rep["requirements"]) and "sqlalchemy" in rep["requirements"]
    af_db, dg_db = tmp_path / "af.db", tmp_path / "dg.db"
    r = _airflow_run(tmp_path, {"AF_OUT": str(tmp_path / "af_out"), "AIRFLOW_CONN_MYSQLITE": json.dumps({"conn_type": "sqlite", "host": str(af_db)})})
    assert af_db.exists() and (tmp_path / "af_out").exists(), r.stderr[-2000:]
    _, res = _dagster_run(pkg, monkeypatch, {"AF_OUT": str(tmp_path / "dg_out"), "MYSQLITE_URL": f"sqlite:///{dg_db}"})
    assert res.success, _failures(res)
    rows = lambda p: sqlite3.connect(p).execute("select id, name from people order by id").fetchall()
    assert rows(dg_db) == rows(af_db) == [(1, "a"), (2, "b"), (3, "c")]               # the skipped DROP ran on neither side
    outs = lambda p: {j["task"]: j["out"] for j in map(json.loads, Path(p).read_text().splitlines())}
    assert outs(tmp_path / "dg_out") == outs(tmp_path / "af_out")                       # `sel` returned [[1, 'a'], [2, 'b'], [3, 'c']] (a DDL / DML statement None) on both
    assert outs(tmp_path / "dg_out")["sel"] == [[1, "a"], [2, "b"], [3, "c"]] and outs(tmp_path / "dg_out")["create"] is None
    assert "skip" not in outs(tmp_path / "dg_out")


def test_the_sql_hook_methods_go_through_the_registry_resource(tmp_path, monkeypatch):
    _need_registry()
    rt = C_runtime()
    db = tmp_path / "h.db"
    monkeypatch.setenv("H_URL", f"sqlite:///{db}")
    hook = rt._SqlHook("h")
    hook.run(["CREATE TABLE t (a INTEGER, b TEXT)"], autocommit=True)
    assert hook.insert_rows("t", [(1, "x"), (2, "y")]) == 2                              # SQLUrlResource.insert_rows
    assert hook.get_records("SELECT a, b FROM t ORDER BY a") == [(1, "x"), (2, "y")]     # .get_records
    assert hook.get_first("SELECT b FROM t WHERE a = 2") == ("y",)                       # .get_first
    assert hook.get_pandas_df("SELECT a FROM t ORDER BY a")["a"].tolist() == [1, 2]      # .get_pandas_df
    assert hook.conn_type == "sqlite" and type(hook.resource).__name__ == "SQLUrlResource"
    assert hook.run("SELECT a FROM t ORDER BY a", handler=rt.fetch_all_handler) == [(1,), (2,)]
    assert hook.run("DELETE FROM t WHERE a = 1", handler=rt.fetch_all_handler) is None   # a statement without a result set: None (the resource's own run() would give [])
    assert hook.run("SELECT a FROM t WHERE a = 99", handler=rt.fetch_all_handler) == []  # ... which is not the same as a SELECT that finds nothing
    assert hook.run(["SELECT 1", "SELECT 2"], handler=rt.fetch_all_handler, return_last=False) == [[(1,)], [(2,)]]
    with pytest.raises(Exception, match="H_URL"):
        monkeypatch.delenv("H_URL")
        rt._SqlHook("h").get_records("select 1")


def test_the_database_argument_changes_the_connection_url(tmp_path, monkeypatch):
    _need_registry()
    rt = C_runtime()
    monkeypatch.setenv("H_URL", "postgresql://u:p@host:5432/one")
    h = rt._SqlHook("h", database="two")
    assert h.resource.connection_url == "postgresql://u:p@host:5432/two" and h.conn_type == "postgresql"


# ---- 3. the amazon SecretsManagerBackend ---------------------------------------------------------------------------------------------------------------------

SECRET_DAG = '''
    import json
    import os
    from airflow.decorators import task
    from airflow.models import Variable
    from airflow.providers.amazon.aws.secrets.secrets_manager import SecretsManagerBackend

    OUT = os.environ.get("AF_OUT", "/tmp/af_out_unused")
    ENDPOINT = os.environ.get("SM_ENDPOINT")

    @task
    def read():
        b = SecretsManagerBackend(connections_prefix="app/conns/", variables_prefix="app/vars", config_prefix=None, sep="/", region_name="us-east-1", endpoint_url=ENDPOINT,
                                  extra_conn_words={"user": ["who"]})
        conn = b.get_connection("my_db")
        facts = {"client": type(b.client).__name__, "json_conn": json.loads(b.get_conn_value("my_db")), "uri_conn": b.get_conn_value("uri_db"), "var": b.get_variable("greeting"),
                 "missing": b.get_variable("nope"), "config": b.get_config("x"), "conn": [conn.conn_type, conn.host, conn.login, conn.schema, conn.port],
                 "prefix": [b.connections_prefix, b.variables_prefix, b.config_prefix]}
        lookup = SecretsManagerBackend(variables_prefix="app/vars", variables_lookup_pattern="^gre", region_name="us-east-1", endpoint_url=ENDPOINT)
        facts["lookup"] = [lookup.get_variable("greeting"), lookup.get_variable("other")]
        facts["variable_get"] = Variable.get("greeting")          # served by the configured backend (AIRFLOW__SECRETS__BACKEND)
        json.dump(facts, open(OUT, "w"), default=str)

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        read()

    if __name__ == "__main__":
        dag.test()
'''


@pytest.fixture
def moto_endpoint(tmp_path):
    exe = SCRATCH / "venvs" / "moto" / "bin" / "moto_server"
    if not exe.exists():
        pytest.skip("no moto_server (venvs/moto)")
    pytest.importorskip("boto3")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen([str(exe), "-p", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.2)
        else:
            pytest.skip("moto_server did not start")
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_secrets_manager_backend_reads_the_same_secrets_as_airflow(tmp_path, monkeypatch, moto_endpoint):
    boto3 = pytest.importorskip("boto3")
    pytest.importorskip("dagster_aws")
    creds = {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1", "SM_ENDPOINT": moto_endpoint}
    sm = boto3.client("secretsmanager", region_name="us-east-1", endpoint_url=moto_endpoint, aws_access_key_id="test", aws_secret_access_key="test")
    sm.create_secret(Name="app/conns/my_db", SecretString=json.dumps({"who": "bob", "pass": "pw", "server": "db.example.com", "port": 5432, "database": "sales", "engine": "postgres"}))
    sm.create_secret(Name="app/conns/uri_db", SecretString="postgres://u:p@h:5432/s")
    sm.create_secret(Name="app/vars/greeting", SecretString="hello")
    sm.create_secret(Name="app/vars/other", SecretString="elsewhere")
    reps, pkg = _extract_and_convert(tmp_path, {"dags/d.py": HEAD + SECRET_DAG})
    rep = reps["d"]
    assert not [c for c in rep["caveats"] if c["kind"] == "stub"], rep["caveats"]
    assert {"dagster-aws", "boto3"} <= set(rep["requirements"]) and "SecretsManagerBackend" in rep["shims"]
    backend = {"AIRFLOW__SECRETS__BACKEND": "airflow.providers.amazon.aws.secrets.secrets_manager.SecretsManagerBackend",
               "AIRFLOW__SECRETS__BACKEND_KWARGS": json.dumps({"variables_prefix": "app/vars", "region_name": "us-east-1", "endpoint_url": moto_endpoint})}
    r = _airflow_run(tmp_path, {"AF_OUT": str(tmp_path / "af_out"), **creds, **backend})
    assert (tmp_path / "af_out").exists(), r.stderr[-2000:]
    _, res = _dagster_run(pkg, monkeypatch, {"AF_OUT": str(tmp_path / "dg_out"), **creds, **backend})
    assert res.success, _failures(res)
    want, got = (json.loads((tmp_path / n).read_text()) for n in ("af_out", "dg_out"))
    assert got == want
    assert got["client"] == "SecretsManager" and got["var"] == "hello" and got["variable_get"] == "hello" and got["lookup"] == ["hello", None]
    assert got["json_conn"]["login"] == "bob" and got["conn"] == ["postgres", "db.example.com", "bob", "sales", 5432] and got["missing"] is None and got["config"] is None


def test_the_original_secret_test_dag_fails_the_same_way_on_both_sides(tmp_path, monkeypatch, moto_endpoint):
    """The DAG of the corpus: `.client` is the boto3 client, which has no `get_conn_value`: Airflow fails with AttributeError, and so must the route (the client is printed first)."""
    pytest.importorskip("dagster_aws")
    src = '''
    from airflow.decorators import dag, task
    from airflow.providers.amazon.aws.secrets.secrets_manager import SecretsManagerBackend

    @dag("d", schedule=None, catchup=False)
    def secret_dag():
        @task()
        def secret_task():
            secret_obj = SecretsManagerBackend()
            sec_client = secret_obj.client
            print(sec_client)
            con_value = sec_client.get_conn_value(conn_id='my_db')
            print(con_value)
        secret_task()

    dag = secret_dag()
    '''
    reps, pkg = _extract_and_convert(tmp_path, {"dags/d.py": src})
    assert not [c for c in reps["d"]["caveats"] if c["kind"] == "stub"]
    env = {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1", "AWS_ENDPOINT_URL": moto_endpoint}
    r = _airflow_run(tmp_path, env)
    assert "AttributeError" in r.stdout + r.stderr and "get_conn_value" in r.stdout + r.stderr
    _, res = _dagster_run(pkg, monkeypatch, env)
    assert not res.success
    assert "get_conn_value" in " ".join(_failures(res))


# ---- the module-level code a copied operator class needs, from repo modules that import Airflow ----------------------------------------------------------------

def test_a_name_from_a_repo_module_that_imports_airflow_is_copied_not_imported(tmp_path, monkeypatch):
    files = {
        "lib/__init__.py": "",
        "lib/tables.py": "from lib.consts import NAMESPACE\n\ndef mapping(conf=None):\n    from lib.consts import parse_list\n    return {'ns': NAMESPACE, 'xs': parse_list(' a, b ')}\n",
        "lib/consts.py": "from airflow.models import Variable\nNAMESPACE = 'radiant'\n\ndef parse_list(v):\n    return [x.strip() for x in v.split(',') if x.strip()]\n",
        "dags/d.py": HEAD + '''
    from airflow.models.baseoperator import BaseOperator
    from lib.tables import mapping

    class Op(BaseOperator):
        def execute(self, context):
            return mapping()

    with DAG("d", schedule=None, start_date=pendulum.datetime(2024, 1, 1), catchup=False) as dag:
        Op(task_id="go")
    ''',
    }
    reps, pkg = _extract_and_convert(tmp_path, files)
    _, res = _dagster_run(pkg, monkeypatch, {})
    assert res.success, _failures(res)
    assert res.asset_value(dg.AssetKey(["d", "go"])) == {"ns": "radiant", "xs": ["a", "b"]}
    assert not (pkg / "project_modules" / "lib").exists() or "airflow" not in (pkg / "project_modules" / "lib" / "consts.py").read_text()
