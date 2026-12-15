"""The sandbox configuration the behaviour harness gives every execution (the original DAG, the converter, a rewrite, and the worker-side `compare_behavior.py`): one definition, so a worker's own run is set up exactly like the measurement."""
from __future__ import annotations

from pathlib import Path
from typing import Any


def conn_uri(cid: str, root: Path) -> str:
    c = cid.lower()
    if "sqlite" in c:
        return f"sqlite:///{root / 'data' / 'app.db'}"
    if "http" in c:
        return "http://eval-http.test"
    if "smtp" in c or "email" in c:
        return "smtp://eval-smtp.test:25"
    if c.startswith("aws") or "s3" in c:
        return "aws://"
    return f"generic://eval-host.test/{cid}"


def trace_cfg(roots: list[Any], exclude: list[Any] | None = None, cap: int = 20000) -> dict[str, Any]:
    """the observation layer's configuration (parity/call_trace.py): the directories or files whose functions are the USER's code on this side of the comparison."""
    return {"roots": [str(r) for r in roots], "exclude": [str(r) for r in (exclude or [])], "cap": cap}


def safe_module(dag_id: str) -> str:
    import re
    n = re.sub(r"\W", "_", dag_id)
    return "_" + n if n[:1].isdigit() else n


# Per-DAG harness options (the second pool's recoveries). Every option is OFF unless a profile names it, so the measurements made before them are unchanged; both sides of a comparison get the same profile.
#   retry_cap     every task's retry delay is 0 (the retry count is kept), on BOTH routes (Airflow: `retry_delay`; converter: the retry policy's and `RetryRequested`'s wait, capped at execution time while the declared delay stays recorded), so a first failure is classified at once instead of waiting out `up_for_retry` until the timeout
#   seed_dirs     repo-relative folders copied whole into the working directory (`include/`, `data/`: an Airflow project runs with its root as the cwd)
#   plugins       repo-relative folder that is Airflow's plugins folder (custom timetables, priority-weight strategies)
#   run_conf      the dag run's conf (Airflow: `dag.test(run_conf=...)`), for params without a usable default
#   http_shapes   {url substring: JSON body}: the HTTP stand-in answers a URL containing the substring with that body (the real API's shape) instead of `{"ok": true}`; both sides
#   sqlite_conns  connection ids that are remapped to the sandbox SQLite database (SQL operators then run on SQLite); a DAG whose baseline then fails by design is not used
#   moto_server   path of a Python that has `moto[server]`: S3 is a local moto server (AWS_ENDPOINT_URL) so s3fs / ObjectStoragePath work; the in-process mock cannot serve async clients
#   s3_buckets    bucket names created (empty) before the run, for a DAG that expects its bucket to exist
#   pythonpath    a list of repo-relative folders (or one string) put on sys.path, e.g. ["dags", "plugins", "."] (a project whose DAG files import siblings that live in the dags folder above them)
#   environment   {"variables": {name: value}, "connections": {id: {conn_type, host, extra, ...}}, "dirs": [...]}: REAL values instead of the placeholders; `{cwd}` and `{data}` are the sandbox's working and data folders.
#                 Applied as AIRFLOW_VAR_* / AIRFLOW_CONN_* (JSON) on every side, and ALSO as rows of the throwaway Airflow metadata database on the Airflow side (a `@provide_session` operator reads rows, never the environment)
#   partners      [{"dag_id", "file"}]: DAGs run first, in the same project and metadata database, for a DAG that waits on or reads what another DAG produces
PROFILE_KEYS = ("retry_cap", "seed_dirs", "plugins", "run_conf", "http_shapes", "sqlite_conns", "partners", "pythonpath", "moto_server", "s3_buckets", "environment")


def load_profile(path: Path | None, key: str) -> dict[str, Any]:
    """the profile of one DAG key from a JSON file {"*": defaults, "<repo>::<dag_id>": {...}} (the entry overrides the defaults); {} when there is no file or no entry."""
    import json
    if path is None or not Path(path).exists():
        return {}
    d = json.loads(Path(path).read_text())
    prof = {**(d.get("*") or {}), **(d.get(key) or {})}
    bad = sorted(set(prof) - set(PROFILE_KEYS) - {"note"})
    if bad:
        raise ValueError(f"unknown harness profile option(s) {bad} for {key}")
    return prof


def sandbox_cfg(root: Path, spec: dict[str, Any], cap: float | None = None, seed: dict[str, str] | None = None, trace: dict[str, Any] | None = None, profile: dict[str, Any] | None = None, repo_root: Path | None = None) -> dict[str, Any]:
    profile = profile or {}
    conns = {c: conn_uri(c, root) for c in spec.get("connections", [])}
    for c in profile.get("sqlite_conns") or []:
        conns[c] = f"sqlite:///{root / 'data' / 'app.db'}"
    env_ = profile.get("environment") or {}
    for c in env_.get("connections") or {}:
        conns.pop(c, None)
    out = {"trace": trace, "root": str(root), "connections": conns, "variables": {v: "eval-variable" for v in spec.get("variables", []) if v not in (env_.get("variables") or {})}, "sleep_cap": cap, "seed": seed or {}}
    if env_:
        out["environment"] = env_
    if profile.get("http_shapes"):
        out["http_shapes"] = profile["http_shapes"]
    if profile.get("moto_server"):
        out["moto_server"] = profile["moto_server"]
    if profile.get("s3_buckets"):
        out["s3_buckets"] = list(profile["s3_buckets"])
    if profile.get("pythonpath") and repo_root is not None:
        roots = [profile["pythonpath"]] if isinstance(profile["pythonpath"], str) else profile["pythonpath"]       # several import roots (dags/, plugins/, include parent): a list; one root may be a plain string
        out["pythonpath"] = [str(Path(repo_root) / p) for p in roots]
    if profile.get("plugins") and repo_root is not None:
        out["plugins"] = str(Path(repo_root) / profile["plugins"])
        out["pythonpath"] = [*out.get("pythonpath", []), out["plugins"]]          # Airflow puts its plugins folder on sys.path: a DAG may import a custom operator from it
    return out


def kit_profile(tools_dir: Path) -> dict[str, Any]:
    """the profile the kit builder shipped in a worker kit's tools/profile.json ({} when the DAG has none): the worker's own sandbox runs then use the retry cap, buckets and HTTP shapes the measurement uses."""
    import json
    f = Path(tools_dir) / "profile.json"
    return json.loads(f.read_text()) if f.exists() else {}
