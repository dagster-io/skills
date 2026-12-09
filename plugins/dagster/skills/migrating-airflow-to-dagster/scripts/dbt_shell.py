"""Parse a simple `dbt <command> ...` shell command line into the fields of the registry `dbt_command_resource` (`DbtCommandResource.run`).

    parse(command, cwd)  ->  DbtCall            the line is one dbt command (optionally after `cd <dir> &&`) the resource can run
                              None               the line is not a dbt command at all
                              raises Unparsed    it is a dbt command, but not one that can be parsed safely: the message is the reason, and the caller keeps the shell command

What is understood: `dbt <run|build|test|seed|snapshot|deps|ls|parse>` (`dbt list` is `ls`) and `dbt source freshness`, the flags `--select/-s/--models/-m`, `--exclude`, `--full-refresh/-f`, `--target/-t`, `--vars`,
`--project-dir`, `--profiles-dir` (also as `--flag=value`), and a leading `cd <dir> &&`. Any other flag (and the values after it) goes to `extra_args` verbatim.
Jinja (`{{ ds }}`, `{{ var.value.x }}`, `{% ... %}`) is carried through as text: the caller renders it with the converter's own templating, so the value is the one Airflow rendered.
Not parsed (the shell command stays): a pipe, `;`, `||`, `&`, a redirection, a second command after the dbt one, a shell variable or command substitution, a comment, several lines, a command that is not
`dbt` itself, a dbt command outside the resource's list (`docs`, `run-operation`, `compile`, ...; the resource of 0.10.206 and 0.10.207 also has `compile`, `run-operation` and `docs generate`, which are not routed yet), a flag before the command, a repeated flag, and a project directory the command line does not
name with an absolute path (the resource's `project_dir` is required and fixed, and is passed as `--project-dir`).
A relative `--profiles-dir` (or `--project-dir`) is resolved against the command's own directory (the `cd` directory, the operator's `cwd`, or the project directory) and written absolute. Registry 0.10.207's resource
accepts a relative `profiles_dir` now (it was an error before), but resolves it against the Dagster PROCESS's working directory, not the directory the Airflow command ran in, so emitting `../prof` as given would point
somewhere else for `cd /w/proj && dbt run --profiles-dir ../prof` (run with real dbt-duckdb: scripts/tests/test_converter_207.py). The resolution stays; only the "no directory named" case below keeps the shell command.
"""
from __future__ import annotations

import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

COMMANDS = ("run", "build", "test", "seed", "snapshot", "deps", "ls", "parse")          # the resource's `command` Literal (0.10.206 and 0.10.207) that is routed (`source` is `dbt source freshness`; 0.10.194 had only the first five)
ALL_DBT = COMMANDS + ("source", "deps", "docs", "run-operation", "compile", "parse", "debug", "clean", "ls", "list", "retry", "show", "init", "clone")      # a line with one of these is a dbt command line
DBT_LINE = re.compile(r"(^|[\s;&|(`'\"/])dbt\s+(?:-\S+\s+)*(?:" + "|".join(re.escape(c) for c in ALL_DBT) + r")\b")      # `dbt run`, `/usr/bin/dbt run`, `dbt --no-use-colors run`
SELECT_FLAGS = {"--select", "-s", "--models", "--model", "-m"}
VALUE_FLAGS = {"--exclude": "exclude", "--target": "target", "-t": "target", "--vars": "vars", "--project-dir": "project_dir", "--profiles-dir": "profiles_dir"}
BOOL_FLAGS = {"--full-refresh": "full_refresh", "-f": "full_refresh"}
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
_OPS = {"&&", "||", "|", ";", "&", ">", ">>", "<", "<<", "(", ")", "|&", ";;", "&>", ">&", "<&"}


class Unparsed(Exception):
    """A dbt command line that is not parsed: the message is the precise reason."""


@dataclass
class DbtCall:
    command: str                                     # run | build | test | seed | snapshot | source
    project_dir: str                                 # absolute
    profiles_dir: str | None = None                  # absolute
    select: str | None = None
    exclude: str | None = None
    full_refresh: bool = False
    target: str | None = None
    vars: Any = None                                 # a dict (parsed YAML/JSON), or text with Jinja that is rendered and parsed at run time
    extra_args: list[str] = field(default_factory=list)
    cwd: str | None = None                           # the directory the command ran in, when it is not the project directory


def has_jinja(s: Any) -> bool:
    return isinstance(s, str) and bool(_JINJA.search(s))


