"""provider_coverage.py on a tiny fixture: one fake provider wheel, a three-component fake registry and one DAG file. No network, nothing downloaded is imported or run
(the wheel is a zip of source text that is parsed with `ast`)."""
import json
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import provider_coverage as PC  # noqa: E402

OPERATORS = '''
from airflow.models import BaseOperator

class HttpOperator(BaseOperator):
    def __init__(self, *, endpoint=None, http_conn_id="x", **kwargs):
        pass

class FooBarOperator(BaseOperator):
    """Runs a foobar job."""
    def __init__(self, *, job_name, region, **kwargs):
        pass

class BaseFooOperator(BaseOperator):
    pass

class FooMixin:
    pass
'''
QUUX = '''
from airflow.sensors.base import BaseSensorOperator

class QuuxSensor(BaseSensorOperator):
    def __init__(self, *, key, **kwargs):
        pass
'''
HOOKS = '''
class FooBarHook:
    def __init__(self, conn_id=None):
        pass
'''
S3 = '''
from airflow.models import BaseOperator

class S3FrobnicateOperator(BaseOperator):
    def __init__(self, *, bucket, **kwargs):
        pass
'''
DAG = '''
from airflow import DAG
from airflow.providers.fake.operators.foobar import FooBarOperator, HttpOperator
from airflow.providers.fake.hooks.foobar import FooBarHook
import airflow.providers.fake.operators.s3 as s3ops

with DAG("d") as dag:
    FooBarOperator(task_id="a", job_name="j", region="r")
    FooBarOperator(task_id="b", job_name="j", region="r")
    HttpOperator(task_id="c")
    s3ops.S3FrobnicateOperator(task_id="d", bucket="b")
    FooBarHook(conn_id="c").foo()
'''


def _manifest(tmp: Path) -> Path:
    reg = tmp / "registry"
    comps = []
    for cid, cat, attrs in (("foobar_resource", "resource", ["resource_key", "job_name", "region"]), ("zzz_resource", "resource", ["resource_key"]), ("http_resource", "resource", ["base_url"])):
        d = reg / "resources" / cid
        d.mkdir(parents=True)
        (d / "schema.json").write_text(json.dumps({"attributes": {a: {"type": "string", "required": a == "resource_key"} for a in attrs}}))
        comps.append({"id": cid, "name": "".join(w.title() for w in cid.split("_")), "category": cat, "description": f"{cid} for tests", "path": f"resources/{cid}", "tags": [cid.split("_")[0]],
                      "keywords": [], "validation": {"level": "code"}})
    (reg / "manifest.json").write_text(json.dumps({"version": "1.0.0", "components": comps}))
    return reg


@pytest.fixture()
def fixture(tmp_path):
    prov = tmp_path / "providers"
    (prov / "wheels").mkdir(parents=True)
    with zipfile.ZipFile(prov / "wheels" / "apache_airflow_providers_fake-1.0.0-py3-none-any.whl", "w") as z:
        z.writestr("airflow/providers/fake/operators/foobar.py", OPERATORS)
        z.writestr("airflow/providers/fake/operators/s3.py", S3)
        z.writestr("airflow/providers/fake/sensors/quux.py", QUUX)
        z.writestr("airflow/providers/fake/hooks/foobar.py", HOOKS)
        z.writestr("airflow/providers/fake/tests/test_x.py", "class NotMeOperator: pass\n")          # tests are skipped
        z.writestr("airflow/providers/fake/__init__.py", "")
    (prov / "lock.json").write_text(json.dumps({"apache-airflow-providers-fake": {"version": "1.0.0", "filename": "x.whl", "sha256": "0"}}))
    (prov / "dagster_libs.json").write_text(json.dumps({"dagster-aws": {"exists": True}}))
    corpus = tmp_path / "repos"
    (corpus / "somerepo" / "dags").mkdir(parents=True)
    (corpus / "somerepo" / "dags" / "d.py").write_text(DAG)
    return prov, _manifest(tmp_path), corpus


