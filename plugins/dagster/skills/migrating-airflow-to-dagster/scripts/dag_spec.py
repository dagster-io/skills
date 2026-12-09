#!/usr/bin/env python3
"""Write a deterministic, facts-only specification of each Airflow DAG, as input to the rewrite route (`rewrite_prompt.py`).

    python3 dag_spec.py ir.json [--report report.json] [--manifest manifest.json] [--parity af_results.json] [--dag DAG_ID ...] [--out-dir rewrite]

Writes `<out-dir>/<dag_id>.spec.md` and `<dag_id>.spec.json` per DAG. Everything in it is read from the IR (what Airflow built), the converter's report (what the converter did, where it
stubbed or degraded), the manifest (units) and a parity result (what Airflow produced): tasks, operator types and resolved arguments, the callables' source, dependencies, what each
task reads and writes, value (XCom) flow, assets in and out, schedule, timezone, catchup, retries, pools and timeouts, callbacks and SLAs, connection and Variable NAMES, trigger rules,
branching and mapping, and for Cosmos the dbt project and selection. The same input gives the same files (no timestamps, sorted lists).

Purpose is stated only as what the facts show and is marked *inferred*. No secret value is written: the value of any argument whose name looks like a credential is replaced, and so is a
string literal assigned to such a name in a callable's source; connection and Variable references are names only.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

SECRET_NAME = re.compile(r"pass|secret|token|key|credential|private|auth", re.I)
NOT_A_SECRET = re.compile(r"^(?:variable|xcom|s3|bucket|dest|dest_bucket|source|src|partition|primary|sort|unique|object|blob|cache|merge|join|lookup|hash|group|dedup|dedupe|idempotency)(?:_key)+$|^key_prefix$", re.I)      # names that end in `key` and name a lookup key, not a credential
SECRET_ASSIGN = re.compile(r"""((?:\w*(?:pass|secret|token|key|credential|private|auth)\w*)\s*[:=]\s*)(['"])([^'"\n]{4,})\2""", re.I)
VAR_RX = [re.compile(r"var\.(?:value|json)\.([A-Za-z0-9_\-]+)"), re.compile(r"Variable\.(?:get|set)\(\s*['\"]([^'\"]+)['\"]")]


NOISE_ARGS = {"deps", "expand_input", "op_kwargs_expand_input", "partial_kwargs", "mapped_kwargs"}      # Airflow internals that carry no behaviour


def mask(v: Any, name: str = "") -> Any:
    if isinstance(v, dict) and "xcom_from" in v:                      # a value reference ({"xcom_from": task, "key": "return_value"}), not a credential
        return v
    if isinstance(v, dict):
        return {str(k): mask(x, str(k)) for k, x in v.items() if str(k) not in NOISE_ARGS}
    if isinstance(v, (list, tuple)):
        return [mask(x, name) for x in v]
    if isinstance(v, str) and name and SECRET_NAME.search(name) and not name.endswith("_conn_id") and name != "conn_id" and not NOT_A_SECRET.match(name):
        return "<redacted: a credential-like argument; its value is not recorded>"
    return v


def mask_source(src: str) -> str:
    return SECRET_ASSIGN.sub(lambda m: m.group(0) if NOT_A_SECRET.match(re.split(r"\s*[:=]", m.group(1))[0].strip()) else f"{m.group(1)}{m.group(2)}<redacted>{m.group(2)}", src)


def strings(x: Any):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from strings(v)


CONN_CALL = re.compile(r"""(?:get_connection|get_hook|BaseHook\.get_connection)\(\s*['"]([^'"]+)['"]""")


def conn_ids(t: dict[str, Any]) -> list[str]:
    out = set(CONN_CALL.findall((t.get("callable") or {}).get("source") or ""))      # a connection read inside a callable (names only)
    for src in (t.get("args") or {}, t.get("template_fields") or {}):
        for k, v in src.items():
            if (k.endswith("_conn_id") or k == "conn_id") and isinstance(v, str):
                out.add(v)
    return sorted(out)


def var_names(t: dict[str, Any]) -> list[str]:
    found = set()
    for text in strings([t.get("template_fields"), t.get("op_args"), t.get("op_kwargs"), (t.get("callable") or {}).get("source")]):
        for rx in VAR_RX:
            found |= set(rx.findall(text))
    for rx in VAR_LIT[:3]:                                             # Variables read by the operator class, a function given as an argument, or a callback
        found |= set(rx.findall(source_text_of(t)))
    args = {**(t.get("args") or {}), **(t.get("template_fields") or {})}
    for rx in VAR_LIT[3:]:                                             # `Variable.key == self.variable_key`: the name is the operator's argument of that name
        for attr in rx.findall(source_text_of(t)):
            v = args.get(attr)
            if isinstance(v, str):
                found.add(v)
    return sorted(found)


def xcom_sources(t: dict[str, Any]) -> list[str]:
    out = set()

    def walk(x):
        if isinstance(x, dict):
            if "xcom_from" in x and x["xcom_from"]:
                out.add(x["xcom_from"])
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)
    walk([t.get("op_args"), t.get("op_kwargs"), t.get("template_fields"), t.get("args")])
    return sorted(out)


