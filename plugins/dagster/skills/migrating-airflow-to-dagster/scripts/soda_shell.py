"""Parse a simple `soda scan ...` shell command line into the fields of the registry `soda_check` component (`SodaCheckComponent`, 0.10.210), and decide from the checks files whether the component reports
the scan the way the command did.

    parse(command, cwd)           ->  SodaCall    the line is one `soda scan` (optionally after `cd <dir> &&`) the component can run
                                      None        the line is not a soda scan at all
                                      raises Unparsed   it is a soda scan, but not one that can be parsed safely: the message is the reason, and the caller keeps the shell command
    inspect_checks(call, roots)   ->  (files read, None)  or  (files read, reason)     the checks files are read at conversion time; a reason keeps the shell command

What is understood: `soda scan -d <data source> -c <configuration> [-v NAME=value ...] [-V] <checks file or directory> ...` (also `--flag=value`), and a leading `cd <dir> &&` (or the operator's `cwd`), which becomes the
component's `working_directory` (it resolves relative paths inside the configuration and the checks files the way the shell's `cd` did). Jinja is NOT carried: the component's settings are fixed when the code location loads,
so a templated value keeps the shell command.
Not parsed (the shell command stays): a pipe, `;`, `||`, `&`, a redirection, a second command after the scan, a shell variable or command substitution, a comment, several lines, a command that is not `soda scan`
itself, a missing `-c` (the default is `~/.soda/configuration.yml` of whoever runs it), more than one `-c`, `-s` (scan definition), `-t` (data timestamp), `-srf` (results file), `-T` (check templates), a relative
path with no directory the command names (Airflow runs a command in a temporary directory), `~`, a repeated `-d`, and a `-v` without `=`.

The checks files are read because the component enumerates the checks from them and reports the checks it enumerated (0.10.209: a block it did not enumerate, such as a `filter` header or a
partition-filtered `checks for orders [daily]:` header beside a plain block, ran in the scan and was silently not reported). Since 0.10.209 the component matches each result to its check by
file, line and table, so a `warn:` / `fail:` threshold, a `schema:` check, a `failed rows:` check, the same check text twice, a nested directory (it expands recursively like `soda scan`) and a
`for each dataset T:` block with a literal `datasets:` list are all reported with their real outcome. Since 0.10.210 anything it cannot enumerate is reported by a catch-all check
(`_unenumerated_soda_results`, fails with the scan's outcome and names the blocks in its metadata), so a `filter <dataset> [name]:` block with its `checks for <dataset> [name]:` block beside plain
blocks is no longer a silent pass (verified by run, soda exit 2 and component run failed), and a wildcard or include/exclude `for each dataset` is reported by the aggregate check with the scan's
outcome (no per-check detail). The converter writes the component for those, and the shell command still stays when a file cannot be found, does not parse, has a top-level block that is not one of
those, has a check type that was not verified with the component, an attribute other than `name`, `warn`, `fail` (and `fail query` / `fail condition` on `failed rows`): `attributes:` (a severity
there makes a failed check a warning, which the shell command's exit code 2 would not), a `checks for <dataset> [name]:` whose filter is not defined in the same file (soda exit 3, reported as a pass
by the component), a `warn:` threshold in a scan that has a filter-scoped or wildcard block, or both kinds of block in one scan.

A `warn:` outcome exits 1 in `soda scan`, which fails a BashOperator task; the component reports it as a WARN-severity check that does not fail the run, so a file with a `warn:` threshold gets
`severity_override: ERROR` (a warning then fails the blocking check, as exit code 1 failed the task).
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import dbt_shell as DBT

SODA_LINE = re.compile(r"(^|[\s;&|(`'\"/])soda\s+scan\b")
VALUE_FLAGS = {"-d": "data_source", "--data-source": "data_source", "-c": "configuration", "--configuration": "configuration"}
UNSUPPORTED_FLAGS = {"-s": "`-s` (scan definition name, used with Soda Cloud)", "--scan-definition": "`-s` (scan definition name, used with Soda Cloud)",
                     "-t": "`-t` (data timestamp)", "--data-timestamp": "`-t` (data timestamp)",
                     "-srf": "`-srf` (a scan results file the rest of the DAG may read)", "--scan-results-file": "`-srf` (a scan results file the rest of the DAG may read)",
                     "-T": "`-T` (check templates)", "--template-path": "`-T` (check templates)"}
# Check types run through the component (0.10.209, soda-core 3.5.6, DuckDB) and reported with their real outcome: the metric at the start of the check string.
VERIFIED_METRICS = ("row_count", "missing_count", "missing_percent", "duplicate_count", "duplicate_percent", "avg", "min", "max", "sum")
_METRIC = re.compile(r"^(" + "|".join(VERIFIED_METRICS) + r")\b")
_HEADER = re.compile(r"^checks\s+for\s+(\S+)\s*$", re.IGNORECASE)             # the component's own pattern (a `checks for orders [daily]:` filter, or `for each`, is not enumerated)
SODA_OPEN_GAP = ("a `checks for <dataset> [name]:` header whose `filter <dataset> [name]:` is not defined in the same file is a soda error (exit 3) that the registry `soda_check` of 0.10.210 reports as a PASS, "
                 "and a `warn:` threshold inside a filter-scoped or wildcard block is reported as a passing run whatever `severity_override` says (open: reference/component-wishlist-open.md)")
FOR_EACH = re.compile(r"^for\s+each\s+dataset\s+\S+\s*$", re.IGNORECASE)
FILTER_HEADER = re.compile(r"^filter\s+(\S+)\s+\[([^\]\s]+)\]\s*$", re.IGNORECASE)                  # `filter orders [big]:` (the body is a `where:`)
SCOPED_HEADER = re.compile(r"^checks\s+for\s+(\S+)\s+\[([^\]\s]+)\]\s*$", re.IGNORECASE)             # `checks for orders [big]:` (a filter or partition name)
WILDCARD = re.compile(r"[%*]|^\s*(include|exclude)\b")
CHECK_ATTRS = {"name", "warn", "fail"}
FAILED_ROWS_ATTRS = CHECK_ATTRS | {"fail query", "fail condition"}


class Unparsed(Exception):
    """A soda scan command line that is not parsed: the message is the precise reason."""


@dataclass
class SodaCall:
    data_source: str
    configuration: str                               # as written (absolute, or relative to working_directory)
    paths: list[str]                                 # checks files or directories, as written
    variables: dict[str, str] = field(default_factory=dict)
    working_directory: str | None = None             # absolute: `cd <dir> &&` or the operator's cwd
    verbose: bool = False                            # `-V`: only changes the console log, so it is dropped
    warns: bool = False                              # set by inspect_checks: a check has a `warn:` threshold (exit code 1 fails a BashOperator; the component's WARN does not)
    scoped: bool = False                             # set by inspect_checks: a `filter` header / filter-scoped `checks for <dataset> [filter]:` block (reported by the component's catch-all check, 0.10.210)
    wild: bool = False                               # set by inspect_checks: a wildcard or include/exclude `for each dataset` block (reported by the component's aggregate check)


def parse(command: str, cwd: str | None = None) -> SodaCall | None:
    """See the module docstring. `cwd` is the operator's own `cwd` (a plain text, or None)."""
    line = command.strip()
    if not SODA_LINE.search(line):
        return None
    if "\n" in line:
        raise Unparsed("the command is several lines (a script, not one soda scan)")
    if "$" in line or "`" in line:
        raise Unparsed("the command uses a shell variable or command substitution (`$` or a backtick), which is only known when the shell runs")
    if "#" in DBT._JINJA.sub("", line):
        raise Unparsed("the command contains a `#` (a shell comment)")
    toks = DBT._tokens(line)
    bad = [t for t in toks if t in DBT._OPS and t != "&&"]
    if bad:
        raise Unparsed(f"the command uses the shell operator `{bad[0]}`" + (" (a pipe or redirection)" if bad[0] in {"|", ">", ">>", "<", "|&"} else ""))
    segs: list[list[str]] = [[]]
    for t in toks:
        if t == "&&":
            segs.append([])
        else:
            segs[-1].append(t)
    if any(not s for s in segs):
        raise Unparsed("an empty command around `&&`")
    if cwd is not None and (DBT.has_jinja(cwd) or not posixpath.isabs(cwd)):
        raise Unparsed(f"the operator's cwd {cwd!r} is " + ("templated" if DBT.has_jinja(cwd) else "relative"))
    workdir = cwd
    if len(segs) > 2:
        raise Unparsed(f"{len(segs)} commands are chained with `&&` ({' && '.join(s[0] for s in segs)}); only `cd <dir> && soda scan ...` is parsed")
    if len(segs) == 2:
        cd, segs = segs[0], segs[1:]
        if cd[0] != "cd" or len(cd) != 2 or cd[1].startswith("-"):
            raise Unparsed(f"another command is chained before soda (`{' '.join(cd)[:60]}`); only `cd <dir> &&` may come first")
        workdir = _absolute(cd[1], cwd, "the `cd` directory")
    w = segs[0]
    if w[0] != "soda" or w[1:2] != ["scan"]:
        raise Unparsed(f"the command is `{' '.join(w[:2])}`, not `soda scan` itself (a wrapper, an environment assignment or a path to the binary)")
    rest = w[2:]
    got: dict[str, Any] = {}
    variables: dict[str, str] = {}
    paths: list[str] = []
    verbose = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        name, eq, inline = tok.partition("=") if tok.startswith("--") else (tok, "", "")
        i += 1
        if name in VALUE_FLAGS or name in ("-v", "--variable"):
            if eq:
                val = inline
            elif i < len(rest):
                val, i = rest[i], i + 1
            else:
                raise Unparsed(f"the flag `{name}` has no value")
            if name in ("-v", "--variable"):
                k, sep, v = val.partition("=")
                if not sep or not k:
                    raise Unparsed(f"`-v {val}` is not NAME=value")
                if k in variables:
                    raise Unparsed(f"the variable `{k}` is given twice")
                variables[k] = v
                continue
            key = VALUE_FLAGS[name]
            if key in got:
                raise Unparsed(f"the flag `{name}` is given twice" + (" (soda accepts several `-c`; the component takes one configuration file)" if key == "configuration" else ""))
            got[key] = val
        elif name in ("-V", "--verbose") and not eq:
            verbose = True
        elif name in UNSUPPORTED_FLAGS:
            raise Unparsed(f"{UNSUPPORTED_FLAGS[name]} has no field in the component")
        elif tok.startswith("-") and tok != "-":
            raise Unparsed(f"the flag `{name}` is not understood")
        else:
            paths.append(tok)
    if "data_source" not in got:
        raise Unparsed("no `-d <data source>`")
    if "configuration" not in got:
        raise Unparsed("no `-c <configuration>`: soda then reads `~/.soda/configuration.yml` of whoever runs the command, a file the converter cannot see")
    if not paths:
        raise Unparsed("no checks file or directory is named")
    everything = [got["data_source"], got["configuration"], *paths, *variables.keys(), *variables.values(), *([workdir] if workdir else [])]
    for s in everything:
        if DBT.has_jinja(s):
            raise Unparsed(f"a value is templated ({s!r}); the component's settings are fixed when the code location loads, not rendered per run")
    for p in [got["configuration"], *paths]:
        if p.startswith("~"):
            raise Unparsed(f"the path {p!r} starts with `~`, which the shell expands to the home directory of the user running the command")
        if not posixpath.isabs(p) and workdir is None:
            raise Unparsed(f"the path {p!r} is relative and the command names no directory (no `cd`, no operator `cwd`; Airflow runs a command in a temporary directory)")
    return SodaCall(got["data_source"], got["configuration"], paths, variables, workdir, verbose)


