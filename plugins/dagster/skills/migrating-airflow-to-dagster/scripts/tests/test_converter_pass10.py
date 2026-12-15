"""Converter pass 10 (reference/converter-triage.md, "Stage 2a, pass 10"): deterministic extraction and conversion, pre_execute / post_execute hooks, callable bash_command, cross-DAG return values,
the full run-context fields, the AWS generic hook, and the caveats that had a general fix. Every test converts an IR and RUNS the emitted Dagster code; where the claim is about what the extractor
records, the IR comes from real Airflow (EVAL_AIRFLOW_PYTHON, an Airflow 2 interpreter)."""
import importlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_converter_stage2a_v8 import af_python, extract_and_convert, load_dag  # noqa: E402


def mat_meta(res):
    return {e.asset_key.to_user_string(): e.materialization.metadata for e in res.get_asset_materialization_events()}


def extract(tmp_path, source, name="d.py", major=2, seed="0"):
    dags = tmp_path / "dags"
    dags.mkdir(exist_ok=True)
    (dags / name).write_text(textwrap.dedent(source))
    out = tmp_path / f"ir_{seed}.json"
    r = subprocess.run([af_python(major), "-W", "ignore", str(HERE.parent / "airflow_ir.py"), str(dags), "--out", str(out), "--pythonpath", str(dags)],
                       capture_output=True, text=True, timeout=600, env={**os.environ, "PYTHONHASHSEED": seed})
    assert out.exists(), r.stderr[-1500:]
    return out


def convert_ir_file(ir, out_dir, seed="0"):
    out_dir.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(ir), "--out-dir", str(out_dir / "defs"), "--report", str(out_dir / "r.json"), "--return-all"],
                       capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": seed})
    assert r.returncode == 0, r.stderr[-1500:]


def tree(path):
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


# ---- 1. determinism -----------------------------------------------------------------------------------------------------------------------------------------------

DETERMINISM = '''
    from datetime import datetime, time
    from airflow import DAG
    from airflow.operators.bash import BashOperator
    from airflow.sensors.time_sensor import TimeSensor

    for name in ("z_dag", "m_dag", "a_dag"):
        with DAG(dag_id=name, start_date=datetime(2024, 1, 1), schedule=None):
            TimeSensor(task_id="wait", target_time=time(9, 30)) >> BashOperator(task_id="go", bash_command="echo " + name)
'''


def test_two_runs_of_extract_and_convert_are_byte_identical(tmp_path):
    ir_a, ir_b = extract(tmp_path, DETERMINISM, seed="1"), extract(tmp_path, DETERMINISM, seed="2")
    assert ir_a.read_bytes() == ir_b.read_bytes()
    ir = json.loads(ir_a.read_text())
    assert [d["dag_id"] for d in ir["dags"]] == ["a_dag", "m_dag", "z_dag"]                   # sorted by id, not the DagBag's order
    convert_ir_file(ir_a, tmp_path / "ca", seed="3")
    convert_ir_file(ir_b, tmp_path / "cb", seed="4")
    ta, tb = tree(tmp_path / "ca"), tree(tmp_path / "cb")
    assert ta == tb


DETERMINISM3 = '''
    from datetime import datetime, time
    from airflow.sdk import DAG
    from airflow.providers.standard.sensors.time import TimeSensor

    with DAG(dag_id="t", start_date=datetime(2024, 1, 1), schedule=None):
        TimeSensor(task_id="wait", target_time=time(9, 30))
'''


def test_time_sensor_target_records_the_time_of_day_not_the_extraction_date(tmp_path):
    ir = json.loads(extract(tmp_path, DETERMINISM3, major=3).read_text())
    assert ir["dags"][0]["tasks"][0]["sensor"]["target_datetime"].startswith("2000-01-01T09:30:00")


def test_converter_ignores_the_order_of_dags_in_the_ir(tmp_path):
    ir = json.loads(extract(tmp_path, DETERMINISM).read_text())
    shuffled = dict(ir, dags=list(reversed(ir["dags"])))
    (tmp_path / "shuf.json").write_text(json.dumps(shuffled))
    convert_ir_file(tmp_path / "ir_0.json", tmp_path / "c1")
    convert_ir_file(tmp_path / "shuf.json", tmp_path / "c2")
    assert tree(tmp_path / "c1") == tree(tmp_path / "c2")


