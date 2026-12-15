#!/usr/bin/env python3
"""Provider coverage matrix: every Airflow provider operator, sensor and hook against the Dagster community-components registry, weighted by how
often real DAGs use it.  Deterministic and re-runnable; nothing downloaded is imported or executed.

    provider_coverage.py fetch  --out DATA_DIR                      download provider wheels from PyPI into DATA_DIR/wheels (+ lock.json with versions and sha256)
    provider_coverage.py build  --providers DATA_DIR --registry PKG_DIR --corpus ROOT [ROOT ...] --out-json F --out-md F [--out-team-md F]

`fetch` is the only step that uses the network, and it only writes files: wheels are zip archives that are READ (`zipfile`) and their Python
sources parsed with `ast`; no wheel is unpacked, installed or imported.  `build` is pure: the same inputs give byte-identical outputs.

Classes of a row (see CLASS_DOC): A the converter already uses a registry component/resource or an official dagster-* integration for it; B a
registry component fits and the converter does not use it; C an official dagster-* library fits and the converter does not use it; D neither exists.
Matching is a HEURISTIC; each row carries a confidence (`curated+schema` = a person read the component's schema.json and the pairing is in
CURATED; `name-match` = keyword scoring only, not read).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import re
import sys
import urllib.request
import warnings
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

OFFICIAL = """standard amazon google microsoft-azure microsoft-mssql microsoft-psrp microsoft-winrm microsoft-fabric snowflake databricks postgres mysql oracle odbc jdbc sqlite
common-sql common-io common-messaging http ssh sftp ftp smtp imap slack docker cncf-kubernetes apache-spark apache-hive apache-kafka apache-beam apache-livy apache-druid
apache-pinot apache-cassandra apache-flink apache-hdfs apache-impala apache-pig apache-kylin apache-sqoop apache-drill apache-iceberg trino presto redis mongo elasticsearch
opensearch dbt-cloud airbyte fivetran openai pinecone weaviate qdrant cohere pgvector pagerduty opsgenie discord telegram github jira atlassian-jira salesforce tableau
sendgrid teradata vertica exasol neo4j ydb dingding singularity papermill samba arangodb asana cloudant datadog grpc hashicorp influxdb jenkins mqtt segment stripe yandex
zendesk facebook apprise alibaba oci openfaas plexus qubole ibm-mq duckdb git anomalo dataquality dq sqlmesh clickhouse celery edge3 common-ai anthropic""".split()
OFFICIAL_PREFIX = "apache-airflow-providers-"
THIRD_PARTY = ["airflow-provider-great-expectations", "airflow-mcd", "astronomer-cosmos", "airflow-provider-fivetran-async", "airflow-provider-hightouch",
               "airflow-provider-census", "airflow-provider-hex", "airflow-dbt", "airflow-dbt-python", "airflow-provider-duckdb"]
PYPI = "https://pypi.org/pypi/{}/json"
SKIP_DIRS = ("/tests/", "/test/", "/example_dags/", "/system/", "/docs/", "/node_modules/")
KIND_SUFFIX = (("Operator", "operator"), ("Sensor", "sensor"), ("Hook", "hook"))
CLASS_DOC = {"A": "the converter already uses a registry component or resource, or an official dagster-* integration (resources.py), for it",
             "B": "a registry component fits and the converter does not use it",
             "C": "an official dagster-* integration library fits and the converter does not use it",
             "D": "no registry component and no official integration (gap)"}


# ---------------------------------------------------------------------------------------------------------------------------------------------
# fetch (network; writes files only)
# ---------------------------------------------------------------------------------------------------------------------------------------------
def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as r:       # noqa: S310  (fixed https PyPI host)
        return r.read()


def fetch(out: Path, packages: list[str] | None = None) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    (out / "wheels").mkdir(exist_ok=True)
    lock_path = out / "lock.json"
    lock: dict[str, Any] = json.loads(lock_path.read_text()) if lock_path.exists() else {}
    names = packages or [OFFICIAL_PREFIX + n for n in OFFICIAL] + THIRD_PARTY
    for name in names:
        have = lock.get(name)
        if have and "filename" in have and (out / "wheels" / have["filename"]).exists():
            continue                                          # pinned: a re-run reuses the locked wheel
        try:
            meta = json.loads(_get(PYPI.format(name)))
        except Exception as e:                                # 404 or network: recorded, not fatal
            lock[name] = {"error": str(e)[:80]}
            continue
        wheels = [u for u in meta["urls"] if u["packagetype"] == "bdist_wheel"]
        if not wheels:
            lock[name] = {"error": "no wheel"}
            continue
        u = wheels[0]
        data = _get(u["url"])
        sha = hashlib.sha256(data).hexdigest()
        if sha != u["digests"]["sha256"]:
            lock[name] = {"error": "sha256 mismatch"}
            continue
        (out / "wheels" / u["filename"]).write_bytes(data)
        lock[name] = {"version": meta["info"]["version"], "filename": u["filename"], "sha256": sha, "requires_python": meta["info"].get("requires_python")}
    lock_path.write_text(json.dumps(dict(sorted(lock.items())), indent=1, sort_keys=True) + "\n")
    libs = {}
    for lib in sorted(INTEGRATION_LIB_NAMES):                 # does the dagster-* package exist on PyPI (existence only; maintainer and coverage are not read)
        try:
            meta = json.loads(_get(PYPI.format(lib)))
            libs[lib] = {"exists": True, "version": meta["info"]["version"]}
        except Exception:
            libs[lib] = {"exists": False}
    (out / "dagster_libs.json").write_text(json.dumps(libs, indent=1, sort_keys=True) + "\n")
    return lock


# ---------------------------------------------------------------------------------------------------------------------------------------------
# inventory (static read of wheels)
# ---------------------------------------------------------------------------------------------------------------------------------------------
def _kind(cls: str) -> str | None:
    if cls.startswith(("Base", "Abstract", "_")) or "Base" in cls or cls.endswith(("Mixin", "Trigger")):
        return None
    for suf, kind in KIND_SUFFIX:
        if cls.endswith(suf) or cls.endswith(suf + "Async") or cls.endswith("Async" + suf):
            return kind
    return None


def _init_args(node: ast.ClassDef) -> list[str]:
    for b in node.body:
        if isinstance(b, ast.FunctionDef) and b.name == "__init__":
            a = b.args
            names = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
            return [n for n in names if n not in ("self", "args", "kwargs")]
    return []


def _module_of(path: str) -> str:
    p = path[:-3] if path.endswith(".py") else path
    p = p.replace("/", ".")
    return p[: -len(".__init__")] if p.endswith(".__init__") else p


def scan_wheel(path: Path) -> dict[str, Any]:
    """Classes (operator / sensor / hook) of one wheel, read statically.  Distribution name and version come from the wheel's METADATA text."""
    dist, version = path.name.split("-")[0].replace("_", "-"), path.name.split("-")[1]
    classes: list[dict[str, Any]] = []
    prefixes: set[str] = set()
    with zipfile.ZipFile(path) as z:
        names = sorted(z.namelist())
        for n in names:
            if not n.endswith(".py") or any(s in "/" + n for s in SKIP_DIRS) or ".dist-info" in n:
                continue
            try:
                tree = ast.parse(z.read(n).decode("utf-8", "replace"))
            except SyntaxError:
                continue
            mod = _module_of(n)
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    kind = _kind(node.name)
                    if kind is None:
                        continue
                    bases = [b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "" for b in node.bases]
                    classes.append({"module": mod, "class": node.name, "kind": kind, "args": _init_args(node), "bases": sorted(b for b in bases if b),
                                    "doc": (ast.get_docstring(node) or "").split("\n")[0][:160]})
    if dist.startswith(OFFICIAL_PREFIX):
        prefixes = {"airflow.providers." + dist[len(OFFICIAL_PREFIX):].replace("-", ".")}      # apache-airflow-providers-microsoft-azure -> airflow.providers.microsoft.azure
    else:
        prefixes = {c["module"].split(".")[0] for c in classes}                                    # a third-party package: its top-level module
    return {"dist": dist, "version": version, "wheel": path.name, "prefixes": sorted(prefixes), "classes": classes}


def inventory(providers_dir: Path) -> list[dict[str, Any]]:
    return [scan_wheel(w) for w in sorted((providers_dir / "wheels").glob("*.whl"))]