def test_inventory_reads_the_wheel_statically(fixture):
    prov, _, _ = fixture
    inv = PC.inventory(prov)
    assert len(inv) == 1 and inv[0]["dist"] == "apache-airflow-providers-fake"
    names = {(c["class"], c["kind"]) for c in inv[0]["classes"]}
    assert names == {("HttpOperator", "operator"), ("FooBarOperator", "operator"), ("QuuxSensor", "sensor"), ("S3FrobnicateOperator", "operator"), ("FooBarHook", "hook")}
    foo = next(c for c in inv[0]["classes"] if c["class"] == "FooBarOperator")
    assert foo["args"] == ["job_name", "region"] and foo["doc"] == "Runs a foobar job."


def test_classes_usage_and_confidence(fixture):
    prov, reg, corpus = fixture
    res, md, team = PC.run_build(prov, reg, [corpus], None)
    rows = {r["class"]: r for r in res["rows"]}
    assert rows["HttpOperator"]["class_"] == "A" and rows["HttpOperator"]["via"] == "registry"          # read from registry_map.OPERATOR_MAP, not typed in the script
    assert rows["FooBarOperator"]["class_"] == "B" and rows["FooBarOperator"]["component"] == "foobar_resource"
    assert rows["FooBarOperator"]["confidence"] == "name-match"
    assert rows["FooBarOperator"]["arg_overlap"]["same_name"] == ["job_name", "region"]                  # the schema fields were read
    assert rows["FooBarHook"]["class_"] == "B"
    assert rows["S3FrobnicateOperator"]["class_"] == "C" and rows["S3FrobnicateOperator"]["lib"] == "dagster-aws"
    assert rows["QuuxSensor"]["class_"] == "D"
    assert rows["FooBarOperator"]["usage"] == {"uses": 2, "files": 1, "repos": 1, "eval_files": 0, "example_files": 0}
    assert rows["S3FrobnicateOperator"]["usage"]["uses"] == 1 and rows["FooBarHook"]["usage"]["uses"] == 1
    assert rows["QuuxSensor"]["usage"]["uses"] == 0
    t = res["summary"]["totals"]
    assert (t["operator"], t["sensor"], t["hook"]) == (3, 1, 1) and t["A"] + t["B"] + t["C"] + t["D"] == 5
    assert "Top 40 opportunities" in md and "Top 40 gaps" in md and "Data-quality tools" in md and "What was not verified" in md
    assert "`FooBarOperator`" in md and "name-match" in md
    assert "Top gaps" in team


def test_deterministic_and_dq_section(fixture):
    prov, reg, corpus = fixture
    a = PC.run_build(prov, reg, [corpus], None)
    b = PC.run_build(prov, reg, [corpus], None)
    assert json.dumps(a[0], sort_keys=True) == json.dumps(b[0], sort_keys=True) and a[1] == b[1] and a[2] == b[2]
    tools = {d["tool"] for d in a[0]["dq"]}
    assert {"Soda", "Great Expectations", "Monte Carlo", "Anomalo", "Deequ (PyDeequ)", "dbt tests (and Cosmos)"} <= tools


def test_curated_pairing_is_checked_against_the_schema(fixture, monkeypatch):
    prov, reg, corpus = fixture
    monkeypatch.setitem(PC.CURATED, "FooBarOperator", PC._c("B", "foobar_resource", "partial", "fixture", {"job_name": "job_name", "region": "nope"}))
    res, _, _ = PC.run_build(prov, reg, [corpus], None)
    r = next(r for r in res["rows"] if r["class"] == "FooBarOperator")
    assert "STALE" in r["confidence"] and "nope" in r["confidence"]            # a field that is not in schema.json is reported, not trusted
    monkeypatch.setitem(PC.CURATED, "FooBarOperator", PC._c("B", "foobar_resource", "partial", "fixture", {"job_name": "job_name", "region": "region"}))
    res, _, _ = PC.run_build(prov, reg, [corpus], None)
    r = next(r for r in res["rows"] if r["class"] == "FooBarOperator")
    assert r["confidence"].startswith("schema read") and r["covers"] == ["job_name", "region"] and r["missing"] == []
