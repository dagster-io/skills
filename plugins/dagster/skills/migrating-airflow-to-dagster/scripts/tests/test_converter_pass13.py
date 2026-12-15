"""Fifth idiom-review pass (converter-wide): sensor timeouts are not retried, owners/tags/description, shared callbacks, shared structural check, SQLExecuteQueryOperator report row."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from test_convert_ir import _convert_and_load, _py, _run_gated, _sensor, dag, fn, task  # noqa: E402,F401
import convert_ir as C  # noqa: E402


def _retry_events(res):
    return [e for e in res.all_events if e.event_type_value == "STEP_UP_FOR_RETRY"]


# ---- (a) a sensor timeout is AirflowSensorTimeout: force-failed, never retried -------------------------------------------------------------------------------------
def test_a_sensor_timeout_is_not_retried_in_the_asset_form(tmp_path):
    dg = pytest.importorskip("dagster")
    s = _sensor("s", "PythonSensor", timeout=0.05, poke=0.01, callable=fn("never_ready"), op_args=[], op_kwargs={}, retries=2, retry_delay_s=0.01)
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [dag([s], kind="once")]}, "pkg_p13a")
    res = dg.materialize([mod.t_s], raise_on_error=False)
    assert not res.success
    assert _retry_events(res) == []                                         # Airflow: one attempt, then failed (AirflowSensorTimeout force-fails)


def test_a_sensor_timeout_is_not_retried_in_the_graph_form(tmp_path):
    dg = pytest.importorskip("dagster")
    s = _sensor("s", "PythonSensor", timeout=0.05, poke=0.01, callable=fn("never_ready"), op_args=[], op_kwargs={}, retries=2, retry_delay_s=0.01)
    other = _sensor("o", "PythonSensor", soft=True, timeout=0.05, poke=0.01, callable=fn("never_ready"), op_args=[], op_kwargs={})     # soft_fail forces the graph form
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [dag([s, other], kind="once")]}, "pkg_p13b", "--return-all")
    res = dg.materialize([mod.d1_graph], raise_on_error=False)
    assert _retry_events(res) == []


def test_a_failing_step_is_still_retried_in_the_graph_form(tmp_path):
    """the negative: af_no_retry must not turn retries off for an ordinary failure."""
    dg = pytest.importorskip("dagster")
    b = _py("b", "boom", retries=2, retry_delay_s=0.01)
    other = _sensor("o", "PythonSensor", soft=True, timeout=0.05, poke=0.01, callable=fn("never_ready"), op_args=[], op_kwargs={})
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [dag([b, other], kind="once")]}, "pkg_p13c", "--return-all")
    res = dg.materialize([mod.d1_graph], raise_on_error=False)
    assert len(_retry_events(res)) == 2


def test_bash_sensor_unexpected_exit_code_and_timeout_are_not_retryable(tmp_path):
    dg = pytest.importorskip("dagster")
    from test_converter_patterns import runtime_module
    rt = runtime_module(tmp_path)
    with pytest.raises(dg.Failure) as e:
        rt.bash_sensor("exit 5", None, 3)
    assert e.value.allow_retries is False
    with pytest.raises(dg.Failure) as e:
        rt.af_poke(None, lambda: False, 0.01, 0.02)
    assert e.value.allow_retries is False
    assert rt.af_no_retry(e.value) and not rt.af_no_retry(RuntimeError("x")) and rt.af_no_retry(rt.AirflowFailException("x"))


def test_soft_fail_sensor_times_out_as_a_skip_not_a_failure(tmp_path):
    dg = pytest.importorskip("dagster")
    from test_converter_patterns import runtime_module
    rt = runtime_module(tmp_path)
    import types
    ctx = types.SimpleNamespace(add_output_metadata=lambda md: None)
    assert isinstance(rt.af_poke(ctx, lambda: False, 0.01, 0.02, soft_fail=True), rt.Skipped)


def test_the_registry_http_sensor_plan_carries_soft_fail():
    import registry_map as R
    src = Path(R.__file__).read_text()
    assert "bool(sn.get('soft_fail'))" in src.split("def _http")[1].split("# Email")[0]


# ---- (c) one shared function per distinct task callback ------------------------------------------------------------------------------------------------------------
def test_a_callback_shared_by_several_tasks_is_written_once_and_still_runs_for_each(tmp_path):
    dg = pytest.importorskip("dagster")
    pytest.importorskip("dagster_community_components")
    ts = [_py(n, "boom", callbacks=["on_failure_callback"], callback_fns={"on_failure_callback": [fn("note_failure")]}) for n in ("a", "b", "c")]
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [dag(ts, kind="once")]}, "pkg_p13d")
    src = (tmp_path / "pkg_p13d" / "defs" / "d1.py").read_text()
    assert src.count("def _af_cb_note_failure(") == 1 and "_af_cb_a_failure_0" not in src          # was one `_af_cb_<task>_failure_0` per task
    mod.CALLBACKS.clear()
    assert not dg.materialize([mod.t_a, mod.t_b, mod.t_c], raise_on_error=False).success
    assert mod.CALLBACKS == [("failure", "RuntimeError", 1)] * 3                                  # every task still fires it, once


def test_two_different_callbacks_with_the_same_name_stay_two_functions(tmp_path):
    ok = _py("a", "step_a", callbacks=["on_success_callback"], callback_fns={"on_success_callback": [fn("note_success")]})
    bad = _py("b", "boom", callbacks=["on_failure_callback"], callback_fns={"on_failure_callback": [fn("note_failure")]})
    code, _ = C.convert_dag(dag([ok, bad], kind="once"), "note", {})
    assert code.count("def _af_cb_note_success(") == 1 and code.count("def _af_cb_note_failure(") == 1


# ---- (c) native dg.failure_hook / dg.success_hook were measured and are NOT adopted (these tests pin the reasons) -----------------------------------------------------
def test_native_failure_hook_does_not_see_a_failure_that_the_graph_guard_turns_into_a_value(tmp_path):
    """Graph form: af_guard makes a failed task a `Failed` value, so the step succeeds and a native failure_hook never fires (a success_hook would fire for a failed task)."""
    dg = pytest.importorskip("dagster")
    from test_converter_patterns import runtime_module
    rt = runtime_module(tmp_path)
    fired = []

    @dg.failure_hook
    def on_fail(context):
        fired.append("failure_hook")

    @dg.success_hook
    def on_ok(context):
        fired.append("success_hook")

    @dg.op
    def step(context):
        def run():
            raise ValueError("task failed")
        return rt.af_guard(context, run, 0, 0)

    @dg.graph
    def g():
        step()

    assert g.to_job(hooks={on_fail, on_ok}).execute_in_process().success
    assert fired == ["success_hook"]                                    # the Airflow task failed: the hook that fires is the wrong one


def test_native_failure_hook_loses_the_attempt_number_the_callback_context_reports(tmp_path):
    """Asset form: the hook runs after the last attempt with a HookContext that has no retry_number, so ti.try_number reads 1 where the wrapper reads the real attempt."""
    dg = pytest.importorskip("dagster")
    from test_converter_patterns import runtime_module
    rt = runtime_module(tmp_path)
    seen = {}

    @dg.failure_hook
    def fh(context):
        seen["hook"] = rt.af_context(context, "d", "t", {}, {})["ti"].try_number

    @dg.asset(hooks={fh}, retry_policy=dg.RetryPolicy(max_retries=1))
    def a(context):
        seen["wrapper"] = rt.af_context(context, "d", "t", {}, {})["ti"].try_number
        raise ValueError("x")

    dg.materialize([a], raise_on_error=False)
    assert seen == {"wrapper": 2, "hook": 1}


# ---- (d) the structural returned_value_present check is one shared builder, not eight lines per asset -------------------------------------------------------------
def test_returned_value_present_checks_share_one_helper_and_check_the_same_things(tmp_path):
    dg = pytest.importorskip("dagster")
    ts = [_py("n", "numbers"), _py("d1", "double", up=["n"]) | {"op_args": [{"xcom_from": "n", "key": "return_value"}]},
          _py("m", "numbers"), _py("d2", "double", up=["m"]) | {"op_args": [{"xcom_from": "m", "key": "return_value"}]}]
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [dag(ts, kind="once")]}, "pkg_p13e")
    src = (tmp_path / "pkg_p13e" / "defs" / "d1.py").read_text()
    assert "def chk_" not in src and src.count("returned_value_check(") == 2 and "structural_size" not in src      # the body lives once, in runtime.py
    checks = [mod.chk_n_value, mod.chk_m_value]
    assert [next(iter(c.check_specs)).key.name for c in checks] == ["returned_value_present"] * 2
    assert len({c.node_def.name for c in checks}) == 2                                                             # distinct op names
    from test_converter_patterns import runtime_module
    rt = runtime_module(tmp_path / "rt")  if (tmp_path / "rt").mkdir() is None else None
    one = rt.returned_value_check(["d", "x"])
    fn = one.node_def.compute_fn.decorated_fn
    bad, empty, good = fn(None), fn([]), fn([1, 2])
    assert (bad.passed, bad.severity) == (False, dg.AssetCheckSeverity.ERROR) and bad.metadata["why"].value == "the value is None but a downstream task consumes it"
    assert (empty.passed, empty.severity, empty.metadata["size"].value) == (False, dg.AssetCheckSeverity.WARN, 0)
    assert good.passed and good.metadata["size"].value == 2 and good.metadata["type"].value == "list"


# ---- (b) owners, tags and description reach the assets ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("owner,want", [("data-eng", ["team:data-eng"]), ("airflow", []), (None, []), ("Data Eng", ["team:data-eng"]), ("a@b.com", ["a@b.com"]),
                                        ("data-eng, ops@x.io", ["team:data-eng", "ops@x.io"]), ("!!!", []), ("  ", [])])
def test_airflow_owner_becomes_a_valid_dagster_owner(owner, want):
    assert C.asset_owners({"owner": owner}) == want


def test_dag_tags_are_sanitized_to_valid_dagster_tag_keys():
    tags = C.asset_tags({"tags": ["ecommerce", "needs review", "a/b:c", "x" * 80, "", "***", "ecommerce"]})
    assert list(tags) == ["ecommerce", "needs_review", "a_b_c", "x" * 63] and set(tags.values()) == {""}
    dg = pytest.importorskip("dagster")
    from dagster._utils.tags import normalize_tags
    assert normalize_tags(tags, strict=True) == tags                                        # Dagster's own strict validator accepts every one


def test_description_prefers_the_task_doc_then_its_docstring_then_the_dag_description():
    d = {"description": "dag text"}
    assert C.asset_description(d, {"doc_md": "task doc"}) == "task doc"
    assert C.asset_description(d, {"callable": {"source": 'def f():\n    """From the docstring.\n\n    More."""\n    return 1\n'}}) == "From the docstring.\n\nMore."
    assert C.asset_description(d, {}) == "dag text" and C.asset_description({}, {}) is None
    assert C.asset_description({"doc_md": "dag md"}, {}) == "dag md"


def _meta_dag(tasks, **kw):
    return {**dag(tasks, kind="once"), "tags": ["ecommerce", "load data"], "description": "Loads orders", **kw}


def test_assets_carry_owners_tags_and_description_asset_form(tmp_path):
    dg = pytest.importorskip("dagster")
    t = _py("a", "step_a", owner="data-eng")
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [_meta_dag([t])]}, "pkg_p13f")
    spec = next(iter(mod.t_a.specs))
    assert list(spec.owners) == ["team:data-eng"] and {"ecommerce": "", "load_data": ""}.items() <= dict(spec.tags).items() and spec.description == "Loads orders"


def test_assets_carry_owners_tags_and_description_graph_form(tmp_path):
    dg = pytest.importorskip("dagster")
    a = _py("a", "step_a", owner="data-eng")
    other = _sensor("o", "PythonSensor", soft=True, timeout=0.05, poke=0.01, callable=fn("never_ready"), op_args=[], op_kwargs={}, owner="airflow")
    rep, mod = _convert_and_load(tmp_path, {"airflow_version": "x", "dags": [_meta_dag([a, other])]}, "pkg_p13g", "--return-all")
    by = {s.key.path[-1]: s for s in mod.d1_graph.specs}
    assert list(by["a"].owners) == ["team:data-eng"] and not by["o"].owners
    assert dict(by["a"].tags)["ecommerce"] == "" and dict(by["a"].tags)["dagster/kind/python"] == "" and by["a"].description == "Loads orders"


def test_a_dag_with_no_owner_tags_or_description_gets_none_of_them(tmp_path):
    code, _ = convert_dag_plain()
    assert "owners=" not in code and "tags=" not in code and "description=" not in code


def convert_dag_plain():
    return C.convert_dag(dag([_py("a", "step_a")], kind="once"), "note", {})


# ---- (e) the report names the component the converter really uses for a SQLExecuteQueryOperator on another database ---------------------------------------------------
def test_operator_hint_follows_the_connection_not_the_operator_class():
    pg = task("p", "SQLExecuteQueryOperator", args={"conn_id": "reporting_sqlite"}, template_fields={"sql": "select 1"})
    sf = task("s", "SQLExecuteQueryOperator", args={"conn_id": "snowflake_default"}, template_fields={"sql": "select 1"})
    h = C.operator_hint("SQLExecuteQueryOperator", [pg])
    assert h["registry"] == ["sql_asset", "sql_url_resource"] and "snowflake" not in (h.get("official") or "").lower() and "no run-SQL-statements asset" not in h["gap"]
    assert "fetch_last_statement_rows" in h["gap"]                                          # sql_asset 0.10.209 can return the last statement's rows (the old text said it could not)
    h = C.operator_hint("SQLExecuteQueryOperator", [sf])
    assert h["registry"] == ["snowflake_resource"]
    h = C.operator_hint("SQLExecuteQueryOperator", [pg, sf])
    assert "sql_asset" in h["registry"] and "snowflake_resource" in h["registry"] and "1 task(s) on a Snowflake connection" in h["gap"]
    assert C.operator_hint("PostgresOperator", [task("q", "PostgresOperator", args={"postgres_conn_id": "pg"}, template_fields={"sql": "select 1"})])["registry"][0] == "sql_asset"


def test_the_report_row_of_a_sqlite_sql_operator_names_sql_asset(tmp_path):
    t = task("q", "SQLExecuteQueryOperator", args={"conn_id": "reporting_sqlite"}, template_fields={"sql": "select 1", "parameters": None})
    (tmp_path / "ir.json").write_text(__import__("json").dumps({"airflow_version": "x", "dags": [dag([t], kind="once")]}))
    import subprocess
    subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(tmp_path / "ir.json"), "--out-dir", str(tmp_path / "pk" / "defs"), "--report", str(tmp_path / "r.json")], check=True, capture_output=True)
    row = __import__("json").loads((tmp_path / "r.json").read_text())["operators"]["SQLExecuteQueryOperator"]
    assert row["registry"] == ["sql_asset", "sql_url_resource"] and "Snowflake" not in row.get("official", "")