def _absolute(path: str, base: str | None, what: str) -> str:
    if DBT.has_jinja(path):
        raise Unparsed(f"{what} is templated ({path!r})")
    if path.startswith("~"):
        raise Unparsed(f"{what} {path!r} starts with `~`, which the shell expands to the home directory of the user running the command")
    if posixpath.isabs(path):
        return posixpath.normpath(path)
    if base is None:
        raise Unparsed(f"{what} {path!r} is relative and the command line names no absolute directory to resolve it against")
    return posixpath.normpath(posixpath.join(base, path))


def explain(command: str, cwd: str | None = None) -> tuple[SodaCall | None, str | None]:
    """(call, None) when the line is parsed, (None, reason) when it is a soda scan that is not, (None, None) when it is not soda."""
    try:
        return parse(command, cwd), None
    except Unparsed as e:
        return None, str(e)


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# the checks files
# ---------------------------------------------------------------------------------------------------------------------------------------------------
def locate(path: str, workdir: str | None, roots: list[Path]) -> Path | None:
    """The file or directory a path of the command names, on the machine the converter runs on: the path itself (relative ones from the working directory), else the same path with its leading
    folders dropped one at a time under the folders Airflow keeps the DAG file in (`/opt/airflow/dags/soda/checks.yml` is found as `<repo>/dags/soda/checks.yml` or `<repo>/soda/checks.yml`)."""
    full = Path(path) if posixpath.isabs(path) else Path(workdir or "/") / path
    if full.exists():
        return full
    parts = [p for p in full.parts if p != "/"]
    for k in range(1, len(parts)):
        sub = Path(*parts[k:])
        for r in roots:
            if (r / sub).exists():
                return r / sub
    return None