# ---- 2. pre_execute / post_execute ---------------------------------------------------------------------------------------------------------------------------

HOOKS = '''
    import pendulum
    from airflow import DAG, Dataset
    from airflow.operators.bash import BashOperator
    from airflow.operators.python import PythonOperator

    asset = Dataset("s3://output/1.txt")

    def _post(context, result):
        context["outlet_events"][asset].extra = {"hi": "bye", "result": result}

    def _pre(context):
        print("PRE-HOOK", context["ti"].task_id)

    def work():
        print("WORK")
        return 41

    def _post_py(context, result):
        print("POST-PY", result + 1)

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule=None, catchup=False):
        BashOperator(task_id="classic", outlets=[asset], bash_command="echo out-line", pre_execute=_pre, post_execute=_post)
        PythonOperator(task_id="py", python_callable=work, pre_execute=_pre, post_execute=_post_py)
'''


def test_pre_and_post_execute_run_around_the_task_and_post_gets_the_result(tmp_path, capfd):
    ir, rep, pkg = extract_and_convert(tmp_path, HOOKS, pkg="p10hooks")
    assert ir["d"]["tasks"][0]["callback_fns"].keys() >= {"post_execute", "pre_execute"}
    assert rep["d"]["status"] == "converted"
    assert not [c for c in rep["d"].get("caveats", []) if "pre_execute" in c["reason"] or "post_execute" in c["reason"]], rep["d"]["caveats"]
    mod = load_dag(pkg, "d")
    res = dg.materialize([a for a in vars(mod).values() if isinstance(a, dg.AssetsDefinition)], raise_on_error=False)
    assert res.success, [str(e.event_specific_data.error)[:500] for e in res.get_step_failure_events()]
    meta = mat_meta(res)
    m = next(v for k, v in meta.items() if k.startswith("s3/output"))
    assert m["hi"].value == "bye"                                            # post_execute set outlet_events on the asset
    assert m["result"].value == "out-line"                                   # with the task's return value
    out = capfd.readouterr()
    text = out.out + out.err
    assert "PRE-HOOK classic" in text and "POST-PY 42" in text
    assert text.index("PRE-HOOK py") < text.index("WORK") < text.index("POST-PY 42")      # pre before the body, post after it


# ---- 3. callable bash_command, inlet and triggering asset events ----------------------------------------------------------------------------------------------------

CALLABLE_BASH = '''
    import pendulum
    from airflow import DAG
    from airflow.datasets import Dataset
    from airflow.operators.bash import BashOperator

    upstream = Dataset("x-dataset-metadata-1")
    other = Dataset("x-dataset-metadata-2")

    def from_inlet(context, jinja_env):
        events = context["inlet_events"][other]
        if len(events) == 0:
            return "echo no-events"
        return f"echo inlet={events[-1].extra.get('myNum')} on {context['ds']}"

    def from_trigger(context, jinja_env):
        for dataset, events in context["triggering_dataset_events"].items():
            return f"echo trigger={events[0].extra['myNum']} from {dataset}"
        return "echo manual-run"

    def not_a_string(context, jinja_env):
        return None

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule=[upstream], catchup=False):
        BashOperator(task_id="inlet_cmd", bash_command=from_inlet, inlets=[other], do_xcom_push=True)
        BashOperator(task_id="trigger_cmd", bash_command=from_trigger)
        BashOperator(task_id="bad_cmd", bash_command=not_a_string)
'''


def _assets(mod):
    return [a for a in vars(mod).values() if isinstance(a, dg.AssetsDefinition)]


def _emit(instance, key, **meta):
    instance.report_runless_asset_event(dg.AssetMaterialization(asset_key=dg.AssetKey(key), metadata=meta))


