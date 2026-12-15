"""Tests for the second-pool work: the baseline classifier does not depend on how much of the log is kept, the verdict snapshot records caveat text (declared change, swapped caveat, strict but caveated), and the
harness features that recover DAGs for the second pool. Pure functions and small synthetic fixtures: no Airflow, no Dagster."""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "parity"))
sys.path.insert(0, str(HERE))
import behavior_compare as B  # noqa: E402
import eval_behavior as EB  # noqa: E402
import eval_report as R  # noqa: E402
import verdict_snapshot as V  # noqa: E402
from test_eval_burndown import run_cli, snapshot_of, write_behavior, write_conv  # noqa: E402
from test_eval_harness import af  # noqa: E402


# ---- the classifier reads the failure, not a window of the log ------------------------------------------------------------------------------------------
FAIL = "FileNotFoundError: [Errno 2] No such file or directory: '/foo/volume_mount_test.txt'"


def class_for(log: str):
    a1 = af("failed", {"t": {"state": "failed"}}, errors=[EB.process_output_error(log)])
    return B.baseline_class(a1, None, {"tasks": [{"task_id": "t", "operator": "BashOperator"}]})[0]


def test_the_same_failure_gets_the_same_class_whatever_the_tail_length():
    head = "2026-01-01 start\n" + FAIL + "\n"
    classes = {class_for(head + "x" * n + "\n" + "tail line\n" * (n % 7)) for n in (0, 4, 1000, 2490, 2500, 2504, 9000, 50000)}
    assert len(classes) == 1


def test_a_very_long_log_keeps_its_head_and_tail_so_the_failure_is_seen_when_it_is_in_either():
    long = "z" * (EB.PROCESS_OUTPUT_CAP * 2)
    assert FAIL in EB.process_output_error(FAIL + "\n" + long) and FAIL in EB.process_output_error(long + "\n" + FAIL)


# ---- the snapshot records caveat text ------------------------------------------------------------------------------------------------------------------
def cv(kind, task, reason):
    return {"kind": kind, "task": task, "reason": reason}


VENV = "virtualenv task runs in the project environment (requirements are not installed)"


def test_save_records_a_digest_and_head_of_each_caveat_and_marks_declared_ones(tmp_path):
    snap = snapshot_of(tmp_path, {"a": ("equivalent", False)}, {"a": {"status": "converted", "caveats": [cv("degraded", "t", VENV), cv("degraded", "", "DAG-level callbacks ['on_failure_callback'] were not converted")]}})
    t = json.loads(snap.read_text())["dags"]["r::a"]["converter"]["texts"]
    assert len(t) == 2 and {x["declared"] for x in t} == {True, False} and sum(x["callbacks"] for x in t) == 1 and all(len(x["h"]) == 10 for x in t)


def test_a_new_declared_virtualenv_caveat_is_a_declared_change_not_a_regression(tmp_path, capsys):
    snap = snapshot_of(tmp_path, {"a": ("equivalent", False)}, {"a": {"status": "converted", "caveats": []}})
    write_behavior(tmp_path / "now", "s", "a", "equivalent")
    write_conv(tmp_path / "convnow", "r", {"a": {"status": "converted", "caveats": [cv("degraded", "t", VENV)]}})
    code = run_cli("check", tmp_path / "now", "--conv-dir", tmp_path / "convnow", "--snapshot", snap)
    text = capsys.readouterr().out
    assert code == 0 and "declared change" in text and "r::a: declared change" in text and "REGRESSIONS: 0" in text


def test_a_new_undeclared_caveat_is_still_a_regression(tmp_path, capsys):
    snap = snapshot_of(tmp_path, {"a": ("equivalent", False)}, {"a": {"status": "converted", "caveats": []}})
    write_behavior(tmp_path / "now", "s", "a", "equivalent")
    write_conv(tmp_path / "convnow", "r", {"a": {"status": "converted", "caveats": [cv("degraded", "t", "something else was dropped")]}})
    assert run_cli("check", tmp_path / "now", "--conv-dir", tmp_path / "convnow", "--snapshot", snap) == 1
    assert "caveats 0 -> 1" in capsys.readouterr().out


