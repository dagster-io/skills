"""Materialize the converted DAGs in Dagster (in-process) and record each task's outcome and returned value.

args: <converted src dir> <ids.json> <report.json> <out.json>; the package that holds `defs/` is named by PARITY_PKG (default `pkg`)."""
import importlib, importlib.util, json, os, signal, sys, tempfile, warnings
warnings.filterwarnings("ignore")
srcdir, ids_file, report_file, out = sys.argv[1:5]
ids_file, report_file, out = os.path.abspath(ids_file), os.path.abspath(report_file), os.path.abspath(out)
sys.path.insert(0, srcdir)


def _load_harness(filename):
    """Load a harness module by path so it cannot shadow the project's modules."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"missing harness file {filename} in {os.path.dirname(path)}")
    spec = importlib.util.spec_from_file_location("_parity_" + os.path.splitext(filename)[0], path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


import dagster as dg
ids = json.load(open(ids_file)); report = json.load(open(report_file))["dags"]


_DATA = None
_stage = "the parity harness could not load its files"
try:
    _environment = _load_harness("environment.py") if os.environ.get("PARITY_ENVIRONMENT") else None
    project_resources = _load_harness("project_resources.py").project_resources
    if _environment:
        _stage = "the parity environment (PARITY_ENVIRONMENT) could not be applied"
        _env = json.loads(os.environ["PARITY_ENVIRONMENT"])
        _DATA = _env.get("data")
        _environment.apply_dagster(_env)      # Variables and Connections as the AIRFLOW_VAR_* / AIRFLOW_CONN_* variables the converted code reads
    _stage = "the project's definitions modules failed to load"
    _RESOURCES, _RESOURCES_ERROR = project_resources(os.environ.get("PARITY_PKG", "pkg"))[0], None
except Exception as e:  # noqa: BLE001
    _RESOURCES, _RESOURCES_ERROR = {}, f"{_stage}: {type(e).__name__}: {str(e)[:1000]}"
import re
safe = lambda n: re.sub(r"\W", "_", n) if not re.sub(r"\W", "_", n)[:1].isdigit() else "_" + re.sub(r"\W", "_", n)
res = {did: {"error": _RESOURCES_ERROR} for did in ids} if _RESOURCES_ERROR else {}
def _norm(t):                                                       # each side has a data folder of its own: its path is written as {data}, so a value that holds a path compares equal
    return t.replace(_DATA, "{data}") if _DATA else t
class TO(Exception): pass
signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TO()))
os.chdir(tempfile.mkdtemp())
for did in ([] if _RESOURCES_ERROR else ids):
    rep = report[did]
    try:
        mod = importlib.import_module(f"{os.environ.get('PARITY_PKG', 'pkg')}.defs.{safe(did)}")
        assets = [v for v in vars(mod).values() if isinstance(v, dg.AssetsDefinition) and not isinstance(v, dg.AssetChecksDefinition)]      # the structural asset checks are not assets
        signal.alarm(300)
        r = dg.materialize(assets, resources=_RESOURCES, raise_on_error=False)       # the connections from defs/resources.py, as the merged project would supply them
        tasks = {}
        events = r.get_asset_materialization_events()
        keys_ok = {e.asset_key.to_user_string() for e in events}
        marked = {e.asset_key.to_user_string(): getattr(e.materialization.metadata.get("airflow/state"), "value", None) for e in events}      # a gated task that did not run, or failed
        skipped = {k for k, v in marked.items() if v == "skipped"}
        for tid, key in rep["task_keys"].items():
            ak = dg.AssetKey(key.split("/"))
            val = None
            try: val = r.asset_value(ak)
            except Exception: pass
            tasks[tid] = {"state": "skipped" if key in skipped else (marked[key] if marked.get(key) in ("failed", "upstream_failed") else ("success" if key in keys_ok else "not_materialized")), "value": _norm(repr(val))[:300] if val is not None else "None"}
        res[did] = {"state": "success" if r.success else "failed", "tasks": tasks}
    except TO: res[did] = {"error": "timeout 300s"}
    except BaseException as e: res[did] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally: signal.alarm(0)
json.dump(res, open(out, "w"), indent=1)
print("dagster ran", len(res), "DAGs;", sum(1 for v in res.values() if v.get("state") == "success"), "succeeded;", sum(1 for v in res.values() if "error" in v), "errors")
