"""Pairing and argument rules of the call comparison (parity/trace_compare.py): representation differences between an Airflow function and its Dagster equivalent are not blamed, real differences still are.

Synthetic traces for each rule and its negative cases, and recorded traces of 60 cold-worker rewrites (fixtures_trace/: the small ones, Airflow's two runs and the rewrite's) as regression fixtures: the
representation cases match, the worker defects do not.
"""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "parity"))
import trace_compare as TC  # noqa: E402


def call(fn, args=None, ret="None", exc=None, fp=None):
    return {"fn": fn, "file": "m", "fp": fp or f"fp_{fn}", "args": args or {}, "ret": ret, "exc": exc}


def trace(calls=()):
    return {"engine": "sys.monitoring", "cap": 100, "dropped": {"calls": 0, "commands": 0}, "calls": list(calls), "commands": []}


def spec_of(**callables):
    """{task_id: callable name}"""
    return {"tasks": [{"task_id": t, "callable": {"name": c}} for t, c in callables.items()]}


def cc(base, route, kind="rewrite", spec=None, base2=None):
    a1 = {"calltrace": trace(base), "run_epoch": None}
    a2 = {"calltrace": trace(base2 if base2 is not None else base)}
    return TC.compare_calls(spec or {"tasks": []}, a1, a2, {"calltrace": trace(route)}, {}, kind, None)


def rules(d):
    return " | ".join((d.get("evidence") or {}).get("representation_rules_applied", []))


# ---- arguments: values by position ----------------------------------------------------------------------------------------------------------------------
def test_a_parameter_named_after_the_upstream_asset_is_the_same_argument():
    d = cc([call("sum_it", {"values": "[2, 3]"}, "5")], [call("sum_it", {"add_one": "[2, 3]"}, "5")])
    assert d["verdict"] == "match" and "positional order" in rules(d)


def test_an_added_or_removed_context_carrier_is_not_an_argument():
    assert cc([call("f", {}, "None")], [call("f", {"context": "<obj>"}, "None")])["verdict"] == "match"
    assert cc([call("f", {"context": "<obj>", "x": "1"})], [call("f", {"x": "1"})])["verdict"] == "match"
    d = cc([call("f", {"x": "1"})], [call("f", {"asset_context": "<obj>", "up": "1"})])
    assert d["verdict"] == "match" and "context" in rules(d)


def test_a_real_argument_difference_is_still_a_difference_whatever_the_names():
    assert cc([call("f", {"x": "1"})], [call("f", {"up": "2"})])["verdict"] == "differ"
    assert cc([call("f", {"x": "1", "y": "2"})], [call("f", {"a": "2", "b": "1"})])["verdict"] == "differ"       # swapped positions
    assert cc([call("f", {"x": "1", "y": "2"})], [call("f", {"a": "1"})])["verdict"] == "differ"                 # a missing value nothing accounts for
    assert cc([call("f", {"x": "1"})], [call("f", {"a": "1", "b": "2"})])["verdict"] == "differ"                 # an extra value
    assert cc([call("f", {"x": "1"}, "2")], [call("f", {"a": "1"}, "3")], kind="converter")["verdict"] == "differ"
    assert cc([call("f", {"x": "1"}, "2")], [call("f", {"a": "1"}, None, exc="KeyError")])["verdict"] == "differ"


def test_a_real_call_count_difference_still_differs_with_the_new_rules():
    base = [call("f", {"x": "1"}, "2")]
    assert cc(base * 3, [call("f", {"up": "1", "context": "<obj>"}, "2")])["verdict"] == "differ"
    assert cc(base, [call("f", {"up": "1"}, "2")] * 2)["verdict"] == "differ"


# ---- pairing a renamed function --------------------------------------------------------------------------------------------------------------------------
def test_a_name_that_differs_by_decoration_pairs_when_unique_and_says_why():
    base = [call("add_one", {"x": str(i)}, str(i + 1)) for i in range(3)]
    route = [call("_add_one", {"x": str(i)}, str(i + 1), fp="other") for i in range(3)]
    d = cc(base, route)
    assert d["verdict"] == "match" and d["evidence"]["paired_by"] == {"_add_one->add_one": "normalised name"}
    d = cc([call("regional", {}, "None")], [call("regional_asset", {"context": "<obj>"}, "None", fp="x")])
    assert d["verdict"] == "match" and d["evidence"]["paired_by"] == {"regional_asset->regional": "normalised name"}


