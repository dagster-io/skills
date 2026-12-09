"""Compare the observation layer's records (call_trace.py): the user's own Python functions and the commands run, Airflow's `dag.test()` against a route. Pure functions.

Dimension `calls`
  1. Events. Each side's trace is a list of calls `{fn, file, fp, args, ret, exc}`. Values are masked (`mask`): wall-clock timestamps within 36 hours of the Airflow run, dates within two days of it, run ids,
     uuids, addresses, sandbox and temporary paths. A fixed business date far from the run time stays compared. The route's partition key is read as `None` (`dag.test()` has no partition key).
     Airflow's context keys passed as `**kwargs` entries are dropped (`CONTEXT_KEYS`): each route rebuilds its own context; a context key that is a NAMED parameter (`def f(ds, ti)`) stays compared.
     A value recorded as `<obj>` / `<airflow-context>` (no stable text) matches any plain value except `None`.
  2. Nondeterminism. A function whose events differ between the baseline's two runs is nondeterministic: when it was called as often in both runs only its CALL COUNT is compared; when the count differs
     it is excluded. Both are listed in the evidence.
  3. Pairing a route function with an Airflow function (a route-only function is never a difference; it is listed):
       a. the same name;
       b. `_af_<safe task id>` (the converter's name for a task's callable) -> the callable name of that task in the spec;
       c. the same body fingerprint (the converter copies a function's body and renames it `_af_<task>` / `_af_cb_...`), when exactly one Airflow function has it.
       d. representation pairing of what is still unpaired, each only when the partner is unique on both sides, the reason shown in `paired_by`: the route function is named `safe(<task id>)` (`<group>_<task>`);
          its name differs only by decoration (`norm_name`: leading `_`, `af_`, suffixes `_asset` `_op` `_task` `_step` `_instance` `_fn` `_func` `_impl`); it has the same non-trivial return values (not `None`, a
          stub answer, 0, 1 ...). A pair still has to agree on arguments, returns and call count.
     Arguments are compared by NAME first; failing that by POSITION and VALUE (parameter names ignored, `context` / `*_context` / `kwargs` carriers dropped on both sides; an original value the route does not
     pass is accepted only when it is the return of a route-only function or a text constant that shows in the route function's return). A route generator (multi_asset: only the call is recorded) stands
     for an original that returned None or whose return is the return of a route-only `<name>_...` function (the decision split out). REWRITE only: an original that returned None against a route function that
     returns a value; an original function folded into exactly one route-only function (one to one: call counts compared; several into one: listed `folded: not compared`). Every rule used is named in
     `representation_rules_applied`.
     Route-only names that match `SHIM_NAMES` are the converter's generated wrappers (`t_*` assets, `chk_*` checks, `op_*` graph ops, `fan_*` / `collect_*` / `pick_*` / `pack_*` / `group_*` loop helpers,
     `*_graph_body`): ignored by an explicit allowlist. Any other route-only function is listed as `route_only`.
  4. Per paired function: the multiset of (arguments, return, exception) must be equal (an `<obj>` matches a plain value). A missing or extra call is a difference.
  5. An Airflow function with no counterpart on the route: a DIFFERENCE (the route did not run the user's code), unless every task that names it as its callable is dropped by the route or not compared (a
     converter glue task, a nondeterministic decision's descendants). For a rewrite (functions are rewritten freely) it is listed, not a difference.
  Not compared, with the reason: no trace on either side, a trace past its cap, the original called no user function, every paired function nondeterministic.
Dimension `commands`: the multiset of (command text, exit code) the baseline ran in BOTH of its runs against the route's. The command text is the shell string or the argv with a `bash -c` wrapper
unwrapped, paths masked; the working directory is not compared (Airflow runs a Bash task in a temporary directory). A command the route did not run (or ran with another exit code) is a difference
(rewrite: listed); a command only the route ran (its own `python run.py` for an isolated task, a version probe) is listed, never a difference. Commands that are the harness's or the framework's own
(`FRAMEWORK_COMMANDS`) are dropped on both sides.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any

CMD_CAP = 6000                                                          # keep equal to call_trace.CMD_CAP (a recorded command's text is cut there)

MATCH, DIFFER, NOT = "match", "differ", "not-compared"
WINDOW_S = 36 * 3600
CONTEXT_KEYS = {"conf", "dag", "dag_run", "data_interval_end", "data_interval_start", "ds", "ds_nodash", "execution_date", "expanded_ti_count", "inlets", "outlets", "logical_date", "macros", "map_index_template",
                "next_ds", "next_ds_nodash", "next_execution_date", "params", "prev_data_interval_end_success", "prev_data_interval_start_success", "prev_ds", "prev_ds_nodash", "prev_end_date_success",
                "prev_execution_date", "prev_execution_date_success", "prev_start_date_success", "run_id", "task", "task_instance", "task_instance_key_str", "test_mode", "ti", "tomorrow_ds", "tomorrow_ds_nodash",
                "triggering_asset_events", "triggering_dataset_events", "ts", "ts_nodash", "ts_nodash_with_tz", "var", "conn", "yesterday_ds", "yesterday_ds_nodash", "templates_dict", "try_number", "task_reschedule_count",
                "reason", "task_instance_key_str", "dag_run_id", "outlet_events", "inlet_events", "run_after", "partition_key"}
SHIM_NAMES = re.compile(r"^(?:t_|chk_|op_|fan_|collect_|pick_|pack_|group_|sensor_|gate_)|_graph_body$|^(?:_run|_body|_gate|_loop\w*|execute_complete|serialize)$")
FRAMEWORK_COMMANDS = re.compile(r"^(?:uv (?:venv|pip)\b|\S*/uv (?:venv|pip)\b|git |uname|locale|getconf|sw_vers|ps |pgrep|which |/usr/bin/(?:uname|sw_vers)|\S*/(?:python|python3)(?:\d[\d.]*)? -(?:c|m (?:pip|ensurepip|venv)|V))")
WILD = ("<obj>", "<airflow-context>")

_RX = {
    "ts": re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:\s?(?:Z|[+-]\d\d:?\d\d|UTC))?"),
    "date": re.compile(r"\d{4}-\d\d-\d\d"),
    "nodash": re.compile(r"(?<!\d)20\d{6}(?:T\d{6}(?:\+\d{4})?)?(?!\d)"),
}
_FIXED = [
    (re.compile(r"\b(?:manual|scheduled|backfill|asset_triggered|dataset_triggered|backfill_to)__\S+?(?=['\"\s,)\]}]|$)"), "<run-id>"),
    (re.compile(r"\bexternally triggered: (?:True|False)"), "externally triggered: <flag>"),       # the DagRun repr's flag records HOW the run was started (the harness drives Airflow with `dag.test()`, which is not an external trigger, and launches the route as a manual run), not what the DAG does
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"0x[0-9a-fA-F]{6,}"), "<addr>"),
    (re.compile(r"(?:/[\w.@+-]+)*/(?:sandboxes|airflowtmp\w*|compare_sandbox_\w*|tmp\w*|T|private|var/folders)(?:/[\w.@+-]+)*"), "<path>"),
]


def _near(text: str, run_epoch: float | None, window: float) -> bool:
    if run_epoch is None:
        return True
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d"):
        core = re.sub(r"[.,]\d+.*$", "", text)[:19 if "%H" in fmt else 10] if fmt != "%Y%m%d" else text[:8]
        try:
            dt = datetime.strptime(core, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return abs(dt.timestamp() - run_epoch) <= window
    return False


def mask(text: str | None, run_epoch: float | None = None) -> str | None:
    """a recorded value with the tokens that differ between two runs of the same code replaced (see the module docstring)."""
    if text is None:
        return None
    for rx, rep in _FIXED:
        text = rx.sub(rep, text)
    text = _RX["ts"].sub(lambda m: "<time>" if _near(m.group(0), run_epoch, WINDOW_S) else m.group(0), text)
    text = _RX["date"].sub(lambda m: "<date>" if _near(m.group(0), run_epoch, 2 * 86400) else m.group(0), text)
    text = _RX["nodash"].sub(lambda m: "<date>" if _near(m.group(0), run_epoch, 2 * 86400) else m.group(0), text)
    return text


def read_partition_key(text: str | None, key: str | None) -> str | None:
    """the route's partition key is read as `None` (the original has no partition key under `dag.test()`): a quoted key becomes the bare `None`, a bare occurrence too."""
    if text is None or not key:
        return text
    return text.replace(f"'{key}'", "None").replace(f'"{key}"', "None").replace(key, "None")


