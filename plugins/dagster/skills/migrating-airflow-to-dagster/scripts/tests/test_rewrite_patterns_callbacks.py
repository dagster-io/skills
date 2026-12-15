"""The callbacks pattern (`reference/rewrite-patterns/callbacks.py`) executed on the installed Dagster: failure / success hooks, an on_retry call before a retry, an on_skipped call, a list, a graph_asset's hook for
its op, and the DAG-level run-status sensor."""
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
sys.path.insert(0, str(Path(__file__).parent))
from test_rewrite_patterns import load  # noqa: E402


def _by(log, cb, **kw):
    return [r for r in log if r["cb"] == cb and all(r.get(k) == v for k, v in kw.items())]


def test_failure_hook_fires_once_after_the_last_attempt_with_ti_dag_run_id_and_exception():
    m = load("callbacks")
    m.LOG.clear()
    r = dg.materialize([m.probe_feed], raise_on_error=False)
    assert not r.success
    f = _by(m.LOG, "failure")
    assert len(f) == 1 and f[0]["dag_id"] == "warehouse_audit" and f[0]["task_id"] == "probe" and f[0]["run_id"] and "not delivered" in f[0]["error"]
    assert not _by(m.LOG, "success")


def test_success_hook_fires_and_no_failure_callback_does():
    m = load("callbacks")
    m.LOG.clear()
    assert dg.materialize([m.count_orders]).success
    assert len(_by(m.LOG, "success", task_id="count", state="success")) == 1
    assert not _by(m.LOG, "failure")                                                    # a success fires no failure callback


def test_on_retry_callback_runs_before_the_retry_and_on_failure_only_after_the_last_attempt():
    m = load("callbacks")
    m.LOG.clear()
    r = dg.materialize([m.flaky], raise_on_error=False)
    assert not r.success
    retry = _by(m.LOG, "retry")
    assert len(retry) == 1 and retry[0]["try"] == 1 and "boom" in retry[0]["error"]
    assert len(_by(m.LOG, "failure")) == 1                                              # once, not once per attempt


def test_on_skipped_callback_called_where_the_task_skips():
    m = load("callbacks")
    m.LOG.clear()
    assert dg.materialize([m.maybe_skipped]).success
    assert len(_by(m.LOG, "skipped")) == 1


def test_a_hook_on_a_graph_asset_covers_its_ops():
    m = load("callbacks")
    m.LOG.clear()
    r = dg.materialize([m.graph_asset_with_hooks], raise_on_error=False)
    assert not r.success and len(_by(m.LOG, "failure", task_id="graph_step")) == 1


def test_dag_level_callback_runs_in_a_run_status_sensor_after_the_run():
    m = load("callbacks")
    m.LOG.clear()
    from dagster import DagsterInstance
    with DagsterInstance.ephemeral() as inst:
        r = dg.materialize([m.probe_feed], instance=inst, raise_on_error=False)
        assert not r.success
        run = inst.get_run_records()[0].dagster_run
        ev = next(e for e in inst.all_logs(run.run_id) if e.dagster_event and e.dagster_event.event_type_value == "PIPELINE_FAILURE")
        out = m.dag_on_failure(dg.build_run_status_sensor_context(sensor_name=m.dag_on_failure.name, dagster_event=ev.dagster_event, dagster_instance=inst, dagster_run=run))
    assert _by(m.LOG, "dag", dag_id="warehouse_audit", state="failed", reason="task_failure")
    assert out is not None


def test_a_list_calls_every_function_in_order_and_a_raising_callback_does_not_change_the_state():
    m = load("callbacks")
    m.LOG.clear()

    def boom(context):
        raise RuntimeError("alert service down")

    @dg.asset(hooks={m.make_failure_hook("listy", [boom, m.record_failure, m.note_skipped])})
    def listy():
        raise ValueError("real failure")
    r = dg.materialize([listy], raise_on_error=False)
    assert not r.success                                                                # the asset's own failure stands
    assert [x["cb"] for x in m.LOG] == ["callback-raised", "failure", "skipped"]        # in order; the one that raised was logged and the rest ran


def test_custom_operator_pattern_reads_variables_and_connections_from_the_environment(monkeypatch, tmp_path):
    import sqlite3
    m = load("custom_operators")
    db = tmp_path / "wh.db"
    with sqlite3.connect(db) as c:
        c.execute("create table orders(id int, status text)")
        c.executemany("insert into orders values (?, ?)", [(1, "paid"), (2, "paid"), (3, "open")])
    monkeypatch.setenv("AIRFLOW_VAR_REVENUE_ALERT_THRESHOLD", "20000")
    monkeypatch.setenv("AIRFLOW_CONN_WAREHOUSE_DUCKDB", '{"conn_type": "generic", "host": "%s"}' % db)
    r = dg.materialize([m.read_config, m.count_paid_orders])
    assert r.success
    assert r.output_for_node("read_config") == {"variable": "20000", "conn_type": "generic", "conn_host": str(db)}
    assert r.output_for_node("count_paid_orders") == 2
    monkeypatch.delenv("AIRFLOW_VAR_REVENUE_ALERT_THRESHOLD")
    with pytest.raises(KeyError, match="AIRFLOW_VAR_REVENUE_ALERT_THRESHOLD"):
        m.variable("revenue_alert_threshold")                                           # missing seed fails loudly, naming the variable