def _check_problem(check: str) -> str | None:
    c = check.strip()
    if c in ("schema", "failed rows") or _METRIC.match(c):
        return None
    return f"the check `{c[:60]}` is not of a type verified with the component (schema, failed rows, {', '.join(VERIFIED_METRICS)})"


def _check_items(f: Path, header: str, items: Any, call: SodaCall, scoped: bool = False) -> str | None:
    if not isinstance(items, list) or not items:
        return f"{f.name}: the block `{header}` has no list of checks"
    for item in items:
        if isinstance(item, str):
            bad = _check_problem(item)
        elif isinstance(item, dict) and len(item) == 1 and isinstance(next(iter(item)), str):
            check, attrs = next(iter(item.items()))
            bad = _check_problem(check)
            if bad is None and attrs is not None:
                allowed = FAILED_ROWS_ATTRS if check.strip() == "failed rows" else CHECK_ATTRS
                extra = sorted(set(attrs) - allowed) if isinstance(attrs, dict) else ["<not a mapping>"]
                if extra:
                    bad = f"the check `{check[:50]}` has the attribute(s) {extra} (verified with the component: {sorted(allowed)}; an `attributes:` severity would turn a failed check into a warning)"
                else:
                    if "warn" in attrs:
                        call.warns = True
                        if scoped:
                            bad = (f"the check `{check[:50]}` has a `warn:` threshold inside a filter-scoped or wildcard block: the component reports its outcome as a passing run even with "
                                   "`severity_override: ERROR` (verified on 0.10.210), where `soda scan` exits 1")
                    if bad is None and "name" in attrs and not isinstance(attrs["name"], str):
                        bad = f"the check `{check[:50]}` has a `name:` that is not text"
        else:
            bad = "a check is not a text or a single check with attributes"
        if bad:
            return f"{f.name}: {bad}"
    return None