def test_callable_bash_command_runs_with_inlet_and_triggering_events(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, CALLABLE_BASH, pkg="p10bash")
    assert rep["d"]["status"] == "converted", rep["d"]
    assert not [c for c in rep["d"].get("caveats", []) if "bash_command" in c["reason"]], rep["d"]["caveats"]
    mod = load_dag(pkg, "d")
    good = [a for a in _assets(mod) if "bad_cmd" not in a.key.to_user_string()]
    with dg.DagsterInstance.ephemeral() as instance:
        res = dg.materialize(good, instance=instance, raise_on_error=False)                       # a manual run: no inlet events, nothing triggered it
        assert res.success, [str(e.event_specific_data.error)[:400] for e in res.get_step_failure_events()]
        vals = {e.asset_key.to_user_string(): res.asset_value(e.asset_key) for e in res.get_asset_materialization_events()}
        assert vals["d/inlet_cmd"] == "no-events" and vals["d/trigger_cmd"] == "manual-run"
        _emit(instance, ["x_dataset_metadata_2"], myNum=7)                                         # an earlier update of the inlet
        _emit(instance, ["x_dataset_metadata_1"], myNum=3)                                         # the update that triggers the DAG
        res2 = dg.materialize(good, instance=instance, raise_on_error=False, tags={"dagster/from_automation_condition": "true"})
        assert res2.success, [str(e.event_specific_data.error)[:400] for e in res2.get_step_failure_events()]
        vals = {e.asset_key.to_user_string(): res2.asset_value(e.asset_key) for e in res2.get_asset_materialization_events()}
        assert vals["d/inlet_cmd"].startswith("inlet=7 on 20")
        assert vals["d/trigger_cmd"] == "trigger=3 from x-dataset-metadata-1"
        bad = dg.materialize([a for a in _assets(mod) if "bad_cmd" in a.key.to_user_string()], instance=instance, raise_on_error=False)
        assert not bad.success
        assert "returned NoneType, not a command string" in " ".join(str(e.event_specific_data.error.cause or e.event_specific_data.error) for e in bad.get_step_failure_events())


# ---- 4. another DAG's return value through xcom_pull ----------------------------------------------------------------------------------------------------------------

CROSS_DAG = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    def make():
        return [{"c": 3}, {"c": 1}]

    def pick(ti=None):
        quotes = ti.xcom_pull(dag_id="producer", task_ids=["make"], key="return_value", include_prior_dates=True)[0]
        single = ti.xcom_pull(dag_id="producer", task_ids="make", include_prior_dates=True)
        return {"max": max(q["c"] for q in quotes), "same": single == quotes}

    with DAG(dag_id="producer", start_date=pendulum.datetime(2024, 1, 1), schedule=None, catchup=False):
        PythonOperator(task_id="make", python_callable=make)

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule=None, catchup=False):
        PythonOperator(task_id="pick", python_callable=pick)
'''


def test_xcom_pull_of_another_converted_dags_return_value_loads_its_asset(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, CROSS_DAG, pkg="p10xdag", major=2)
    assert rep["d"]["status"] == "converted"
    assert not [c for c in rep["d"].get("caveats", [])], rep["d"]["caveats"]
    prod, cons = importlib.import_module("p10xdag.defs.producer"), load_dag(pkg, "d")
    make, pick = [a for a in _assets(prod)][0], [a for a in _assets(cons)][0]
    assert make.key.to_user_string() == "producer/make"
    with dg.DagsterInstance.ephemeral() as instance:
        res = dg.materialize([make], instance=instance)                                     # the producer's job ran earlier
        assert res.success
        res2 = dg.materialize([make, pick], selection=[pick], instance=instance, raise_on_error=False)       # the consumer's job alone: the value comes from the stored materialization
        assert res2.success, [str(e.event_specific_data.error)[:600] for e in res2.get_step_failure_events()]
        assert res2.asset_value(pick.key) == {"max": 3, "same": True}


def test_xcom_pull_of_another_dag_that_is_not_converted_stays_loud(tmp_path):
    src = CROSS_DAG.replace('dag_id="producer", task_ids=["make"]', 'dag_id="nowhere", task_ids=["make"]').replace('dag_id="producer", task_ids="make"', 'dag_id="nowhere", task_ids="make"')
    ir, rep, pkg = extract_and_convert(tmp_path, src, pkg="p10xdag2", major=2)
    cons = load_dag(pkg, "d")
    res = dg.materialize([a for a in _assets(cons)], raise_on_error=False)
    assert not res.success
    assert "another DAG's (or a prior run's) return value" in " ".join(str(e.event_specific_data.error.cause) for e in res.get_step_failure_events())


def test_cross_dag_pull_before_the_producer_ever_ran_fails_naming_the_asset(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, CROSS_DAG, pkg="p10xdag3", major=2)
    prod, cons = importlib.import_module("p10xdag3.defs.producer"), load_dag(pkg, "d")
    make, pick = _assets(prod)[0], _assets(cons)[0]
    with dg.DagsterInstance.ephemeral() as instance:
        res = dg.materialize([make, pick], selection=[pick], instance=instance, raise_on_error=False)
        assert not res.success
        text = " ".join(str(e.event_specific_data.error) for e in res.get_step_failure_events())
        assert "never been materialized" in text and "producer/make" in text


# ---- 5. the run context: run_after and the members that come from the run's time or the previous run -----------------------------------------------------------------------

CONTEXT_PROBE = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    def probe(**context):
        dr = context["dag_run"]
        return {"run_after": dr.run_after.isoformat(), "dis": dr.data_interval_start.isoformat(), "die": dr.data_interval_end.isoformat(), "type": dr.run_type,
                "ts": context["ts"], "ds_nodash": context["ds_nodash"], "prev_ds": context["prev_ds"], "next_ds": context["next_ds"],
                "prev_end": str(context["prev_data_interval_end_success"]), "prev_start_date_set": context["prev_start_date_success"] is not None,
                "ld": context["logical_date"].isoformat()}

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule="@daily", catchup=False):
        PythonOperator(task_id="probe", python_callable=probe)
'''