SANDBOX_CWD = re.compile(r"(?:/[\w.@+-]+)*/sandboxes/[\w.-]+/[\w.-]+/cwd/")
PENDULUM = [("<DateTime ", "<datetime "), ("<_PDate ", "<datetime "), ("<_IsoDatetime ", "<datetime "), ("<Date ", "<date "), ("<Time ", "<time "), ("<Duration ", "<timedelta ")]


def norm_value(text: str | None) -> str | None:
    """representation rules that are not differences (each is part of the module's contract; none hides a value):
      * a local `file://` URL and the plain path it names (the converter reads an `ObjectStoragePath("file://include/x")` as the relative path `include/x`; Airflow records it absolute), a path inside the
        sandbox's working directory is read relative to it;
      * pendulum's `DateTime`, `Date`, `Time`, `Duration` are the standard library's classes for this purpose (Airflow hands out pendulum, the route's context hands out `datetime`)."""
    if not text:
        return text
    text = text.replace("<path file://", "<path ")
    text = SANDBOX_CWD.sub("", text) if "<path " in text else text
    for a, b in PENDULUM:
        text = text.replace(a, b)
    return text


def tuples_as_lists(text: str) -> str:
    """the same value with every tuple written as a list (outside string literals): Airflow hands a mapped `zip(...)` argument over as a tuple, a Dagster dynamic output arrives as a list."""
    out, quote, i = [], None, 0
    while i < len(text):
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "(":
            out.append("[")
        elif ch == ")":
            if out and out[-1] == ",":
                out.pop()
            out.append("]")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def norm_event(e: dict[str, Any], run_epoch: float | None, partition_key: str | None = None) -> tuple[str, str | None, str | None]:
    args = {k: mask(read_partition_key(norm_value(v), partition_key), run_epoch) for k, v in (e.get("args") or {}).items() if not (k.startswith("**") and k[2:] in CONTEXT_KEYS)}
    if args.get("test_mode") in ("None", "False"):
        args["test_mode"] = "False"                                          # `dag.test()` hands out test_mode=None, a real run False: neither is test mode
    return json.dumps(args), mask(read_partition_key(norm_value(e.get("ret")), partition_key), run_epoch), e.get("exc")      # the parameters' order is kept: the positional comparison reads it


def _wild_match(a: str | None, b: str | None) -> bool:
    if a == b:
        return True
    if a is None or b is None:
        return False
    for x, y in ((a, b), (b, a)):
        if any(w in x for w in WILD) and y != "None":
            rx = "".join(".+?" if p in WILD else re.escape(p) for p in re.split("(" + "|".join(map(re.escape, WILD)) + ")", x))
            if re.fullmatch(rx, y, re.S):
                return True
    return False


