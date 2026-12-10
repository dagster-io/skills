"""Fixes made in dagster-io/skills on top of the upstream skill (see PATCHES.md): parity exit status, per-connection Snowflake names,
the project's own interpreter for the rewrite gates, and the project's resources in the parity run."""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))
import connections as CN  # noqa: E402
import connections_to_resources as CR  # noqa: E402
import rewrite_project as RPJ  # noqa: E402


# ---- parity/compare.py exits nonzero when a DAG differs, failed on both sides, or was not compared --------------------------------------

def _results(tmp_path: Path, af: dict, dg: dict) -> Path:
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"dags": {"d1": {"status": "converted", "task_keys": {"t1": "d1/t1"}}}}))
    (tmp_path / "reports.json").write_text(json.dumps({"repo": str(report)}))
    (tmp_path / "af_repo.json").write_text(json.dumps(af))
    (tmp_path / "dg_repo.json").write_text(json.dumps(dg))
    return tmp_path


def _compare(results: Path) -> int:
    return subprocess.run([sys.executable, str(SCRIPTS / "parity" / "compare.py"), str(results)], capture_output=True, text=True).returncode


def _ok(state: str = "success", value: str = "1") -> dict:
    return {"state": state, "tasks": {"t1": {"state": state, "value": value}}}


def test_compare_exits_zero_when_identical(tmp_path):
    assert _compare(_results(tmp_path, {"d1": _ok()}, {"d1": _ok()})) == 0


def test_compare_exits_nonzero_when_values_differ(tmp_path):
    assert _compare(_results(tmp_path, {"d1": _ok(value="1")}, {"d1": _ok(value="2")})) == 1


def test_compare_exits_nonzero_when_both_sides_fail(tmp_path):
    assert _compare(_results(tmp_path, {"d1": _ok("failed")}, {"d1": _ok("failed")})) == 1


def test_compare_exits_nonzero_when_a_side_errors(tmp_path):
    assert _compare(_results(tmp_path, {"d1": _ok()}, {"d1": {"error": "boom"}})) == 1


# ---- Snowflake: one connection keeps the shared names, two or more get their own ---------------------------------------------------------

def test_single_snowflake_connection_keeps_shared_names():
    rows = CR.build([("snowflake_default", "snowflake"), ("aws_default", "aws")])["connections"]
    sf = next(r for r in rows if r["kind"] == "snowflake")
    assert sf["env"] == ["SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"]
    assert sf["resource"] == CN.SNOWFLAKE_CTOR


def test_two_snowflake_connections_get_their_own_names():
    rows = CR.build([("sf_finance", "snowflake"), ("sf-marketing", "snowflake")])["connections"]
    env = {r["conn_id"]: r["env"] for r in rows}
    assert env["sf_finance"] == ["SF_FINANCE_SNOWFLAKE_ACCOUNT", "SF_FINANCE_SNOWFLAKE_USER", "SF_FINANCE_SNOWFLAKE_PASSWORD"]
    assert env["sf-marketing"] == ["SF_MARKETING_SNOWFLAKE_ACCOUNT", "SF_MARKETING_SNOWFLAKE_USER", "SF_MARKETING_SNOWFLAKE_PASSWORD"]
    resources = {r["conn_id"]: r["resource"] for r in rows}
    assert "SF_FINANCE_SNOWFLAKE_ACCOUNT" in resources["sf_finance"] and "SF_MARKETING_SNOWFLAKE_ACCOUNT" in resources["sf-marketing"]


# ---- the rewrite gates run with the project's own interpreter when it has what the check needs --------------------------------------------

def test_project_python_falls_back_without_a_project_venv(tmp_path):
    assert RPJ.project_python(tmp_path) == sys.executable


def test_project_python_prefers_the_project_venv(tmp_path):
    venv = tmp_path / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(venv)], check=True)
    py = RPJ.project_python(tmp_path, needs=("json",))
    assert Path(py).parent.parent == venv


def test_project_python_skips_a_venv_missing_a_needed_module(tmp_path):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / ".venv")], check=True)
    assert RPJ.project_python(tmp_path, needs=("a_module_that_does_not_exist_xyz",)) == sys.executable


# ---- parity/parity_dg.py gives the assets the resources from defs/resources.py ------------------------------------------------------------

def test_parity_dg_supplies_project_resources(tmp_path):
    defs = tmp_path / "src" / "pkg" / "defs"
    defs.mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
    (defs / "__init__.py").write_text("")
    (defs / "resources.py").write_text(
        "import dagster as dg\n\n\nclass Conn(dg.ConfigurableResource):\n    name: str\n\n\n"
        "@dg.definitions\ndef resources() -> dg.Definitions:\n    return dg.Definitions(resources={'warehouse': Conn(name='wh')})\n")
    (defs / "needs_conn.py").write_text(
        "import dagster as dg\n\n\n@dg.asset(key=['needs_conn', 't1'], required_resource_keys={'warehouse'})\n"
        "def t1(context):\n    return context.resources.warehouse.name\n")
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps(["needs_conn"]))
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"dags": {"needs_conn": {"status": "converted", "task_keys": {"t1": "needs_conn/t1"}}}}))
    out = tmp_path / "out.json"
    r = subprocess.run([sys.executable, str(SCRIPTS / "parity" / "parity_dg.py"), str(tmp_path / "src"), str(ids), str(report), str(out)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    res = json.loads(out.read_text())["needs_conn"]
    assert res.get("state") == "success", res
    assert res["tasks"]["t1"] == {"state": "success", "value": "'wh'"}