def _tokens(line: str) -> list[str]:
    """Shell words with Jinja protected (a `{{ ds }}` is one piece of a word, whatever it contains), operators as their own tokens."""
    saved: list[str] = []

    def hide(m: re.Match) -> str:
        saved.append(m.group(0))
        return f"{len(saved) - 1}"

    lex = shlex.shlex(_JINJA.sub(hide, line), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        toks = list(lex)
    except ValueError as e:
        raise Unparsed(f"the command line does not parse as shell words ({e})") from e
    return [re.sub("(\\d+)", lambda m: saved[int(m.group(1))], t) for t in toks]


def _absolute(path: str, base: str | None, what: str) -> str:
    if has_jinja(path):
        raise Unparsed(f"{what} is templated ({path!r}); the resource's project_dir and profiles_dir are fixed settings, not rendered per run")
    if path.startswith("~"):
        raise Unparsed(f"{what} {path!r} starts with `~`, which the shell expands to the home directory of the user running the command")
    if posixpath.isabs(path):
        return posixpath.normpath(path)
    if base is None:
        raise Unparsed(f"{what} {path!r} is relative and the command line names no absolute directory to resolve it against (the operator has no `cwd` and Airflow runs a command in a temporary directory)")
    return posixpath.normpath(posixpath.join(base, path))


def parse(command: str, cwd: str | None = None) -> DbtCall | None:
    """See the module docstring. `cwd` is the operator's own `cwd` (a plain text, or None)."""
    line = command.strip()
    if not DBT_LINE.search(line):
        return None
    if "\n" in line:
        raise Unparsed("the command is several lines (a script, not one dbt command)")
    if "$" in line or "`" in line:
        raise Unparsed("the command uses a shell variable or command substitution (`$` or a backtick), which is only known when the shell runs")
    if "#" in _JINJA.sub("", line):
        raise Unparsed("the command contains a `#` (a shell comment)")
    toks = _tokens(line)
    bad = [t for t in toks if t in _OPS and t != "&&"]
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
    base = cwd
    if cwd is not None and (has_jinja(cwd) or not posixpath.isabs(cwd)):
        raise Unparsed(f"the operator's cwd {cwd!r} is " + ("templated" if has_jinja(cwd) else "relative"))
    workdir = base
    if len(segs) > 2:
        raise Unparsed(f"{len(segs)} commands are chained with `&&` ({' && '.join(s[0] for s in segs)}); only `cd <dir> && dbt ...` is parsed")
    if len(segs) == 2:
        cd, segs = segs[0], segs[1:]
        if cd[0] != "cd" or len(cd) != 2 or cd[1].startswith("-"):
            raise Unparsed(f"another command is chained before dbt (`{' '.join(cd)[:60]}`); only `cd <dir> &&` may come first")
        workdir = _absolute(cd[1], base, "the `cd` directory")
    w = segs[0]
    if w[0] != "dbt":
        raise Unparsed(f"the command is `{w[0]}`, not `dbt` itself (a wrapper, an environment assignment or a path to the binary)")
    rest = w[1:]
    if not rest or rest[0].startswith("-"):
        raise Unparsed("a flag comes before the dbt command; the resource puts its flags after the command")
    sub = "ls" if rest[0] == "list" else rest[0]                    # `dbt list` and `dbt ls` are the same command; the resource spells it `ls`
    rest = rest[1:]
    if sub == "source":
        if rest[:1] != ["freshness"]:
            raise Unparsed(f"`dbt source {rest[0] if rest else ''}` is not in the resource's commands (only `dbt source freshness`)".replace("  ", " "))
        rest = rest[1:]
    elif sub not in COMMANDS:
        raise Unparsed(f"`dbt {sub}` is not in the routed commands (run, build, test, snapshot, seed, deps, ls, parse, source freshness)")
    got: dict[str, Any] = {}
    extra: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        name, eq, inline = tok.partition("=") if tok.startswith("--") else (tok, "", "")
        key: str | None = None
        if name in SELECT_FLAGS:
            key = "select"
        elif name in VALUE_FLAGS:
            key = VALUE_FLAGS[name]
        elif name in BOOL_FLAGS and not eq:
            key = BOOL_FLAGS[name]
        if key is None:                                              # not understood: verbatim, with the values that follow it
            extra.append(tok)
            i += 1
            while i < len(rest) and not rest[i].startswith("-"):
                extra.append(rest[i])
                i += 1
            continue
        if key in got:
            raise Unparsed(f"the flag `{name}` is given twice")
        i += 1
        if key == "full_refresh":
            got[key] = True
            continue
        vals: list[str] = [inline] if eq else []
        if key == "select" or key == "exclude":                      # dbt takes several selectors after one flag
            while i < len(rest) and not rest[i].startswith("-"):
                vals.append(rest[i])
                i += 1
        elif not eq:
            if i >= len(rest):
                raise Unparsed(f"the flag `{name}` has no value")
            vals.append(rest[i])
            i += 1
        if not vals:
            raise Unparsed(f"the flag `{name}` has no value")
        got[key] = " ".join(vals)
    vars_: Any = None
    if "vars" in got:
        raw = got["vars"]
        if has_jinja(raw):
            vars_ = raw                                              # rendered, then read as YAML, when the step runs
        else:
            import yaml
            try:
                vars_ = yaml.safe_load(raw)
                json.dumps(vars_)
            except (yaml.YAMLError, TypeError, ValueError) as e:
                raise Unparsed(f"`--vars` is not YAML or JSON the resource's dict can hold ({str(e).splitlines()[0][:80]})") from e
            if not isinstance(vars_, dict) or not all(isinstance(k, str) for k in vars_):
                raise Unparsed("`--vars` is not a mapping with text keys")
    if got.get("project_dir"):
        project = _absolute(got["project_dir"], workdir, "`--project-dir`")
    elif workdir is not None:
        project = workdir
    else:
        raise Unparsed("the project directory is not named: no `cd`, no `--project-dir` and no operator `cwd` (dbt would use the temporary directory Airflow runs the command in, or DBT_PROJECT_DIR)")
    profiles = _absolute(got["profiles_dir"], workdir, "`--profiles-dir`") if got.get("profiles_dir") else None
    return DbtCall(command="source" if sub == "source" else sub, project_dir=project, profiles_dir=profiles, select=got.get("select"), exclude=got.get("exclude"),
                   full_refresh=bool(got.get("full_refresh")), target=got.get("target"), vars=vars_, extra_args=extra,
                   cwd=workdir if workdir is not None and workdir != project else None)


def explain(command: str, cwd: str | None = None) -> tuple[DbtCall | None, str | None]:
    """(call, None) when the line is parsed, (None, reason) when it is a dbt command that is not, (None, None) when it is not dbt."""
    try:
        return parse(command, cwd), None
    except Unparsed as e:
        return None, str(e)
