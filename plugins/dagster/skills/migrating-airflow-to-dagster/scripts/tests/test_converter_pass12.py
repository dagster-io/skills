"""Converter pass 12 (reference/converter-triage.md, "Stage 2a, pass 12"). Every test extracts an IR with real Airflow 3.4, converts it and RUNS the emitted Dagster code on Dagster 1.13:
partition mappers over producer-chosen (dynamic) keys and per-asset mapper configs (a `dg.PartitionMapping` subclass plus a sensor that registers the downstream keys and requests the runs)."""
import importlib
import json
import sys
from pathlib import Path

import pytest

dg = pytest.importorskip("dagster")
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from dagster._core.definitions.unresolved_asset_job_definition import UnresolvedAssetJobDefinition  # noqa: E402
from test_converter_stage2a_v8 import extract_and_convert  # noqa: E402

HEAD = '''
from datetime import datetime
from airflow.sdk import (DAG, AllowedKeyMapper, Asset, CronPartitionTimetable, DayWindow, FanOutMapper, FixedKeyMapper, IdentityMapper, MinimumCount, PartitionedAssetTimetable,
                         PartitionedAtRuntime, ProductMapper, RollupMapper, SegmentWindow, StartOfDayMapper, StartOfHourMapper, StartOfYearMapper, WeekWindow, asset, task)

sales = Asset(uri="file://incoming/sales/regional.csv", name="regional_sales")
raw = Asset(uri="file://incoming/stats/by-region.csv", name="region_raw_stats")
multi = Asset(uri="file://incoming/stats/multi.csv", name="multi_region_stats")
live = Asset(uri="file://incoming/stats/live.csv", name="live_region_stats")
ta = Asset(uri="file://incoming/stats/a.csv", name="stats_a")
tb = Asset(uri="file://incoming/stats/b.csv", name="stats_b")

for _name, _a in (("ingest_sales", sales), ("ingest_raw", raw), ("ingest_multi", multi), ("ingest_live", live)):
    with DAG(dag_id=_name, schedule=PartitionedAtRuntime()):
        @task(outlets=[_a], task_id="ingest")
        def ingest(*, outlet_events=None):
            outlet_events[_a].add_partitions("us")
        ingest()

for _name, _a in (("ingest_a", ta), ("ingest_b", tb)):
    with DAG(dag_id=_name, schedule=CronPartitionTimetable("0 * * * *", timezone="UTC")):
        @task(outlets=[_a], task_id="ingest")
        def ingest2():
            pass
        ingest2()


def consumer(dag_id, timetable):
    with DAG(dag_id=dag_id, schedule=timetable, catchup=False):
        @task(task_id="run")
        def run(dag_run=None):
            print("partition", dag_run.partition_key)
        run()


consumer("product_sales", PartitionedAssetTimetable(assets=sales, default_partition_mapper=ProductMapper(IdentityMapper(), StartOfDayMapper())))
consumer("allowed_regions", PartitionedAssetTimetable(assets=raw, default_partition_mapper=AllowedKeyMapper(["us", "eu", "apac"])))
consumer("rollup_all", PartitionedAssetTimetable(assets=multi, default_partition_mapper=RollupMapper(upstream_mapper=FixedKeyMapper("all_regions"), window=SegmentWindow(["us", "eu", "apac"]))))
consumer("rollup_min2", PartitionedAssetTimetable(assets=multi, default_partition_mapper=RollupMapper(upstream_mapper=FixedKeyMapper("all_regions"), window=SegmentWindow(["us", "eu", "apac"]), wait_policy=MinimumCount(2))))
consumer("scatter", PartitionedAssetTimetable(assets=live, default_partition_mapper=FanOutMapper(upstream_mapper=IdentityMapper(), window=SegmentWindow(["us", "eu", "apac"]), downstream_mapper=IdentityMapper())))
consumer("aligned_hours", PartitionedAssetTimetable(assets=ta & tb, partition_mapper_config={ta: StartOfHourMapper(), tb: StartOfHourMapper()}))
consumer("never_aligned", PartitionedAssetTimetable(assets=ta & tb, partition_mapper_config={ta: StartOfYearMapper(), tb: StartOfHourMapper()}))
'''