def test_a_swapped_caveat_with_the_same_count_is_visible(tmp_path, capsys):
    snap = snapshot_of(tmp_path, {"a": ("equivalent", False)}, {"a": {"status": "converted", "caveats": [cv("degraded", "t", "first reason")]}})
    write_behavior(tmp_path / "now", "s", "a", "equivalent")
    write_conv(tmp_path / "convnow", "r", {"a": {"status": "converted", "caveats": [cv("degraded", "t", "a different reason")]}})
    run_cli("check", tmp_path / "now", "--conv-dir", tmp_path / "convnow", "--snapshot", snap)
    text = capsys.readouterr().out
    assert "swapped caveat" in text and "r::a: caveat swapped (same count 1)" in text and "first reason" in text and "a different reason" in text


def test_strict_but_caveated_is_its_own_group_and_marks_dropped_callbacks(tmp_path, capsys):
    snap = snapshot_of(tmp_path, {"a": ("equivalent", False), "b": ("equivalent", False), "c": ("different", False)},
                       {"a": {"status": "converted", "caveats": [cv("degraded", "", "DAG-level callbacks ['on_failure_callback'] were not converted")]}, "b": {"status": "converted", "caveats": [cv("degraded", "t", "pool dropped")]},
                        "c": {"status": "converted", "caveats": [cv("degraded", "t", "x")]}})
    for n, v in (("a", "equivalent"), ("b", "equivalent"), ("c", "different")):
        write_behavior(tmp_path / "now", "s", n, v)
    run_cli("check", tmp_path / "now", "--conv-dir", tmp_path / "convbase", "--snapshot", snap)
    text = capsys.readouterr().out
    assert "strict but caveated" in text and ": 2, of which 1 drop callbacks" in text and "r::a: degraded (dag)" in text and "[drops callbacks]" in text and "r::c" not in text.split("strict but caveated")[1]


def test_the_report_has_a_strict_but_caveated_group():
    mk = lambda d, cav: {"dag_id": d, "baseline_failed": False, "verdicts": {"converter": "equivalent"}, "behavior": {"converter_caveats": cav, "routes": {"converter": {"rollup": {"thin": False}}}}}      # noqa: E731
    recs = [mk("a", [cv("degraded", "", "DAG-level callbacks ['x'] were not converted")]), mk("b", []), mk("c", [cv("degraded", "t", "pool")])]
    text = "\n".join(R.strict_caveated_lines(recs))
    assert "strict but caveated (2 DAGs, 1 drop callbacks)" in text and "| `a` | substantive | yes |" in text and "`b`" not in text


# ---- the per-DAG harness profile (second-pool recoveries): every option is off unless named ------------------------------------------------------------
import pytest  # noqa: E402
from harness_cfg import load_profile, sandbox_cfg  # noqa: E402
from sandbox import Sandbox  # noqa: E402


def test_a_profile_entry_overrides_the_defaults_and_unknown_options_are_refused(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"*": {"retry_cap": True, "seed_dirs": ["include"]}, "r::a": {"seed_dirs": ["data"], "run_conf": {"x": 1}}}))
    assert load_profile(f, "r::a") == {"retry_cap": True, "seed_dirs": ["data"], "run_conf": {"x": 1}}
    assert load_profile(f, "r::other") == {"retry_cap": True, "seed_dirs": ["include"]}
    assert load_profile(None, "r::a") == {} and load_profile(tmp_path / "missing.json", "r::a") == {}
    f.write_text(json.dumps({"r::a": {"retries": 1}}))
    with pytest.raises(ValueError):
        load_profile(f, "r::a")