VAR_LIT = [re.compile(r"Variable\.(?:get|set|delete|setdefault)\(\s*['\"]([^'\"]+)['\"]"), re.compile(r"var\.(?:value|json)\.([A-Za-z0-9_\-]+)"), re.compile(r"Variable\.key\s*==\s*['\"]([^'\"]+)['\"]"),
           re.compile(r"Variable\.key\s*==\s*self\.(\w+)")]
CONN_ATTR = re.compile(r"\.(host|login|password|schema|port|extra_dejson|extra|conn_type|get_uri|get_password)\b")
SESSION_USE = re.compile(r"@provide_session|create_session\(|settings\.Session|session\.query\(|\bSession\(\)")


def _callable_fact(c: dict[str, Any]) -> dict[str, Any]:
    out = {"name": c.get("name"), "source": mask_source(c.get("source") or ""), "params": c.get("params")}
    if c.get("notifier"):                                              # a BaseNotifier instance: the class source and the state it was built with
        n = c["notifier"]
        out["notifier"] = {"class": (n.get("class") or {}).get("name"), "class_source": mask_source((n.get("class") or {}).get("source") or ""), "state": mask(n.get("state") or {})}
    return out


def callback_facts(fns: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    """Callbacks by kind (on_failure_callback, on_success_callback, on_retry_callback, on_skipped_callback, on_execute_callback, pre/post_execute): every function (a list is a list), with its source."""
    return {k: [_callable_fact(x or {}) for x in v] for k, v in sorted((fns or {}).items()) if v}


def operator_class_fact(t: dict[str, Any], roots: list[str]) -> dict[str, Any] | None:
    oc = t.get("operator_class")
    if not oc or not oc.get("source"):
        return None
    f = oc.get("file") or ""
    return {"name": oc.get("name"), "module": oc.get("module"), "file": rel_to_roots(f, roots), "import_root": import_root(f, oc.get("module"), roots), "source": mask_source(oc.get("source") or ""),
            "template_fields": oc.get("template_fields") or [], "bases": (oc.get("mro") or [])[:3]}


def _common(roots: list[str]) -> str:
    import os
    return os.path.commonpath(roots) if len(roots) > 1 else (str(Path(roots[0]).parent) if roots else "")


def rel_to_roots(path: str, roots: list[str]) -> str:
    """`path` relative to the folder that holds the project's source roots (so the spec never carries the extraction machine's absolute paths)."""
    base = _common(roots)
    return path[len(base):].lstrip("/") if base and path.startswith(base) else path


def import_root(path: str, module: str | None, roots: list[str]) -> str | None:
    """The folder that must be on sys.path for `import <module>` (an Airflow `plugins/` or `dags/` folder), relative to the folder that holds the source roots: the file's path minus the module's own path."""
    if not path:
        return None
    parts = (module or "").split(".") if module else []
    p = Path(path)
    root = p.parent
    if parts and p.stem == "__init__":
        root = p.parent.parents[len(parts) - 1] if len(parts) > 1 else p.parent.parent
    elif parts:
        root = p.parent
        for _ in parts[:-1]:
            root = root.parent
    return rel_to_roots(str(root), roots) or "."


def source_text_of(t: dict[str, Any]) -> str:
    """Every piece of source a task runs: its callable, callables given as arguments, its operator class, its callbacks."""
    parts = [(t.get("callable") or {}).get("source") or "", (t.get("operator_class") or {}).get("source") or ""]
    parts += [(v or {}).get("source") or "" for v in (t.get("callable_arg_info") or {}).values()]
    for fns in (t.get("callback_fns") or {}).values():
        for f in fns:
            parts.append((f or {}).get("source") or "")
            parts.append(((f or {}).get("notifier") or {}).get("class", {}).get("source") or "")
    return "\n".join(parts)


def task_fact(t: dict[str, Any], roots: list[str] | None = None) -> dict[str, Any]:
    c = t.get("callable") or {}
    src_all = source_text_of(t)
    return {
        "callback_sources": callback_facts(t.get("callback_fns")), "operator_class": (operator_class_fact(t, roots or []) or {}).get("name"),
        "connection_fields_read": sorted(set(CONN_ATTR.findall(src_all))) if CONN_CALL.search(src_all) or "conn" in src_all else [], "reads_metadata_db": bool(SESSION_USE.search(src_all)),
        "variables_only_via_callbacks": sorted(set(var_names(t)) - set(var_names({**t, "callback_fns": {}}))),
        "task_id": t["task_id"], "operator": t["type"], "group": t.get("group"), "upstream": sorted(t.get("upstream") or []), "downstream": sorted(t.get("downstream") or []),
        "retries": t.get("retries") or 0, "retry_delay_s": t.get("retry_delay_s"), "retry_exponential_backoff": bool(t.get("retry_exponential_backoff")), "pool": t.get("pool"), "pool_slots": t.get("pool_slots"),
        "execution_timeout_s": t.get("execution_timeout_s"), "trigger_rule": t.get("trigger_rule"), "owner": t.get("owner"), "queue": t.get("queue"),
        "depends_on_past": bool(t.get("depends_on_past")), "wait_for_downstream": bool(t.get("wait_for_downstream")), "max_active_tis_per_dag": t.get("max_active_tis_per_dag"),
        "is_mapped": bool(t.get("is_mapped")), "expand": t.get("expand"), "mapped_group": t.get("mapped_group"), "is_setup": bool(t.get("is_setup")), "is_teardown": bool(t.get("is_teardown")), "on_failure_fail_dagrun": bool(t.get("on_failure_fail_dagrun")),
        "sensor": t.get("sensor"), "sla_s": t.get("sla_s"), "callbacks": sorted(t.get("callbacks") or []),
        "arguments": mask({**(t.get("args") or {}), **(t.get("template_fields") or {})}), "callable_args": sorted((t.get("callable_args") or {}).keys()),
        "callable_arg_sources": {k: {"name": (v or {}).get("name"), "source": mask_source((v or {}).get("source") or "")} for k, v in sorted((t.get("callable_arg_info") or {}).items())},
        "callable": ({"name": c.get("name"), "source": mask_source(c.get("source") or ""), "params": c.get("params")} if c else None),
        "op_args": mask(t.get("op_args") or []), "op_kwargs": mask(t.get("op_kwargs") or {}),
        "reads_value_from": xcom_sources(t), "produces_value": bool(t.get("do_xcom_push", True)),
        "outlets": [] if t.get("cosmos") else sorted(o for o in (t.get("outlets") or []) if "object at 0x" not in o), "inlets": sorted(i for i in (t.get("inlets") or []) if "object at 0x" not in i), "connections": conn_ids(t), "variables": var_names(t),
        "cosmos": ({k: v for k, v in t["cosmos"].items() if k in ("kind", "mode", "select", "exclude", "selector", "vars", "full_refresh", "node")} if t.get("cosmos") else None),
    }


def purpose(d: dict[str, Any], tasks: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What the facts support, each marked inferred. Never a business claim."""
    out = []
    ops = sorted({t["operator"] for t in tasks})
    out.append({"statement": f"a {len(tasks)}-task DAG using {', '.join(ops)}", "basis": "the task list", "inferred": "no"})
    sinks = [t["task_id"] for t in tasks if not t["downstream"]]
    if sinks:
        out.append({"statement": f"its final step(s) are {', '.join(sinks)}", "basis": "tasks with no downstream task", "inferred": "no"})
    persisted = sorted({o for t in tasks for o in t["outlets"]})
    if persisted:
        out.append({"statement": f"it produces {', '.join(persisted)}", "basis": "task outlets", "inferred": "no"})
    if any(t["operator"].startswith("Dbt") or t.get("cosmos") for t in tasks):
        out.append({"statement": "it runs a dbt project", "basis": "Cosmos operators", "inferred": "no"})
    if d.get("description"):
        out.append({"statement": f"its description reads: {d['description']}", "basis": "the DAG's description", "inferred": "no"})
    if any(t["sensor"] for t in tasks):
        out.append({"statement": "it waits for an external condition before processing", "basis": "a sensor task", "inferred": "yes"})
    if not persisted and not any(t["connections"] for t in tasks):
        out.append({"statement": "it has no persisted output and uses no connection, so it may be a demonstration or a local computation", "basis": "no outlets, no connection ids", "inferred": "yes"})
    return out


MUST_PRESERVE = [
    "the dependencies between tasks (what must finish before what), including trigger rules, which branch or skip decisions are taken, and the effects of the branch taken and none of the branch not taken",
    "each task's end state in Airflow (success, failed, skipped, upstream_failed): `skipped` is kept, or its loss is declared in the rewrite's decision record",
    "the schedule (cron or interval) and its timezone, and what `catchup` and `start_date` meant for missed intervals",
    "retries, retry delay and backoff, pools and concurrency limits, execution timeouts",
    "every value that one task passes to another, and every output a task persists (outlets / assets, files, tables, keys)",
    "the failure behaviour of each step (what fails the run, what is skipped, what continues)",
    "the connections and Variables used, by name (values come from the environment, never from the code)",
    "the result of each external side effect (the file written, the message sent, the job started) for the same inputs",
]
ACCEPTABLE = [
    "asset keys and the grouping of tasks into data products (one asset per data product is the target; several tasks may become one asset)",
    "per-task run records, durations and logs are replaced by per-asset runs and materializations (a task's `skipped` state is NOT in this list: it is kept, or its loss is declared in the decision record)",
    "XCom is replaced by asset values (IO manager) or by plain function calls inside an asset",
    "the Airflow UI, task instances and `dag_run` objects have no counterpart",
    "notification, wait and glue tasks may become sensors, hooks, run-status sensors or be folded into the producing asset",
    "operators may be replaced by an official integration or a registry component with the same effect",
]


def mapped_groups(dag: dict[str, Any], tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The mapped task groups (`@task_group.expand(...)`): the group id, what it iterates over (`form`, `expand`: the expand arguments as the IR records them) and its member task ids. A member's own `mapped_group` field
    names the group, so a member is marked mapped even though Airflow does not report the member as a mapped task. `[]` when the DAG has none (the key is always present in a current spec: its absence means an old spec)."""
    ids = {t["mapped_group"] for t in tasks if t.get("mapped_group")} | set((dag.get("mapped_groups") or {}))
    out = []
    for gid in sorted(ids):
        g = (dag.get("mapped_groups") or {}).get(gid) or {}
        out.append({"group": gid, "form": g.get("form"), "expand": mask(g.get("args") or {}), "members": sorted(t["task_id"] for t in tasks if t.get("mapped_group") == gid)})
    return out


IMPORT_RX = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.]*))", re.M)


