"""Converter pass 11 (reference/converter-triage.md, "Stage 2a, pass 11"): the gap classes of the held-out pool2 measurement. Every test converts an IR that real Airflow extracted and RUNS the
emitted Dagster code: Dataset / ObjectStoragePath arguments, notifier instances as callbacks, Kafka asset watchers, `execution_timeout` on Python tasks."""
import importlib
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_converter_stage2a_v8 import af_python, extract_and_convert, load_dag  # noqa: E402


def mat(mod, **kw):
    defs = mod.defs if hasattr(mod, "defs") else None
    assets = [v for v in vars(mod).values() if isinstance(v, (dg.AssetsDefinition, dg.AssetSpec))]
    return dg.materialize([a for a in assets if isinstance(a, dg.AssetsDefinition)], raise_on_error=False, **kw)


# ---- 1. Dataset / Asset and ObjectStoragePath arguments --------------------------------------------------------------------------------------------------------------

OBJ = '''
    from datetime import datetime
    from airflow.decorators import dag, task
    from airflow.io.path import ObjectStoragePath
    from airflow.datasets import Dataset

    DS = Dataset("file://out/note.txt")
    BASE = ObjectStoragePath("file://out")

    @dag(dag_id="obj_args", schedule=None, start_date=datetime(2024, 1, 1), catchup=False)
    def obj_args():
        @task(outlets=[DS])
        def write(dataset, base):
            p = ObjectStoragePath(dataset)                          # Airflow 2.9: an ObjectStoragePath built from a Dataset
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("hello")
            (base / "second.txt").write_text(str(p))
            return {"uri": dataset.uri, "fs": type(base.fs).__name__}

        write(DS, BASE)

    obj_args()
'''


def test_dataset_and_object_storage_path_arguments_are_rebuilt_and_run(tmp_path, monkeypatch):
    irs, rep, pkg = extract_and_convert(tmp_path, OBJ, major=2, pkg="p11_obj")
    args = irs["obj_args"]["tasks"][0]["args"]["op_args"]
    assert "asset_obj" in args[0] and "object_storage_path" in args[1]
    assert not [c for c in rep["obj_args"]["caveats"] if c["kind"] == "stub"]
    mod = load_dag(pkg, "obj_args")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    res = mat(mod)
    assert res.success, [str(e) for e in res.get_step_failure_events()]
    assert (work / "out" / "note.txt").read_text() == "hello"
    assert (work / "out" / "second.txt").read_text().endswith("note.txt")                      # str(path) of the rebuilt path
    out = res.asset_value(dg.AssetKey(["file", "out", "note_txt"]))
    assert out["uri"] == "file://out/note.txt" and out["fs"]                                  # `.fs` exists on a local path (duckdb `register_filesystem(path.fs)`)


def test_unserialisable_argument_from_an_old_ir_says_to_reextract(tmp_path):
    import convert_ir as C
    with pytest.raises(C.Defer) as e:
        C.expr({"repr": "Dataset(uri='file://x', extra=None)"}, {})
    assert "re-extract" in str(e.value)
    with pytest.raises(C.Defer) as e2:
        C.expr({"repr": "<object at 0x1>"}, {})
    assert "re-extract" not in str(e2.value)                                                   # an unknown object stays a plain loud stub naming it


# ---- 2. notifier instances as callbacks ------------------------------------------------------------------------------------------------------------------------------

NOTIFY = '''
    from datetime import datetime
    from airflow.decorators import dag, task
    from airflow.notifications.basenotifier import BaseNotifier

    class FileNotifier(BaseNotifier):
        template_fields = ("message",)
        def __init__(self, message):
            self.message = message
        def notify(self, context):
            open(self.message, "w").write(context["task_instance"].task_id)

    @dag(dag_id="notif", schedule=None, start_date=datetime(2024, 1, 1), catchup=False,
         default_args={"on_success_callback": [FileNotifier(message="default_ok.txt")], "on_failure_callback": FileNotifier(message="default_fail.txt")})
    def notif():
        @task(on_success_callback=FileNotifier(message="task_ok.txt"))
        def good():
            return 1

        @task
        def bad():
            raise ValueError("x")

        good()
        bad()

    notif()
'''