def test_a_renamed_function_with_other_values_is_a_difference_not_a_pass():
    d = cc([call("add_one", {"x": "1"}, "2")], [call("_add_one", {"x": "1"}, "9", fp="o")], kind="converter")
    assert d["verdict"] == "differ" and d["evidence"]["differences"][0]["function"] == "add_one"
    d = cc([call("add_one", {"x": "1"}, "2")] * 3, [call("add_one_step", {"x": "1"}, "2", fp="o")], kind="converter")
    assert d["verdict"] == "differ"


def test_an_ambiguous_normalised_name_does_not_pair():
    base = [call("load", {}, "1")]
    route = [call("load_asset", {}, "1", fp="a"), call("load_op", {}, "1", fp="b")]
    d = cc(base, route, kind="converter")
    assert d["verdict"] == "differ" and d["evidence"]["differences"][0]["difference"] == "the route never called it"


def test_the_converter_route_never_called_function_without_evidence_is_still_a_difference_and_a_rewrites_is_listed():
    base = [call("f", {}, "1"), call("gone", {"x": "1"}, "7")]
    route = [call("f", {}, "1"), call("something_else", {}, "9")]
    assert cc(base, route, kind="converter")["verdict"] == "differ"
    d = cc(base, route, kind="rewrite")
    assert d["verdict"] == "match" and d["evidence"]["unaccounted"][0]["function"] == "gone"


def test_a_task_id_in_a_group_names_the_route_function():
    spec = spec_of(**{"grp.t1": "t1"})
    d = cc([call("t1", {}, "'hi'")], [call("grp_t1", {}, "'hi'", fp="z")], spec=spec)
    assert d["verdict"] == "match" and d["evidence"]["paired_by"] == {"grp_t1->t1": "task id"}


def test_the_same_non_trivial_return_values_pair_a_folded_helper_but_trivial_ones_do_not():
    d = cc([call("push_df", {}, "<DataFrame (2, 2)>")], [call("_inline", {"context": "<obj>"}, "<DataFrame (2, 2)>", fp="q")])
    assert d["verdict"] == "match" and d["evidence"]["paired_by"] == {"_inline->push_df": "return values"}
    d = cc([call("a", {}, "None")] + [call("keep", {}, "1")], [call("keep", {}, "1"), call("zzz", {}, "None")], kind="converter")
    assert d["verdict"] == "differ"                                                                              # None says nothing about who made it
    stub = '{"ok": true}'
    d = cc([call("extract", {"c": "'US'"}, stub)], [call("_extract", {}, stub, fp="y")], kind="converter")
    assert d["verdict"] == "match" or d["evidence"]["paired_by"].get("_extract->extract") != "return values"


def test_a_return_pairing_still_compares_the_calls():
    d = cc([call("a", {"x": "1"}, "'v'")] * 2, [call("zz", {}, "'v'", fp="n")], kind="converter")
    assert d["verdict"] == "differ"


# ---- a generator (multi_asset) with its decision split out -----------------------------------------------------------------------------------------------
def test_a_generator_stands_for_the_decision_split_out_of_it_only_with_that_evidence():
    base = [call("choose", {}, "'grp'")]
    route = [call("choose", {"context": "<obj>"}, "<generator>"), call("choose_decision", {}, "'grp'", fp="d")]
    d = cc(base, route)
    assert d["verdict"] == "match" and d["evidence"]["decision_split_out_of_generator"] == {"choose_decision": "choose"}
    wrong = [call("choose", {"context": "<obj>"}, "<generator>"), call("choose_decision", {}, "'other'", fp="d")]
    assert cc(base, wrong)["verdict"] == "differ"
    assert cc(base, [call("choose", {"context": "<obj>"}, "<generator>")])["verdict"] == "differ"
    assert cc([call("g", {}, "None")], [call("g", {"context": "<obj>"}, "<generator>")])["verdict"] == "match"


# ---- folded arguments and folded functions ---------------------------------------------------------------------------------------------------------------
def test_an_argument_the_route_computes_itself_is_not_blamed_but_an_unaccounted_one_is():
    base = [call("reveal", {"correction": "42"}, "None")]
    route = [call("reveal", {}, "None"), call("expensive", {}, "42", fp="e")]
    d = cc(base, route)
    assert d["verdict"] == "match" and "folded into the function body" in rules(d)
    assert cc(base, [call("reveal", {}, "None"), call("expensive", {}, "41", fp="e")])["verdict"] == "differ"
    assert cc(base, [call("reveal", {}, "None")])["verdict"] == "differ"


