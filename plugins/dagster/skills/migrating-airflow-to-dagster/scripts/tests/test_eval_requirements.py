"""The behavior harness installs a converted project's requirements into a per-set overlay (the shared Dagster venv is not mutated), and a missing package is an environment note, not a converter failure.
`run_group` is replaced by a recorder: nothing is installed."""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "parity"))
import eval_behavior as EB  # noqa: E402

REQS = ["pymongo>=4", "psycopg2-binary"]


def fake_run_group(monkeypatch, probe_rc=1, install_rc=0, timeout=False):
    calls = []

    def rg(cmd, timeout_s, env=None, cwd=None):
        calls.append(cmd)
        if "-c" in cmd:
            return subprocess.CompletedProcess(cmd, probe_rc, "", "")
        if timeout:
            raise subprocess.TimeoutExpired(cmd, timeout_s)
        return subprocess.CompletedProcess(cmd, install_rc, "", "no matching distribution" if install_rc else "")
    monkeypatch.setattr(EB.C, "run_group", rg)
    return calls


def test_requirement_lines_read_the_file_and_narrow_to_the_dag(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "converted_requirements.txt").write_text("pymongo>=4\npsycopg2-binary\nother==1\n")
    assert EB.requirement_lines(tmp_path) == ["other==1", "psycopg2-binary", "pymongo>=4"]
    assert EB.requirement_lines(tmp_path, {"requirements": ["PyMongo>=4"]}) == ["pymongo>=4"]
    assert EB.requirement_lines(tmp_path / "nope") == []


def test_installs_into_an_overlay_once_per_requirement_set(tmp_path, monkeypatch):
    calls = fake_run_group(monkeypatch)
    r = EB.install_requirements("/v/python", REQS, offline=False, root=tmp_path)
    assert r["status"] == "installed" and Path(r["overlay"]).parent == tmp_path
    install = [c for c in calls if "-c" not in c][0]
    assert "--target" in install and str(Path(r["overlay"]) / "site") in install        # never the shared venv
    again = EB.install_requirements("/v/python", list(reversed(REQS)), offline=False, root=tmp_path)
    assert again["status"] == "cached" and again["overlay"] == r["overlay"]
    assert len([c for c in calls if "-c" not in c]) == 1


def test_satisfied_offline_failed_and_timeout(tmp_path, monkeypatch):
    fake_run_group(monkeypatch, probe_rc=0)
    assert EB.install_requirements("/v/python", REQS, root=tmp_path)["status"] == "satisfied"
    fake_run_group(monkeypatch)
    off = EB.install_requirements("/v/python", REQS, offline=True, root=tmp_path)
    assert off["status"] == "offline" and off["overlay"] is None
    fake_run_group(monkeypatch, install_rc=1)
    bad = EB.install_requirements("/v/python", REQS, offline=False, root=tmp_path)
    assert bad["status"] == "failed" and "no matching" in bad["detail"] and not (tmp_path / "x").exists()
    fake_run_group(monkeypatch, timeout=True)
    assert EB.install_requirements("/v/python", REQS, offline=False, root=tmp_path / "t")["status"] == "timeout"
    assert EB.install_requirements("/v/python", [], root=tmp_path)["status"] == "none"


def test_missing_module_maps_to_requirement():
    assert EB.missing_module("ModuleNotFoundError: No module named 'psycopg2'", REQS) == "psycopg2-binary"
    assert EB.missing_module("No module named 'bson.son'", REQS) == "pymongo>=4"
    assert EB.missing_module("No module named 'other'", REQS) is None


def test_assess_records_environment_and_reports_missing_package_as_environment_note(tmp_path):
    (tmp_path / "converter.log").write_text("Traceback\nModuleNotFoundError: No module named 'pymongo'\n")
    env = {"status": "failed", "requirements": REQS, "overlay": None, "detail": "no matching distribution"}
    res = EB.assess(tmp_path, {"tasks": []}, "d", {"status": "converted"}, tmp_path, ["converter"], {}, {}, 1.0, environment=env)
    route = res["routes"]["converter"]
    assert route["rollup"]["verdict"] == "not-comparable" and route["rollup"]["why"].startswith("environment:")
    assert "pymongo" in route["environment_note"]
    saved = json.loads((tmp_path / "behavior.json").read_text())
    assert saved["environment"]["converter_requirements"]["status"] == "failed"
