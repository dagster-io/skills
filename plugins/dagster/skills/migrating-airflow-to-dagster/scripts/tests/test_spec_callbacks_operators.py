"""The rewrite route's spec carries what a worker needs for the field-report cases (synthetic project, parsed by real Airflow): callback functions and DAG-level callbacks with their source, a custom operator class with
its `@provide_session` body, import roots, Variable and Connection names to seed (including a Variable named by an operator argument), cutover notes; `variable_key` is not redacted as a credential; the prompt injects
the callbacks and custom_operators patterns."""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import dag_spec as DS  # noqa: E402
import rewrite_patterns as RP  # noqa: E402
import rewrite_prompt as RPR  # noqa: E402
from test_field_report import extract  # noqa: E402

FILES = {
    "plugins/acme_ops.py": '''
        from airflow.models import BaseOperator, Variable, Connection
        from airflow.utils.session import provide_session


        class CfgOperator(BaseOperator):
            def __init__(self, *, variable_key, conn_id, **kw):
                super().__init__(**kw)
                self.variable_key = variable_key
                self.conn_id = conn_id

            @provide_session
            def execute(self, context, session=None):
                v = session.query(Variable).filter(Variable.key == self.variable_key).one()
                c = session.query(Connection).filter(Connection.conn_id == self.conn_id).one()
                return {"v": v.val, "host": c.host}
    ''',
    "dags/helpers/__init__.py": "",
    "dags/helpers/util.py": "def twice(x):\n    return x * 2\n",
    "dags/audit.py": '''
        import os
        from datetime import datetime
        from airflow import DAG
        from airflow.models import Variable
        from airflow.operators.python import PythonOperator
        from acme_ops import CfgOperator
        from helpers.util import twice


        def alert(context):
            ti = context["task_instance"]
            open(os.path.join(Variable.get("report_dir"), "alerts"), "a").write(ti.task_id)


        def also(context):
            pass


        def dag_alert(context):
            print("dag failed", context["dag_run"].run_id)


        def work():
            return twice(2)


        with DAG("audit", schedule=None, start_date=datetime(2024, 1, 1), catchup=False, on_failure_callback=dag_alert,
                 default_args={"on_failure_callback": [alert, also]}) as dag:
            c = CfgOperator(task_id="cfg", variable_key="alert_threshold", conn_id="wh")
            w = PythonOperator(task_id="work", python_callable=work, trigger_rule="all_done", on_skipped_callback=also)
            c >> w
    ''',
}


@pytest.fixture(scope="module")
def spec(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("specproj")
    ir = json.loads(extract(tmp, FILES).read_text())
    d = next(x for x in ir["dags"] if x["dag_id"] == "audit")
    return DS.build(d, None, None, None, ir.get("airflow_version"), {"source_roots": ir.get("source_roots"), "source_files": ir.get("source_files")}), DS.render_md(DS.build(
        d, None, None, None, ir.get("airflow_version"), {"source_roots": ir.get("source_roots"), "source_files": ir.get("source_files")}))


def test_callbacks_are_carried_with_their_source_as_a_list_per_kind(spec):
    s, md = spec
    cfg = next(t for t in s["tasks"] if t["task_id"] == "cfg")
    fns = cfg["callback_sources"]["on_failure_callback"]
    assert [f["name"] for f in fns] == ["alert", "also"] and 'context["task_instance"]' in fns[0]["source"]          # a default_args list reaches the task, both functions, in order
    work = next(t for t in s["tasks"] if t["task_id"] == "work")
    assert "on_skipped_callback" in work["callback_sources"] and "on_failure_callback" in work["callback_sources"]
    assert [f["name"] for f in s["dag_callbacks"]["on_failure_callback"]] == ["dag_alert"] and "dag failed" in s["dag_callbacks"]["on_failure_callback"][0]["source"]
    assert "## DAG-level callbacks" in md and "on_failure_callback -> `alert`" in md


def test_custom_operator_source_import_root_and_the_provide_session_body_are_in_the_spec(spec):
    s, md = spec
    op = s["custom_operators"][0]
    assert op["name"] == "CfgOperator" and "@provide_session" in op["source"] and "session.query(Variable)" in op["source"] and op["used_by"] == ["cfg"]
    assert op["import_root"] == "plugins" and "plugins" in s["import_roots"] and "dags" in s["import_roots"]          # a plugins folder and the dags folder (helpers/) both need to be on the path
    assert not op["file"].startswith("/")                                                                                 # no extraction-machine absolute path
    assert any(m["module"] == "helpers.util" and "def twice" in m["source"] for m in s["local_modules"])
    assert "## Custom operator classes" in md


def test_variables_connections_and_the_metadata_database_are_listed_for_seeding(spec):
    s, md = spec
    env = s["environment_to_seed"]
    names = {v["name"] for v in env["variables"]}
    assert {"alert_threshold", "report_dir"} <= names                       # `report_dir` from the callback, `alert_threshold` from the operator's `variable_key` argument
    assert [c["conn_id"] for c in env["connections"]] == ["wh"] and env["reads_metadata_db"] == ["cfg"]
    cfg = next(t for t in s["tasks"] if t["task_id"] == "cfg")
    assert cfg["arguments"]["variable_key"] == "alert_threshold"           # a lookup key is not a credential: not redacted
    assert "AIRFLOW_VAR_X" in env["how"] and "Variables and Connections to seed" in md
    assert any("metadata database" in n for n in s["cutover_notes"]) and any("DAG-level callbacks" in n for n in s["cutover_notes"]) and any("all_done" in n for n in s["cutover_notes"])


def test_credential_like_names_are_still_redacted():
    assert DS.mask({"api_key": "abc123", "variable_key": "x", "s3_key": "a/b", "password": "p"}) == {"api_key": "<redacted: a credential-like argument; its value is not recorded>", "variable_key": "x", "s3_key": "a/b",
                                                                                                    "password": "<redacted: a credential-like argument; its value is not recorded>"}
    assert "<redacted>" in DS.mask_source('api_key = "supersecretvalue"') and 'variable_key = "x_name"' in DS.mask_source('variable_key = "x_name"')


def test_the_patterns_are_detected_flagged_and_injected_into_the_prompt(spec):
    s, md = spec
    assert {"callbacks", "custom_operators"} <= set(RP.detect(s))
    assert {"callbacks", "custom operators"} <= set(RP.flagged(s))
    prompt = RPR.render(s, md, None, "proj", "pkg")
    assert "failure_hook" in prompt and "provide_session" in prompt and "Custom operator classes" in prompt
    ok, detail, _ = RP.check_record(s, "Decision record:\n- callbacks: preserved\n- custom operators: preserved\n- trigger rules: preserved\n- retries: preserved\n- failure semantics: preserved\n- templating / connections: preserved\n")
    assert ok, detail