def _file_problem(f: Path, call: SodaCall) -> str | None:
    try:
        import yaml
        data = yaml.safe_load(f.read_text())
    except Exception as e:                                         # noqa: BLE001
        return f"{f.name} does not read as YAML ({str(e).splitlines()[0][:80]})"
    if not isinstance(data, dict) or not data:
        return f"{f.name} is empty or not a mapping of `checks for <dataset>:` blocks"
    headers = [h.strip() if isinstance(h, str) else "" for h in data]
    filters = {(m.group(1), m.group(2)) for m in map(FILTER_HEADER.match, headers) if m}
    for header, body in data.items():
        h = header.strip() if isinstance(header, str) else ""
        if _HEADER.match(h):
            bad = _check_items(f, header, body, call)
        elif FILTER_HEADER.match(h):
            m = FILTER_HEADER.match(h)
            if not isinstance(body, dict) or set(body) != {"where"} or not isinstance(body["where"], str):
                return f"{f.name}: the block `{header}` is not a filter with a single `where:` condition"
            if not any(SCOPED_HEADER.match(x) and SCOPED_HEADER.match(x).groups() == m.groups() for x in headers):
                return f"{f.name}: the filter `{header}` is defined but no `checks for {m.group(1)} [{m.group(2)}]:` block uses it"
            call.scoped = True
            continue
        elif SCOPED_HEADER.match(h):
            m = SCOPED_HEADER.match(h)
            if m.groups() not in filters:
                return (f"{f.name}: the block `{header}` names a filter that is not defined in the same file (`filter {m.group(1)} [{m.group(2)}]:`); soda stops with an error (exit 3) "
                        "that the component reports as a passing run (verified on 0.10.210)")
            call.scoped = True
            bad = _check_items(f, header, body, call, scoped=True)
        elif FOR_EACH.match(h):
            ds = body.get("datasets") if isinstance(body, dict) else None
            if not isinstance(ds, list) or not ds or any(not isinstance(d, str) for d in ds) or set(body) - {"datasets", "checks"}:
                return f"{f.name}: the block `{header}` is not a `for each dataset` over a `datasets:` list of names or patterns with a `checks:` list"
            wild = any(WILDCARD.search(d) for d in ds)
            call.wild = call.wild or wild
            bad = _check_items(f, header, body.get("checks"), call, scoped=wild)
        else:
            return (f"{f.name} has the top-level block `{header}`, which is not a `checks for <dataset>:` (plain or filter-scoped), a `filter <dataset> [name]:` or a `for each dataset` "
                    "(the component enumerates or reports only those; `variables:` or an automated-monitoring block would run in the scan and not be reported)")
        if bad:
            return bad
    return None


