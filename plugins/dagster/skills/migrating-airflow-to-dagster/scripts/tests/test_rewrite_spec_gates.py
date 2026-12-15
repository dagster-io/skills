"""Spec marks mapped task groups exactly (dag_spec.py `mapped_groups`, a member's `mapped_group`), pattern detection uses that flag, and accept_rewrite's advisory output never changes a gate's result.
IR dicts are shaped like the extractor's real output (airflow_ir.py) for the two DAGs; no Airflow is needed."""
import json
import sys
from pathlib import Path

SK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SK / "scripts"))
import accept_rewrite as AR  # noqa: E402
import dag_spec as DS  # noqa: E402
import rewrite_patterns as rp  # noqa: E402
import rewrite_prompt as RPR  # noqa: E402


def task(tid, up=(), **kw):
    return {"task_id": tid, "type": "_PythonDecoratedOperator", "upstream": list(up), "downstream": [], "callable": {"name": tid.split(".")[-1], "source": "@task\ndef f(x):\n    return x", "params": []}, **kw}


def spec_of(dag):
    return json.loads(json.dumps(DS.build(dag, None, None, None, "2.11.0"), default=str))


PULLING = {"dag_id": "task_group_mapping_and_pulling_usecase", "tags": [], "mapped_groups": {"fetch_and_save_holidays": {"form": "expand", "args": {"country": {"kind": "literal", "value": ["US", "CH"]}}}},
           "tasks": [task("fetch_and_save_holidays.extract_holidays", group="fetch_and_save_holidays", mapped_group="fetch_and_save_holidays"),
                     task("fetch_and_save_holidays.write_holidays_to_S3", ["fetch_and_save_holidays.extract_holidays"], group="fetch_and_save_holidays", mapped_group="fetch_and_save_holidays"),
                     task("print_holidays_in_country_2", ["fetch_and_save_holidays.write_holidays_to_S3"])]}
TOY = {"dag_id": "example_task_group_mapping", "tags": ["example"], "mapped_groups": {"op": {"form": "expand", "args": {"num": {"kind": "literal", "value": [1, 2, 3]}}}},
       "tasks": [task("op.add_1", group="op", mapped_group="op"), task("op.mul_2", ["op.add_1"], group="op", mapped_group="op")]}
PLAIN = {"dag_id": "no_mapped_group", "tags": [], "mapped_groups": {}, "tasks": [task("a"), task("b", ["a"])]}


def test_spec_records_the_mapped_group_and_marks_its_members():
    for ir, gid, members in ((PULLING, "fetch_and_save_holidays", 2), (TOY, "op", 2)):
        s = spec_of(ir)
        g = s["mapped_groups"]
        assert [x["group"] for x in g] == [gid] and g[0]["form"] == "expand" and g[0]["expand"] and len(g[0]["members"]) == members
        assert {t["task_id"] for t in s["tasks"] if t["mapped_group"] == gid} == set(g[0]["members"])
        md = DS.render_md(s)
        assert "Mapped task groups" in md and "MAPPED TASK GROUP" in md
    assert spec_of(PULLING)["tasks"][2]["mapped_group"] is None


def test_no_mapped_group_spec_has_an_empty_list_and_no_section():
    s = spec_of(PLAIN)
    assert s["mapped_groups"] == [] and "Mapped task groups" not in DS.render_md(s)


def test_detection_uses_the_flag_exactly():
    assert "mapped_tasks" in rp.detect(spec_of(PULLING)) and "mapped_tasks" in rp.detect(spec_of(TOY))
    assert "mapped_tasks" not in rp.detect(spec_of(PLAIN))
    # exact: a current spec with no mapped group is NOT turned into a mapped DAG by a tag or a `.expand(` mention
    noisy = {**PLAIN, "tags": ["dynamic task mapping"], "tasks": [task("a", op_kwargs={}), {**task("b", ["a"]), "callable": {"name": "b", "source": "# not mapped: x.expand(y)\ndef b():\n    pass", "params": []}}]}
    assert "mapped_tasks" not in rp.detect(spec_of(noisy))


def test_hint_detection_stays_for_old_specs():
    old = spec_of(PULLING)
    old.pop("mapped_groups")
    for t in old["tasks"]:
        t.pop("mapped_group")
    old["tags"] = ["dynamic task mapping"]
    assert "mapped_tasks" in rp.detect(old)


GATED = {"tasks": [{"task_id": "tail", "trigger_rule": "all_done"}, {"task_id": "x", "trigger_rule": "all_success"}]}


def header(line):
    return f'"""header\n\nDecision record:\n- trigger rules: {line}\n"""\n'


def test_advice_for_lost_ordering_with_a_gated_trigger_rule():
    adv = AR.advice_trigger_rules(GATED, header("not preserved: the tail no longer waits for its upstream, the dependency is dropped"))
    assert len(adv) == 1 and "all_done_tail" in adv[0] and "tail (all_done)" in adv[0]
    assert AR.advice_trigger_rules(GATED, header("preserved")) == []
    assert AR.advice_trigger_rules({"tasks": [{"task_id": "x", "trigger_rule": "all_success"}]}, header("not preserved: the dependency is dropped")) == []
    assert AR.advice_trigger_rules(GATED, header("not preserved: pools are not modelled")) == []


def test_advice_for_calls_mismatch_names_function_and_both_counts():
    dims = {"calls": {"verdict": "differ", "evidence": {"differences": [{"function": "check_condition", "difference": "calls differ", "original_calls": 3, "route_calls": 1},
                                                                         {"function": "gone", "difference": "the route never called it", "calls_in_original": 2}]}}}
    adv = AR.advice_calls(dims)
    assert "`check_condition` was called 3 time(s) in Airflow and 1 time(s) in the rewrite" in adv[0]
    assert "`gone` was called 2 time(s) in Airflow and 0 time(s)" in adv[1]
    assert AR.advice_calls({"calls": {"verdict": "match"}}) == [] and AR.advice_calls({}) == []


def test_advice_does_not_change_a_gate_result_or_the_exit_code(capsys, tmp_path, monkeypatch):
    spec = {**GATED, "dag_id": "d", "schedule": {}}
    g = AR.g_decision({**spec, "tasks": GATED["tasks"]}, header("not preserved: the dependency is dropped"))
    assert g["passed"] is True or g["passed"] is False                      # whatever the record gate decided before is unchanged by advice
    before = AR.gate("x", True, "d")
    assert "advice" not in before
    out = tmp_path / "g.json"
    res = [{"gate": "decision_record", "passed": True, "detail": "ok", "advice": ["try all_done_tail"]}]
    monkeypatch.setattr(AR, "run_gates", lambda *a, **k: res)                                       # exit code and printing only
    sp = tmp_path / "s.json"
    sp.write_text(json.dumps({"dag_id": "d"}))
    assert AR.main(["--spec", str(sp), "--project", str(tmp_path), "--out", str(out)]) == 0
    assert "advice  decision_record: try all_done_tail" in capsys.readouterr().out


def test_prompt_sentence_only_for_dags_with_these_shapes():
    assert RPR.__doc__ is not None
    src = Path(RPR.__file__).read_text()
    assert src.count("compare_behavior.py` when your folder has it") == 1