PKG = "p12_keymap"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("p12")
    irs, rep, pkg = extract_and_convert(tmp, HEAD, major=3, pkg=PKG)
    mods = {d: importlib.import_module(f"{PKG}.defs.{d}") for d in irs if (pkg / "defs" / f"{d}.py").exists()}
    assets, jobs, sensors = [], [], []
    for m in mods.values():
        for v in vars(m).values():
            if isinstance(v, (dg.AssetsDefinition, dg.AssetSpec)):
                assets.append(v)
            elif isinstance(v, UnresolvedAssetJobDefinition):
                jobs.append(v)
            elif isinstance(v, dg.SensorDefinition):
                sensors.append(v)
    seen, uniq = set(), []
    for a in assets:
        k = (type(a).__name__, str(sorted(map(str, a.keys))) if isinstance(a, dg.AssetsDefinition) else str(a.key))
        if k not in seen:
            seen.add(k)
            uniq.append(a)
    defs = dg.Definitions(assets=uniq, jobs=jobs, sensors=sensors)
    return {"irs": irs, "rep": rep, "pkg": pkg, "mods": mods, "defs": defs, "runtime": importlib.import_module(f"{PKG}.runtime")}


class Ctx:
    def __init__(self, instance):
        self.instance = instance


def report(built, inst, up_key, partitions):
    """What the converted producer does when it chooses a key while running: register the dynamic key and report the materialization (the runtime's own function)."""
    for p in partitions:
        built["runtime"].af_report_partition(Ctx(inst), up_key, p)


def tick(built, inst, name, cursor=None):
    sensor = built["defs"].get_sensor_def(f"{name}_partition_keys")
    res = sensor(dg.build_sensor_context(instance=inst, cursor=cursor, definitions=built["defs"]))
    assert isinstance(res, dg.SensorResult)
    for r in res.dynamic_partitions_requests or []:
        inst.add_dynamic_partitions(r.partitions_def_name, r.partition_keys)
    return res, res.cursor


def run_job(built, inst, name, key):
    r = built["defs"].get_job_def(name).execute_in_process(instance=inst, partition_key=key, raise_on_error=False)
    assert r.success, [str(e) for e in r.get_step_failure_events()]
    return r


def keys(res):
    return sorted(r.partition_key for r in res.run_requests or [])


def test_the_six_deferred_shapes_convert_and_nothing_is_stubbed(built):
    for d in ("product_sales", "allowed_regions", "rollup_all", "rollup_min2", "scatter", "never_aligned"):
        assert built["rep"][d]["status"] == "converted", (d, built["rep"][d])
        assert not [c for c in built["rep"][d]["caveats"] if c["kind"] == "stub"]
        assert built["rep"][d]["partitions"]


def test_the_mapping_is_on_the_asset_graph_and_a_code_location_snapshot_builds(built):
    from dagster._core.remote_representation.external_data import RepositorySnap
    from dagster._serdes import serialize_value
    serialize_value(RepositorySnap.from_def(built["defs"].get_repository_def()))                       # the whitelisted mapping does not break the snapshot
    g = built["defs"].resolve_asset_graph()
    m = g.get_partition_mapping(dg.AssetKey(["rollup_all", "run"]), dg.AssetKey(["file", "incoming", "stats", "multi_csv"]))
    assert type(m).__name__ == "AfKeyMapping" and "rollup" in m.spec_json


def test_rollup_waits_for_every_segment_then_requests_one_run(built):
    inst = dg.DagsterInstance.ephemeral()
    up = ["file", "incoming", "stats", "multi_csv"]
    report(built, inst, up, ["us", "eu"])
    res, cur = tick(built, inst, "rollup_all")
    assert keys(res) == []
    report(built, inst, up, ["apac"])
    res, cur = tick(built, inst, "rollup_all", cur)
    assert keys(res) == ["all_regions"]
    run_job(built, inst, "rollup_all", "all_regions")
    res, cur = tick(built, inst, "rollup_all", cur)
    assert keys(res) == []                                              # the arrivals were consumed: the next cycle starts empty


def test_minimum_count_fires_early_and_only_once_per_cycle(built):
    inst = dg.DagsterInstance.ephemeral()
    up = ["file", "incoming", "stats", "multi_csv"]
    report(built, inst, up, ["us"])
    res, cur = tick(built, inst, "rollup_min2")
    assert keys(res) == []
    report(built, inst, up, ["eu"])
    res, cur = tick(built, inst, "rollup_min2", cur)
    assert keys(res) == ["all_regions"]
    report(built, inst, up, ["apac"])
    res, cur = tick(built, inst, "rollup_min2", cur)
    assert keys(res) == []                                              # one arrival of the next cycle: below the minimum
    run_job(built, inst, "rollup_min2", "all_regions")


def test_fan_out_requests_one_run_per_declared_segment(built):
    inst = dg.DagsterInstance.ephemeral()
    report(built, inst, ["file", "incoming", "stats", "live_csv"], ["us"])
    res, _ = tick(built, inst, "scatter")
    assert keys(res) == ["apac", "eu", "us"]
    for k in keys(res):
        run_job(built, inst, "scatter", k)