# ---------------------------------------------------------------------------------------------------------------------------------------------
# official dagster-* integration libraries (class C).  The table maps SERVICE TOKENS to a library.  `fetch` checks that each name exists on PyPI;
# who maintains it and what it covers were NOT read here, so `tier` records only what the author knows without reading code:
#   monorepo = in dagster-io/dagster (from memory); other = a PyPI name that exists (maintainer unverified, may be a community integration).
# ---------------------------------------------------------------------------------------------------------------------------------------------
INTEGRATION_LIBS: dict[str, dict[str, Any]] = {
    "dagster-aws": {"tier": "monorepo", "tokens": ["s3", "athena", "emr", "glue", "redshift", "ecs", "cloudwatch", "secretsmanager", "ssm", "lambda"],
                    "provides": "S3Resource/S3 IO manager, AthenaClientResource, RedshiftClientResource, EMR and ECS helpers, Glue/Lambda/EMR Pipes clients, CloudWatch, Secrets Manager"},
    "dagster-gcp": {"tier": "monorepo", "tokens": ["bigquery", "gcs", "dataproc"], "provides": "BigQueryResource, GCSResource, DataprocResource, BigQuery/GCS IO managers"},
    "dagster-azure": {"tier": "monorepo", "tokens": ["adls", "adls2", "wasb", "blob"], "provides": "ADLS2Resource, Azure Blob resource and IO managers"},
    "dagster-snowflake": {"tier": "monorepo", "tokens": ["snowflake"], "provides": "SnowflakeResource, Snowflake IO manager"},
    "dagster-databricks": {"tier": "monorepo", "tokens": ["databricks"], "provides": "DatabricksClientResource, Pipes Databricks client"},
    "dagster-dbt": {"tier": "monorepo", "tokens": ["dbt", "cosmos"], "provides": "DbtProjectComponent, DbtCliResource, DbtCloudClientResource"},
    "dagster-fivetran": {"tier": "monorepo", "tokens": ["fivetran"], "provides": "FivetranResource, FivetranWorkspaceComponent"},
    "dagster-airbyte": {"tier": "monorepo", "tokens": ["airbyte"], "provides": "AirbyteResource, AirbyteWorkspaceComponent"},
    "dagster-slack": {"tier": "monorepo", "tokens": ["slack"], "provides": "SlackResource"},
    "dagster-msteams": {"tier": "monorepo", "tokens": ["msteams", "teams"], "provides": "Teams resource and hooks"},
    "dagster-pagerduty": {"tier": "monorepo", "tokens": ["pagerduty"], "provides": "PagerDutyService resource"},
    "dagster-datadog": {"tier": "monorepo", "tokens": ["datadog"], "provides": "DatadogResource"},
    "dagster-openai": {"tier": "monorepo", "tokens": ["openai"], "provides": "OpenAIResource"},
    "dagster-anthropic": {"tier": "monorepo", "tokens": ["anthropic"], "provides": "AnthropicResource"},
    "dagster-gemini": {"tier": "monorepo", "tokens": ["gemini"], "provides": "GeminiResource"},
    "dagster-k8s": {"tier": "monorepo", "tokens": ["kubernetes", "k8s"], "provides": "execute_k8s_job, PipesK8sClient"},
    "dagster-docker": {"tier": "monorepo", "tokens": ["docker"], "provides": "execute_docker_container, PipesDockerClient"},
    "dagster-spark": {"tier": "monorepo", "tokens": ["spark"], "provides": "spark job configuration helpers (spark-submit)"},
    "dagster-ssh": {"tier": "monorepo", "tokens": ["ssh"], "provides": "SSHResource"},
    "dagster-duckdb": {"tier": "monorepo", "tokens": ["duckdb"], "provides": "DuckDBResource, IO managers"},
    "dagster-tableau": {"tier": "monorepo", "tokens": ["tableau"], "provides": "Tableau workspace component (refresh, sync assets)"},
    "dagster-powerbi": {"tier": "monorepo", "tokens": ["powerbi"], "provides": "Power BI workspace component"},
    "dagster-looker": {"tier": "monorepo", "tokens": ["looker"], "provides": "Looker component"},
    "dagster-census": {"tier": "monorepo", "tokens": ["census"], "provides": "Census sync resource"},
    "dagster-github": {"tier": "monorepo", "tokens": ["github"], "provides": "GithubResource"},
    "dagster-teradata": {"tier": "monorepo", "tokens": ["teradata"], "provides": "TeradataResource"},
    "dagster-ge": {"tier": "monorepo", "tokens": ["great_expectations", "greatexpectations"], "provides": "Great Expectations validation ops/assets"},
    "dagster-weaviate": {"tier": "other", "tokens": ["weaviate"], "provides": "WeaviateResource"},
    "dagster-qdrant": {"tier": "other", "tokens": ["qdrant"], "provides": "QdrantResource"},
    "dagster-kafka": {"tier": "other", "tokens": ["kafka"], "provides": "Kafka resources"},
    "dagster-salesforce": {"tier": "other", "tokens": ["salesforce"], "provides": "Salesforce resource"},
    "dagster-elasticsearch": {"tier": "other", "tokens": ["elasticsearch"], "provides": "Elasticsearch resource"},
    "dagster-dask": {"tier": "monorepo", "tokens": ["dask"], "provides": "Dask executor"},
    "dagster-datahub": {"tier": "monorepo", "tokens": ["datahub"], "provides": "DataHub emitters"},
    "dagster-hex": {"tier": "other", "tokens": ["hex"], "provides": "Hex resource"},
    "dagster-soda": {"tier": "other", "tokens": ["soda"], "provides": "Soda checks (the registry's soda_check says: DEPRECATED, use dagster-soda)"},
    "dagster-sftp": {"tier": "other", "tokens": ["sftp"], "provides": "SFTP resource"},
}
INTEGRATION_LIB_NAMES = sorted(INTEGRATION_LIBS)

# ---------------------------------------------------------------------------------------------------------------------------------------------
# what the converter already maps (A): read from the converter's own tables, not typed here
# ---------------------------------------------------------------------------------------------------------------------------------------------
COSMOS_A = re.compile(r"^Dbt(Run|Build|Seed|Snapshot|Test)(Local|Docker|Kubernetes|AwsEks|AwsEcs|AzureContainerInstance|GcpCloudRunJob|Virtualenv)?Operator$")


def converter_map() -> dict[str, dict[str, str]]:
    """class name -> {via: registry|integration|native, uses: ..., source: where in the converter}.  Imports the converter's own modules (no Dagster, no Airflow)."""
    import provider_ops as P
    import provider_ops_more as PM
    import registry_map as R
    out: dict[str, dict[str, str]] = {}

    def put(name: str, via: str, uses: str, source: str) -> None:
        out.setdefault(name, {"via": via, "uses": uses, "source": source})

    for row in R.OPERATOR_MAP:                                       # registry_map.OPERATOR_MAP
        uses = row["uses"]
        via = "integration" if "resources.py" in uses or row["shape"] == "plain" else "registry"
        for n in re.findall(r"[A-Z]\w*(?:Operator|Sensor)", row["operator"]):
            put(n, via, uses, "registry_map.OPERATOR_MAP")
    for n in R.RESOURCE_PLANS:                                       # registry_map.RESOURCE_PLANS (a plan names a registry resource)
        if n != "SqlQuery":
            put(n, "registry", "resource plan (see OPERATOR_MAP)", "registry_map.RESOURCE_PLANS")
    for n in sorted(P.SQL_OPS):
        put(n, "registry", "sql_url_resource", "provider_ops.SQL_OPS")
    for n in sorted(P.TYPES | set(PM.MORE_TYPES if hasattr(PM, "MORE_TYPES") else ()) | {t for h in PM.MORE.values() for t in h.types}):
        put(n, "integration", "plain-Python shim over a dagster-* resource (resources.py) or the call library", "provider_ops/provider_ops_more handlers")
    try:
        import convert_ir as C
        for n in sorted(C.S3_OPS | {"S3KeySensor"}):
            put(n, "integration", "dagster-aws S3Resource (resources.py)", "convert_ir.S3_OPS")
        for n in sorted(C.SNOWFLAKE_OPS - {"SQLExecuteQueryOperator"}):
            put(n, "integration", "dagster-snowflake SnowflakeResource (resources.py)", "convert_ir.SNOWFLAKE_OPS")
        for n in sorted(C.ELIDED | C.BRANCH | C.SHORT | C.CLOCK_BRANCH | C.TRIGGER | C.SENSORS | {"ExternalTaskSensor"}):
            put(n, "native", "converted by convert_ir.py itself (Python step, branch, skip, poll, job trigger or dropped)", "convert_ir constants")
        for m, n in sorted(C.SHIM_IMPORTS):
            if n.endswith("Hook"):
                put(n, "shim", "compatibility shim in the generated project (boto3 / requests / sqlite3 / env connection), not a registry resource", "convert_ir.SHIM_IMPORTS")
        for n in sorted(C.PY_TASKS | C.BASH):
            put(n, "registry" if n in ("PythonOperator", "BashOperator") else "native",
                "python_callable_asset" if n == "PythonOperator" else "shell_command_asset" if n == "BashOperator" else "Python step", "convert_ir.PY_TASKS/BASH")
    except Exception as e:                                           # the converter's main module could not be imported: say so, keep the rest
        out["__convert_ir_import_error__"] = {"via": "error", "uses": str(e)[:100], "source": "convert_ir"}
    return out


def converter_hints() -> dict[str, str]:
    """class name -> the registry component(s) the converter's report/caveat NAMES for hand replacement (convert_ir.OPERATOR_COMPONENTS and HINTS): named, not emitted."""
    out: dict[str, str] = {}
    try:
        import convert_ir as C
        for k, v in C.OPERATOR_COMPONENTS.items():
            out[k] = v
        for k, v in C.HINTS.items():
            if v.get("registry"):
                out.setdefault(k, ", ".join(v["registry"]))
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------------------------------------------------------------------------
# registry (read from the package's manifest.json and schema.json files)
# ---------------------------------------------------------------------------------------------------------------------------------------------
def load_registry(pkg: Path) -> dict[str, Any]:
    m = json.loads((pkg / "manifest.json").read_text())
    comps = {}
    for c in m["components"]:
        sp = pkg / c["path"] / "schema.json"
        attrs: list[str] = []
        required: list[str] = []
        if sp.exists():
            try:
                s = json.loads(sp.read_text())
                a = s.get("attributes") or s.get("properties") or {}
                attrs = sorted(a)
                required = sorted(k for k, v in a.items() if isinstance(v, dict) and v.get("required") is True) + sorted(s.get("required") or [])
            except Exception:
                pass
        comps[c["id"]] = {"id": c["id"], "category": c.get("category", ""), "name": c.get("name", ""), "description": c.get("description", ""), "vendor": c.get("vendor") or "",
                          "tags": c.get("tags") or [], "keywords": c.get("keywords") if isinstance(c.get("keywords"), list) else [], "validation": (c.get("validation") or {}).get("level"),
                          "deprecated": bool(c.get("deprecated")) or c.get("description", "").startswith("[DEPRECATED"), "attrs": attrs, "required": sorted(set(required))}
    dist = sorted(pkg.parent.glob("dagster_community_components-*.dist-info"))
    ver = dist[0].name[len("dagster_community_components-"):-len(".dist-info")] if dist else "unknown"
    return {"version_manifest": m.get("version"), "package_version": ver, "count": len(comps), "components": comps}