def test_without_a_profile_the_sandbox_config_is_what_it_was(tmp_path):
    spec = {"connections": ["sqlite_default", "pg"], "variables": ["v"]}
    cfg = sandbox_cfg(tmp_path, spec, None, {"a": "b"}, None)
    assert set(cfg) == {"trace", "root", "connections", "variables", "sleep_cap", "seed"}
    assert cfg["connections"]["pg"].startswith("generic://")


def test_a_profile_remaps_connections_to_sqlite_and_adds_shapes_plugins_and_pythonpath(tmp_path):
    prof = {"sqlite_conns": ["pg"], "http_shapes": {"astros": {"number": 3}}, "plugins": "plugins", "pythonpath": ["dags"]}
    cfg = sandbox_cfg(tmp_path / "sb", {"connections": ["pg"]}, None, None, None, prof, tmp_path / "repo")
    assert cfg["connections"]["pg"].startswith("sqlite:///") and cfg["http_shapes"] == {"astros": {"number": 3}}
    assert cfg["plugins"] == str(tmp_path / "repo" / "plugins") and cfg["pythonpath"] == [str(tmp_path / "repo" / "dags"), str(tmp_path / "repo" / "plugins")]


def test_the_http_stand_in_answers_a_matching_url_with_the_real_shape_and_others_with_ok(tmp_path):
    sb = Sandbox(tmp_path, http_shapes={"open-notify.org/astros": {"number": 3, "people": []}})
    assert json.loads(sb._shape("http://api.open-notify.org/astros.json")) == {"number": 3, "people": []}
    assert json.loads(sb._shape("http://elsewhere.test/x")) == {"ok": True}


def test_a_sandbox_with_a_plugins_folder_sets_airflows_plugins_path(tmp_path):
    code = ("import sys, os; sys.path.insert(0, %r); from sandbox import Sandbox; "
            "Sandbox(%r, plugins=%r, moto=False).install(); print(os.environ.get('AIRFLOW__CORE__PLUGINS_FOLDER'))") % (str(SCRIPTS / "parity"), str(tmp_path / "sb"), str(tmp_path / "plug"))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)           # the sandbox changes the process (cwd, HOME, patches): its own process
    assert out.stdout.strip() == str(tmp_path / "plug"), out.stderr


def test_seed_dirs_copy_the_folder_whole_but_not_caches(tmp_path):
    root = tmp_path / "repo"
    (root / "include" / "sub").mkdir(parents=True)
    (root / "include" / "a.csv").write_text("x")
    (root / "include" / "sub" / "b.sql").write_text("y")
    (root / "include" / "__pycache__").mkdir()
    (root / "include" / "__pycache__" / "z.pyc").write_text("z")
    (root / "dags").mkdir()
    dag = root / "dags" / "d.py"
    dag.write_text("from airflow import DAG\n")
    plain = EB.seed_for(dag, root)
    seeded = EB.seed_for(dag, root, {"seed_dirs": ["include", "missing"]})
    assert set(seeded) - set(plain) == {"include/a.csv", "include/sub/b.sql"}


MOTO_PY = Path(os.environ.get("EVAL_MOTO_PYTHON", Path.home() / "airflow-eval-scratch/venvs/moto/bin/python"))


@pytest.mark.skipif(not MOTO_PY.exists(), reason="needs a Python with moto[server] (EVAL_MOTO_PYTHON)")
def test_a_moto_server_sandbox_serves_buckets_to_boto3_and_snapshots_them(tmp_path):
    code = ("import sys; sys.path.insert(0, %r); from sandbox import Sandbox; sb = Sandbox(%r, moto_server=%r, s3_buckets=['bucket-one']).install(); "
            "import boto3; c = boto3.client('s3'); c.put_object(Bucket='bucket-one', Key='x/y.txt', Body=b'hi'); print(sb.snapshot()['s3']); sb.stop()") % (str(SCRIPTS / "parity"), str(tmp_path / "sb"), str(MOTO_PY))
    out = subprocess.run([str(MOTO_PY), "-c", code], capture_output=True, text=True, timeout=120)
    assert "bucket-one/x/y.txt" in out.stdout, out.stderr[-500:]