def local_modules(dag: dict[str, Any], ir_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Project files the DAG imports (found among the files the IR embeds): the DAG file's own imports, the files of its operator classes and callbacks, and what those import in turn. Each: the module, its file
    and import root (relative to the folder that holds the source roots), whether it imports Airflow, and its source (masked; the first 160 lines)."""
    files: dict[str, str] = ir_info.get("source_files") or {}
    roots = ir_info.get("source_roots") or []
    if not files:
        return []
    dag_files = {f for f in files if f.endswith("/" + (dag.get("file") or "\0"))}
    seen: dict[str, str] = {}

    def find(mod: str) -> str | None:
        parts = mod.split(".")
        for f in files:
            for r in roots:
                base = r.rstrip("/") + "/" + "/".join(parts)
                if f in (base + ".py", base + "/__init__.py"):
                    return f
        return None

    queue = list(dag_files) + [(t.get("operator_class") or {}).get("file") for t in dag["tasks"]] + [(x or {}).get("file") for t in dag["tasks"] for fns in (t.get("callback_fns") or {}).values() for x in fns]
    queue += [(x or {}).get("file") for fns in (dag.get("callback_fns") or {}).values() for x in fns]
    queue += [(t.get("callable") or {}).get("file") for t in dag["tasks"]]
    work = [q for q in queue if q and q in files]
    done: set[str] = set()
    while work:
        f = work.pop()
        if f in done:
            continue
        done.add(f)
        for m1, m2 in IMPORT_RX.findall(files[f]):
            mod = m1 or m2
            for cand in (mod, mod.rsplit(".", 1)[0] if "." in mod else mod):
                hit = find(cand)
                if hit and hit not in dag_files:
                    seen[hit] = cand
                    work.append(hit)
                    break
    out = []
    for f, mod in sorted(seen.items(), key=lambda kv: kv[0]):
        text = files[f]
        lines = text.splitlines()
        out.append({"module": mod, "file": rel_to_roots(f, roots), "import_root": import_root(f, mod, roots), "imports_airflow": bool(re.search(r"^\s*(?:from|import)\s+airflow", text, re.M)),
                    "lines": len(lines), "source": mask_source("\n".join(lines[:160])), "truncated": len(lines) > 160})
    return out


def libraries(dag: dict[str, Any], custom_ops: dict[str, Any], mods: list[dict[str, Any]], pkgs: dict[str, Any], files: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Third-party libraries the DAG's own code imports (callables, operator classes, callbacks, project modules) with the version installed where Airflow ran (the IR's `package_versions`). A rewrite must install the
    SAME version: two versions of a storage library (DuckDB) write files the other cannot read."""
    import ast
    import sys as _sys
    texts = []
    for f_ in {dag.get("file"), *[(x or {}).get("file") for x in [t_.get("callable") or {} for t_ in dag["tasks"]]]} - {None}:
        texts.append((files or {}).get(f_) or "")                      # the module-level imports of the DAG file and of the files its callables live in
    for t in dag["tasks"]:
        texts.append(source_text_of(t))
    texts += [(o or {}).get("source") or "" for o in custom_ops.values()] + [m.get("source") or "" for m in mods]
    for fns in (dag.get("callback_fns") or {}).values():
        texts += [(f or {}).get("source") or "" for f in fns]
    top: set[str] = set()
    for txt in texts:
        try:
            tree = ast.parse(textwrap_dedent(txt))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                top |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                top.add(n.module.split(".")[0])
    std = set(getattr(_sys, "stdlib_module_names", ()))
    mod_dists = (pkgs or {}).get("module_dists") or {}
    versions = (pkgs or {}).get("packages") or {}
    out = []
    for m in sorted(top - std):
        if m in ("airflow", "__future__") or m not in mod_dists:
            continue
        d = mod_dists[m]
        if d.lower().startswith("apache-airflow") or d not in versions:
            continue
        out.append({"module": m, "distribution": d, "version": versions[d]})
    return out


def textwrap_dedent(s: str) -> str:
    import textwrap
    return textwrap.dedent(s)


def environment_to_seed(tasks: list[dict[str, Any]], dag: dict[str, Any]) -> dict[str, Any]:
    """What the DAG reads from Airflow's configuration store, by NAME (no value is known to the IR): Variables (and the tasks reading them), Connections (the tasks, and the Connection fields their code reads),
    and which tasks read the metadata database directly (`session.query(Variable)`, `@provide_session`), which no environment variable reaches."""
    variables = {}
    conns = {}
    for t in tasks:
        for v in t["variables"]:
            variables.setdefault(v, []).append(t["task_id"])
        for c in t["connections"]:
            e = conns.setdefault(c, {"tasks": [], "fields_read": set()})
            e["tasks"].append(t["task_id"])
            e["fields_read"] |= set(t["connection_fields_read"])
    via_cb = {}
    for t in tasks:
        for v in t.get("variables_only_via_callbacks") or []:
            via_cb.setdefault(v, []).append(t["task_id"])
    return {"variables": [{"name": k, "read_by": sorted(set(v)), "only_through_a_callback": sorted(set(via_cb.get(k, [])))} for k, v in sorted(variables.items())],
            "connections": [{"conn_id": k, "read_by": sorted(set(v["tasks"])), "fields_read": sorted(v["fields_read"])} for k, v in sorted(conns.items())],
            "reads_metadata_db": sorted(t["task_id"] for t in tasks if t["reads_metadata_db"]),
            "how": "values are not in the IR. Dagster side: Variable `x` -> environment variable AIRFLOW_VAR_X (or a resource), Connection `c` -> AIRFLOW_CONN_C (URI or JSON; a `fs`, `generic` or `sqlite` Connection is JSON "
                   "with conn_type, host, extra) or a resource built from EnvVar. Seed the same values the Airflow side has before any comparison. A task that reads the metadata database through a SQLAlchemy session "
                   "(`@provide_session`, `session.query(Variable)`) must be rewritten to the environment or a resource: there is no metadata database on the Dagster side."}


def cutover_notes(dag: dict[str, Any], tasks: list[dict[str, Any]], dag_callbacks: dict[str, Any]) -> list[str]:
    """Facts a cutover needs, stated once: triggers that need a daemon, callbacks that run after a run, rules that change shape in Dagster."""
    out = []
    sc = dag.get("timetable") or {}
    if sc.get("assets"):
        out.append("asset-triggered schedule (Airflow `schedule=[Dataset(...)]`): in Dagster an automation condition or a sensor on the producing asset; it needs the automation-condition sensor / daemon running, and the producing DAG must be cut over with it")
    if dag_callbacks:
        out.append("DAG-level callbacks (" + ", ".join(sorted(dag_callbacks)) + "): run-status sensors on the job in Dagster; they need the sensor daemon, fire after the run ends, and get no task context")
    kinds = sorted({k for t in tasks for k in t["callback_sources"]})
    if kinds:
        out.append("task callbacks (" + ", ".join(kinds) + "): the callback body reads `context[...]` keys such as ti / task_instance, dag, dag_run, exception, run_id, ds, task, try_number; the Dagster form must supply what the body reads (see the callbacks pattern)")
    odd = sorted({t["trigger_rule"] for t in tasks if t["trigger_rule"] not in (None, "all_success")})
    if odd:
        out.append("trigger rules other than all_success (" + ", ".join(odd) + "): Dagster separate assets apply all_success only; see the trigger_rules pattern for the forms")
    if any(t["reads_metadata_db"] for t in tasks):
        out.append("a task reads Airflow's metadata database (session.query / @provide_session): no equivalent in Dagster; read the Variable / Connection from the environment or a resource")
    return out


def build(dag: dict[str, Any], report: dict[str, Any] | None, manifest: dict[str, Any] | None, parity: dict[str, Any] | None, airflow_version: str | None, ir_info: dict[str, Any] | None = None) -> dict[str, Any]:
    ir_info = ir_info or {}
    roots = list(ir_info.get("source_roots") or [])
    tasks = [task_fact(t, roots) for t in sorted(dag["tasks"], key=lambda t: t["task_id"])]
    custom_ops: dict[str, Any] = {}
    for t in sorted(dag["tasks"], key=lambda t: t["task_id"]):
        f = operator_class_fact(t, roots)
        if f:
            custom_ops.setdefault(f["name"], {**f, "used_by": []})["used_by"].append(t["task_id"])
    dag_cbs = callback_facts(dag.get("callback_fns"))
    tt = dag.get("timetable") or {}
    rep = ((report or {}).get("dags") or {}).get(dag["dag_id"])
    units = [{"id": u["id"], "task_id": u.get("task_id"), "class": u.get("classification"), "status": u.get("status")} for u in ((manifest or {}).get("units") or [])
             if u.get("dag_id") == dag["dag_id"]] if manifest else []
    spec: dict[str, Any] = {
        "dag_id": dag["dag_id"], "file": dag.get("file"), "airflow_version": airflow_version, "description": dag.get("description"), "tags": sorted(dag.get("tags") or []),
        "owners": sorted({t["owner"] for t in tasks if t.get("owner")}),
        "schedule": {"kind": tt.get("kind"), "cron": tt.get("cron"), "interval_seconds": tt.get("interval_seconds"), "timezone": tt.get("timezone"), "assets": [a for a in (tt.get("assets") or []) if "object at 0x" not in str(a)] or None, "asset_logic": tt.get("asset_logic") if [a for a in (tt.get("assets") or []) if "object at 0x" not in str(a)] else None,
                     "catchup": dag.get("catchup"), "start_date": dag.get("start_date"), "max_active_runs": dag.get("max_active_runs"), "settings": dag.get("dag_settings"), "has_dag_callbacks": dag.get("has_callbacks")},
        "default_args": mask(dag.get("default_args") or {}), "user_defined_macros": mask(dag.get("user_defined_macros") or {}), "user_defined_macro_functions": dag.get("user_defined_macro_functions") or [], "params": mask(dag.get("params") or {}),
        "tasks": tasks, "mapped_groups": mapped_groups(dag, tasks),
        "dag_callbacks": dag_cbs, "sla_miss_callback": bool(dag.get("sla_miss_callback")),
        "custom_operators": [custom_ops[k] for k in sorted(custom_ops)], "local_modules": local_modules(dag, ir_info),
        "import_roots": sorted({x for x in [o["import_root"] for o in custom_ops.values()] + [m["import_root"] for m in local_modules(dag, ir_info)] if x}),
        "libraries": libraries(dag, custom_ops, local_modules(dag, ir_info), ir_info.get("package_versions") or {}, ir_info.get("source_files") or {}),
        "environment_to_seed": environment_to_seed(tasks, dag), "cutover_notes": cutover_notes(dag, tasks, dag_cbs),
        "edges": sorted([u, t["task_id"]] for t in tasks for u in t["upstream"]),
        "value_flow": sorted([s, t["task_id"]] for t in tasks for s in t["reads_value_from"]),
        "assets_out": sorted({o for t in tasks for o in t["outlets"]}), "assets_in": sorted({i for t in tasks for i in t["inlets"]} | {a for a in (tt.get("assets") or []) if "object at 0x" not in str(a)}),
        "connections": sorted({c for t in tasks for c in t["connections"]}), "variables": sorted({v for t in tasks for v in t["variables"]}),
        "cosmos_groups": [{k: g.get(k) for k in ("group", "cosmos_type", "project_name", "render", "execution", "dbt_vars", "env_names")} | {"nodes": sorted(n["unique_id"] for n in g.get("nodes") or [])}
                          | {"profile": {"name": (g.get("profile") or {}).get("profile_name"), "target": (g.get("profile") or {}).get("target_name"), "mapping": ((g.get("profile") or {}).get("mapping") or {}).get("class")}}
                          for g in dag.get("cosmos_groups") or []],
        "purpose": purpose(dag, tasks),
        "must_preserve": MUST_PRESERVE, "acceptable_differences": ACCEPTABLE,
        "converter": None, "manifest_units": units, "parity_baseline": None,
    }
    if rep:
        spec["converter"] = {"status": rep.get("status"), "reason": rep.get("reason"), "output": rep.get("output"), "keys": ["/".join(k) if isinstance(k, list) else k for k in rep.get("keys") or []],
                             "task_keys": rep.get("task_keys"), "stubbed": sorted({c["task"] for c in rep.get("caveats") or [] if c.get("kind") == "stub"}),
                             "caveats": [{"task": c.get("task"), "kind": c.get("kind"), "reason": c.get("reason")} for c in rep.get("caveats") or []], "notes": rep.get("notes"),
                             "asset_checks": rep.get("asset_checks"), "generated_tests": rep.get("generated_tests")}
    if parity and dag["dag_id"] in parity and "error" not in parity[dag["dag_id"]]:
        p = parity[dag["dag_id"]]
        spec["parity_baseline"] = {"state": p.get("state"), "tasks": {tid: {"state": v.get("state"), "value": (v.get("value") or "")[:120]} for tid, v in sorted((p.get("tasks") or {}).items())},
                                   "note": "Airflow's own outcome from dag.test(); a value is a repr truncated to 120 characters and may contain data"}
    return spec


def render_md(s: dict[str, Any]) -> str:
    L = [f"# Specification: Airflow DAG `{s['dag_id']}`", "",
         "Facts read from the IR (what Airflow built). Statements marked *inferred* are not facts. No secret value is in this file: credential-like arguments are redacted and connections and Variables are names only.", "",
         f"- file: `{s['file']}`; Airflow {s['airflow_version']}; tags: {', '.join(s['tags']) or 'none'}; owners: {', '.join(s['owners']) or 'none'}",
         f"- description: {s['description'] or 'none'}", "", "## What it does (from the facts)", ""]
    for p in s["purpose"]:
        L.append(f"- {p['statement']} ({p['basis']}){' *inferred*' if p['inferred'] == 'yes' else ''}")
    sc = s["schedule"]
    if s["user_defined_macros"] or s["user_defined_macro_functions"]:
        L += ["", "## User-defined macros (names a template can use, e.g. `{{ my_json }}`)", "", f"values: `{json.dumps(s['user_defined_macros'], sort_keys=True, default=str)}`; functions (source not recorded): {', '.join(s['user_defined_macro_functions']) or 'none'}"]
    L += ["", "## DAG parameters (`params`, readable as `context[\"params\"]` and `{{ params.x }}`)", "", f"`{json.dumps(s['params'], sort_keys=True, default=str)}`" if s["params"] else "none"]
    L += ["", "## Schedule", "", f"- kind `{sc['kind']}`, cron `{sc['cron']}`, interval seconds {sc['interval_seconds']}, timezone `{sc['timezone']}`", f"- catchup {sc['catchup']}, start date {sc['start_date']}, max active runs {sc['max_active_runs']}",
          f"- triggered by assets: {sc['assets'] or 'none'} ({sc['asset_logic']})", f"- DAG settings: {json.dumps(sc['settings'], sort_keys=True)}; DAG-level callbacks: {sc['has_dag_callbacks']}", "",
          "## Graph", "", f"- edges (upstream -> downstream): {', '.join(f'{a} -> {b}' for a, b in s['edges']) or 'none'}", f"- value flow (producer -> consumer): {', '.join(f'{a} -> {b}' for a, b in s['value_flow']) or 'none'}",
          f"- assets in: {', '.join(s['assets_in']) or 'none'}; assets out: {', '.join(s['assets_out']) or 'none'}", f"- connections (names): {', '.join(s['connections']) or 'none'}; Variables (names): {', '.join(s['variables']) or 'none'}",
          f"- default_args: `{json.dumps(s['default_args'], sort_keys=True)}`", ""]
    ex = []
    if s.get("dag_callbacks") or s.get("sla_miss_callback"):
        ex += ["## DAG-level callbacks", ""]
        for k, fns in s["dag_callbacks"].items():
            for f in fns:
                ex += [f"- `{k}` -> `{f['name']}`" + (f" (a notifier instance of `{f['notifier']['class']}`, state `{json.dumps(f['notifier']['state'], default=str)[:200]}`)" if f.get("notifier") else ""), "", "```python", (f["notifier"]["class_source"] if f.get("notifier") else f["source"]).rstrip(), "```", ""]
        if s.get("sla_miss_callback"):
            ex += ["- `sla_miss_callback` is set (its function is not recorded; Dagster has no run-level equivalent: freshness checks or an alert policy)", ""]
    if s.get("custom_operators"):
        ex += ["## Custom operator classes (their `execute` body is what the task does; read it, do not infer it from the arguments)", ""]
        for o in s["custom_operators"]:
            ex += [f"### `{o['name']}` (module `{o['module']}`, file `{o['file']}`, import root `{o['import_root']}`; base `{(o['bases'] or ['?'])[0]}`; used by {', '.join(o['used_by'])})", "",
                   f"template fields: {o['template_fields'] or 'none'}", "", "```python", o["source"].rstrip(), "```", ""]
    if s.get("local_modules"):
        ex += ["## Project modules the DAG imports (import roots: " + ", ".join(f"`{r}`" for r in s["import_roots"]) + ")", ""]
        op_files = {o["file"] for o in s.get("custom_operators") or []}
        for m in s["local_modules"]:
            if m["file"] in op_files:                                  # its operator classes are printed above
                ex += [f"- `{m['module']}` (`{m['file']}`, {m['lines']} lines, imports Airflow): the operator classes above are its content", ""]
                continue
            ex += [f"### `{m['module']}` (`{m['file']}`, {m['lines']} lines{', imports Airflow' if m['imports_airflow'] else ', plain Python'}{', first 160 lines shown' if m['truncated'] else ''})", "", "```python", m["source"].rstrip(), "```", ""]
    elif s.get("import_roots"):
        ex += ["## Import roots", "", "- " + ", ".join(f"`{r}`" for r in s["import_roots"]) + " must be on the Python path (Airflow adds `dags/` and `plugins/`)", ""]
    if s.get("libraries"):
        ex += ["## Libraries the code imports (install these versions: the ones Airflow ran)", "",
               "- " + ", ".join(f"`{x['distribution']}=={x['version']}`" for x in s["libraries"]),
               "- pin the same version on the Dagster side: a storage library such as DuckDB writes files that another version may not read, so output comparison and a shared warehouse depend on it", ""]
    ev = s.get("environment_to_seed") or {}
    if ev.get("variables") or ev.get("connections") or ev.get("reads_metadata_db"):
        ex += ["## Variables and Connections to seed (names only; the values are not in the IR)", ""]
        ex += [f"- Variable `{v['name']}` (read by {', '.join(v['read_by'])}" + (f"; of these only inside a callback, so only when it fires: {', '.join(v['only_through_a_callback'])}" if v.get("only_through_a_callback") else "") + ")" for v in ev["variables"]]
        ex += [f"- Connection `{c['conn_id']}` (read by {', '.join(c['read_by'])}; fields read: {', '.join(c['fields_read']) or 'not seen in the source'})" for c in ev["connections"]]
        if ev.get("reads_metadata_db"):
            ex.append(f"- reads Airflow's METADATA DATABASE directly (session / `@provide_session`): {', '.join(ev['reads_metadata_db'])}")
        ex += ["", ev["how"], ""]
    if s.get("cutover_notes"):
        ex += ["## Cutover notes", ""] + [f"- {n}" for n in s["cutover_notes"]] + [""]
    L += ex + ["## Tasks", ""]
    seen_cb: dict[str, str] = {}
    for t in s["tasks"]:
        L += [f"### `{t['task_id']}` ({t['operator']})", "",
              f"- upstream: {', '.join(t['upstream']) or 'none'}; trigger rule `{t['trigger_rule']}`; group {t['group']}; owner {t['owner']}",
              f"- retries {t['retries']} (delay {t['retry_delay_s']} s, exponential {t['retry_exponential_backoff']}); pool {t['pool']}{' (its slot count lives in Airflow\'s metadata database and is not in the IR)' if t['pool'] else ''}; timeout {t['execution_timeout_s']} s; SLA {t['sla_s']} s; callbacks {t['callbacks'] or 'none'}",
              f"- reads a value from: {', '.join(t['reads_value_from']) or 'nothing'}; pushes a value: {t['produces_value']}; outlets {t['outlets'] or 'none'}; inlets {t['inlets'] or 'none'}",
              f"- connections: {t['connections'] or 'none'}; Variables: {t['variables'] or 'none'}"]
        if t["is_mapped"] or t["expand"]:
            L.append(f"- dynamic mapping: `{json.dumps(t['expand'], sort_keys=True, default=str)[:400]}`")
        if t.get("mapped_group"):
            L.append(f"- MAPPED TASK GROUP: this task runs once per item of the mapped group `{t['mapped_group']}` (see \"Mapped task groups\")")
        if t["sensor"]:
            L.append(f"- sensor: `{json.dumps(t['sensor'], sort_keys=True)}`")
        if t["cosmos"]:
            L.append(f"- Cosmos: `{json.dumps(t['cosmos'], sort_keys=True, default=str)[:600]}`")
        if t.get("operator_class"):
            L.append(f"- operator class `{t['operator_class']}`: its source is under \"Custom operator classes\"")
        if t.get("reads_metadata_db"):
            L.append("- reads Airflow's metadata database (session / `@provide_session`)")
        for k, fns in (t.get("callback_sources") or {}).items():
            for f in fns:
                body_ = (f["notifier"]["class_source"] if f.get("notifier") else f["source"]).rstrip()
                if body_ in seen_cb:                                       # the same function on several tasks (default_args): its source is printed once
                    L.append(f"- {k} -> `{f['name']}` (same function and source as on task `{seen_cb[body_]}`)")
                    continue
                seen_cb[body_] = t["task_id"]
                L += [f"- {k} -> `{f['name']}` (a list is a list: every function is called):", "", "```python", body_, "```"]
        if t["arguments"]:
            args_ = json.dumps(t["arguments"], sort_keys=True, default=str)       # a long SQL text is an argument: cut only far out, and say so
            L.append(f"- resolved arguments: `{args_[:8000]}`" + (f" ... (TRUNCATED: {len(args_)} characters; the rest is in the .spec.json)" if len(args_) > 8000 else ""))
        if t["callable_args"]:
            L.append(f"- arguments that hold a function: {', '.join(t['callable_args'])}")
        for k, v in t["callable_arg_sources"].items():
            if v["source"]:
                L += [f"- source of the function given as `{k}` (`{v['name']}`):", "", "```python", v["source"].rstrip(), "```"]
        if t["callable"]:
            L += ["- callable source:", "", "```python", t["callable"]["source"].rstrip(), "```"]
            if t["op_args"] or t["op_kwargs"]:
                L.append(f"- called with args `{json.dumps(t['op_args'], default=str)[:400]}` kwargs `{json.dumps(t['op_kwargs'], default=str)[:400]}`")
        L.append("")
    if s.get("mapped_groups"):
        L += ["## Mapped task groups (`@task_group.expand(...)`)", ""] + [f"- group `{g['group']}` ({g['form']}): expand `{json.dumps(g['expand'], sort_keys=True, default=str)[:400]}`; members (each runs once per item): {', '.join(g['members']) or 'none'}" for g in s["mapped_groups"]] + [""]
    if s["cosmos_groups"]:
        L += ["## dbt (Cosmos)", ""] + [f"- group `{g['group']}` ({g['cosmos_type']}): project `{g['project_name']}`, render `{json.dumps(g['render'], sort_keys=True, default=str)}`, execution `{json.dumps(g['execution'], sort_keys=True)}`, vars `{json.dumps(g['dbt_vars'], sort_keys=True)}`, "
                                          f"profile `{json.dumps(g['profile'])}`, {len(g['nodes'])} nodes" for g in s["cosmos_groups"]] + [""]
    L += ["## Behaviours that must be preserved", ""] + [f"- {x}" for x in s["must_preserve"]] + ["", "## Differences that are acceptable", ""] + [f"- {x}" for x in s["acceptable_differences"]] + [""]
    cv = s["converter"]
    L += ["## What the converter did (reference draft, not a requirement)", ""]
    if not cv:
        L.append("- no conversion report was given")
    else:
        L += [f"- status: {cv['status']}" + (f" ({cv['reason']})" if cv.get("reason") else ""), f"- converter asset keys: {', '.join(cv['keys']) or 'none'}", f"- tasks it stubbed (loud `AIRFLOW-CAVEAT`): {', '.join(cv['stubbed']) or 'none'}"]
        L += [f"- {c['kind']} caveat on `{c['task'] or 'the DAG'}`: {c['reason']}" for c in cv["caveats"]]
        L += [f"- note: {n}" for n in cv.get("notes") or []]
        if cv.get("asset_checks"):
            L.append(f"- structural checks it generated: {', '.join(c['name'] + ' on ' + c['asset'] for c in cv['asset_checks'])}")
    L += ["", "## Parity baseline", ""]
    pb = s["parity_baseline"]
    L += ["- none: no Airflow parity result was given (the DAG may be ineligible: external systems, long waits)"] if not pb else [f"- Airflow ran it: {pb['state']}"] + [f"- `{k}`: {v['state']}, value `{v['value']}`" for k, v in pb["tasks"].items()] + [f"- {pb['note']}"]
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ir", type=Path)
    ap.add_argument("--report", type=Path)
    ap.add_argument("--manifest", type=Path)
    ap.add_argument("--parity", type=Path, help="Airflow results (af_*.json from the parity harness): outcome and value per task")
    ap.add_argument("--dag", action="append", default=[])
    ap.add_argument("--out-dir", type=Path, default=Path("rewrite"))
    a = ap.parse_args(argv)
    ir = json.loads(a.ir.read_text())
    load = lambda p: json.loads(p.read_text()) if p else None          # noqa: E731
    report, manifest, parity = load(a.report), load(a.manifest), load(a.parity)
    a.out_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    for d in sorted(ir["dags"], key=lambda d: d["dag_id"]):
        if a.dag and d["dag_id"] not in a.dag:
            continue
        spec = build(d, report, manifest, parity, ir.get("airflow_version"), {"source_roots": ir.get("source_roots"), "source_files": ir.get("source_files"), "package_versions": ir.get("package_versions")})
        (a.out_dir / f"{d['dag_id']}.spec.json").write_text(json.dumps(spec, indent=1, sort_keys=True, default=str) + "\n")
        (a.out_dir / f"{d['dag_id']}.spec.md").write_text(render_md(spec))
        n += 1
    print(f"wrote {n} spec(s) to {a.out_dir} (facts only; no secret value)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
