"""Fixes made in dagster-io/skills on top of the upstream skill (see PATCHES.md): parity exit status, per-connection Snowflake names,
the project's own interpreter for the rewrite gates, and the project's resources in the parity run."""
import importlib.util
import json
import os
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
    assert sf["resource"] == CN.snowflake_ctor("")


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


# ---- review follow-ups ----------------------------------------------------------------------------------------------------------------------

def test_compare_exits_nonzero_when_the_dagster_results_file_is_missing(tmp_path):
    results = _results(tmp_path, {"d1": _ok()}, {"d1": _ok()})
    (results / "dg_repo.json").unlink()
    assert _compare(results) == 1


def test_compare_exits_nonzero_when_nothing_was_compared(tmp_path):
    results = _results(tmp_path, {"d1": _ok()}, {"d1": _ok()})
    (results / "af_repo.json").unlink()
    assert _compare(results) == 1


def test_every_connection_kind_accepts_the_per_connection_flag():
    for kind, spec in CN.KINDS.items():
        assert CN.env_names(kind, "x", True) == CN.env_names(kind, "x", False) or kind == "snowflake"
        assert (CN.resource_entry(kind, "x", True) is None) == (spec["ctor"] is None)


def _project(tmp_path: Path, files: dict[str, str]) -> Path:
    defs = tmp_path / "src" / "pkg" / "defs"
    defs.mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
    (defs / "__init__.py").write_text("")
    for name, text in files.items():
        (defs / name).parent.mkdir(parents=True, exist_ok=True)
        (defs / name).write_text(text)
    return tmp_path


_NEEDS_CONN = ("import dagster as dg\n\n\n@dg.asset(key=['needs_conn', 't1'], required_resource_keys={'warehouse'})\n"
               "def t1(context):\n    return context.resources.warehouse.name\n")
_CONN = "import dagster as dg\n\n\nclass Conn(dg.ConfigurableResource):\n    name: str\n\n\n"


def _parity_dg(root: Path, script: Path = SCRIPTS / "parity" / "parity_dg.py", env: dict | None = None) -> dict:
    ids, report, out = root / "ids.json", root / "report.json", root / "out.json"
    ids.write_text(json.dumps(["needs_conn"]))
    report.write_text(json.dumps({"dags": {"needs_conn": {"status": "converted", "task_keys": {"t1": "needs_conn/t1"}}}}))
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("PARITY_")} | (env or {})
    r = subprocess.run([sys.executable, str(script), str(root / "src"), str(ids), str(report), str(out)], capture_output=True, text=True, timeout=300, env=clean_env)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(out.read_text())["needs_conn"]


def test_parity_dg_skips_a_definitions_function_that_needs_a_load_context(tmp_path):
    root = _project(tmp_path, {
        "needs_conn.py": _NEEDS_CONN,
        "resources.py": _CONN + "@dg.definitions\ndef resources() -> dg.Definitions:\n    return dg.Definitions(resources={'warehouse': Conn(name='wh')})\n",
        "ctx.py": "import dagster as dg\n\n\n@dg.definitions\ndef from_context(context: dg.ComponentLoadContext) -> dg.Definitions:\n    return dg.Definitions()\n",
    })
    assert _parity_dg(root).get("state") == "success"


def test_parity_dg_supplies_resources_registered_as_components(tmp_path):
    root = _project(tmp_path, {
        "needs_conn.py": _NEEDS_CONN,
        "comp.py": _CONN + "class RegRes(dg.Component, dg.Model, dg.Resolvable):\n    def build_defs(self, context):\n        return dg.Definitions(resources={'warehouse': Conn(name='reg')})\n",
        "registry_resources/defs.yaml": "type: pkg.defs.comp.RegRes\nattributes: {}\n",
    })
    res = _parity_dg(root)
    assert res.get("state") == "success", res
    assert res["tasks"]["t1"]["value"] == "'reg'"


def test_run_dagster_and_parity_dg_share_one_resource_collector():
    assert "project_resources" in (SCRIPTS / "parity" / "run_dagster.py").read_text()
    assert "project_resources" in (SCRIPTS / "parity" / "parity_dg.py").read_text()


def test_parity_dg_does_not_swallow_an_invariant_error_from_a_no_context_function(tmp_path):
    root = _project(tmp_path, {
        "needs_conn.py": _NEEDS_CONN,
        "resources.py": "import dagster as dg\n\n\n@dg.definitions\ndef resources() -> dg.Definitions:\n    raise dg.DagsterInvariantViolationError('bad resource config')\n",
    })
    assert "bad resource config" in _parity_dg(root)["error"]