TRIVIAL = {None, "None", "True", "False", "", "''", '""', "0", "1", "[]", "{}", "()", "{'ok': True}", '{"ok": true}', "'{\"ok\": true}'"}      # a stub's own answer (the sandbox's HTTP stand-in) says nothing about which function made it
SUFFIXES = ("_asset", "_op", "_task", "_step", "_instance", "_fn", "_func", "_impl")
GENERATOR = "<generator>"


def is_carrier(name: str) -> bool:
    """a parameter that carries the framework's context and no user value: Dagster hands `context` first, a `**kwargs` collects the rest."""
    n = name.lstrip("*")
    return n in ("context", "kwargs") or n.endswith("_context")


def norm_name(name: str) -> str:
    """a function's name with a converter's or a rewrite's decoration removed: leading underscores and `af_`, trailing `_asset` / `_op` / `_task` / `_step` / `_instance` / `_fn` / `_func` / `_impl`."""
    n = name.lower().lstrip("_")
    n = n[3:] if n.startswith("af_") else n
    for _ in range(3):
        for suf in SUFFIXES:
            if n.endswith(suf) and len(n) > len(suf):
                n = n[: -len(suf)]
                break
        else:
            break
    return n


def _eqv(x: Any, y: Any, lists: bool, ws: bool) -> bool:
    def t(v: Any) -> Any:
        if isinstance(v, str):
            v = tuples_as_lists(v) if lists else v
            v = " ".join(v.split()) if ws else v
        return v
    x, y = t(x), t(y)
    if _wild_match(x, y):
        return True
    if ws and isinstance(x, str) and isinstance(y, str):                       # a long string is cut at 200 characters (the cut falls at another word once the indentation differs): the shorter, without its length marker, is a prefix of the longer
        xs, ys = re.sub(r"'?\.\.\.\(len \d+\)$", "", x).rstrip(" "), re.sub(r"'?\.\.\.\(len \d+\)$", "", y).rstrip(" ")
        short, long_ = sorted((xs, ys), key=len)
        return len(short) >= 60 and long_.startswith(short) and ("...(len" in x or "...(len" in y)
    return False


def _used_in_return(v: str, ret: str | None) -> bool:
    """a constant the original passed as an argument (`greeting='Hello'`) that the route's function no longer takes shows in the text the route's function returns: it is used inside the body (a default folded in)."""
    m = re.fullmatch(r"(['\"])(.{2,})\1", v, re.S)
    return bool(m and ret and m.group(2) in ret)


AIRFLOW_ONLY_EXC: dict[str, set[str] | None] = {"AirflowTaskTimeout": {"TimeoutError"}, "AirflowSensorTimeout": {"TimeoutError"}, "AirflowException": None, "AirflowFailException": None}  # original's class -> builtin classes that stand for it (None: any)


def _is_wild(v: Any) -> bool:
    return isinstance(v, str) and v in WILD


def _compat(a: tuple, b: tuple, lists: bool = False, ws: bool = False, positional: bool = False, ctx: dict[str, Any] | None = None, used: set[str] | None = None) -> bool:
    """two normalised events agree: the same arguments by name (an opaque value matches a plain one), the same return, the same exception class. `lists`: a tuple and a list with the same items agree.
    `ws`: values equal once runs of whitespace are collapsed (a multi-line string literal the converter re-indented when it copied the function one level out).
    `positional` (the route's side may rename its parameters): the framework's context carriers (`context`, `*_context`, `kwargs`) are dropped on both sides and the argument VALUES are compared in positional
    order, whatever the parameters are called (Dagster passes an upstream value under the upstream asset's name). `ctx['fold_vals']`: values of the original that the route computes inside the function (an
    argument that is the return of a route-only function). `ctx['gen_ok']`: returns of the original that a route's generator (a multi_asset: only the call is recorded) may stand for. `used` collects the rules that were needed."""
    if a[2] != b[2]:
        # REWRITE ONLY: an exception class that exists only in Airflow (AirflowTaskTimeout, AirflowException, AirflowFailException) cannot be raised by a Dagster project; the same failure raised as a builtin
        # (TimeoutError for a timeout, any exception for the generic ones) is the same behaviour. Whether the task failed at all is compared separately (outcome, task states, failure).
        if not ((ctx or {}).get("extra_return") and a[2] in AIRFLOW_ONLY_EXC and b[2] and not b[2].startswith("Airflow") and (AIRFLOW_ONLY_EXC[a[2]] is None or b[2] in AIRFLOW_ONLY_EXC[a[2]])):
            return False
        if used is not None:
            used.add("exc")
    da, db = json.loads(a[0]), json.loads(b[0])
    if not positional:
        if set(da) != set(db):
            return False
        return all(_eqv(da[k], db[k], lists, ws) for k in da) and _eqv(a[1], b[1], lists, ws)
    ia = [(k, v) for k, v in da.items() if not is_carrier(k)]
    ib = [(k, v) for k, v in db.items() if not is_carrier(k)]
    fold = (ctx or {}).get("fold_vals") or set()
    # the route's values in order against the original's; an original value the route does not take is accepted only when a route-only function returns it (folded into the body)
    skipped: list[Any] = []
    extra_opaque: list[str] = []
    injected: list[str] = []
    rw = bool((ctx or {}).get("extra_return"))                                             # the rewrite route (the rules below are rewrite only)
    i = 0
    for k, v in ia:
        if rw and i < len(ib) and _is_wild(ib[i][1]) and not _is_wild(v):                  # the route's leading parameter is an opaque object the original built itself (a client, a session): skip it to the route value that equals this one
            j = next((j for j in range(i + 1, len(ib)) if not _is_wild(ib[j][1]) and _eqv(v, ib[j][1], lists, ws)), None)
            if j is not None:
                i = j
                extra_opaque.append(k)
        if i < len(ib) and _eqv(v, ib[i][1], lists, ws):
            i += 1
        elif v not in TRIVIAL and (any(_eqv(v, f, lists, ws) for f in fold) or _used_in_return(v, b[1])):
            skipped.append(v)
        elif rw and v in (None, "None") and any(isinstance(x, str) and x.startswith("<path ") for _, x in ia):   # a `None` parameter beside the injected path (`my_conn_id=None`): nothing the rewrite has to take
            skipped.append(v)
        elif rw and isinstance(v, str) and v.startswith("<path "):                          # an inlet / dataset path Airflow injected into the function: the rewrite reads the same path itself
            skipped.append(v)
            injected.append(v)
        else:
            return False
    leftover = i != len(ib)
    if leftover and not (rw and (len(da) > len(ia) or extra_opaque)):                       # route arguments the original did not have: only where the original took the framework's context (the rewrite passes explicitly what the function read from it)
        return False
    ret_ok = _eqv(a[1], b[1], lists, ws)
    gen = extra_ret = to_exec = False
    if not ret_ok and rw and a[1] not in TRIVIAL and b[1] in ("None", None) and a[1] in ((ctx or {}).get("ro_args") or set()):   # `@task.bash`: the original returns the command, the rewrite hands it to its own executor helper
        ret_ok = to_exec = True
    if not ret_ok and (ctx or {}).get("extra_return") and a[1] in ("None", None) and b[1] not in ("None", None, GENERATOR):
        ret_ok = extra_ret = True
    if not ret_ok and b[1] == GENERATOR and a[1] != GENERATOR and (a[1] in ("None", None) or a[1] in ((ctx or {}).get("gen_ok") or set())):
        ret_ok, gen = True, True
    if not ret_ok:
        return False
    if used is not None:
        if [k for k, _ in ia] != [k for k, _ in ib] and not skipped:
            used.add("params")
        if len(da) != len(ia) or len(db) != len(ib):
            used.add("carrier")
        if skipped:
            used.add("fold-arg")
        if gen:
            used.add("generator")
        if extra_ret:
            used.add("extra-return")
        if injected:
            used.add("injected-path")
        if leftover:
            used.add("route-extra-args")
        if extra_opaque:
            used.add("opaque-leading")
        if to_exec:
            used.add("to-executor")
    return True