_TOK = re.compile(r"[A-Z][a-z]+|[A-Z]+(?![a-z])\d*|[a-z]+\d*|\d+")
GENERIC = frozenset("""operator sensor hook base operators sensors hooks transfers transfer create delete get list run start stop update submit execute check wait trigger async key object
objects bucket table tables dataset job jobs cluster query queries file files data to from in for with by and the of on at or is a an api sql cloud aws azure google gcp apache microsoft
microsoft amazon standard cncf common provider providers airflow resource resources asset assets component components source sink sync send load export import copy move put post call invoke start status result
results response request requests message messages event events record records format sql_ db database connection conn default custom generic general client service services manager
instance instances version type types name names new existing exists exist add remove set refresh describe fetch read write open close insert upsert merge select count value values
step steps task tasks batch batches pipeline pipelines workflow workflows flow flows run_ operation operations action actions upload download sync_ schedule schedules deploy deployment
ingestion integration reverse etl python build intelligence container model text wait local bulk watcher platform marketing language scan studio power notebook docs compile ai bi pub sub big """.split())
ACTIONS = frozenset("create delete get list run start stop update submit execute check wait trigger send load export import copy move put post call invoke refresh describe fetch read write open close insert upsert merge select count add remove set upload download".split())


def words(s: str) -> list[str]:
    return [w.lower() for w in _TOK.findall(s)]


JOINERS = frozenset({"to", "from", "and", "in", "for", "with", "by", "on", "of", "the"})


def pair_joins(ws: list[str]) -> list[str]:
    return [a + b for a, b in zip(ws, ws[1:]) if a not in JOINERS and b not in JOINERS]


def service_tokens(mod: str, cls: str, dist: str, prefix: str) -> tuple[dict[str, int], set[str]]:
    """(token -> weight, identity tokens): module stem 3, class words 2, distribution words 2.  Identity tokens are the module stem and the distribution words: the service the class belongs to."""
    tw: dict[str, int] = {}
    ident: set[str] = set()

    def add(t: str, w: int, is_ident: bool = False) -> None:
        if t and t not in GENERIC and not t.isdigit() and len(t) > 1:
            tw[t] = max(tw.get(t, 0), w)
            if is_ident:
                ident.add(t)

    rel = mod[len(prefix):].strip(".") if mod.startswith(prefix) else mod
    for seg in rel.split("."):
        if seg in GENERIC:
            continue
        ws = [w for w in seg.split("_") if w]
        for w in ws:
            add(w, 3, True)
        for j in pair_joins(ws):
            add(j, 3, True)
        add("".join(ws), 3, True)
    cw = words(cls)
    for w in cw:
        add(w, 2)
    for j in pair_joins(cw):
        add(j, 2)
    dw = [w for w in re.split(r"[-_.]", dist.replace(OFFICIAL_PREFIX, "").replace("airflow-provider-", "")) if w]
    for w in dw:
        add(w, 2, True)
    for j in pair_joins(dw):
        add(j, 2, True)
    return tw, ident


def component_tokens(c: dict[str, Any]) -> dict[str, int]:
    tw: dict[str, int] = {}

    def add(t: str, w: int) -> None:
        if t and t not in GENERIC and len(t) > 1:
            tw[t] = max(tw.get(t, 0), w)

    idw = [w for w in c["id"].split("_") if w]
    for w in idw:
        add(w, 3)
    for j in pair_joins(idw):
        add(j, 3)
    for w in words(c["name"]):
        add(w, 2)
    for v in re.split(r"[^a-z0-9]+", c["vendor"].lower()):
        add(v, 3)
    for t in c["tags"]:
        for w in re.split(r"[^a-z0-9]+", str(t).lower()):
            add(w, 2)
    for k in c["keywords"]:
        for w in re.split(r"[^a-z0-9]+", str(k).lower()):
            add(w, 1)
    return tw


CAT_PREF = {"hook": {"resource": 1.3, "integration": 1.0}, "sensor": {"sensor": 1.3, "observation": 1.2, "resource": 1.1},
            "operator": {"resource": 1.2, "ingestion": 1.0, "sink": 1.0, "reverse_etl": 1.0, "jobs": 1.0, "check": 1.0, "integration": 1.0}}
MATCH_MIN = 6.0