def test_run_context_has_run_after_and_previous_success_members(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, CONTEXT_PROBE, pkg="p10ctx", major=2)
    assert not [c for c in rep["d"].get("caveats", []) if "context" in c["reason"]], rep["d"]["caveats"]
    mod = load_dag(pkg, "d")
    probe = _assets(mod)[0]

    def tags(day):
        return {"airflow/logical_date": f"2024-01-0{day}T00:00:00+00:00", "airflow/data_interval_end": f"2024-01-0{day + 1}T00:00:00+00:00",
                "airflow/run_after": f"2024-01-0{day + 1}T00:00:00+00:00", "airflow/prev_logical_date": f"{'2023-12-31' if day == 1 else '2024-01-01'}T00:00:00+00:00",
                "airflow/next_logical_date": f"2024-01-0{day + 1}T00:00:00+00:00"}
    with dg.DagsterInstance.ephemeral() as instance:
        first = dg.materialize([probe], instance=instance, tags=tags(1)).asset_value(probe.key)
        assert first["run_after"] == "2024-01-02T00:00:00+00:00" and first["dis"] == "2024-01-01T00:00:00+00:00" and first["die"] == "2024-01-02T00:00:00+00:00"
        assert first["type"] == "scheduled" and first["ds_nodash"] == "20240101" and first["prev_ds"] == "2023-12-31" and first["next_ds"] == "2024-01-02"
        assert first["prev_end"] == "None" and first["prev_start_date_set"] is False            # no earlier successful run
        second = dg.materialize([probe], instance=instance, tags=tags(2)).asset_value(probe.key)
        assert second["prev_end"] == "2024-01-02 00:00:00+00:00" and second["prev_start_date_set"] is True
        manual = dg.materialize([probe], instance=instance).asset_value(probe.key)            # a manual run: due when it was launched, which is its logical date
        assert manual["type"] == "manual" and manual["run_after"] == manual["ld"]


# ---- 6. provider hooks that wrap boto3 / requests -------------------------------------------------------------------------------------------------------------------

HOOKS_DAG = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    def aws_task(**context):
        from airflow.providers.amazon.aws.hooks.base_aws import AwsBaseHook, AwsGenericHook

        hook = AwsGenericHook(aws_conn_id="my_aws_conn", client_type="s3")
        s3 = hook.get_client_type()
        s3.create_bucket(Bucket="demo-bucket", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
        s3.put_object(Bucket="demo-bucket", Key="k.txt", Body=b"hello")
        res = AwsBaseHook(aws_conn_id="my_aws_conn", resource_type="s3").get_resource_type()
        body = res.Object("demo-bucket", "k.txt").get()["Body"].read().decode()
        sts = hook.get_session().client("sts").get_caller_identity()["Account"]
        return {"region": hook.conn_config.region_name, "access_key": hook.conn_config.aws_access_key_id, "body": body, "account": sts, "keys": [o["Key"] for o in s3.list_objects_v2(Bucket="demo-bucket")["Contents"]]}

    def http_task(**context):
        from airflow.providers.http.hooks.http import HttpHook

        r = HttpHook(method="GET", http_conn_id="my_api").run("/items", data={"q": "x"}, headers={"X-Test": "1"})
        return r.json()

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule=None, catchup=False):
        PythonOperator(task_id="aws_task", python_callable=aws_task)
        PythonOperator(task_id="http_task", python_callable=http_task)