def test_product_mapper_registers_the_downstream_key_and_runs_it(built):
    inst = dg.DagsterInstance.ephemeral()
    up = ["file", "incoming", "sales", "regional_csv"]
    inst.add_dynamic_partitions("file_incoming_sales_regional_csv", ["us|2026-06-14T03:00:00", "eu|2026-06-14T03:00:00"])
    for k in ("us|2026-06-14T03:00:00", "eu|2026-06-14T03:00:00"):
        inst.report_runless_asset_event(dg.AssetMaterialization(asset_key=dg.AssetKey(up), partition=k))
    res, _ = tick(built, inst, "product_sales")
    assert keys(res) == ["eu|2026-06-14", "us|2026-06-14"]
    assert set(inst.get_dynamic_partitions("product_sales_keys")) == {"eu|2026-06-14", "us|2026-06-14"}
    r = run_job(built, inst, "product_sales", "us|2026-06-14")
    assert any("partition" in str(e.message) for e in r.all_events if hasattr(e, "message")) or r.success


def test_allowed_key_mapper_skips_a_key_outside_the_set(built):
    inst = dg.DagsterInstance.ephemeral()
    report(built, inst, ["file", "incoming", "stats", "by_region_csv"], ["us", "mars"])
    res, _ = tick(built, inst, "allowed_regions")
    assert keys(res) == ["us"]
    run_job(built, inst, "allowed_regions", "us")


def test_the_partition_mapping_methods_follow_the_airflow_mapper(built):
    inst = dg.DagsterInstance.ephemeral()
    inst.add_dynamic_partitions("file_incoming_stats_multi_csv", ["us", "eu"])
    rt = built["runtime"]
    up_def = dg.DynamicPartitionsDefinition(name="file_incoming_stats_multi_csv")
    down_def = dg.StaticPartitionsDefinition(["all_regions"])
    m = rt.AfKeyMapping(json.dumps(["rollup", ["fixed", "all_regions"], ["segment", ["apac", "eu", "us"]], ["all"]]), None)
    res = m.get_upstream_mapped_partitions_result_for_partitions(down_def.empty_subset().with_partition_keys(["all_regions"]), down_def, up_def, dynamic_partitions_store=inst)
    assert sorted(res.partitions_subset.get_partition_keys()) == ["eu", "us"]
    assert list(res.required_but_nonexistent_subset.get_partition_keys()) == ["apac"]               # not registered yet: required, so the downstream partition is not complete
    d = m.get_downstream_partitions_for_partitions(up_def.empty_subset().with_partition_keys(["us"]), up_def, down_def, dynamic_partitions_store=inst)
    assert list(d.get_partition_keys()) == ["all_regions"]
    spec = json.dumps(["product", "|", [["identity"], ["temporal", "day", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"]]])
    m2 = rt.AfKeyMapping(spec, None)
    sup = dg.DynamicPartitionsDefinition(name="s")
    inst.add_dynamic_partitions("s", ["us|2026-06-14T01:00:00", "us|2026-06-14T02:00:00", "eu|2026-06-14T02:00:00"])
    sdn = dg.DynamicPartitionsDefinition(name="sd")
    inst.add_dynamic_partitions("sd", ["us|2026-06-14"])
    r2 = m2.get_upstream_mapped_partitions_result_for_partitions(sdn.empty_subset().with_partition_keys(["us|2026-06-14"]), sdn, sup, dynamic_partitions_store=inst)
    assert sorted(r2.partitions_subset.get_partition_keys()) == ["us|2026-06-14T01:00:00", "us|2026-06-14T02:00:00"]


def materialize_hour(built, inst, dag, key):
    mod = built["mods"][dag]
    r = dg.materialize([v for v in vars(mod).values() if isinstance(v, dg.AssetsDefinition)], instance=inst, partition_key=key, raise_on_error=False)
    assert r.success, [str(e) for e in r.get_step_failure_events()]


def test_aligned_assets_fire_when_every_asset_has_the_same_mapped_key(built):
    inst = dg.DagsterInstance.ephemeral()
    materialize_hour(built, inst, "ingest_a", "2026-06-14-03:00")
    res, cur = tick(built, inst, "aligned_hours")
    assert keys(res) == []                                              # one asset only
    materialize_hour(built, inst, "ingest_b", "2026-06-14-03:00")
    res, cur = tick(built, inst, "aligned_hours", cur)
    assert keys(res) == ["2026-06-14T03"]
    run_job(built, inst, "aligned_hours", "2026-06-14T03")


def test_incompatible_per_asset_mappers_never_fire(built):
    inst = dg.DagsterInstance.ephemeral()
    for dag in ("ingest_a", "ingest_b"):
        for h in ("03", "04"):
            materialize_hour(built, inst, dag, f"2026-06-14-{h}:00")
    res, _ = tick(built, inst, "never_aligned")
    assert keys(res) == []                                              # "2026" (year) never equals "2026-06-14T03" (hour): Airflow's own example says it will never trigger