def match_registry(svc: dict[str, int], ident: set[str], kind: str, comps: dict[str, Any], ctoks: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    scored = []
    for cid, c in comps.items():
        ct = ctoks[cid]
        shared = sorted(t for t in svc if t in ct)
        score = sum(svc[t] * ct[t] for t in shared)
        if score < MATCH_MIN or not any(t in ident and ct[t] == 3 and len(t) >= 4 for t in shared):      # the service itself (module stem or provider name) must match an id/vendor token of the component
            continue
        score *= CAT_PREF.get(kind, {}).get(c["category"], 0.8)
        scored.append({"component": cid, "category": c["category"], "score": round(score, 1), "shared": shared, "validation": c["validation"], "deprecated": c["deprecated"]})
    scored.sort(key=lambda x: (-x["score"], x["component"]))
    return scored[:3]


def match_lib(svc: dict[str, int], libs_ok: set[str] | None) -> list[str]:
    hits = []
    for lib, d in INTEGRATION_LIBS.items():
        if libs_ok is not None and lib not in libs_ok:
            continue
        if any(t in svc and svc[t] >= 2 for t in d["tokens"]):
            hits.append(lib)
    return hits


# ---------------------------------------------------------------------------------------------------------------------------------------------
# corpus usage (static: ast over the DAG repos; nothing is executed)
# ---------------------------------------------------------------------------------------------------------------------------------------------
THIRD_PARTY_MODS = ("cosmos", "great_expectations_provider", "airflow_mcd", "fivetran_provider_async", "fivetran_provider", "airflow_dbt", "airflow_dbt_python", "airflow_provider_hightouch",
                    "airflow_provider_census", "airflow_provider_hex", "duckdb_provider", "anomalo")
IGNORE_DIRS = {".git", "node_modules", "site-packages", "venv", ".venv", "__pycache__"}
DQ_TEXT = {  # tool -> regex over the file text
    "soda": r"soda scan|\bfrom soda\b|\bimport soda\b|soda-core|SodaCL|soda\.scan|soda_core",
    "great_expectations": r"great_expectations|GreatExpectations|great_expectations_provider|GXValidate",
    "dbt test": r"dbt test|dbt build|DbtTest\w*Operator|DbtBuild\w*Operator|\"test\"\s*,\s*\"--select\"",
    "cosmos (dbt)": r"\bfrom cosmos\b|\bimport cosmos\b",
    "monte carlo": r"pycarlo|airflow_mcd|montecarlo|SimpleCircuitBreakerOperator",
    "anomalo": r"anomalo",
    "deequ": r"pydeequ|deequ",
    "elementary": r"\belementary\b|\bedr\b",
    "sql check operators": r"SQL(Column|Table|Check|Value|IntervalCheck|ThresholdCheck)\w*Operator|\w*CheckOperator",
}


def _dag_file_category(repo: str, rel: str, folders: list[str]) -> str | None:
    p = "/" + rel
    if repo == "apache_airflow":
        return "examples" if ("/example_dags/" in p or "/tests/system/" in p) else None
    if "/tests/" in p or "/.astro/" in p:
        return None
    return "eval" if any(rel == f or rel.startswith(f.rstrip("/") + "/") for f in folders) else "other"


def collect_files(roots: list[Path], manifest: dict[str, Any] | None) -> list[tuple[str, str, Path, str]]:
    import os
    folders = {r: v.get("dag_folders", []) for r, v in (manifest or {}).get("repos", {}).items()}
    out = []
    for root in roots:
        for repo in sorted(p.name for p in root.iterdir() if p.is_dir()):
            base = root / repo
            for dp, dn, fn in os.walk(base):
                dn[:] = sorted(d for d in dn if d not in IGNORE_DIRS)
                for f in sorted(fn):
                    if f.endswith(".py"):
                        full = Path(dp) / f
                        rel = str(full.relative_to(base))
                        cat = _dag_file_category(repo, rel, folders.get(repo, []))
                        if cat:
                            out.append((repo, rel, full, cat))
    return out


def scan_file(src: str) -> dict[tuple[str, str], int]:
    """(module, name) -> uses (calls and subclass bases) for names imported from airflow or a third-party provider module."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return {}
    imp: dict[str, tuple[str, str]] = {}
    mods: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module and (n.module.startswith("airflow") or n.module.split(".")[0] in THIRD_PARTY_MODS):
            for a in n.names:
                imp[a.asname or a.name] = (n.module, a.name)
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name.startswith("airflow") or a.name.split(".")[0] in THIRD_PARTY_MODS:
                    mods[a.asname or a.name.split(".")[0]] = a.name
    uses: dict[tuple[str, str], int] = defaultdict(int)
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef):
            for b in n.bases:
                _hit(b, imp, mods, uses)
        elif isinstance(n, ast.Call):
            _hit(n.func, imp, mods, uses)
    return dict(uses)


def _hit(node: ast.AST, imp: dict[str, tuple[str, str]], mods: dict[str, str], uses: dict[tuple[str, str], int]) -> None:
    if isinstance(node, ast.Name) and node.id in imp:
        uses[imp[node.id]] += 1
    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in mods:
        uses[(mods[node.value.id], node.attr)] += 1


def corpus_usage(files: list[tuple[str, str, Path, str]]) -> dict[str, Any]:
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    dq: dict[str, dict[str, Any]] = {k: {"files": 0, "repos": set(), "examples": 0} for k in DQ_TEXT}
    dq_re = {k: re.compile(v) for k, v in DQ_TEXT.items()}
    for repo, rel, full, cat in files:
        try:
            src = full.read_text(errors="replace")
        except OSError:
            continue
        if "airflow" not in src and "cosmos" not in src:
            continue
        for key, n in scan_file(src).items():
            r = rows.setdefault(key, {"uses": 0, "files": set(), "repos": set(), "eval_files": set(), "example_files": set()})
            r["uses"] += n
            tag = f"{repo}/{rel}"
            if cat == "examples":
                r["example_files"].add(tag)
            else:
                r["files"].add(tag)
                r["repos"].add(repo)
                if cat == "eval":
                    r["eval_files"].add(tag)
        for k, rx in dq_re.items():
            if rx.search(src):
                if cat == "examples":
                    dq[k]["examples"] += 1
                else:
                    dq[k]["files"] += 1
                    dq[k]["repos"].add(repo)
    return {"rows": {f"{m}::{n}": {"module": m, "name": n, "uses": v["uses"], "files": len(v["files"]), "repos": len(v["repos"]), "eval_files": len(v["eval_files"]),
                                   "example_files": len(v["example_files"])} for (m, n), v in sorted(rows.items())},
            "dq": {k: {"files": v["files"], "repos": len(v["repos"]), "example_files": v["examples"]} for k, v in dq.items()},
            "files_scanned": len(files), "files_by_category": {c: sum(1 for f in files if f[3] == c) for c in ("eval", "other", "examples")}}


# ---------------------------------------------------------------------------------------------------------------------------------------------
# curated pairings: a person read the registry component's schema.json (0.10.210) and the Airflow operator's signature.
#   `covers`: operator arguments that have a field in the component's schema.json (checked against the schema at build time);
#   `missing`: operator arguments with no field;  `fields`: the schema fields that carry them.  Keyed by class name.
# ---------------------------------------------------------------------------------------------------------------------------------------------
CURATED: dict[str, dict[str, Any]] = {}      # filled below


def _c(klass: str, component: str | None = None, fit: str = "", note: str = "", map: dict[str, str] | None = None, args_known: list[str] | None = None, lib: str | None = None,
       closest: str | None = None, supersedes_converter: bool = False) -> dict[str, Any]:
    return {"class": klass, "component": component, "fit": fit, "note": note, "map": map or {}, "args_known": args_known or [], "lib": lib, "closest": closest,
            "supersedes_converter": supersedes_converter, "evidence": f"schema.json of {component} (registry 0.10.210) read against the operator's __init__ signature" if component else note[:120]}


RES = "resource-only: gives the client; the hook's method calls stay plain Python in the asset"
CURATED.update({
    # --- the converter maps these with a plain-Python shim over a dagster-* library, and the registry has a component that mirrors the Airflow operator (adoption opportunity)
    "S3ListOperator": _c("B", "s3_list_keys_asset", "full", "registry description: mirrors Airflow's S3ListOperator; convert_ir HINTS still says there is no such component", {"bucket": "bucket", "prefix": "prefix", "delimiter": "delimiter"}, supersedes_converter=True),
    "S3CopyObjectOperator": _c("B", "s3_copy_object_asset", "partial", "no field for source_version_id, kms_key_id, kms_encryption_type", {"source_bucket_name": "source_bucket", "dest_bucket_name": "dest_bucket", "source_bucket_key": "source_key", "dest_bucket_key": "dest_key", "acl_policy": "acl", "meta_data_directive": "metadata_directive"}, supersedes_converter=True),
    "S3DeleteObjectsOperator": _c("B", "s3_delete_objects_asset", "partial", "keys only: no `prefix`, `from_datetime`, `to_datetime` selection", {"bucket": "bucket", "keys": "keys"}, supersedes_converter=True),
    "S3CreateObjectOperator": _c("B", "s3_create_object_asset", "partial", "no encrypt, acl_policy, encoding, compression", {"s3_bucket": "bucket", "s3_key": "key", "data": "data", "replace": "replace"}, supersedes_converter=True),
    "LocalFilesystemToS3Operator": _c("B", "s3_upload_file_asset", "partial", "no gzip, encrypt, acl_policy (`extra_args` may carry encrypt/acl)", {"filename": "local_path", "dest_key": "key", "dest_bucket": "bucket", "replace": "replace"}, supersedes_converter=True),
    "BigQueryInsertJobOperator": _c("B", "bigquery_query_asset", "partial", "`configuration.query` jobs only (query, params, destination_table, write_disposition); load jobs fit bigquery_load_from_gcs_asset; extract jobs bigquery_export_to_gcs_asset; copy jobs have no component",
                                    {"project_id": "project_id", "location": "location", "configuration": "query"}, supersedes_converter=True),
    "GCSToBigQueryOperator": _c("B", "bigquery_load_from_gcs_asset", "partial", "no schema_object, max_id_key, external_table, src_fmt_configs, time_partitioning (partition field/type are there)",
                                {"destination_project_dataset_table": "destination_table_id", "bucket": "source_uris", "source_objects": "source_uris", "source_format": "format", "write_disposition": "write_disposition", "create_disposition": "create_disposition", "skip_leading_rows": "skip_leading_rows",
                                 "field_delimiter": "csv_field_delimiter", "quote_character": "csv_quote", "allow_quoted_newlines": "csv_allow_quoted_newlines", "schema_fields": "table_schema"}),
    "CopyFromExternalStageToSnowflakeOperator": _c("B", "snowflake_copy_into_asset", "full", "registry description: mirrors this operator", {"table": "table", "stage": "stage", "files": "files", "pattern": "pattern", "schema": "schema", "database": "database", "copy_options": "file_format_options", "file_format": "file_format_name", "validation_mode": "validation_mode"}, supersedes_converter=True),
    "SnowflakeOperator": _c("B", "snowflake_sql_asset", "full", "registry description: mirrors SnowflakeOperator / SQLExecuteQueryOperator; class removed from the downloaded snowflake provider 6.22 (kept in corpus DAGs)",
                            {"sql": "sql", "parameters": "parameters", "warehouse": "session_warehouse", "database": "session_database", "schema": "session_schema", "role": "session_role"},
                            args_known=["sql", "snowflake_conn_id", "parameters", "autocommit", "warehouse", "database", "role", "schema", "authenticator", "session_parameters"], supersedes_converter=True),
    # --- data quality
    "GreatExpectationsOperator": _c("B", "great_expectations_check", "partial", "component is built on GX 0.x datasource / data connector / expectation suite; no checkpoint_name, batch_request, run_name, GX Cloud; reports one asset check per expectation (not one task result)",
                                    {"data_context_root_dir": "ge_context_root_dir", "expectation_suite_name": "expectation_suite_name", "data_asset_name": "data_asset_name"},
                                    args_known=["run_name", "conn_id", "data_context_root_dir", "data_context_config", "checkpoint_name", "checkpoint_config", "checkpoint_kwargs", "expectation_suite_name", "batch_request", "data_asset_name", "fail_task_on_validation_failure", "return_json_dict", "use_open_lineage"]),
    "GXValidateCheckpointOperator": _c("B", "great_expectations_check", "partial", "GX 1.x operators take Python callables (configure_checkpoint, configure_expectations, configure_batch_definition); the component takes a 0.x-style datasource and suite name: no checkpoint, no dataframe or batch definition, no GX Cloud"),
    "GXValidateBatchOperator": _c("B", "great_expectations_check", "partial", "same as GXValidateCheckpointOperator: callables with no field equivalent"),
    "GXValidateDataFrameOperator": _c("B", "great_expectations_check", "partial", "validates an in-memory dataframe; the component reads a configured datasource only"),
    "SimpleCircuitBreakerOperator": _c("B", "monte_carlo_check", "partial", "rule_uuid only: no `namespace`/`rule_name` lookup, `fail_open`, `runtime_variables`; timeout is seconds not minutes; credentials are two env vars, not an Airflow connection",
                                       {"rule_uuid": "rule_uuid", "timeout_in_minutes": "timeout_seconds", "mcd_session_conn_id": "mcd_token_env_var"}),
    "SQLColumnCheckOperator": _c("B", "enhanced_data_quality_checks", "partial", "field names only read: table_name, where_clause, null_check, row_count_check, custom_sql_check exist; the per-column `column_mapping` (min/max/unique_check/distinct_check with tolerances) has no one-to-one field; nested semantics NOT read", {"table": "table_name", "partition_clause": "where_clause"}),
    "SQLTableCheckOperator": _c("B", "enhanced_data_quality_checks", "partial", "`custom_sql_check`/`row_count_check` can express a table-level SQL assertion; the named-checks dict has no one-to-one field; nested semantics NOT read", {"table": "table_name", "partition_clause": "where_clause"}),
    "SQLCheckOperator": _c("D", None, "", "no component runs `sql` and fails when the first row is falsy (enhanced_data_quality_checks.custom_sql_check is the nearest; not verified to give that semantics)", closest="enhanced_data_quality_checks"),
    "SQLValueCheckOperator": _c("D", None, "", "no component compares a SQL scalar to pass_value with tolerance", closest="enhanced_data_quality_checks"),
    "SQLIntervalCheckOperator": _c("D", None, "", "no ratio-vs-days-back metric comparison component", closest="enhanced_data_quality_checks"),
    "SQLThresholdCheckOperator": _c("D", None, "", "no min/max threshold-on-SQL-scalar component", closest="enhanced_data_quality_checks"),
    "AnomaloRunCheckOperator": _c("D", None, "", "no Anomalo component (a `*_check` sibling of monte_carlo_check / sifflet_check / acceldata_check would fit: trigger run, poll, map result to an AssetCheckResult)"),
    "AnomaloPassFailOperator": _c("D", None, "", "same: no Anomalo component"),
    "AnomaloCheckRunResultOperator": _c("D", None, "", "same: no Anomalo component"),
    # --- reverse ETL / ELT triggers
    "CensusOperator": _c("B", "census_sync_asset", "partial", "runs a sync on materialization via dagster-census; no wait/poll fields; auth is an API key env var", {"sync_id": "sync_id", "census_conn_id": "api_key_env_var"}),
    "HightouchTriggerSyncOperator": _c("D", None, "", "no Hightouch component (dagster-hightouch exists on PyPI per fetch; not read)", closest="http_external_asset"),
    "LivyOperator": _c("B", "spark_livy_batch_asset", "partial", "no proxy_user, durable/deferrable; basic auth type not a field (request_headers only)",
                       {"file": "file", "class_name": "class_name", "conf": "spark_conf", "jars": "jars", "py_files": "py_files", "files": "files", "archives": "archives", "driver_memory": "driver_memory", "driver_cores": "driver_cores",
                        "executor_memory": "executor_memory", "executor_cores": "executor_cores", "num_executors": "num_executors", "queue": "queue", "name": "batch_name", "polling_interval": "poll_interval_seconds", "livy_conn_id": "livy_url", "extra_headers": "request_headers"}),
    "PapermillOperator": _c("B", "dagstermill_notebook_asset", "partial", "no parameters injection, output_nb, kernel_name, nbconvert fields (only notebook_path)", {"input_nb": "notebook_path"}),
    "S3ToRedshiftOperator": _c("B", "s3_to_database_asset", "partial", "loads through pandas/SQLAlchemy (`database_url`), not Redshift COPY: no copy_options, IAM role, upsert_keys, column_list; reads a file format (csv/json)",
                               {"table": "table_name", "s3_bucket": "s3_bucket", "s3_key": "s3_key", "schema": "schema_name"}),
    "HITLOperator": _c("B", "email_approval_gate", "partial", "an email approval (SMTP + IMAP reply) instead of Airflow 3's UI response; no options/defaults/multiple/assigned_users", {"subject": "subject_template", "body": "body_template", "response_timeout": "timeout_hours"}),
    "HITLEntryOperator": _c("B", "email_approval_gate", "partial", "the nearest approval gate is email-based; the form-entry (params) response has no equivalent"),
    "HITLBranchOperator": _c("B", "email_approval_gate", "partial", "approve/reject only; the chosen option does not select a downstream branch"),
    "ApprovalOperator": _c("B", "email_approval_gate", "partial", "approve/reject by email; Airflow's approval is answered in the UI"),
    # --- hooks (a resource that gives the client)
    "BigQueryHook": _c("B", "bigquery_resource", RES, "", {"location": "location"}),
    "GCSHook": _c("B", "gcs_resource", RES, ""),
    "SnowflakeHook": _c("B", "snowflake_resource", RES, ""),
    "PostgresHook": _c("B", "postgres_resource", RES, ""),
    "MySqlHook": _c("B", "mysql_resource", RES, ""),
    "OpenAIHook": _c("B", "openai_resource", RES, "", {"conn_id": "api_key_env_var"}),
    "DuckDBHook": _c("B", "duckdb_resource", RES, ""),
    "DbtCloudHook": _c("B", "dbt_cloud_resource", RES, "(the converter deliberately keeps its own DbtCloudClientResource: dbt_cloud_resource forces disable_schedule_on_trigger=True per registry_map.OPERATOR_MAP)", {"dbt_cloud_conn_id": "auth_token_env_var"}),
    "SlackWebhookHook": _c("B", "slack_resource", RES, "", {"slack_webhook_conn_id": "webhook_url_env_var"}),
    "DatabricksHook": _c("B", "databricks_resource", RES, "", {"databricks_conn_id": "token_env_var"}),
    "SFTPHook": _c("B", "sftp_resource", RES, ""),
    "SftpHook": _c("B", "sftp_resource", RES, ""),
    "WeaviateHook": _c("B", "weaviate_resource", RES, ""),
    "PagerdutyHook": _c("B", "pagerduty_resource", RES, ""),
    "ProduceToTopicOperator": _c("B", "kafka_resource", "resource-only: producer/consumer factories; the operator's producer_function callable stays Python", "", {"kafka_config_id": "bootstrap_servers"}),
    "ConsumeFromTopicOperator": _c("B", "kafka_resource", "resource-only: consumer factory; apply_function stays Python (kafka_to_database_asset covers consume-to-table)", "", {"kafka_config_id": "bootstrap_servers"}),
    # --- closest component has different semantics: counted as a gap, with the nearest named
    "DbtCloudJobRunSensor": _c("D", None, "", "dbt_cloud_job_sensor starts a Dagster job when a dbt Cloud run completes (event source); Airflow's sensor holds a step until a given run_id finishes", closest="dbt_cloud_job_sensor"),
    "GithubSensor": _c("D", None, "", "github_event_sensor triggers a run on repo events; GithubSensor polls an arbitrary PyGithub method until a processor returns truthy", closest="github_event_sensor"),
    "GithubTagSensor": _c("D", None, "", "github_event_sensor covers PR/push/issue events; waiting for a tag has no field", closest="github_event_sensor"),
    "BigQueryTableExistenceSensor": _c("D", None, "", "bigquery_table_observation_sensor emits observations; it does not hold a step open until the table exists", closest="bigquery_table_observation_sensor"),
    "SageMakerTrainingOperator": _c("D", None, "", "aws_sagemaker imports COMPLETED SageMaker jobs as assets (discovery); no component starts a training/transform/processing job and waits", closest="aws_sagemaker"),
    "SageMakerTransformOperator": _c("D", None, "", "same: aws_sagemaker only discovers finished jobs", closest="aws_sagemaker"),
    "SnsPublishOperator": _c("D", None, "", "no SNS component (pubsub_publish_asset is Google Pub/Sub)", closest="pubsub_publish_asset"),
    "FileTransferOperator": _c("D", None, "", "no object-store-to-object-store copy by URL across schemes (s3_copy_object_asset / gcs_copy_asset are single-scheme)", closest="gcs_copy_asset"),
})


# ---------------------------------------------------------------------------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------------------------------------------------------------------------
def _norm(a: str) -> str:
    return re.sub(r"[^a-z0-9]", "", a.lower().replace("_env_var", "").replace("_env", ""))


def arg_overlap(args: list[str], attrs: list[str]) -> tuple[list[str], list[str]]:
    """Operator __init__ arguments that have a same-named (normalised) schema field, and those that do not.  Name equality only: a different name for the same thing counts as missing."""
    skip = {"task_id", "owner", "retries", "retry_delay", "dag", "queue", "pool", "priority_weight", "trigger_rule", "depends_on_past", "email", "on_failure_callback",
            "on_success_callback", "on_retry_callback", "start_date", "end_date", "execution_timeout", "sla", "do_xcom_push", "wait_for_downstream", "params", "doc", "doc_md"}
    an = {_norm(a) for a in attrs}
    cov = sorted(a for a in args if a not in skip and _norm(a) in an)
    miss = sorted(a for a in args if a not in skip and _norm(a) not in an and not a.endswith(("conn_id", "_conn_id", "gcp_conn_id", "impersonation_chain", "deferrable", "poll_interval", "wait_for_completion")))
    return cov, miss


def build(inv: list[dict[str, Any]], reg: dict[str, Any], usage: dict[str, Any], libs_exist: dict[str, Any] | None) -> dict[str, Any]:
    conv = converter_map()
    hints = converter_hints()
    comps = reg["components"]
    ctoks = {cid: component_tokens(c) for cid, c in comps.items()}
    libs_ok = {k for k, v in libs_exist.items() if v.get("exists")} if libs_exist else None
    prefixes = sorted(((p, p_["dist"]) for p_ in inv for p in p_["prefixes"]), key=lambda x: -len(x[0]))
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rows: dict[str, dict[str, Any]] = {}
    for p in inv:
        for c in p["classes"]:
            key = f"{p['dist']}::{c['class']}"
            if key in rows:
                continue
            rows[key] = {"key": key, "dist": p["dist"], "version": p["version"], "prefix": p["prefixes"][0], "module": c["module"], "class": c["class"], "kind": c["kind"], "args": c["args"],
                         "doc": c["doc"], "legacy": False, "usage": {"uses": 0, "files": 0, "repos": 0, "eval_files": 0, "example_files": 0}}
            by_name[c["class"]].append(rows[key])
    # usage -> rows
    for uk, u in sorted(usage["rows"].items()):
        name, mod = u["name"], u["module"]
        if _kind(name) is None and name not in conv:
            continue                                                             # DAG, task, Asset, Param ... : framework, not an operator, sensor or hook
        cands = by_name.get(name, [])
        tgt = None
        if len(cands) == 1:
            tgt = cands[0]
        elif cands:
            tgt = next((r for r in cands if r["module"] == mod), None) or next((r for r in cands if mod.startswith(r["prefix"])), None)
        if tgt is None:                                                          # moved, renamed or removed in the downloaded release: keep as a legacy row, provider read from the import path
            dist = next((d for p_, d in prefixes if mod == p_ or mod.startswith(p_ + ".")), None)
            if dist is None:
                dist = "airflow-core (legacy import path)" if mod.startswith("airflow.") else mod.split(".")[0]
            key = f"{dist}::{name}"
            tgt = rows.setdefault(key, {"key": key, "dist": dist, "version": "", "prefix": next((p_ for p_, d in prefixes if d == dist), "airflow"), "module": mod, "class": name,
                                        "kind": _kind(name) or "operator", "args": [], "doc": "", "legacy": True, "usage": {"uses": 0, "files": 0, "repos": 0, "eval_files": 0, "example_files": 0}})
        for f in tgt["usage"]:
            tgt["usage"][f] = max(tgt["usage"][f], u[f]) if f == "repos" else tgt["usage"][f] + u[f]
    out = []
    for key, r in sorted(rows.items()):
        svc, ident = service_tokens(r["module"], r["class"], r["dist"], r["prefix"])
        cands = match_registry(svc, ident, r["kind"], comps, ctoks)
        libs = match_lib(svc, libs_ok)
        a = conv.get(r["class"])
        if a is None and r["dist"] == "astronomer-cosmos" and COSMOS_A.match(r["class"]):
            a = {"via": "integration", "uses": "dagster-dbt (DbtProjectComponent / DbtCliResource) via cosmos_ops.py", "source": "cosmos_ops.py"}
        cur = CURATED.get(r["class"])
        row = {k: r[k] for k in ("dist", "version", "module", "class", "kind", "legacy", "usage")}
        row["n_args"] = len(r["args"])
        row["args"] = r["args"][:12]
        row["doc"] = r["doc"]
        if r["class"] in hints:
            row["converter_hint"] = hints[r["class"]]
        row["registry_candidates"] = cands
        row["libs"] = libs
        if a and a["via"] != "error" and not (cur and cur.get("supersedes_converter")):
            row.update({"class_": "A", "via": a["via"], "uses": a["uses"], "evidence": a["source"], "confidence": "read from the converter's tables"})
            if cands:
                row["registry_alt"] = cands[0]["component"]
        elif cur:
            if a:
                row["converter_via"] = f"{a['via']}: {a['uses']}"
            comp = comps.get(cur.get("component", "")) if cur.get("component") else None
            row.update({"class_": cur["class"], "confidence": "curated", "evidence": cur.get("evidence", ""), "note": cur.get("note", ""), "fit": cur.get("fit", ""),
                        "component": cur.get("component"), "lib": cur.get("lib"), "closest": cur.get("closest")})
            if cur.get("component") and comp is None:
                row["confidence"] = f"curated (STALE: component {cur['component']} is not in this registry)"
            elif comp:
                args = r["args"] or cur.get("args_known", [])
                mp = cur.get("map", {})
                stale = [f for f in mp.values() if f not in comp["attrs"]]
                cov, miss = arg_overlap(args, comp["attrs"])
                cov = sorted(set(cov) | {a for a in args if a in mp})
                miss = [a for a in miss if a not in mp]
                row["covers"] = cov
                row["map"] = mp
                row["missing"] = miss
                row["schema_fields"] = comp["attrs"]
                row["confidence"] = "schema read" + ("" if r["args"] else " (operator signature from memory: class not in the downloaded wheel)")
                if stale:
                    row["confidence"] = "curated (STALE: fields not in schema: " + ", ".join(stale) + ")"
            else:
                row["confidence"] = "curated (no component to read)"
        elif cands:
            c0 = cands[0]
            comp = comps[c0["component"]]
            cov, miss = arg_overlap(r["args"], comp["attrs"])
            row.update({"class_": "B", "component": c0["component"], "confidence": "name-match", "evidence": f"keyword overlap {c0['shared']} (score {c0['score']})",
                        "arg_overlap": {"same_name": cov, "no_field": miss}})
        elif libs:
            row.update({"class_": "C", "lib": libs[0], "confidence": "name-match", "evidence": f"service token matches {libs[0]} ({INTEGRATION_LIBS[libs[0]]['provides']})"})
        else:
            row.update({"class_": "D", "confidence": "name-match", "evidence": "no registry component and no dagster-* library matched the service tokens"})
        out.append(row)
    return {"rows": out}


# ---------------------------------------------------------------------------------------------------------------------------------------------
# data-quality tools
# ---------------------------------------------------------------------------------------------------------------------------------------------
DQ_TOOLS: list[dict[str, Any]] = [
    {"tool": "Soda", "corpus": "soda", "search": [r"(?<![a-z])soda(?![a-z])"], "airflow": "no Airflow provider; `soda scan` in a BashOperator, or soda-core in a Python callable",
     "converter": "YES for `soda scan` in a BashOperator: SodaCheckComponent (`soda_check`) with one blocking asset check per SodaCL check (registry_map.OPERATOR_MAP, soda_shell.py)",
     "ask": "the registry marks `soda_check` as [DEPRECATED, use dagster-soda] in 0.10.210; tell the converter owners the replacement's component id and field names (the converter targets soda_check today)"},
    {"tool": "Great Expectations", "corpus": "great_expectations", "search": [r"great[ _]expectations", r"(?<![a-z])gx(?![a-z])"], "airflow": "airflow-provider-great-expectations 1.0.0 (GXValidateBatch/Checkpoint/DataFrame operators, GXCloudHook); the pre-1.0 GreatExpectationsOperator is what the corpus uses",
     "converter": "NO (nothing in the converter maps a Great Expectations operator; grep of scripts/ finds no operator handling)",
     "ask": "`great_expectations_check` takes a 0.x style datasource / data_connector / suite: add checkpoint, GX 1.x batch definition and dataframe validation, and GX Cloud"},
    {"tool": "dbt tests (and Cosmos)", "corpus": "dbt test", "search": [r"dbt[ _]test", r"dbt_command"], "airflow": "Cosmos DbtTestOperator / test nodes in DbtDag; `dbt test` or `dbt build` in a BashOperator",
     "converter": "YES: Cosmos -> dagster-dbt DbtProjectComponent (dbt tests become asset checks, cosmos_ops.py); BashOperator `dbt test|build` -> dbt_command_resource",
     "ask": "none evidenced; not checked whether a BashOperator `dbt test` routed to dbt_command_resource surfaces per-test results as asset checks (the Cosmos route does: cosmos_ops.py turns dbt tests into asset checks)"},
    {"tool": "Monte Carlo", "corpus": "monte carlo", "search": [r"monte[ _]?carlo", r"\bmcd\b"], "airflow": "airflow-mcd 0.3.13 (SimpleCircuitBreakerOperator, DbtOperator family, SessionHook)",
     "converter": "NO", "ask": "`monte_carlo_check` covers the circuit-breaker rule run; it needs rule lookup by name/namespace, fail_open, runtime variables, and the dbt-run upload (airflow_mcd DbtOperator family)"},
    {"tool": "Anomalo", "corpus": "anomalo", "search": [r"anomalo"], "airflow": "apache-airflow-providers-anomalo 0.3.0 (AnomaloRunCheck, AnomaloPassFail, AnomaloCheckRunResult operators, AnomaloJobCompleteSensor, AnomaloHook)",
     "converter": "NO", "ask": "NEW component `anomalo_check` (trigger run for table_name/check_ids, poll the job, one AssetCheckResult per check, must_pass flag)"},
    {"tool": "Deequ (PyDeequ)", "corpus": "deequ", "search": [r"deequ"], "airflow": "no Airflow provider; PyDeequ inside a Spark job (SparkSubmitOperator, EmrAddStepsOperator, Databricks)",
     "converter": "the Spark/EMR operator converts (spark_submit_resource / emr_resource), but its verification results do not become asset checks", "ask": "NEW component or a documented pattern: run a Deequ suite on Spark and map its metrics/constraints to AssetCheckResult"},
    {"tool": "SQL check operators (common-sql)", "corpus": "sql check operators", "search": [r"sql[ _]check", r"enhanced_data_quality"], "airflow": "apache-airflow-providers-common-sql 3.2.0: SQLCheck, SQLValueCheck, SQLIntervalCheck, SQLThresholdCheck, SQLColumnCheck, SQLTableCheck (+ BigQuery/Snowflake variants)",
     "converter": "NO (not mapped; they are not in provider_ops handlers)", "ask": "a `sql_check` component (sql or table + column_mapping/checks, partition_clause, tolerance, threshold) that returns AssetCheckResult; `enhanced_data_quality_checks` is the nearest, semantics not verified"},
    {"tool": "Elementary / re_data / Bigeye / Datafold / Metaplane / Lightup", "corpus": "elementary", "search": [r"(?<![a-z])elementary", r"(?<![a-z])re_data", r"bigeye", r"datafold", r"metaplane", r"lightup"], "airflow": "no provider in the downloaded set (bigeye, datafold, deequ names 404 on PyPI); elementary is a dbt package run via `edr` in a BashOperator",
     "converter": "NO", "ask": "none evidenced by the corpus; add only if customers use them"},
    {"tool": "Sifflet / Acceldata / Dataplex DQ / Glue DQ", "corpus": None, "search": [r"sifflet", r"acceldata", r"dataplex_dq", r"(?<![a-z])aws_glue"], "airflow": "Amazon provider: GlueDataQualityRuleSetEvaluationRun operator + sensor; Google provider: Dataplex data-quality operators",
     "converter": "NO", "ask": "registry has sifflet_check, acceldata_check, dataplex_dq_scan_results_asset (reads results only) and aws_glue (imports rulesets as assets): no component that STARTS a Glue DQ or Dataplex DQ scan and waits"},
]


def dq_section(reg: dict[str, Any], usage: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in DQ_TOOLS:
        rx = [re.compile(p, re.I) for p in t["search"]]
        hits = []
        for cid, c in reg["components"].items():
            hay = " ".join([cid, c["name"], " ".join(map(str, c["tags"])), " ".join(map(str, c["keywords"])), c["description"][:200]])
            if any(r.search(hay) for r in rx) and c["category"] in ("check", "resource", "integration", "source", "sensor", "observation", "infrastructure", "jobs", "decorator"):
                hits.append({"id": cid, "category": c["category"], "deprecated": c["deprecated"], "validation": c["validation"]})
        u = usage["dq"].get(t["corpus"]) if t["corpus"] else None
        out.append({**{k: t[k] for k in ("tool", "airflow", "converter", "ask")}, "registry": sorted(hits, key=lambda h: h["id"])[:8], "corpus": u})
    return out


# ---------------------------------------------------------------------------------------------------------------------------------------------
# summary and rendering
# ---------------------------------------------------------------------------------------------------------------------------------------------
def usage_key(r: dict[str, Any]) -> tuple[int, int, int, int, str]:
    u = r["usage"]
    return (-u["repos"], -u["files"], -u["example_files"], -u["uses"], r["dist"] + "::" + r["class"])


def stem(r: dict[str, Any], prefix_len: int = 0) -> str:
    parts = [p for p in r["module"].split(".") if p not in ("airflow", "providers", "operators", "sensors", "hooks", "transfers", "cloud", "aws", "common")]
    return parts[-1] if parts else r["dist"]


def summarize(rows: list[dict[str, Any]], inv: list[dict[str, Any]]) -> dict[str, Any]:
    prov: dict[str, dict[str, Any]] = {}
    for p in inv:
        prov[p["dist"]] = {"dist": p["dist"], "version": p["version"], "operator": 0, "sensor": 0, "hook": 0, "A": 0, "B": 0, "B_curated": 0, "C": 0, "D": 0, "uses_files": 0, "example_files": 0, "legacy": 0}
    for r in rows:
        d = prov.setdefault(r["dist"], {"dist": r["dist"], "version": "", "operator": 0, "sensor": 0, "hook": 0, "A": 0, "B": 0, "B_curated": 0, "C": 0, "D": 0, "uses_files": 0, "example_files": 0, "legacy": 0})
        if r["legacy"]:
            d["legacy"] += 1
        else:
            d[r["kind"]] += 1
        d[r["class_"]] += 1
        if r["class_"] == "B" and r["confidence"].startswith("schema read"):
            d["B_curated"] += 1
        d["uses_files"] += r["usage"]["files"]
        d["example_files"] += r["usage"]["example_files"]
    tot = {k: sum(p[k] for p in prov.values()) for k in ("operator", "sensor", "hook", "A", "B", "B_curated", "C", "D", "legacy")}
    via: dict[str, int] = defaultdict(int)
    for r in rows:
        if r["class_"] == "A":
            via[r["via"]] += 1
    return {"providers": sorted(prov.values(), key=lambda p: (-p["uses_files"], -p["example_files"], -(p["operator"] + p["sensor"] + p["hook"]), p["dist"])), "totals": tot, "A_via": dict(sorted(via.items()))}


def _u(r: dict[str, Any]) -> str:
    u = r["usage"]
    return f"{u['repos']}/{u['files']}/{u['example_files']}"


def _short(s: str, n: int = 150) -> str:
    s = " ".join(str(s).split()).replace("|", "/")
    return s if len(s) <= n else s[: n - 1] + "…"


def need_for_gap(r: dict[str, Any]) -> str:
    if r.get("note"):
        return r["note"]
    what = {"operator": "an asset/step component", "sensor": "a wait/poll component", "hook": "a resource"}[r["kind"]]
    args = ", ".join(r.get("args", [])[:6])
    return f"{what} for {stem(r)} ({r['dist'].replace('apache-airflow-providers-', '')}): {r.get('doc') or r['class']}" + (f" (arguments: {args})" if args else "")


def group_key_B(r: dict[str, Any]) -> str:
    return (r.get("component") or r.get("lib") or "?")


def render_md(res: dict[str, Any], lock: dict[str, Any], reg: dict[str, Any], usage: dict[str, Any], dq: list[dict[str, Any]], libs_exist: dict[str, Any] | None) -> str:
    rows = res["rows"]
    summ = res["summary"]
    t = summ["totals"]
    L: list[str] = []
    ok = {k: v for k, v in lock.items() if "error" not in v}
    miss = sorted(k for k, v in lock.items() if "error" in v)
    L += ["# Airflow provider coverage against the Dagster community-components registry", "",
          "Generated by `scripts/provider_coverage.py` (do not edit by hand; re-run it). Deterministic: the same downloaded wheels, registry and corpus give the same file.", "",
          "## What this is, and how far to trust it", "",
          f"- **Airflow side:** {len(ok)} wheels from PyPI (`fetch` pins versions and sha256 in `lock.json`), read statically (`zipfile` + `ast`; nothing unpacked, imported or run). "
          f"{t['operator']} operators, {t['sensor']} sensors and {t['hook']} hooks found in the downloaded releases (plus {t['legacy']} classes seen only in corpus DAGs: moved, renamed or removed since). Classes are found by name (`*Operator`, `*Sensor`, `*Hook`) in the wheel's modules, not by `provider.yaml`; base classes, mixins and triggers are skipped; `@task.*` decorators and DAG-level objects are not counted.",
          f"- **Registry side:** `dagster-community-components` **{reg['package_version']}**; its `manifest.json` lists **{reg['count']} components** (more than the ~1,461 quoted elsewhere; counted here as listed), and each component's `schema.json` is read.",
          f"- **Usage side:** static `ast` over {usage['files_scanned']} DAG files in the 33 cloned repos ({usage['files_by_category']['eval']} in the evaluation corpus's DAG folders, {usage['files_by_category']['other']} elsewhere in the non-Apache repos, {usage['files_by_category']['examples']} Apache Airflow example/system-test files). "
          "This is a small public corpus (Astronomer tutorials, Airflow's own examples), not a customer estate: it ranks what tutorials use. The three usage numbers in the tables are `repos/files/example-files` = distinct non-Apache repos / DAG files in them / Apache example files. Apache's per-provider system tests show which operators have documented examples, not real use.",
          "- **Class (A-D):** " + "; ".join(f"**{k}** {v}" for k, v in CLASS_DOC.items()) + ". A row mapped by the converter through a plain-Python shim or a dagster-* library, where the registry also has a component that mirrors the operator and a person verified it, is counted **B** (`supersedes the converter's route`).",
          "- **Confidence:** `schema read` = a person read the component's `schema.json` (0.10.210) and the operator's signature, and the script re-checks that every field named in the pairing still exists; `curated` = judged from descriptions only; `name-match` = keyword scoring on names/tags/keywords/vendor, **not read**. Do not treat a `name-match` B as an instruction: it says a registry component for the same SERVICE exists, not that it covers the operator's arguments.", "",
          "## Re-run", "",
          "```", "python3 scripts/provider_coverage.py fetch --out <DATA_DIR>          # network: writes wheels + lock.json + dagster_libs.json",
          "python3 scripts/provider_coverage.py build --providers <DATA_DIR> --registry <site-packages>/dagster_community_components \\",
          "    --corpus <dir of DAG repo clones> --manifest <corpus/manifest.json> --out-json out.json \\",
          "    --out-md reference/provider-coverage.md --out-team-md reference/provider-coverage-for-components-team.md", "```", "",
          "A one-page version for the components team: `provider-coverage-for-components-team.md`. Releases read: " + ", ".join(f"{d.replace('apache-airflow-providers-', '')} {v}" for d, v in sorted(res["inputs"]["wheels"].items())) + ".", "",
          "## Totals", "",
          "| Class | Rows | Meaning |", "|---|---:|---|"]
    for k in "ABCD":
        L.append(f"| {k} | {t[k]} | {CLASS_DOC[k]} |")
    L += ["", f"Of the {t['B']} B rows, {t['B_curated']} are `schema read`; the rest are `name-match` (service exists in the registry; fit not checked). "
          f"How class A rows are mapped: " + ", ".join(f"{k} {v}" for k, v in summ["A_via"].items()) + " (registry = a registry component/resource; integration = a dagster-* library resource inside the asset; shim = a compatibility shim in the generated project; native = converted by convert_ir.py itself).", "",
          "## Summary per provider", "",
          "Sorted by corpus use, then size. `op/sen/hook` = classes in the downloaded release; `legacy` = classes only seen in corpus DAGs; `B*` = of which `schema read`.", "",
          "| Provider (release) | op | sen | hook | legacy | A | B | B* | C | D | corpus files | example files |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for p in summ["providers"]:
        L.append(f"| {p['dist'].replace('apache-airflow-providers-', '')} {p['version']} | {p['operator']} | {p['sensor']} | {p['hook']} | {p['legacy']} | {p['A']} | {p['B']} | {p['B_curated']} | {p['C']} | {p['D']} | {p['uses_files']} | {p['example_files']} |")
    opp = sorted((r for r in rows if r["class_"] in ("B", "C")), key=lambda r: (r["confidence"].startswith("name-match"),) + usage_key(r))
    gap = sorted((r for r in rows if r["class_"] == "D"), key=usage_key)
    L += ["", "## Top 40 opportunities (B and C): a registry component or dagster-* library fits and the converter does not use it", "",
          "Ranked by corpus use (verified rows before name-match rows within the same use). Usage = repos/files/example-files.", "",
          "| # | Airflow class | Provider | Kind | Use | Class | Registry component or library | Fit | Covers (operator args with a schema field) | Not covered | Confidence |", "|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(opp[:40], 1):
        what = r.get("component") or r.get("lib") or ""
        cov = ", ".join(r.get("covers", [])[:6]) or ", ".join(r.get("arg_overlap", {}).get("same_name", [])[:6])
        mis = ", ".join(r.get("missing", [])[:6]) or ", ".join(r.get("arg_overlap", {}).get("no_field", [])[:6])
        fit = r.get("fit") or ""
        via = f" (converter today: {_short(r['converter_via'], 60)})" if r.get("converter_via") else (f" (converter's report only names: {_short(r['converter_hint'], 50)})" if r.get("converter_hint") else "")
        L.append(f"| {i} | `{r['class']}` | {r['dist'].replace('apache-airflow-providers-', '')} | {r['kind']} | {_u(r)} | {r['class_']} | `{what}`{via} | {_short(fit, 60)} | {_short(cov, 60)} | {_short(mis, 60)} | {r['confidence'].split(' (')[0]} |")
    L += ["", "Notes on the verified rows (what is missing, from the schema):", ""]
    for r in opp[:40]:
        if r.get("note") and r["confidence"].startswith("schema read"):
            L.append(f"- `{r['class']}` -> `{r.get('component')}`: {_short(r['note'], 260)}")
    L += ["", "## Top 40 gaps (D): no registry component and no dagster-* library", "",
          "| # | Airflow class | Provider | Kind | Use | What a component would need | Nearest registry component |", "|---|---|---|---|---|---|---|"]
    for i, r in enumerate(gap[:40], 1):
        L.append(f"| {i} | `{r['class']}` | {r['dist'].replace('apache-airflow-providers-', '')} | {r['kind']} | {_u(r)} | {_short(need_for_gap(r), 170)} | {('`' + r['closest'] + '`') if r.get('closest') else ''} |")
    # groups
    gg: dict[str, dict[str, Any]] = {}
    for r in gap:
        k = f"{r['dist'].replace('apache-airflow-providers-', '')}: {stem(r)}"
        g = gg.setdefault(k, {"n": 0, "files": 0, "ex": 0, "classes": []})
        g["n"] += 1
        g["files"] += r["usage"]["files"]
        g["ex"] += r["usage"]["example_files"]
        g["classes"].append(r["class"])
    L += ["", "### Gaps grouped by service (many operators of one service are one component)", "", "| Service | D classes | corpus files | example files | Examples |", "|---|---:|---:|---:|---|"]
    for k, g in sorted(gg.items(), key=lambda kv: (-kv[1]["files"], -kv[1]["ex"], -kv[1]["n"], kv[0]))[:25]:
        L.append(f"| {k} | {g['n']} | {g['files']} | {g['ex']} | {_short(', '.join(sorted(g['classes'])[:5]), 110)} |")
    # A with registry alternative (unverified)
    alt = [r for r in rows if r["class_"] == "A" and r.get("registry_alt") and r["via"] in ("integration", "shim") and r["dist"] != "astronomer-cosmos"]
    L += ["", "## Mapped by the converter through a library or shim, where a registry component of the same service exists (name-match, not verified)", "",
          "| Class | Converter route | Registry component (same service) | Use |", "|---|---|---|---|"]
    for r in sorted(alt, key=usage_key)[:25]:
        L.append(f"| `{r['class']}` | {r['via']}: {_short(r['uses'], 70)} | `{r['registry_alt']}` | {_u(r)} |")
    # data quality
    L += ["", "## Data-quality tools", "", "Registry components found by keyword search of id/name/tags/keywords/description (categories check, resource, integration, source, sensor, observation, infrastructure, jobs). Corpus = files / repos (non-Apache) mentioning the tool.", "",
          "| Tool | Airflow side | Converter today | Registry (keyword search) | Corpus | Ask of the components team / converter |", "|---|---|---|---|---|---|"]
    for d in dq:
        regs = ", ".join(f"`{h['id']}`" + (" (DEPRECATED)" if h["deprecated"] else "") for h in d["registry"]) or "none"
        c = f"{d['corpus']['files']} files / {d['corpus']['repos']} repos (+{d['corpus']['example_files']} Apache example files)" if d["corpus"] else "not scanned"
        L.append(f"| {d['tool']} | {_short(d['airflow'], 150)} | {_short(d['converter'], 150)} | {_short(regs, 150)} | {c} | {_short(d['ask'], 200)} |")
    L += ["", "Data-quality components, read (0.10.210 `schema.json` fields):", ""]
    for cid in ("soda_check", "great_expectations_check", "monte_carlo_check", "sifflet_check", "acceldata_check", "pandera_asset_check", "freshness_check", "enhanced_data_quality_checks"):
        c = reg["components"].get(cid)
        if c:
            L.append(f"- `{cid}` ({c['validation']}{', DEPRECATED' if c['deprecated'] else ''}): {_short(', '.join(c['attrs'][:14]), 200)}")
    L += ["", "## What was not verified", "",
          "- Every `name-match` row (see Confidence). Fit was checked only for the rows marked `schema read`, and only for field NAMES: the meaning of nested fields (for example `enhanced_data_quality_checks.null_check`) and runtime behaviour were not run. Nothing live was run, no component was executed.",
          "- Operator arguments come from each class's own `__init__` (inherited arguments from base classes are not followed), so a `Not covered` list can miss inherited arguments and over-report arguments with a different name for the same thing.",
          "- Where a class is not in the downloaded wheel (removed or moved: `GreatExpectationsOperator`, `SnowflakeOperator`, ...), its signature in a `schema read` row is from memory and the row says so.",
          "- Official `dagster-*` libraries: `fetch` checked that each package name exists on PyPI" + ((" (missing on PyPI: " + (", ".join(sorted(k for k, v in libs_exist.items() if not v.get('exists'))) or "none of the " + str(len(libs_exist)) + " names") + ")") if libs_exist else " (not checked: no dagster_libs.json)") + "; who maintains each one and what it covers were NOT read, and `tier: other` entries may be community integrations. `dagster-component search` was not run (not installed in the registry venv); matching is the script's own.",
          f"- {len(miss)} requested packages had no usable wheel on PyPI: {', '.join(m.replace('apache-airflow-providers-', '') for m in miss) or 'none'}.",
          "- Usage is from a public tutorial/example corpus; it under-represents operators that only appear in private estates. The registry manifest count in this file is what the manifest lists; some entries carry `unavailable_reason` (a pip dependency missing where the manifest was generated), which was not treated as unavailability.",
          "- The converter's class A list is read from its own tables (`registry_map.OPERATOR_MAP`, `RESOURCE_PLANS`, `provider_ops` handlers, `convert_ir` constants). An operator the converter handles in code that is not in those tables is shown as not mapped.", ""]
    return "\n".join(L)


def render_team(res: dict[str, Any], dq: list[dict[str, Any]], reg: dict[str, Any]) -> str:
    rows = res["rows"]
    n_wheels = len(res["inputs"]["wheels"])
    t = res["summary"]["totals"]
    opp = sorted((r for r in rows if r["class_"] == "B" and r["confidence"].startswith("schema read")), key=usage_key)
    gap = sorted((r for r in rows if r["class_"] == "D"), key=usage_key)
    L = ["# Provider coverage: what the converter needs from the registry (one page)", "",
         "From `provider-coverage.md` in this folder (generated by `scripts/provider_coverage.py`; full tables, per-provider counts and method there; ranked by how many real DAGs in our corpus use each operator, not by how many exist). "
         f"We compared {t['operator']} Airflow operators, {t['sensor']} sensors and {t['hook']} hooks ({n_wheels} downloaded packages) with the registry's {reg['count']} components (release {reg['package_version']}): "
         f"**{t['A']}** are already converted, **{t['B']}** have a registry component of the same service the converter does not use (**{t['B_curated']}** of those checked against `schema.json`, the rest only matched by name), **{t['C']}** have only a dagster-* library, **{t['D']}** have nothing. "
         "The corpus is small and public (tutorials and Airflow examples): treat the order as a first cut. Everything below was read statically; nothing live was run.", "",
         "## Top gaps (no component): what to add", "", "| Airflow operator | Why it matters (corpus: repos/files/Apache examples) | What the component would need |", "|---|---|---|"]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in gap:
        groups.setdefault((r["dist"], stem(r)), []).append(r)
    ordered = sorted(groups.values(), key=lambda g: usage_key(g[0]))
    for g in ordered[:12]:
        r = g[0]
        more = f" (+{len(g) - 1} more {r['dist'].replace('apache-airflow-providers-', '')} {stem(r)} classes)" if len(g) > 1 else ""
        L.append(f"| `{r['class']}` ({r['dist'].replace('apache-airflow-providers-', '')}){more} | {_u(r)} | {_short(need_for_gap(r), 190)} |")
    L += ["", "## Top opportunities (component exists; checked against its schema)", "", "| Airflow operator | Registry component | Corpus | What is missing |", "|---|---|---|---|"]
    for r in opp[:12]:
        L.append(f"| `{r['class']}` | `{r['component']}` | {_u(r)} | {_short(r.get('note') or ', '.join(r.get('missing', [])[:6]), 170)} |")
    L += ["", "## Data-quality tools", ""]
    for d in dq[:7]:
        regs = ", ".join(f"`{h['id']}`" for h in d["registry"][:3]) or "none"
        L.append(f"- **{d['tool']}**: registry {regs}. {_short(d['ask'], 230)}")
    L += ["", "## Not verified", "",
          "Rows marked `name-match` in the full file only say a component for the same service exists; fit, nested field meaning and behaviour were not checked or run. "
          "`dagster-component search` was not run. Operator arguments come from each class's own `__init__` (inherited ones are not followed). Corpus use is tutorial-grade, not a customer estate.", ""]
    return "\n".join(L)


# ---------------------------------------------------------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------------------------------------------------------
def run_build(providers: Path, registry: Path, corpus: list[Path], manifest: Path | None) -> tuple[dict[str, Any], str, str]:
    inv = inventory(providers)
    reg = load_registry(registry)
    man = json.loads(manifest.read_text()) if manifest and manifest.exists() else None
    usage = corpus_usage(collect_files(corpus, man)) if corpus else {"rows": {}, "dq": {k: {"files": 0, "repos": 0, "example_files": 0} for k in DQ_TEXT}, "files_scanned": 0, "files_by_category": {"eval": 0, "other": 0, "examples": 0}}
    lp = providers / "dagster_libs.json"
    libs = json.loads(lp.read_text()) if lp.exists() else None
    lock = json.loads((providers / "lock.json").read_text()) if (providers / "lock.json").exists() else {}
    res = build(inv, reg, usage, libs)
    res["summary"] = summarize(res["rows"], inv)
    dq = dq_section(reg, usage, res["rows"])
    res["dq"] = dq
    res["inputs"] = {"wheels": {p["dist"]: p["version"] for p in inv}, "registry_components": reg["count"], "corpus_files": usage["files_scanned"], "corpus_by_category": usage["files_by_category"]}
    return res, render_md(res, lock, reg, usage, dq, libs), render_team(res, dq, reg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--out", required=True, type=Path)
    b = sub.add_parser("build")
    b.add_argument("--providers", required=True, type=Path)
    b.add_argument("--registry", required=True, type=Path)
    b.add_argument("--corpus", nargs="*", default=[], type=Path)
    b.add_argument("--manifest", type=Path)
    b.add_argument("--out-json", type=Path)
    b.add_argument("--out-md", type=Path)
    b.add_argument("--out-team-md", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        lock = fetch(a.out)
        print(f"{sum('error' not in v for v in lock.values())} wheels, {sum('error' in v for v in lock.values())} unavailable")
        return 0
    res, md, team = run_build(a.providers, a.registry, a.corpus, a.manifest)
    if a.out_json:
        a.out_json.write_text(json.dumps(res, indent=1, sort_keys=True) + "\n")
    if a.out_md:
        a.out_md.write_text(md)
    if a.out_team_md:
        a.out_team_md.write_text(team)
    t = res["summary"]["totals"]
    print(f"A {t['A']}  B {t['B']} (schema read {t['B_curated']})  C {t['C']}  D {t['D']}  ({t['operator']} operators, {t['sensor']} sensors, {t['hook']} hooks, {t['legacy']} legacy)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