def test_a_default_that_shows_in_the_returned_text_is_folded_but_not_one_that_does_not():
    base = [call("hello", {"greeting": "'Hi'", "who": "'Bob'"}, "None")]
    assert cc(base, [call("hello", {"who": "'Bob'"}, "'Bob says Hi'")])["verdict"] == "match"
    assert cc(base, [call("hello", {"who": "'Bob'"}, "'Bob says Yo'")])["verdict"] == "differ"
    assert cc(base, [call("hello", {"who": "'Bob'"}, "None")])["verdict"] == "differ"


def test_an_extra_return_value_is_accepted_for_a_rewrite_only_and_only_over_none():
    base = [call("map_me", {"input": "3"}, "None")]
    route = [call("map_me", {"seconds": "3"}, "3")]
    d = cc(base, route)
    assert d["verdict"] == "match" and "REWRITE ONLY" in rules(d)
    assert cc(base, route, kind="converter")["verdict"] == "differ"
    assert cc([call("map_me", {"input": "3"}, "4")], route)["verdict"] == "differ"                               # a value the original returned still has to agree
    assert cc(base, [call("map_me", {"seconds": "4"}, "3")])["verdict"] == "differ"                              # and the arguments


def test_a_function_folded_one_to_one_is_compared_on_counts_and_listed_otherwise():
    base = [call("push", {}, "[1, 2]"), call("keep", {}, "1")]
    d = cc(base, [call("keep", {}, "1"), call("inline", {}, "[1, 2]", fp="i")])
    assert d["verdict"] == "match"                                                                                # paired by return values (not a fold)
    # returns not equal as a whole, all among those of one route-only function: a fold
    base = [call("part", {"i": "1"}, "'a'"), call("part", {"i": "2"}, "'b'"), call("keep", {}, "1")]
    route = [call("keep", {}, "1"), call("whole", {}, "'a'", fp="w1"), call("whole", {}, "'b'", fp="w1"), call("whole", {}, "'c'", fp="w1")]
    d = cc(base, route)
    assert d["verdict"] == "differ" and "folded into `whole` (one to one)" in d["evidence"]["differences"][0]["difference"]
    base = [call("part", {}, "'a'"), call("part", {}, "'a'"), call("keep", {}, "1")]
    route2 = [call("keep", {}, "1"), call("whole", {}, "'a'", fp="w1"), call("whole", {}, "'b'", fp="w1")]
    d = cc(base, route2)
    assert d["verdict"] == "match" and "folded one to one, 2 call(s) each" in d["evidence"]["folded"][0]
    d = cc(base + [call("part2", {}, "'a'")], route2)
    assert d["verdict"] == "match" and any("folded: not compared" in r for r in d["evidence"]["folded"])
    assert cc(base, route2, kind="converter")["verdict"] == "differ"                                              # the converter never folds


def test_check_condition_called_once_for_three_stays_a_difference():
    base = [call("check_condition", {"condition": "True"}, "True"), call("check_condition", {"condition": "False"}, "False"), call("check_condition", {"condition": "True"}, "True")]
    route = [call("check_condition", {"condition": "True"}, "True"), call("_asset", {"context": "<obj>"}, "None", fp="a")]
    d = cc(base, route)
    assert d["verdict"] == "differ" and d["evidence"]["differences"][0]["function"] == "check_condition"


# ---- recorded traces -------------------------------------------------------------------------------------------------------------------------------------
def recorded(name, kind="rewrite"):
    d = json.loads((HERE / "fixtures_trace" / f"{name}.json").read_text())
    a1 = {"calltrace": d["airflow1"], "run_epoch": None}
    return TC.compare_calls(d["spec"], a1, {"calltrace": d["airflow2"]}, {"calltrace": d["rewrite"]}, {}, kind, None)


@pytest.mark.parametrize("name", ["dag_test_example", "example_dynamic_task_mapping", "my_dag_traditional", "pandas_xcom", "launch_readiness_report", "task_group_branching", "top_level_code", "UI_dag",
                                  "regional_stats_breakdown", "xcom_concat_taskflow", "example_astronauts__astronomer_gsd-airflow-basics"])
def test_recorded_representation_cases_match(name):
    d = recorded(name)
    assert d["verdict"] == "match", d


@pytest.mark.parametrize("name", ["2_4_example_toy_dag_map_function", "example_short_circuit_decorator", "example_bash_decorator"])
def test_recorded_worker_defects_still_differ(name):
    d = recorded(name)
    assert d["verdict"] == "differ", d


