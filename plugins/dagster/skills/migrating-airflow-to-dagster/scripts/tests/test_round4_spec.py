"""Round 4, item 5: the spec's refinements after reading all nine specs of the field-report estate (a synthetic project here): a callback shared by several tasks is printed once; a Variable read only inside a
callback is marked; the libraries the code imports are listed with the version Airflow ran (a rewrite must install the same one); a long argument (SQL) is not cut at 1200 characters; and
parity_incremental names a library pin the Dagster interpreter does not satisfy."""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import dag_spec as DS  # noqa: E402
import parity_incremental as PI  # noqa: E402
from test_field_report import extract  # noqa: E402

LONG_SQL = "SELECT " + ", ".join(f"col_{i}" for i in range(400)) + " FROM t"

FILES = {
    "dags/shared.py": f'''
        import json
        import os
        from datetime import datetime
        import yaml
        from airflow import DAG
        from airflow.models import Variable
        from airflow.operators.python import PythonOperator


        def alert(context):
            open(os.path.join(Variable.get("alert_dir"), "a"), "a").write(context["ti"].task_id)


        def one():
            return yaml.safe_dump({{"a": 1}})


        def two():
            return Variable.get("body_var")


        with DAG("shared", schedule=None, start_date=datetime(2024, 1, 1), catchup=False, default_args={{"on_failure_callback": alert}}) as dag:
            a = PythonOperator(task_id="a", python_callable=one)
            b = PythonOperator(task_id="b", python_callable=two, op_kwargs={{"sql": {LONG_SQL!r}}})
            a >> b
    ''',
}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("spec4")
    ir = json.loads(extract(tmp, FILES).read_text())
    d = next(x for x in ir["dags"] if x["dag_id"] == "shared")
    info = {"source_roots": ir.get("source_roots"), "source_files": ir.get("source_files"), "package_versions": ir.get("package_versions")}
    s = DS.build(d, None, None, None, ir.get("airflow_version"), info)
    return s, DS.render_md(s), ir


def test_a_callback_shared_by_tasks_is_printed_once(built):
    s, md, _ = built
    assert md.count("def alert(context):") == 1 and "same function and source as on task `a`" in md


def test_a_variable_read_only_in_a_callback_is_marked(built):
    s, md, _ = built
    v = {x["name"]: x for x in s["environment_to_seed"]["variables"]}
    assert v["alert_dir"]["only_through_a_callback"] == ["a", "b"] and v["body_var"]["only_through_a_callback"] == []
    assert "only inside a callback" in md


def test_libraries_the_code_imports_carry_the_version_airflow_ran(built):
    s, md, ir = built
    libs = {x["distribution"].lower(): x["version"] for x in s["libraries"]}
    have = {k.lower(): v for k, v in ir["package_versions"]["packages"].items()}
    assert "pyyaml" in libs and libs["pyyaml"] == have["pyyaml"]
    assert "json" not in {x["module"] for x in s["libraries"]} and "airflow" not in {x["module"] for x in s["libraries"]}
    assert f"`PyYAML=={have['pyyaml']}`" in md or f"`pyyaml=={have['pyyaml']}`" in md.lower()


def test_a_long_sql_argument_is_not_cut_at_1200_characters(built):
    s, md, _ = built
    assert "col_399" in md


def test_parity_names_a_pin_the_interpreter_does_not_satisfy(tmp_path):
    req = tmp_path / "converted_requirements.txt"
    req.write_text("# c\nduckdb==0.0.1\nSQLAlchemy==1.4.54 ; python_version>'3'\nnot-a-pin\n")
    pins = PI.read_pins(req)
    assert pins == {"duckdb": "0.0.1", "SQLAlchemy": "1.4.54"}
    miss = PI.pin_mismatches(pins, sys.executable)
    assert any(m.startswith("duckdb==0.0.1 pinned") for m in miss)
    assert PI.pin_mismatches({}, sys.executable) == []


def test_output_diff_counts_a_table_that_differs_only_by_a_run_timestamp_as_identical_with_a_note(tmp_path):
    import sqlite3
    sys.path.insert(0, str(HERE.parent / "parity"))
    import output_diff as OD
    for side, ts in (("a", "2026-12-08 21:24:50.152517+00:00"), ("b", "2026-12-08 21:24:59.772904+00:00")):
        (tmp_path / side).mkdir()
        c = sqlite3.connect(tmp_path / side / "r.sqlite")
        c.execute("create table w (ds text, loaded text)")
        c.execute("insert into w values ('2026-12-08', ?)", (ts,))
        c.commit()
        c.close()
    c = sqlite3.connect(tmp_path / "b" / "r.sqlite")
    lines, n = OD.diff(str(tmp_path / "a"), str(tmp_path / "b"))
    assert lines == [] and n == 1 and any("identical except run timestamps" in x for x in OD.NOTES)
    c.execute("update w set ds = '2026-12-09'")
    c.commit()
    c.close()
    lines, n = OD.diff(str(tmp_path / "a"), str(tmp_path / "b"))
    assert len(lines) == 1 and "differs" in lines[0]                           # a real difference is still reported


def test_the_kit_spec_carries_libraries_and_project_modules_from_the_ir(tmp_path, built):
    """Item 6 follow-up: eval_common.make_spec (what a cold worker's kit holds) used to build the spec without the IR's package versions and source files; the measured worker then chose `duckdb>=2.0.1`
    although Airflow ran 1.1.3. The kit spec now lists the libraries with Airflow's versions."""
    import eval_common as C
    s, md, ir = built
    (tmp_path / "irs").mkdir()
    (tmp_path / "irs" / "r.2.json").write_text(json.dumps(ir))
    row = {"repo": "r", "airflow": "2", "dag_id": "shared", "file": "shared.py", "key": "r::shared"}
    spec, text = C.make_spec(tmp_path, row)
    assert {x["module"] for x in spec["libraries"]} >= {"yaml"} and "Libraries the code imports" in text


def test_the_harness_profile_environment_sets_real_values_and_replaces_the_placeholders(tmp_path):
    import subprocess
    sys.path.insert(0, str(HERE.parent / "parity"))
    import harness_cfg as H
    prof = {"environment": {"variables": {"report_dir": "{cwd}/reports"}, "connections": {"wh": {"conn_type": "generic", "host": "{cwd}/data/w.duckdb"}}, "dirs": ["reports"]}}
    cfg = H.sandbox_cfg(tmp_path, {"connections": ["wh", "other"], "variables": ["report_dir", "x"]}, profile=prof)
    assert "wh" not in cfg["connections"] and "other" in cfg["connections"] and cfg["variables"] == {"x": "eval-variable"} and cfg["environment"] == prof["environment"]
    code = ("import json, os, sys\nsys.path.insert(0, %r)\nfrom pathlib import Path\nfrom sandbox import Sandbox\n"
            "sb = Sandbox(Path(%r), environment=%r).install()\n"
            "print(json.dumps({'v': os.environ['AIRFLOW_VAR_REPORT_DIR'], 'c': json.loads(os.environ['AIRFLOW_CONN_WH']), 'd': os.path.isdir(os.path.join(sb.cwd, 'reports')), 'cwd': str(sb.cwd)}))\n"
            % (str(HERE.parent / "parity"), str(tmp_path / "sb"), prof["environment"]))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["v"] == out["cwd"] + "/reports" and out["c"]["host"] == out["cwd"] + "/data/w.duckdb" and out["d"]