PAIR_NOTES = {
    "task id": "a route function named after the task's id (`<group>_<task>` for a task in a group) stands for the task's callable: paired, reason in `paired_by`",
    "normalised name": "a route function whose name differs only by decoration (leading underscore, `af_`, a suffix such as `_asset`, `_op`, `_step`, `_instance`) stands for the Airflow function: paired when unique on both sides, reason in `paired_by`",
    "return values": "an unpaired Airflow function and the one unpaired route function with the same non-trivial return values (in the same number of calls) are paired: reason in `paired_by`; their arguments and calls are still compared",
}


POSITIONAL_NOTES = {
    "exc": "an exception class that exists only in Airflow (AirflowTaskTimeout, AirflowException, AirflowFailException) is the same failure as the builtin the rewrite raises (TimeoutError for a timeout, any exception for the generic ones): a Dagster project cannot raise it",
    "params": "argument names are not compared for a rewrite or a renamed function: the VALUES are compared in positional order (Dagster passes an upstream value under the upstream asset's name)",
    "carrier": "an added or removed `context` / `*_context` / `kwargs` parameter is not an argument (Dagster passes `context` first; the framework's context is not a user value): dropped on both sides before the positional comparison",
    "fold-arg": "an argument value of the original that the route does not pass is either the return value of a route-only function the route calls itself (a value computed at parse time or in another task, folded into the function body) or a text constant that shows in what the route's function returns (a default folded into the body): not blamed; the rest of the call still has to match",
    "injected-path": "REWRITE ONLY: an argument of the original that is a path Airflow injected (a Dataset / inlet / `ObjectStoragePath` parameter) is not passed by the rewrite, which reads the same path itself",
    "route-extra-args": "REWRITE ONLY: the original's function took the framework's context; the rewrite passes explicit values (a task id, a client) where the function used to read them from it",
    "opaque-leading": "REWRITE ONLY: the route's function has a leading opaque parameter (a client or session the original built inside the function); the values after it are compared",
    "to-executor": "REWRITE ONLY: the original's function returned a command string (`@task.bash`) and the rewrite's function returns nothing because it hands the same string to its own executor helper",
    "extra-return": "REWRITE ONLY: the original's function returned None (no consumer can depend on the value) and the route's function returns a value (a Dagster asset carries its input or result so it can be materialised and loaded): the extra return value is not compared; arguments and the call count still are",
    "generator": "a route function that is a generator (a multi_asset: only the call is recorded, its yield is not) stands for an original that returned None, or whose return is the return of the route-only function named `<function>_...` (the decision split out of the generator)",
}