def test_recorded_short_circuit_check_condition_is_counted_three_against_one():
    row = [r for r in recorded("example_short_circuit_decorator")["evidence"]["differences"] if r["function"] == "check_condition"][0]
    assert row["original_calls"] == 3 and row["route_calls"] == 1


@pytest.mark.parametrize("name", ["pool_example", "task_group_mapping_and_pulling_usecase"])
def test_recorded_defects_that_show_elsewhere_are_not_made_to_match_here(name):
    assert recorded(name)["verdict"] != "match"


def test_an_airflow_only_exception_class_matches_the_builtin_a_rewrite_raises_but_not_a_converter_or_a_success():
    base = [call("slow_task", exc="AirflowTaskTimeout")]
    assert cc(base, [call("slow_task", exc="TimeoutError")])["verdict"] == "match"
    assert "exists only in Airflow" in rules(cc(base, [call("slow_task", exc="TimeoutError")]))
    assert cc(base, [call("slow_task", exc="ValueError")])["verdict"] == "differ"                 # a timeout is not a ValueError
    assert cc(base, [call("slow_task", ret="1")])["verdict"] == "differ"                          # the route did not fail
    assert cc(base, [call("slow_task", exc="TimeoutError")], kind="converter")["verdict"] == "differ"
    assert cc([call("t", exc="AirflowException")], [call("t", exc="RuntimeError")])["verdict"] == "match"


def test_a_same_named_wrapper_does_not_hide_the_route_only_function_that_holds_the_originals_calls():
    base = [call("print_num", {"num": "19"}), call("print_num", {"num": "23"}), call("print_num", {"num": "42"})]
    route = [call("print_num"), call("print_num_impl", {"num": "19"}), call("print_num_impl", {"num": "23"}), call("print_num_impl", {"num": "42"})]
    d = cc(base, route)
    assert d["verdict"] == "match", d
    assert (d["evidence"].get("wrapper_repaired") or [""])[0].startswith("print_num: the route's `print_num` is a wrapper")
    wrong = [call("print_num"), call("print_num_impl", {"num": "19"}), call("print_num_impl", {"num": "23"}), call("print_num_impl", {"num": "99"})]
    assert cc(base, wrong)["verdict"] == "differ"                                                    # a changed argument is still a difference
    assert cc(base, route, kind="converter")["verdict"] == "differ"                                  # rewrite route only


def test_rewrite_only_rules_for_injected_paths_executor_helpers_opaque_leading_params_and_context_replaced_by_values():
    # an inlet path Airflow injected into the function is not passed by the rewrite, which reads the path itself
    base = [call("read", {"my_dataset": "<path include/a.txt>", "my_conn_id": "None"})]
    d = cc(base, [call("read", {"context": "<obj>"})])
    assert d["verdict"] == "match" and "injected" in rules(d)
    assert cc(base, [call("read", {"context": "<obj>"})], kind="converter")["verdict"] == "differ"
    assert cc([call("read", {"x": "5"})], [call("read", {"context": "<obj>"})])["verdict"] == "differ"          # a plain value that is simply missing is still a difference
    # `@task.bash`: the original returns the command, the rewrite returns None and hands the string to its own helper
    base = [call("hello", ret="'echo Hello!'")]
    route = [call("hello"), call("_bash", {"cmd": "'echo Hello!'"})]
    assert cc(base, route)["verdict"] == "match"
    assert cc(base, [call("hello"), call("_bash", {"cmd": "'echo Bye!'"})])["verdict"] == "differ"             # the helper got another command
    # a leading opaque parameter (a client the original built inside the function)
    base = [call("upload", {"file_name": "7"})]
    assert cc(base, [call("upload", {"client": "<obj>", "file_name": "7"})])["verdict"] == "match"
    assert cc(base, [call("upload", {"client": "<obj>", "file_name": "0"})])["verdict"] == "differ"            # the value after it must equal
    # the original read the task id from the framework's context; the rewrite passes it
    base = [call("decide", {"context": "<obj>"}, ret="True")]
    assert cc(base, [call("decide", {"task_id": "'x'"}, ret="True")])["verdict"] == "match"
    assert cc([call("decide", {"a": "1"}, ret="True")], [call("decide", {"a": "1", "task_id": "'x'"}, ret="True")])["verdict"] == "differ"   # an extra argument where the original took no context