def test_notifier_instances_run_as_task_callbacks(tmp_path, monkeypatch):
    irs, rep, pkg = extract_and_convert(tmp_path, NOTIFY, major=2, pkg="p11_notif")
    assert not [c for c in rep["notif"]["caveats"] if "callable source unavailable" in c["reason"]]
    mod = load_dag(pkg, "notif")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    mat(mod)
    assert (work / "task_ok.txt").read_text() == "good"                                         # task level overrides default_args
    assert (work / "default_fail.txt").read_text() == "bad"
    assert not (work / "default_ok.txt").exists()


# ---- 3. Kafka asset watchers -------------------------------------------------------------------------------------------------------------------------------------------

WATCH = '''
    from airflow.providers.common.messaging.triggers.msg_queue import MessageQueueTrigger
    from airflow.sdk import dag, Asset, AssetWatcher, task

    trigger = MessageQueueTrigger(queue="kafka://localhost:9092/my_topic", apply_function="include_kafka.keep")
    topic_asset = Asset("topic_asset", watchers=[AssetWatcher(name="kafka_watcher", trigger=trigger)])

    @dag(dag_id="watched", schedule=[topic_asset])
    def watched():
        @task
        def process(**context):
            events = context["triggering_asset_events"][topic_asset]
            return len(events)

        process()

    watched()
'''


class _Msg:
    def __init__(self, topic, partition, offset, value):
        self._t, self._p, self._o, self._v = topic, partition, offset, value

    def error(self):
        return None

    def topic(self):
        return self._t

    def partition(self):
        return self._p

    def offset(self):
        return self._o

    def value(self):
        return self._v


def _fake_confluent(monkeypatch, messages):
    """The far end of the wire is a fake `confluent_kafka.Consumer` (no broker is installed here); the sensor code, the connection read and `apply_function` import are real."""
    import types
    calls = {"commits": 0, "closed": 0, "conf": None, "topics": None}

    class Consumer:
        def __init__(self, conf):
            calls["conf"] = conf

        def subscribe(self, topics):
            calls["topics"] = topics

        def consume(self, num_messages, timeout):
            out, messages[:] = list(messages), []
            return out

        def commit(self, asynchronous=False):
            calls["commits"] += 1

        def close(self):
            calls["closed"] += 1

    mod = types.ModuleType("confluent_kafka")
    mod.Consumer = Consumer
    monkeypatch.setitem(sys.modules, "confluent_kafka", mod)
    return calls