def inspect_checks(call: SodaCall, roots: list[Path]) -> tuple[list[str], str | None]:
    """(the files read, None) when every file is one the component reports faithfully, else (the files read, the reason the shell command stays). Sets `call.warns` when a check has a `warn:` threshold."""
    read: list[str] = []
    call.warns = call.scoped = call.wild = False
    for p in call.paths:
        loc = locate(p, call.working_directory, roots)
        if loc is None:
            return read, (f"the checks path {p!r} was not found on this machine (next to the DAG file or in a folder above it), so it could not be checked for blocks, check types and "
                          "attributes the component does not report (convert from a checkout that has the checks files)")
        if loc.is_dir():
            files = sorted(f for f in loc.rglob("*") if f.is_file() and f.suffix in (".yml", ".yaml"))
            if not files:
                return read, f"the checks directory {p!r} holds no .yml or .yaml file"
        else:
            files = [loc]
        for f in files:
            read.append(str(f))
            bad = _file_problem(f, call)
            if bad:
                return read, bad
    if call.scoped and call.wild:
        return read, "a filter-scoped block and a wildcard `for each dataset` block are in the same scan: that combination was not verified with the component (each alone was, on 0.10.210)"
    if (call.scoped or call.wild) and call.warns:
        return read, ("a `warn:` threshold is in a scan that also has a filter-scoped or wildcard block: the component's reporting of a warning there was not verified to fail the run the way "
                      "`soda scan` (exit 1) fails a BashOperator (a `warn:` inside such a block is reported as a passing run on 0.10.210)")
    return read, None
