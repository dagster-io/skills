"""Materialize the converted DAGs in Dagster (in-process) and record each task's outcome and returned value.

args: <converted src dir> <ids.json> <report.json> <out.json>; the package that holds `defs/` is named by PARITY_PKG (default `pkg`)."""
import importlib, json, os, signal, sys, tempfile, warnings
warnings.filterwarnings("ignore")
srcdir, ids_file, report_file, out = sys.argv[1:5]
ids_file, report_file, out = os.path.abspath(ids_file), os.path.abspath(report_file), os.path.abspath(out)
sys.path.insert(0, srcdir)
if os.environ.get("PARITY_ENVIRONMENT"):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import environment as _penv                                     # Variables and Connections as the AIRFLOW_VAR_* / AIRFLOW_CONN_* variables the converted code reads
    _penv.apply_dagster(json.loads(os.environ["PARITY_ENVIRONMENT"]))
import dagster as dg
ids = json.load(open(ids_file)); report = json.load(open(report_file))["dags"]


def _project_resources(pkg):
    """The resources the merged project would give every asset: `dg` loads every `@dg.definitions` module under defs/ (the converter writes
    `defs/resources.py` for the connections), so collect their resources the same way `run_dagster.py` does. A module that fails to import
    is an error for every DAG, as it would fail `dg` for the whole project."""
    import pathlib, re as _re
    defs_pkg = importlib.import_module(f"{pkg}.defs")
    found = {}
    for f in sorted(pathlib.Path(next(iter(defs_pkg.__path__))).glob("*.py")):
        if f.stem == "__init__" or not _re.search(r"^\s*@(?:dg\.|dagster\.)?definitions\b|=\s*(?:dg\.|dagster\.)?Definitions\(", f.read_text(errors="replace"), _re.M):
            continue
        m = importlib.import_module(f"{pkg}.defs.{f.stem}")
        for v in list(vars(m).values()):
            d = v if isinstance(v, dg.Definitions) else (v() if type(v).__name__ == "LazyDefinitions" else None)
            if isinstance(d, dg.Definitions):
                found.update(dict(d.resources or {}))
    return found


try:
    _RESOURCES, _RESOURCES_ERROR = _project_resources(os.environ.get("PARITY_PKG", "pkg")), None
except BaseException as e:  # noqa: BLE001
    _RESOURCES, _RESOURCES_ERROR = {}, f"the project's definitions modules failed to load: {type(e).__name__}: {str(e)[:200]}"
import re
safe = lambda n: re.sub(r"\W", "_", n) if not re.sub(r"\W", "_", n)[:1].isdigit() else "_" + re.sub(r"\W", "_", n)
res = {}
_DATA = (json.loads(os.environ["PARITY_ENVIRONMENT"]).get("data") if os.environ.get("PARITY_ENVIRONMENT") else None)
def _norm(t):                                                       # each side has a data folder of its own: its path is written as {data}, so a value that holds a path compares equal
    return t.replace(_DATA, "{data}") if _DATA else t
class TO(Exception): pass
signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TO()))
os.chdir(tempfile.mkdtemp())
for did in ids:
    rep = report[did]
    try:
        if _RESOURCES_ERROR:
            raise RuntimeError(_RESOURCES_ERROR)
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