'''


def test_aws_generic_hook_and_http_hook_shims_run_against_moto_and_a_local_server(tmp_path, monkeypatch):
    moto = pytest.importorskip("moto")
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("X-Test"), self.headers.get("Authorization")))
            body = json.dumps({"path": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIRFLOW_CONN_MY_AWS_CONN", json.dumps({"conn_type": "aws", "login": "AKIATEST", "password": "secret", "extra": {"region_name": "eu-west-1"}}))
    monkeypatch.setenv("AIRFLOW_CONN_MY_API", json.dumps({"conn_type": "http", "host": "127.0.0.1", "schema": "http", "port": srv.server_port, "login": "u", "password": "p"}))
    ir, rep, pkg = extract_and_convert(tmp_path, HOOKS_DAG, pkg="p10hooks2", major=2)
    assert rep["d"]["status"] == "converted"
    assert not [c for c in rep["d"].get("caveats", []) if c["kind"] == "stub"], rep["d"]["caveats"]
    mod = load_dag(pkg, "d")
    with moto.mock_aws():
        res = dg.materialize(_assets(mod), raise_on_error=False)
    srv.shutdown()
    assert res.success, [str(e.event_specific_data.error)[:600] for e in res.get_step_failure_events()]
    aws = res.asset_value(dg.AssetKey(["d", "aws_task"]))
    assert aws["region"] == "eu-west-1" and aws["access_key"] == "AKIATEST" and aws["body"] == "hello" and aws["keys"] == ["k.txt"] and aws["account"]
    assert res.asset_value(dg.AssetKey(["d", "http_task"])) == {"path": "/items?q=x"}
    assert seen and seen[0][1] == "1" and seen[0][2].startswith("Basic ")


def test_aws_hook_with_an_undefined_connection_uses_boto_defaults_and_assume_role_is_loud(tmp_path, monkeypatch):
    pytest.importorskip("moto")
    sys.path.insert(0, str(tmp_path))
    ir, rep, pkg = extract_and_convert(tmp_path, HOOKS_DAG, pkg="p10hooks3", major=2)
    rt = importlib.import_module("p10hooks3.runtime")
    monkeypatch.delenv("AIRFLOW_CONN_NOPE", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    hook = rt.AwsGenericHook(aws_conn_id="nope")
    assert hook.conn_config.aws_access_key_id is None                       # boto3's own chain decides, as Airflow does when the connection is not defined
    monkeypatch.setenv("AIRFLOW_CONN_ROLE", json.dumps({"conn_type": "aws", "extra": {"role_arn": "arn:aws:iam::1:role/x"}}))
    with pytest.raises(NotImplementedError, match="role_arn"):
        rt.AwsGenericHook(aws_conn_id="role").get_session()


# ---- 7. caveats that had a general fix ------------------------------------------------------------------------------------------------------------------------------

CONTINUOUS = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.bash import BashOperator

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule="@continuous", max_active_runs=1, catchup=False):
        BashOperator(task_id="work", bash_command="echo go")
'''


def test_continuous_timetable_becomes_a_sensor_that_requests_a_run_when_none_is_in_progress(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, CONTINUOUS, pkg="p10cont", major=2)
    assert ir["d"]["timetable"]["class"] == "ContinuousTimetable"
    assert rep["d"]["status"] == "converted", rep["d"]
    assert not [c for c in rep["d"].get("caveats", []) if "Continuous" in c["reason"]], rep["d"]["caveats"]
    mod = load_dag(pkg, "d")
    sensor = next(v for v in vars(mod).values() if isinstance(v, dg.SensorDefinition))
    assert not any(isinstance(v, dg.ScheduleDefinition) for v in vars(mod).values())          # not a per-minute schedule
    with dg.DagsterInstance.ephemeral() as instance:
        ctx = dg.build_sensor_context(instance=instance)
        first = sensor.evaluate_tick(ctx)
        assert len(first.run_requests) == 1                                                       # nothing ran yet: start the loop
        run = dg.DagsterRun(job_name="d", run_id="r1", status=dg.DagsterRunStatus.STARTED)
        instance.run_storage.add_run(run)
        busy = sensor.evaluate_tick(dg.build_sensor_context(instance=instance))
        assert not busy.run_requests and "in progress" in (busy.skip_message or "")                # a run is in progress: wait
        instance.run_storage.delete_run("r1")
        instance.run_storage.add_run(dg.DagsterRun(job_name="d", run_id="r2", status=dg.DagsterRunStatus.SUCCESS))
        assert len(sensor.evaluate_tick(dg.build_sensor_context(instance=instance)).run_requests) == 1       # the last run ended: the next starts at once