def test_parity_dg_does_not_put_the_harness_folder_ahead_of_project_packages(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN, "environment.py": "VALUE = 'project'\n"})
    (root / "src" / "pkg" / "defs" / "resources.py").write_text(
        _CONN + "import importlib\nassert importlib.import_module('environment').VALUE == 'project'\n"
        "@dg.definitions\ndef resources() -> dg.Definitions:\n    return dg.Definitions(resources={'warehouse': Conn(name='wh')})\n")
    (root / "src" / "environment.py").write_text("VALUE = 'project'\n")
    assert _parity_dg(root).get("state") == "success"


def test_compare_ignores_a_results_file_from_another_run(tmp_path):
    results = _results(tmp_path, {"d1": _ok()}, {"d1": _ok()})
    (results / "af_old.json").write_text("{}")
    assert _compare(results) == 0


def _project_resources_module():
    spec = importlib.util.spec_from_file_location("_project_resources_under_test", SCRIPTS / "parity" / "project_resources.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_registry_project_root_is_the_nearest_project_folder(tmp_path):
    defs = tmp_path / "src" / "pkg" / "defs"
    defs.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("")
    assert _project_resources_module()._project_root(defs) == tmp_path


def test_registry_project_root_falls_back_to_the_folder_above_src(tmp_path, monkeypatch):
    defs = tmp_path / "src" / "pkg" / "defs"
    defs.mkdir(parents=True)
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    assert _project_resources_module()._project_root(defs) == tmp_path


def test_parity_dg_with_an_environment_does_not_shadow_project_modules(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN})
    (root / "src" / "environment.py").write_text("VALUE = 'project'\n")
    (root / "src" / "pkg" / "defs" / "resources.py").write_text(
        _CONN + "import environment\nassert environment.VALUE == 'project'\n"
        "@dg.definitions\ndef resources() -> dg.Definitions:\n    return dg.Definitions(resources={'warehouse': Conn(name='wh')})\n")
    env = {"PARITY_ENVIRONMENT": json.dumps({"variables": {"K": "v"}, "connections": {}, "dirs": [], "data": str(tmp_path / "data")})}
    assert _parity_dg(root, env=env).get("state") == "success"


def test_registry_project_root_prefers_the_nearest_project_folder(tmp_path):
    defs = tmp_path / "src" / "pkg" / "defs"
    defs.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "src" / "pyproject.toml").write_text("")
    assert _project_resources_module()._project_root(defs) == tmp_path / "src"


def test_parity_dg_reports_a_missing_harness_file_without_blaming_the_project(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN})
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "parity_dg.py").write_text((SCRIPTS / "parity" / "parity_dg.py").read_text())
    error = _parity_dg(root, harness / "parity_dg.py")["error"]
    assert "parity harness" in error and "missing harness file project_resources.py" in error


def test_parity_dg_reports_a_missing_environment_file_per_dag(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN})
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "parity_dg.py").write_text((SCRIPTS / "parity" / "parity_dg.py").read_text())
    (harness / "project_resources.py").write_text((SCRIPTS / "parity" / "project_resources.py").read_text())
    env = {"PARITY_ENVIRONMENT": json.dumps({"variables": {}, "connections": {}, "dirs": [], "data": str(tmp_path / "data")})}
    error = _parity_dg(root, harness / "parity_dg.py", env)["error"]
    assert "parity harness" in error and "environment.py" in error


def test_parity_dg_reports_a_bad_environment_value_per_dag(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN})
    for value, exception in (("not json", "JSONDecodeError"), ("[]", "AttributeError"), (json.dumps({"connections": {}}), "KeyError")):
        error = _parity_dg(root, env={"PARITY_ENVIRONMENT": value})["error"]
        assert error.startswith("the parity environment (PARITY_ENVIRONMENT) could not be applied: " + exception), error


def test_parity_dg_keeps_a_long_project_load_error_whole(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN, "resources.py": "import dagster as dg\n\n\n@dg.definitions\ndef r() -> dg.Definitions:\n    raise RuntimeError('" + "x" * 150 + "END_OF_CAUSE')\n"})
    root_error = _parity_dg(root)["error"]
    assert root_error.endswith("END_OF_CAUSE"), root_error


def test_parity_dg_keeps_a_long_import_error_whole(tmp_path):
    root = _project(tmp_path, {"needs_conn.py": _NEEDS_CONN, "resources.py": "import dagster as dg\n\nraise RuntimeError('" + "x" * 280 + "END_OF_CAUSE')\n\n\n@dg.definitions\ndef r() -> dg.Definitions:\n    return dg.Definitions()\n"})
    error = _parity_dg(root)["error"]
    assert "defs/resources.py" in error and error.endswith("END_OF_CAUSE"), error