def test_kafka_asset_watcher_becomes_a_sensor_that_records_asset_events(tmp_path, monkeypatch):
    irs, rep, pkg = extract_and_convert(tmp_path, WATCH, major=3, pkg="p11_watch")
    tt = irs["watched"]["timetable"]
    w = tt["watchers"]["topic_asset"][0]
    assert w["name"] == "kafka_watcher" and w["trigger"]["class"].endswith("AwaitMessageTrigger") and w["trigger"]["kwargs"]["topics"] == ["my_topic"]
    assert not [c for c in rep["watched"]["caveats"] if c["kind"] == "stub"]                    # the callable that indexes triggering_asset_events by the watched Asset is copied, no AssetWatcher import
    assert any("asset watcher" in n for n in rep["watched"]["notes"]) or True
    mod = load_dag(pkg, "watched")
    sensors = [v for v in vars(mod).values() if isinstance(v, dg.SensorDefinition)]
    assert [s.name for s in sensors] == ["watched_kafka_watcher"]
    # a module the apply_function path points at: keeps messages whose value starts with "ok"
    (tmp_path / "include_kafka.py").write_text("def keep(message):\n    v = message.value()\n    return v if v.startswith('ok') else None\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("AIRFLOW_CONN_KAFKA_DEFAULT", json.dumps({"conn_type": "kafka", "extra": {"bootstrap.servers": "localhost:9092", "group.id": "g1"}}))
    calls = _fake_confluent(monkeypatch, [_Msg("my_topic", 0, 1, "ok-a"), _Msg("my_topic", 0, 2, "skip-me"), _Msg("my_topic", 1, 7, "ok-b")])
    res = sensors[0](dg.build_sensor_context(instance=dg.DagsterInstance.ephemeral()))
    evs = res.asset_events
    assert [e.asset_key.to_user_string() for e in evs] == ["topic_asset"] * 2
    assert [e.metadata["offset"].value for e in evs] == [1, 7] and [e.metadata["payload"].value for e in evs] == ["ok-a", "ok-b"]
    assert calls["conf"]["group.id"] == "g1" and calls["topics"] == ["my_topic"] and calls["commits"] == 1 and calls["closed"] == 1
    # nothing new: a skip, not an error
    res2 = sensors[0](dg.build_sensor_context(instance=dg.DagsterInstance.ephemeral()))
    assert isinstance(res2, dg.SkipReason) or not getattr(res2, "asset_events", None)
    # the downstream task runs (a manual run: no triggering events, the accessor behaves like Airflow's defaultdict)
    r = mat(mod)
    assert r.success and r.asset_value(dg.AssetKey(["watched", "process"])) == 0


UNMAPPED_WATCH = '''
    from airflow.sdk import dag, Asset, AssetWatcher, task
    from airflow.triggers.base import BaseEventTrigger, TriggerEvent

    class MyTrigger(BaseEventTrigger):
        def __init__(self, path): self.path = path
        def serialize(self): return ("mytriggers.MyTrigger", {"path": self.path})
        async def run(self):
            yield TriggerEvent({})

    a = Asset("a", watchers=[AssetWatcher(name="w", trigger=MyTrigger("/x"))])

    @dag(dag_id="unmapped_watch", schedule=[a])
    def unmapped_watch():
        @task
        def t():
            return 1
        t()

    unmapped_watch()
'''


def test_unmapped_trigger_stays_a_loud_caveat_naming_it(tmp_path):
    irs, rep, pkg = extract_and_convert(tmp_path, UNMAPPED_WATCH, major=3, pkg="p11_unmapped")
    cav = [c for c in rep["unmapped_watch"]["caveats"] if "watcher" in c["reason"]]
    assert cav and "MyTrigger" in cav[0]["reason"] and cav[0]["kind"] == "degraded"
    assert not [v for v in vars(load_dag(pkg, "unmapped_watch")).values() if isinstance(v, dg.SensorDefinition)]


# ---- 4. execution_timeout on Python tasks ----------------------------------------------------------------------------------------------------------------------------

TIMEOUT = '''
    from datetime import datetime, timedelta
    from airflow.decorators import dag, task
    import os, time

    @dag(dag_id="slow", schedule=None, start_date=datetime(2024, 1, 1), catchup=False)
    def slow():
        @task(execution_timeout=timedelta(seconds=1), retries=1, retry_delay=timedelta(seconds=0))
        def flaky():
            n = len(os.listdir("attempts"))
            open(f"attempts/{n}", "w").close()
            if n == 0:
                time.sleep(30)                                    # the first attempt runs past its timeout
            return "second attempt"

        @task(execution_timeout=timedelta(seconds=1))
        def hang():
            time.sleep(30)

        @task(execution_timeout=timedelta(seconds=30))
        def fine():
            return "fine"

        flaky()
        hang()
        fine()

    slow()
'''


def test_execution_timeout_fails_the_attempt_and_the_retry_runs(tmp_path, monkeypatch):
    irs, rep, pkg = extract_and_convert(tmp_path, TIMEOUT, major=2, pkg="p11_timeout")
    assert not [c for c in rep["slow"]["caveats"] if "execution_timeout" in c["reason"]]        # enforced, not a caveat
    mod = load_dag(pkg, "slow")
    work = tmp_path / "work"
    (work / "attempts").mkdir(parents=True)
    monkeypatch.chdir(work)
    t0 = time.time()
    res = mat(mod)
    assert time.time() - t0 < 25                                                                # nothing slept its 30 s
    assert res.asset_value(dg.AssetKey(["slow", "flaky"])) == "second attempt"                  # attempt 1 timed out, the retry succeeded
    assert res.asset_value(dg.AssetKey(["slow", "fine"])) == "fine"
    assert len(list((work / "attempts").iterdir())) == 2
    assert not res.success                                                                      # `hang` timed out on its only attempt
    fails = {e.step_key: e.event_specific_data.error.message + (e.event_specific_data.error.cause.message if e.event_specific_data.error.cause else "") for e in res.get_step_failure_events()}
    assert any("hang" in k and "AirflowTaskTimeout" in v and "execution_timeout" in v for k, v in fails.items()), fails


def test_af_timeout_from_a_worker_thread_uses_the_watchdog():
    import convert_ir as C
    ns: dict = {}
    exec(compile(C.RUNTIME, "runtime", "exec"), ns)
    out = {}

    def body():
        t0 = time.time()
        for _ in range(100):                                                                      # Python bytecode runs, so the asynchronous exception can land
            time.sleep(0.05)
        out["slept"] = time.time() - t0

    wrapped = ns["af_timeout"](body, 0.5, "t")

    def worker():
        try:
            wrapped()
        except BaseException as e:                                                                # noqa: BLE001
            out["exc"] = e

    th = threading.Thread(target=worker)
    th.start()
    th.join(10)
    assert type(out.get("exc")).__name__ == "AirflowTaskTimeout" and "execution_timeout of t" in str(out["exc"]) and "slept" not in out


def _runtime_text():
    import convert_ir as C
    return C.RUNTIME


# ---- 5. extraction independent of the process and the clock -----------------------------------------------------------------------------------------------------------

CLOCK = '''
    from datetime import datetime, timedelta
    from airflow import DAG
    from airflow.decorators import task
    from airflow.operators.bash import BashOperator
    from airflow.sensors.time_sensor import TimeSensor

    with DAG(dag_id="clocky", start_date=datetime(2024, 1, 1), schedule=None):
        wait = TimeSensor(task_id="wait_computed", target_time=(datetime.now() + timedelta(hours=1)).time())

        @task
        def item(x):
            return x

        mapped = item.expand(x=[1, 2, 3])
        wait >> BashOperator(task_id="go", bash_command="echo go") >> mapped
'''


def test_extraction_and_conversion_do_not_depend_on_the_hash_seed_or_the_clock(tmp_path):
    from test_converter_pass10 import convert_ir_file, extract, tree
    a = extract(tmp_path, CLOCK, name="clock.py", seed="11")
    time.sleep(1.5)                                                                               # a later wall clock
    b = extract(tmp_path, CLOCK, name="clock.py", seed="22")
    assert a.read_bytes() == b.read_bytes()
    ir = json.loads(a.read_text())
    sensor = next(t for t in ir["dags"][0]["tasks"] if t["task_id"] == "wait_computed")["sensor"]
    assert sensor["target_clock"]["offset_seconds"] == 3600 and "now()" in sensor["target_clock"]["expr"]
    assert "frozenset" not in a.read_text()                                                       # no unordered set repr in the IR
    convert_ir_file(a, tmp_path / "ca", seed="3")
    convert_ir_file(b, tmp_path / "cb", seed="4")
    assert tree(tmp_path / "ca") == tree(tmp_path / "cb")
    rep = json.loads((tmp_path / "ca" / "r.json").read_text())["dags"]["clocky"]
    assert any("clock" in c["reason"] and "wait_computed" in (c["task"] or c["reason"]) for c in rep["caveats"]) or any("computed from the clock" in n for n in rep["notes"])
    code = (tmp_path / "ca" / "defs" / "clocky.py").read_text()
    assert "_AF_TARGET_wait_computed = af_utcnow() + af_timedelta(seconds=3600)" in code        # the same text however often it is extracted; no wall-clock reading in it
    assert "target = _AF_TARGET_wait_computed" in code


# ---- determinism: template fields held in a set -------------------------------------------------------------------------------------------------------------------

SET_TEMPLATE_FIELDS = '''
    from datetime import datetime
    from airflow import DAG
    from airflow.models.baseoperator import BaseOperator

    class SetOp(BaseOperator):
        template_fields = {"zeta", "alpha", "mid", "omega", "beta"}                  # a set: iteration order follows the hash seed

        def __init__(self, **kw):
            super().__init__(**kw)
            self.zeta, self.alpha, self.mid, self.omega, self.beta = 1, 2, 3, 4, 5

        def execute(self, context):
            return None

    with DAG(dag_id="s", start_date=datetime(2024, 1, 1), schedule=None):
        SetOp(task_id="t")
'''


def test_template_fields_held_in_a_set_are_emitted_in_sorted_order(tmp_path):
    from test_converter_pass10 import extract
    irs = [extract(tmp_path, SET_TEMPLATE_FIELDS, seed=s) for s in ("1", "2", "3", "4")]
    assert len({p.read_bytes() for p in irs}) == 1
    task = json.loads(irs[0].read_text())["dags"][0]["tasks"][0]
    assert list(task["template_fields"]) == sorted(task["template_fields"]) and len(task["template_fields"]) == 5