def match_events(base: list[tuple], route: list[tuple], notes: set[str] | None = None, ctx: dict[str, Any] | None = None) -> tuple[list[tuple], list[tuple]]:
    """(baseline events with no route partner, route events with no baseline partner): exact matches first, then an opaque value matching a plain one, then a tuple matching a list (noted), then the positional
    comparison (parameter names ignored, context carriers dropped; noted)."""
    cb, cr = Counter(base), Counter(route)
    exact = cb & cr
    rb, rr = list((cb - exact).elements()), list((cr - exact).elements())
    for lists, ws, positional in ((False, False, False), (True, False, False), (False, True, False), (False, False, True), (True, False, True), (False, True, True)):
        if rb and rr and len(rb) * len(rr) <= 160000:
            for e in list(rb):
                for i, r in enumerate(rr):
                    used: set[str] = set()
                    if _compat(e, r, lists, ws, positional, ctx, used):
                        rb.remove(e)
                        rr.pop(i)
                        if notes is not None and lists:
                            notes.add("a tuple argument or return reached the route as a list with the same items (Airflow's in-memory mapped zip against a Dagster dynamic output): not a difference")
                        if notes is not None and ws:
                            notes.add("a value differs only in whitespace: a multi-line string literal is re-indented when the converter copies the function out of the DAG body (a minor converter artefact; harmless for a shell command, not for a string whose indentation matters)")
                        if notes is not None:
                            notes.update(POSITIONAL_NOTES[u] for u in used)
                        break
    return rb, rr


def _show(e: tuple) -> str:
    args = json.loads(e[0])
    return f"({', '.join(f'{k}={v}' for k, v in args.items())})" + (f" raised {e[2]}" if e[2] else f" -> {e[1]}")


def is_jinja_template_code(c: dict[str, Any]) -> bool:
    """a Jinja-compiled template's `root(context, missing, environment)` generator is framework code that happened to be compiled from a file under the project (`call_trace` now records only `.py` files)."""
    return c["fn"] == "root" and set(c.get("args") or {}) == {"context", "environment", "missing"}


def _by_fn(calls: list[dict[str, Any]], run_epoch: float | None, partition_key: str | None = None) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    for c in calls:
        if is_jinja_template_code(c):
            continue
        out.setdefault(c["fn"], []).append(norm_event(c, run_epoch, partition_key))
    return out


def safe(name: str) -> str:
    s = re.sub(r"\W", "_", name)
    return f"_{s}" if s[:1].isdigit() else s


def _dim(verdict: str, reason: str | None = None, evidence: Any = None, **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"verdict": verdict}
    if reason:
        d["reason"] = reason
    if evidence:
        d["evidence"] = evidence
    d.update(extra)
    return d


def _incomplete(tr: dict[str, Any] | None, who: str) -> str | None:
    if not tr:
        return f"no call trace recorded for {who} (the observation layer was off, or the run left no result)"
    if tr.get("engine") is None:
        return f"{who}'s interpreter has no sys.monitoring (Python < 3.12): calls not recorded"
    if (tr.get("dropped") or {}).get("calls"):
        return f"{who}'s call trace passed its cap of {tr.get('cap')} events ({tr['dropped']['calls']} dropped): incomplete, not compared"
    return None