MAX_FAILED = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.bash import BashOperator

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule="@daily", max_consecutive_failed_dag_runs=2, catchup=False):
        BashOperator(task_id="work", bash_command="echo go")
'''


def test_max_consecutive_failed_dag_runs_pauses_the_schedule_until_a_run_succeeds(tmp_path):
    import datetime
    ir, rep, pkg = extract_and_convert(tmp_path, MAX_FAILED, pkg="p10maxfail", major=2)
    assert ir["d"]["dag_settings"]["max_consecutive_failed_dag_runs"] == 2
    assert rep["d"]["status"] == "converted", rep["d"]
    assert any("skips its ticks while" in c["reason"] for c in rep["d"]["caveats"]), rep["d"]["caveats"]          # stated, no longer "not mapped"
    schedule = next(v for v in vars(load_dag(pkg, "d")).values() if isinstance(v, dg.ScheduleDefinition))
    tick = datetime.datetime(2024, 3, 1, tzinfo=datetime.timezone.utc)

    def evaluate(instance):
        return schedule.evaluate_tick(dg.build_schedule_context(instance=instance, scheduled_execution_time=tick))
    (tmp_path / "dgh").mkdir()
    with dg.DagsterInstance.local_temp(tempdir=str(tmp_path / "dgh")) as instance:                # a schedule context rebuilds the instance from its reference
        assert len(evaluate(instance).run_requests) == 1                                           # no history: runs
        for i, st in enumerate([dg.DagsterRunStatus.SUCCESS, dg.DagsterRunStatus.FAILURE, dg.DagsterRunStatus.FAILURE]):
            instance.run_storage.add_run(dg.DagsterRun(job_name="d", run_id=f"r{i}", status=st))
        paused = evaluate(instance)
        assert not paused.run_requests and "all failed" in (paused.skip_message or "")             # the last two runs failed: paused
        instance.run_storage.add_run(dg.DagsterRun(job_name="d", run_id="r9", status=dg.DagsterRunStatus.SUCCESS))
        assert len(evaluate(instance).run_requests) == 1                                           # a success breaks the streak: resumed


PER_RUN = '''
    import time
    from datetime import datetime
    from airflow import DAG
    from airflow.operators.python import PythonOperator

    LOG = {log!r}

    def work(n):
        with open(LOG, "a") as f:
            f.write(f"start {{time.time()}}\\n")
        time.sleep(1.5)
        with open(LOG, "a") as f:
            f.write(f"end {{time.time()}}\\n")
        return n

    with DAG(dag_id="d", start_date=datetime(2024, 1, 1), schedule=None, catchup=False):
        PythonOperator.partial(task_id="work", python_callable=work, max_active_tis_per_dagrun=2).expand(op_args=[[1], [2], [3], [4]])
