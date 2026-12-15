"""`--output components` carries what the Python output carries (owners, DAG tags, description) on every registry component that has the field, and only there (sixth pass).
The fields come from the registry's own schema.json (0.10.210): a component without a field gets nothing, and the gap is a row in reference/component-wishlist-open.md."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import convert_ir as C  # noqa: E402
from test_convert_ir import dag, fn, task  # noqa: E402
from test_registry_resources import _convert, _load, _reg207_pkg  # noqa: E402,F401
from test_converter_pass9 import _docs, _reg_env  # noqa: E402

COMPONENT_DIRS = {"ShellCommandAssetComponent": "shell_command_asset", "PythonCallableAssetComponent": "python_callable_asset", "WaitUntilAssetComponent": "wait_until_asset",
                  "K8sJobAssetComponent": "k8s_job_asset", "DockerContainerAssetComponent": "docker_container_asset", "SodaCheckComponent": "soda_check", "CronScheduleComponent": "cron_schedule"}


def _schema_attrs(comp):
    root = _reg207_pkg()
    f = next(root.rglob(f"{COMPONENT_DIRS[comp]}/schema.json"))
    return set(json.loads(f.read_text())["attributes"])


def test_the_pinned_field_table_equals_what_each_registry_schema_declares():
    """a component that gains owners / asset_tags / description in a later release shows up here as a failure to update the table (and the wishlist row)."""
    if _reg207_pkg() is None:
        pytest.skip("registry is not installed")
    for comp, fields in C.COMPONENT_META_FIELDS.items():
        assert fields == _schema_attrs(comp) & {"owners", "asset_tags", "description"}, comp
    assert set(C.COMPONENT_META_FIELDS) == set(COMPONENT_DIRS)


def test_component_meta_attrs_emits_only_what_the_component_has():
    d = dag([], kind="once")
    d.update(tags=["finance", "bad tag!"], description="Nightly load")
    t = task("a", "BashOperator", owner="data-eng", template_fields={"bash_command": "true"})
    want = {"owners": ["team:data-eng"], "asset_tags": {"finance": "", "bad_tag": ""}, "description": "Nightly load"}
    assert C.component_meta_attrs("ShellCommandAssetComponent", d, t) == want
    assert C.component_meta_attrs("K8sJobAssetComponent", d, t) == {"owners": want["owners"], "asset_tags": want["asset_tags"]}        # no description attribute
    for none in ("DockerContainerAssetComponent", "SodaCheckComponent", "CronScheduleComponent", "SomethingElse"):
        assert C.component_meta_attrs(none, d, t) == {}
    assert C.component_meta_attrs("ShellCommandAssetComponent", dag([], kind="once"), task("b", "BashOperator", owner="airflow")) == {}     # nothing to say: nothing emitted


def _ir():
    d = dag([task("sh", "BashOperator", owner="data-eng,ops@example.com", template_fields={"bash_command": "echo hi"}, doc_md="Say hi"),
             task("py", "PythonOperator", up=["sh"], owner="data-eng", callable=fn("step_a"), op_args=[], op_kwargs={}),
             task("wait", "BashSensor", up=["py"], owner="data-eng", template_fields={"bash_command": "true"}, args={"retry_exit_code": 1},
                  sensor={"poke_interval": 5, "timeout": 60, "mode": "poke", "soft_fail": False, "exponential_backoff": False, "silent_fail": False, "never_fail": False})], kind="once")
    d.update(tags=["finance", "nightly"], description="Nightly load")
    return {"airflow_version": "x", "dags": [d]}


def test_components_output_carries_owners_tags_and_description_and_the_real_loader_accepts_them(tmp_path):
    _reg_env()
    rep = _convert(tmp_path, _ir(), "pkg_meta")["dags"]["d1"]
    assert rep["output"] == "components", rep
    docs = _docs(tmp_path, "pkg_meta")
    by = {d["attributes"].get("asset_name") or d["attributes"].get("asset_key"): d for d in docs if "Schedule" not in d["type"]}
    sh, py, wait = by["d1__sh"], by["d1/py" if "d1/py" in by else "d1__py"], by["d1__wait"]
    assert sh["attributes"]["owners"] == ["team:data-eng", "ops@example.com"] and sh["attributes"]["description"] == "Say hi" and sh["attributes"]["asset_tags"] == {"finance": "", "nightly": ""}
    assert py["attributes"]["owners"] == ["team:data-eng"] and py["attributes"]["description"] == "Nightly load" and py["attributes"]["asset_tags"] == {"finance": "", "nightly": ""}
    assert wait["attributes"]["owners"] == ["team:data-eng"] and wait["attributes"]["description"] == "Nightly load"
    defs = _load(tmp_path, "pkg_meta")                                   # the registry's own component classes validate every attribute (an invented field fails here)
    specs = {a.key.to_user_string(): a for ad in defs.assets for a in ad.specs}
    s = specs["d1__sh"] if "d1__sh" in specs else next(v for k, v in specs.items() if k.endswith("sh"))
    assert set(s.owners) == {"team:data-eng", "ops@example.com"} and s.description == "Say hi" and "finance" in s.tags and "nightly" in s.tags


def test_the_generated_components_project_loads_with_dg_list_defs(tmp_path):
    _reg_env()
    import rewrite_project as RPJ
    proj = tmp_path / "proj"
    shutil.copytree(HERE / "fixtures_component_project" / "rw_comp_demo", proj)
    pkg_dir = proj / "src" / "rw_comp_demo"
    shutil.rmtree(pkg_dir / "defs")
    (pkg_dir / "defs").mkdir()
    (pkg_dir / "defs" / "__init__.py").touch()
    (tmp_path / "ir.json").write_text(json.dumps(_ir()))
    subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(tmp_path / "ir.json"), "--out-dir", str(pkg_dir / "defs"), "--report", str(tmp_path / "r.json"), "--output", "components"],
                   check=True, capture_output=True)
    lst = RPJ.dg_list_defs(proj)
    if lst is None:
        pytest.skip("dg is not available here")
    keys = {a["asset_key"]: a for a in lst["assets"]}
    assert set(keys) == {"d1__sh", "d1__py", "d1__wait"}, sorted(keys)
    sh = keys["d1__sh"]                                                       # what `dg list defs --json` reports of the generated component
    assert sh["owners"] == [{"team": "data-eng"}, {"email": "ops@example.com"}] and sh["description"] == "Say hi"
    assert {t["key"] for t in sh["tags"]} == {"finance", "nightly"}