def compare_calls(spec: dict[str, Any], a1: dict[str, Any], a2: dict[str, Any] | None, route: dict[str, Any], taskmap: dict[str, dict[str, Any]], route_kind: str, excused_tasks: dict[str, str] | None = None, nd_decisions: dict[str, str] | None = None) -> dict[str, Any]:
    t1, t2, tr = a1.get("calltrace"), (a2 or {}).get("calltrace"), route.get("calltrace")
    why = _incomplete(t1, "the original") or _incomplete(tr, "the route")
    if why:
        return _dim(NOT, why)
    run_epoch = a1.get("run_epoch")
    pk = route.get("partition_key")
    b1 = _by_fn(t1["calls"], run_epoch)
    b2 = _by_fn(t2["calls"], run_epoch) if t2 and not _incomplete(t2, "x") else None
    if not b1:
        return _dim(NOT, "the original called no user function (its tasks are stock operators)")
    rt = _by_fn(tr["calls"], run_epoch, pk)
    # nondeterministic functions: the baseline's two runs disagree
    nd: dict[str, str] = {}
    if b2 is not None:
        for fn in set(b1) | set(b2):
            if Counter(b1.get(fn, [])) != Counter(b2.get(fn, [])):
                nd[fn] = "call count" if len(b1.get(fn, [])) != len(b2.get(fn, [])) else "values"
    # a decision callable whose own source draws a random number or reads the clock (spec-level knowledge, not luck of two baseline runs that happened to agree): its return values are nondeterministic, its call count is not
    owners_of: dict[str, list[str]] = {}
    for t in spec.get("tasks", []):
        if (t.get("callable") or {}).get("name"):
            owners_of.setdefault(t["callable"]["name"], []).append(t["task_id"])
    for fn_, own_ in owners_of.items():
        if nd_decisions and own_ and all(o in nd_decisions for o in own_):
            nd.setdefault(fn_, "values")
    # pairing
    fp_names: dict[str, set[str]] = {}
    for c in t1["calls"]:
        if not is_jinja_template_code(c):
            fp_names.setdefault(c["fp"], set()).add(c["fn"])
    spec_name = {"_af_" + safe(t["task_id"]): (t.get("callable") or {}).get("name") for t in spec.get("tasks", []) if (t.get("callable") or {}).get("name")}
    callers: dict[str, list[str]] = {}
    for t in spec.get("tasks", []):
        if (t.get("callable") or {}).get("name"):
            callers.setdefault(t["callable"]["name"], []).append(t["task_id"])
    paired: dict[str, list[tuple]] = {}
    ro_ev: dict[str, list[tuple]] = {}                                        # route-only functions (not the converter's wrappers) and their events
    shims: dict[str, int] = {}

    def add_ro(n: str, ev: tuple) -> None:
        if SHIM_NAMES.search(n):
            shims[n] = shims.get(n, 0) + 1
        else:
            ro_ev.setdefault(n, []).append(ev)
    how: dict[str, str] = {}
    rn: dict[str, set[str]] = {}                                              # Airflow function -> the route names that stand for it
    leftover: dict[str, list[tuple[str, tuple]]] = {}                         # body fingerprint -> route events no name or task accounts for
    for c in tr["calls"]:
        if is_jinja_template_code(c):
            continue
        n, ev = c["fn"], norm_event(c, run_epoch, pk)
        target, via = None, None
        if n in b1:
            target, via = n, "name"
        elif spec_name.get(n) in b1:
            target, via = spec_name[n], "task"
        if target is None:
            if c["fp"] in fp_names and any(f in b1 for f in fp_names[c["fp"]]):
                leftover.setdefault(c["fp"], []).append((n, ev))
            else:
                add_ro(n, ev)
            continue
        paired.setdefault(target, []).append(ev)
        rn.setdefault(target, set()).add(n)
        how.setdefault(f"{n}->{target}" if n != target else target, via)
    # a copy the converter renamed pairs by body: one Airflow function with that body pairs with it directly; several (a DAG that defines the same one-line body under many names) pair as a POOL: the
    # Airflow functions with that body that no route function accounts for by name, against the route events with that body
    pooled: dict[str, list[str]] = {}
    for fp, evs in leftover.items():
        cands = sorted(f for f in fp_names[fp] if f in b1 and f not in paired)
        if not cands:
            for n, e in evs:
                add_ro(n, e)
            continue
        if len(cands) == 1:
            paired.setdefault(cands[0], []).extend(e for _, e in evs)
            for n, _ in evs:
                rn.setdefault(cands[0], set()).add(n)
                how.setdefault(f"{n}->{cands[0]}", "body")
        else:
            pooled[fp] = cands
            for n, _ in evs:
                how.setdefault(f"{n}->pool({', '.join(cands[:3])}{', ...' if len(cands) > 3 else ''})", "body (pooled: the body is shared by several functions)")
    pool_events = {fp: [e for _, e in leftover[fp]] for fp in pooled}
    # representation: a route function that no name, task or body accounts for, paired with an unpaired Airflow function by (1) the task's id (`<group>_<task>` for a task in a group), (2) the name without the
    # decoration (`_add_one`, `regional_stats_breakdown_asset`), (3) the same non-trivial return values, each only when the partner is unique on both sides; the reason is reported next to the pair
    in_pool = {f for cands in pooled.values() for f in cands}
    rules_used: set[str] = set()

    def nontriv_rets(evs: list[tuple]) -> list[str]:
        return sorted(str(e[1]) for e in evs if e[1] not in TRIVIAL and e[1] != GENERATOR)

    def pair_stage(reason: str, key: Any) -> None:
        unp = [f for f in sorted(b1) if f not in paired and f not in in_pool]
        prop: dict[str, list[str]] = {}
        for f in unp:
            for n in ro_ev:
                if key(f, n):
                    prop.setdefault(f, []).append(n)
        claimed = Counter(n for ns in prop.values() for n in ns if len(ns) == 1)
        for f, ns in prop.items():
            if len(ns) == 1 and claimed[ns[0]] == 1 and ns[0] in ro_ev:
                n = ns[0]
                paired.setdefault(f, []).extend(ro_ev.pop(n))
                rn.setdefault(f, set()).add(n)
                how[f"{n}->{f}"] = reason
                rules_used.add(reason)
    pair_stage("task id", lambda f, n: any(n == safe(t) for t in callers.get(f, [])))
    pair_stage("normalised name", lambda f, n: norm_name(n) == norm_name(f))
    pair_stage("return values", lambda f, n: bool(nontriv_rets(b1[f])) and nontriv_rets(b1[f]) == nontriv_rets(ro_ev[n]))
    # a route function that is a generator (a multi_asset) with its decision split out into a route-only `<name>_...`: that function's returns stand for the generator's
    gen_ok: dict[str, set[str]] = {}
    split_helpers: dict[str, str] = {}
    for f, names in rn.items():
        for n in sorted(names):
            if any(e[1] == GENERATOR for e in paired.get(f, [])):
                for m in sorted(ro_ev):
                    if m.startswith(n + "_") and any(e[1] in {b[1] for b in b1[f]} for e in ro_ev[m]):
                        gen_ok.setdefault(f, set()).update(e[1] for e in ro_ev[m])
                        split_helpers[m] = f
                        break
    for m in split_helpers:
        ro_ev.pop(m, None)
    # a rewrite folds functions (rewrite route only): an Airflow function that no name, task, body or return pairs, whose non-trivial return values are all among the returns of exactly ONE route-only function,
    # is "folded" into it; its call count is compared with that function's only when the fold is one to one (one Airflow function into one route function), otherwise it is listed with the reason
    folded: dict[str, str] = {}
    if route_kind == "rewrite":
        for f in sorted(b1):
            if f in paired or f in in_pool or f in nd:
                continue
            fr = set(nontriv_rets(b1[f]))
            hit = [n for n, evs in ro_ev.items() if fr and fr <= {e[1] for e in evs}]
            if len(hit) == 1:
                folded[f] = hit[0]
    ro_args = {str(v) for evs in ro_ev.values() for e in evs for v in json.loads(e[0]).values()}       # argument values the route-only functions were called with
    fold_vals = {e[1] for evs in ro_ev.values() for e in evs if e[1] not in TRIVIAL and e[1] != GENERATOR}
    notes: set[str] = set()
    diffs: list[dict[str, Any]] = []
    counted_only: list[str] = []
    excluded: list[str] = []
    compared_fn: list[str] = []
    calls_compared = 0
    nontrivial = 0
    unaccounted: list[dict[str, Any]] = []
    excused: list[str] = []
    folded_rows: list[str] = []
    wrapper_rows: list[str] = []

    def nontriv(evs: list[tuple]) -> int:
        return sum(1 for e in evs if json.loads(e[0]) or e[1] not in (None, "None"))
    for fp, cands in sorted(pooled.items()):
        if any(f in nd for f in cands):
            excluded.append(f"{'/'.join(cands[:3])}: nondeterministic (pooled functions with one body)")
            continue
        base_evs = [e for f in cands for e in b1[f]]
        miss, extra = match_events(base_evs, pool_events[fp], notes)
        compared_fn.append("/".join(cands))
        calls_compared += len(base_evs)
        nontrivial += nontriv(base_evs)
        if miss or extra:
            diffs.append({"function": "/".join(cands), "difference": "calls differ (pooled: these functions share one body)", "missing_in_route": [_show(e)[:220] for e in miss[:3]], "extra_in_route": [_show(e)[:220] for e in extra[:3]],
                          "original_calls": len(base_evs), "route_calls": len(pool_events[fp])})
    for fn in sorted(b1):
        if fn in in_pool:
            continue
        if fn in nd and nd[fn] == "call count":
            excluded.append(f"{fn}: nondeterministic (the original's two runs called it a different number of times)")
            continue
        if fn not in paired:
            owners = callers.get(fn, [])
            if owners and all(o in (excused_tasks or {}) for o in owners):
                excused.append(f"{fn}: every task that names it ({', '.join(owners[:3])}) is excused ({'; '.join(sorted({(excused_tasks or {})[o] for o in owners}))[:100]})")
                continue
            row = {"function": fn, "calls_in_original": len(b1[fn]), "example": _show(b1[fn][0])[:200], "tasks": owners[:4]}
            if fn in folded:
                g = folded[fn]
                into = sorted(f for f, n in folded.items() if n == g)
                if len(into) == 1:
                    if len(b1[fn]) == len(ro_ev[g]):
                        folded_rows.append(f"{fn} -> {g}: folded one to one, {len(b1[fn])} call(s) each")
                    else:
                        folded_rows.append(f"{fn} -> {g}: folded one to one, call counts differ")
                        diffs.append({"function": fn, "difference": f"folded into `{g}` (one to one) but the call count differs", "original_calls": len(b1[fn]), "route_calls": len(ro_ev[g]), "example": row["example"]})
                    calls_compared += len(b1[fn])
                    compared_fn.append(f"{fn} (folded into {g})")
                else:
                    folded_rows.append(f"{fn} -> {g}: folded: not compared (several original functions ({', '.join(into[:3])}) fold into the same route function)")
                continue
            if route_kind == "rewrite":
                unaccounted.append({**row, "listed_only": "a rewrite folds and rewrites functions freely"})
            else:
                unaccounted.append(row)
                diffs.append({"function": fn, "difference": "the route never called it", **{k: row[k] for k in ("calls_in_original", "example", "tasks")}})
            continue
        if fn in nd:                                                          # same count in both baseline runs, values differ: the count is what is deterministic
            counted_only.append(fn)
            if len(paired[fn]) != len(b1[fn]):
                diffs.append({"function": fn, "difference": "call count (values are nondeterministic)", "original": len(b1[fn]), "route": len(paired[fn])})
            compared_fn.append(fn)
            calls_compared += len(b1[fn])
            continue
        ctx_ = {"fold_vals": fold_vals, "gen_ok": gen_ok.get(fn, set()), "extra_return": route_kind == "rewrite", "ro_args": ro_args}
        miss, extra = match_events(b1[fn], paired[fn], notes, ctx_)
        if (miss or extra) and route_kind == "rewrite":
            # REWRITE ONLY: the route function with the original's NAME is a thin wrapper (a Dagster asset `print_num()` that calls `print_num_impl(19)`), and the original's calls are the calls of ONE route-only function
            # (the same arguments in order, the same returns, the same count): the original function is that one. The wrapper's own calls are then the framework's, not a difference.
            for m in sorted(ro_ev):
                m_miss, m_extra = match_events(b1[fn], ro_ev[m], set(), ctx_)
                if not m_miss and not m_extra and ro_ev[m] and nontriv(b1[fn]):
                    wrapper_rows.append(f"{fn}: the route's `{fn}` is a wrapper; the original's {len(b1[fn])} call(s) match `{m}` ({len(ro_ev[m])} call(s))")
                    miss, extra = [], []
                    break
        compared_fn.append(fn)
        calls_compared += len(b1[fn])
        nontrivial += nontriv(b1[fn])
        if miss or extra:
            diffs.append({"function": fn, "difference": "calls differ", "missing_in_route": [_show(e)[:220] for e in miss[:3]], "extra_in_route": [_show(e)[:220] for e in extra[:3]], "original_calls": len(b1[fn]), "route_calls": len(paired[fn])})
    ev = {k: v for k, v in {
        "paired_by": dict(sorted(how.items())[:12]),
        "route_only": {n: len(e) for n, e in sorted(ro_ev.items())[:12]},
        "folded": folded_rows[:8],
        "wrapper_repaired": wrapper_rows[:8] or None,
        "decision_split_out_of_generator": {m: f for m, f in sorted(split_helpers.items())} or None,
        "converter_wrappers_ignored": sorted(shims)[:8],
        "count_only_nondeterministic": counted_only[:8],
        "excluded": excluded[:8],
        "excused": excused[:6],
        "unaccounted": unaccounted[:6],
        "partition_key_read_as_None": pk if pk else None,
        "representation_rules_applied": sorted(notes),
    }.items() if v}
    for r in rules_used:
        notes.add(PAIR_NOTES[r])
    if diffs:
        return _dim(DIFFER, evidence={"differences": diffs[:10], **ev}, functions=len(compared_fn), calls=calls_compared)
    if not compared_fn:
        return _dim(NOT, "no function the original called could be compared: " + ("; ".join(excluded + excused)[:240] or "none paired with the route"), ev)
    return _dim(MATCH, evidence=ev or None, functions=len(compared_fn), calls=calls_compared, nontrivial_calls=nontrivial)