'''


def test_max_active_tis_per_dagrun_is_enforced_by_the_jobs_executor(tmp_path, monkeypatch):
    log = tmp_path / "log.txt"
    ir, rep, pkg = extract_and_convert(tmp_path, PER_RUN.format(log=str(log)), pkg="p10tis", major=2)
    assert rep["d"]["status"] == "converted", rep["d"]
    assert ir["d"]["tasks"][0]["max_active_tis_per_dagrun"] == 2
    assert any("max_active_tis_per_dagrun=2 is enforced" in c["reason"] for c in rep["d"]["caveats"]), rep["d"]["caveats"]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]))
    job = dg.build_reconstructable_job("p10tis.runtime", "reconstruct_dag_job", ("p10tis.defs.d", "d"), reconstructor_working_directory=str(tmp_path))
    (tmp_path / "dgh").mkdir()
    with dg.DagsterInstance.local_temp(tempdir=str(tmp_path / "dgh")) as instance:
        res = dg.execute_job(job, instance=instance, raise_on_error=False)
        assert res.success, [str(e.event_specific_data.error)[:500] for e in res.get_step_failure_events()]
    rows = sorted((float(ln.split()[1]), 1 if ln.startswith("start") else -1) for ln in log.read_text().splitlines())
    running = peak = 0
    for _, d in rows:
        running += d
        peak = max(peak, running)
    assert peak == 2, f"{peak} instances ran at once"                                      # parallel, but never more than the limit


SHARED_OUTLET = '''
    import pendulum
    from airflow import DAG
    from airflow.datasets import Dataset
    from airflow.operators.bash import BashOperator

    shared = Dataset("s3://bucket/shared.txt")

    for name in ("a_producer", "b_producer"):
        with DAG(dag_id=name, start_date=pendulum.datetime(2024, 1, 1), schedule=None, catchup=False):
            BashOperator(task_id="write", bash_command="echo " + name, outlets=[shared])

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule=[shared], catchup=False):
        BashOperator(task_id="consume", bash_command="echo consumed")
'''


def test_second_producer_of_a_shared_outlet_also_records_the_shared_asset(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, SHARED_OUTLET, pkg="p10shared", major=2)
    a, b = importlib.import_module("p10shared.defs.a_producer"), importlib.import_module("p10shared.defs.b_producer")
    first, second = _assets(a)[0], _assets(b)[0]
    assert first.key.to_user_string() == "s3/bucket/shared_txt" and second.key.to_user_string() == "s3/bucket/shared_txt/by_b_producer"
    assert any("also produced" in c["reason"] and "records a materialization" in c["reason"] for c in rep["b_producer"]["caveats"]), rep["b_producer"]["caveats"]
    with dg.DagsterInstance.ephemeral() as instance:
        assert instance.get_latest_materialization_event(first.key) is None
        res = dg.materialize([second], instance=instance)
        assert res.success
        ev = instance.get_latest_materialization_event(first.key)                                   # the shared asset saw the second producer's update (what an eager consumer reacts to)
        assert ev is not None and ev.asset_materialization.metadata["airflow_dag"].value == "b_producer"


def test_max_consecutive_failed_dag_runs_on_an_unscheduled_dag_is_a_note_not_a_caveat(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, MAX_FAILED.replace('schedule="@daily"', "schedule=None"), pkg="p10maxfail2", major=2)
    assert rep["d"]["status"] == "converted"
    assert not [c for c in rep["d"].get("caveats", []) if "max_consecutive" in c["reason"]], rep["d"]["caveats"]
    assert "has no effect here" in (pkg / "defs" / "d.py").read_text()


DOP = '''
    import pendulum
    from airflow import DAG
    from airflow.operators.empty import EmptyOperator
    from airflow.operators.python import PythonOperator

    def make():
        return 1

    with DAG(dag_id="d", start_date=pendulum.datetime(2024, 1, 1), schedule=None, catchup=False):
        start = EmptyOperator(task_id="start", depends_on_past=True)
        a = PythonOperator(task_id="a", python_callable=make, depends_on_past=True)
        start >> a
'''


def test_depends_on_past_on_an_empty_task_is_a_note_and_the_python_task_is_guarded(tmp_path):
    ir, rep, pkg = extract_and_convert(tmp_path, DOP, pkg="p10dop", major=2)
    assert rep["d"]["status"] == "converted"
    reasons = " ".join(c["reason"] for c in rep["d"].get("caveats", []))
    assert "depends_on_past is checked by failing the step" in reasons and "is not enforced" not in reasons, rep["d"]["caveats"]
    text = (pkg / "defs" / "d.py").read_text()
    assert "af_depends_on_past(context)" in text and "depends_on_past on the empty task(s) start" in text
    mod = load_dag(pkg, "d")
    with dg.DagsterInstance.ephemeral() as instance:
        res = dg.materialize(_assets(mod), instance=instance, raise_on_error=False)
        assert res.success, [str(e.event_specific_data.error)[:400] for e in res.get_step_failure_events()]
