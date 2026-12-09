"""The five stage-2a worker defects (rw-trace re-score): each DAG's real spec must inject the pattern that covers it, and the pattern's code is run on Dagster here.
Specs come from the stage-2a kit (EVAL_STAGE2A_DIR, default ~/airflow-eval-scratch/stage2a); those tests skip when it is absent. The pattern-behaviour tests need only dagster."""
import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

SK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SK / "scripts"))
import rewrite_patterns as rp  # noqa: E402

PAT = SK / "reference" / "rewrite-patterns"
KIT = Path(os.environ.get("EVAL_STAGE2A_DIR", Path.home() / "airflow-eval-scratch" / "stage2a"))
EXPECT = {                                                                   # dag -> patterns its spec must show
    "2_4_example_toy_dag_map_function": {"mapped_tasks", "mapped_skip"},
    "pool_example": {"mapped_tasks", "pools"},
    "task_group_mapping_and_pulling_usecase": {"mapped_tasks", "task_groups"},
    "example_short_circuit_decorator": {"short_circuit", "trigger_rules"},
    "example_bash_decorator": {"skip", "trigger_rules"},
}


@pytest.fixture(autouse=True)
def _restore_logging():
    """several tests silence logging with `logging.disable(CRITICAL)`; that is process-wide, so put it back after each test (otherwise log-capture assertions in tests that run later, such as the Pipes log test, find no logs)"""
    yield
    logging.disable(logging.NOTSET)


def load(name):
    spec = importlib.util.spec_from_file_location(f"defect_{name}", PAT / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("dag", sorted(EXPECT))
def test_each_defect_dags_spec_injects_its_patterns(dag):
    p = KIT / dag / "spec.json"
    if not p.exists():
        pytest.skip("stage-2a kit not present")
    spec = json.loads(p.read_text())
    names = set(rp.detect(spec))
    assert EXPECT[dag] <= names, (dag, names)
    text = rp.render(rp.detect(spec))
    for n in EXPECT[dag]:
        assert f"# {n}.py (tested)" in text


def test_mapped_group_is_detected_from_the_pull_and_the_tag_not_only_is_mapped():
    spec = {"tags": ["dynamic_task_mapping"], "tasks": [{"task_id": "g.t", "operator": "_PythonDecoratedOperator", "group": "g", "is_mapped": False, "expand": None}]}
    assert "mapped_tasks" in rp.detect(spec)
    spec = {"tags": [], "tasks": [{"task_id": "p", "operator": "_PythonDecoratedOperator", "callable": {"source": 'ti.xcom_pull(task_ids=["g.t"], map_indexes=1)'}}]}
    assert "mapped_tasks" in rp.detect(spec)
    assert "mapped_tasks" not in rp.detect({"tags": ["etl"], "tasks": [{"task_id": "p", "operator": "BashOperator"}]})


def test_a_skip_in_a_map_function_selects_mapped_skip_and_flags_skip_branch():
    spec = {"tasks": [{"task_id": "m", "operator": "_PythonDecoratedOperator", "is_mapped": True, "expand": {"args": {"s": {"callables": [{"source": "raise AirflowSkipException('x')"}]}}}}]}
    names = rp.detect(spec)
    assert "mapped_skip" in names and "skip" not in names
    assert {"skip/branch", "mapped tasks"} <= set(rp.flagged(spec))


def test_mapped_skip_drops_skipped_items_in_index_order_and_skips_the_collector_when_all_skip():
    dg = pytest.importorskip("dagster")
    logging.disable(logging.CRITICAL)
    m = load("mapped_skip")
    r = dg.materialize([m.mapped_with_skips], raise_on_error=False)
    assert r.success and r.asset_value(dg.AssetKey("mapped_with_skips")) == ["Say hi!", "Say hola!", "Say hey!"]
    m.ITEMS["v"] = ["skip_a", "skip_b"]
    r = dg.materialize([m.mapped_with_skips], raise_on_error=False)
    skipped = {e.step_key for e in r.all_events if e.event_type_value == "STEP_SKIPPED"}
    assert r.success and not list(r.get_asset_materialization_events()) and "mapped_with_skips.collect_ordered" in skipped


def test_mapped_group_collects_in_item_order_so_a_map_index_pull_is_an_index():
    dg = pytest.importorskip("dagster")
    logging.disable(logging.CRITICAL)
    m = load("mapped_tasks")
    m.ITEMS["groups"] = ["US", "CH"]
    r = dg.materialize([m.mapped_group], raise_on_error=False)
    assert r.success and r.asset_value(dg.AssetKey("mapped_group"))[1] == "extracted-CH"


def test_short_circuit_factory_calls_the_callable_once_per_gate_and_skips_only_the_false_one():
    dg = pytest.importorskip("dagster")
    logging.disable(logging.CRITICAL)
    m = load("short_circuit")
    m.CALLS.clear()
    r = dg.materialize([m.gate_true, m.gate_false, m.after_true, m.after_false], raise_on_error=False)
    mat = {e.asset_key.to_user_string() for e in r.get_asset_materialization_events()}
    skipped = {e.step_key for e in r.all_events if e.event_type_value == "STEP_SKIPPED"}
    assert r.success and sorted(m.CALLS) == [False, True]
    assert {"cond_true", "cond_false", "cond_true_go", "after_true"} == mat and skipped == {"after_false"}


def test_all_done_tail_runs_below_a_skipped_upstream_keeping_its_edges():
    dg = pytest.importorskip("dagster")
    logging.disable(logging.CRITICAL)
    m = load("trigger_rules")
    m.SKIPS["v"] = True
    r = dg.materialize([m.may_skip, m.plain_upstream, m.all_done_tail], raise_on_error=False)
    mat = {e.asset_key.to_user_string() for e in r.get_asset_materialization_events()}
    assert r.success and mat == {"plain_upstream", "all_done_tail"}                # may_skip skipped, the tail ran
    deps = {k.to_user_string() for k in m.all_done_tail.asset_deps[dg.AssetKey("all_done_tail")]}
    assert deps == {"may_skip", "plain_upstream"}                                 # the edge to the skipped task is kept
    m.SKIPS["v"] = False
    r = dg.materialize([m.may_skip, m.plain_upstream, m.all_done_tail], raise_on_error=False)
    assert r.asset_value(dg.AssetKey("all_done_tail")) == "ran after 2 upstream(s)"


def test_registry_conditional_asset_three_short_circuit_instances_each_call_the_callable_once():
    py = os.environ.get("EVAL_REGISTRY194_PYTHON")
    if not py or not Path(py).exists():
        pytest.skip("no registry 0.10.194 interpreter (EVAL_REGISTRY194_PYTHON)")
    code = '''
import logging, sys, pathlib, tempfile, json
import dagster as dg
from dagster_community_components import ConditionalAssetComponent as C
logging.disable(logging.CRITICAL)
d = pathlib.Path(tempfile.mkdtemp()); sys.path.insert(0, str(d))
(d/"p.py").write_text("CALLS=[]\\ndef cond(condition):\\n    CALLS.append(condition)\\n    return condition\\n")
mk = lambda k, v: C(mode="short_circuit", callable_path="p:cond", kwargs={"condition": v}, asset_key=k).build_defs(None)
defs = dg.Definitions.merge(mk("g/a", True), mk("g/b", False), mk("g/c", False))
r = dg.materialize(list(defs.assets), raise_on_error=False)
import p
print(json.dumps([r.success, sorted(p.CALLS, key=str)]))
'''
    out = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=300, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})      # the interpreter's own registry (0.10.194), not one a caller put first on PYTHONPATH
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [True, [False, False, True]], out.stderr[-500:]