def _cmd_norm(cmd: str, run_epoch: float | None) -> str:
    out = re.sub(r"\s+", " ", mask(norm_value(cmd), run_epoch) or "").strip()
    if len(cmd) >= CMD_CAP:                                  # a command cut at the recording cap: a path of a different length on each side moves the cut, so only the part well before it is comparable
        out = out[:CMD_CAP - 600]
    return out


NONDET_CMD = re.compile(r"\bRANDOM\b|/dev/u?random|\buuidgen\b|\bshuf\b")                  # a command whose own text draws a random number: its exit code and what runs after it are nondeterministic whatever two runs showed
ISOLATED_OPS = re.compile(r"Virtualenv|ExternalPython")


def compare_commands(a1: dict[str, Any], a2: dict[str, Any] | None, route: dict[str, Any], route_kind: str, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """see the module docstring. The command TEXT is the unit; an exit code is compared per command only where the original's two runs agree on it (`exit $((RANDOM % 2))` is not a difference)."""
    t1, t2, tr = a1.get("calltrace"), (a2 or {}).get("calltrace"), route.get("calltrace")
    if not t1 or not tr:
        return _dim(NOT, "no command trace recorded for " + ("the original" if not t1 else "the route"))
    if (t1.get("dropped") or {}).get("commands") or (tr.get("dropped") or {}).get("commands"):
        return _dim(NOT, "a command trace passed its cap: incomplete, not compared")
    if any(ISOLATED_OPS.search(t.get("operator") or "") for t in (spec or {}).get("tasks", [])):
        return _dim(NOT, "the DAG has a virtualenv / external-python task: both sides run its callable through a launcher (Airflow: a virtualenv build plus `python script in out`; the route: `uv` plus its own `run.py`), "
                         "so the launcher commands differ by design; the callable itself runs in a child interpreter and is not traced")
    run_epoch = a1.get("run_epoch")

    def sigs(t: dict[str, Any]) -> list[tuple[str, int | None]]:
        return [(_cmd_norm(c["cmd"], run_epoch), c.get("rc")) for c in t.get("commands", []) if not FRAMEWORK_COMMANDS.search(c["cmd"].strip())]
    s1 = sigs(t1)
    texts1 = Counter(c for c, _ in s1)
    nd: list[str] = []
    rc_nd: set[str] = set()
    if t2:
        s2 = sigs(t2)
        texts2 = Counter(c for c, _ in s2)
        texts1_stable = texts1 & texts2
        nd = sorted(set(texts1) ^ set(texts2))
        for cmd in texts1_stable:
            if sorted(r for c, r in s1 if c == cmd) != sorted(r for c, r in s2 if c == cmd):
                rc_nd.add(cmd)
        texts1 = texts1_stable
    rc_nd |= {c for c in texts1 if NONDET_CMD.search(c)}
    if not texts1:
        return _dim(NOT, "the original ran no command" + (f" (and {len(nd)} differ between its two runs)" if nd else ""), {"nondeterministic_excluded": [c[:100] for c in nd[:4]]} if nd else None)
    sr = sigs(tr)
    route_cmds = Counter(c for c, _ in sr)
    missing = texts1 - route_cmds
    extra = route_cmds - Counter(c for c, _ in s1)
    rc_diff = []
    for cmd in set(texts1) & set(route_cmds):
        if cmd in rc_nd:
            continue
        rb = sorted(r for c, r in s1 if c == cmd and r is not None)
        rr = sorted(r for c, r in sr if c == cmd and r is not None)
        if rb and rr and set(rb) != set(rr):
            rc_diff.append({"command": cmd[:160], "original_exit": rb[:4], "route_exit": rr[:4]})
    ev = {k: v for k, v in {"missing_in_route": [f"{c[:200]} (x{n})" for c, n in missing.items()][:6], "extra_in_route": [f"{c[:160]} (x{n})" for c, n in extra.items()][:6],
                            "exit_code_differs": rc_diff[:4], "exit_code_nondeterministic": sorted(c[:100] for c in rc_nd)[:4], "nondeterministic_excluded": [c[:100] for c in nd[:4]]}.items() if v}
    n_cmds = sum(texts1.values())
    if missing and rc_nd and route_kind != "rewrite":                         # an exit code that varies between the original's runs decides which later task runs: a command only the original ran is not a difference then
        ev["missing_in_route_excused"] = "the original's exit codes are nondeterministic (" + ", ".join(sorted(c[:50] for c in rc_nd)[:2]) + "), so which later commands ran is nondeterministic too"
        ev.pop("missing_in_route", None)
        missing = Counter()
        ev["missing_in_route_listed"] = [f"{c[:200]} (x{n})" for c, n in (texts1 - route_cmds).items()][:6]
    if rc_diff or (missing and route_kind != "rewrite"):
        return _dim(DIFFER, evidence=ev, commands=n_cmds)
    if missing:                                                               # rewrite: listed
        both = texts1 & route_cmds
        return _dim(MATCH, evidence={**ev, "listed_only": "a rewrite may run the work another way"}, commands=sum(both.values())) if both else _dim(NOT, "a rewrite ran none of the original's commands (it may do the work in Python)", ev)
    return _dim(MATCH, evidence=ev or None, commands=n_cmds)
