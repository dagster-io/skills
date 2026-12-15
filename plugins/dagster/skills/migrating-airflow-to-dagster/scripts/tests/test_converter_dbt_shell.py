"""`dbt <command> ...` in a BashOperator's shell command: parsed into the fields of the registry `dbt_command_resource` (`DbtCommandResource.run`), run through it, and the lines that cannot be parsed
safely stay shell commands with the reason named (`dbt_shell.py`, `registry_map.dbt_shell_plan`, `convert_ir.dbt_step_call` / `af_dbt_command`).

The parse tests need nothing installed. The run tests convert a DAG, load the project with dagster's own loader and run `dbt build` / `dbt run` against a real DuckDB project; they need dagster,
dbt-core and dbt-duckdb (skipped otherwise), and the components run needs the registry package (EVAL_REGISTRY_207, see test_registry_resources.py)."""
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
import convert_ir as C  # noqa: E402
import dbt_shell as D  # noqa: E402
import registry_map as RM  # noqa: E402
from test_convert_ir import dag, task  # noqa: E402
from test_provider_ops import op, ir_of  # noqa: E402
from test_registry_resources import _convert, _load, _run, reg207  # noqa: E402,F401


def p(cmd, cwd=None):
    return D.parse(cmd, cwd)


def why(cmd, cwd=None):
    with pytest.raises(D.Unparsed) as e:
        D.parse(cmd, cwd)
    return str(e.value)


# ---- the parser: what is understood ---------------------------------------------------------------------------------------------------------------

def test_cd_prefix_select_target_and_vars_become_fields():
    c = p("cd /opt/proj && dbt build --select tag:x --target dev --vars '{a: 1}'")
    assert (c.command, c.project_dir, c.select, c.target, c.vars) == ("build", "/opt/proj", "tag:x", "dev", {"a": 1})
    assert c.profiles_dir is None and c.exclude is None and not c.full_refresh and c.extra_args == [] and c.cwd is None


@pytest.mark.parametrize("flags,field,value", [
    ("--select a", "select", "a"), ("-s a", "select", "a"), ("--models a", "select", "a"), ("-m a", "select", "a"), ("--select=a", "select", "a"),
    ("--select a b tag:c", "select", "a b tag:c"),                       # dbt takes several selectors after one flag
    ("--exclude a", "exclude", "a"), ("--exclude=a", "exclude", "a"), ("--target prod", "target", "prod"), ("-t prod", "target", "prod"), ("--target=prod", "target", "prod"),
    ("--full-refresh", "full_refresh", True), ("-f", "full_refresh", True),
    ("--profiles-dir /pp", "profiles_dir", "/pp"), ("--profiles-dir=/pp", "profiles_dir", "/pp"), ("--project-dir /other", "project_dir", "/other"),
])
def test_each_flag_is_its_own_field(flags, field, value):
    c = p(f"dbt run {flags} --project-dir /proj" if "project-dir" not in flags else f"dbt run {flags}")
    assert getattr(c, field) == value
    assert c.extra_args == []


@pytest.mark.parametrize("command", ["run", "build", "test", "seed", "snapshot"])
def test_every_command_of_the_resource_literal(command):
    assert p(f"dbt {command} --project-dir /proj").command == command


def test_dbt_source_freshness_is_the_source_command():
    c = p("dbt source freshness --select source:raw --project-dir /proj")
    assert (c.command, c.select) == ("source", "source:raw")
    assert "freshness" in why("dbt source snapshot-freshness --project-dir /proj") or "source" in why("dbt source snapshot-freshness --project-dir /proj")


def test_vars_json_yaml_and_quoting_forms_give_the_same_dict():
    want = {"a": 1, "b": "x"}
    for v in ("'{a: 1, b: x}'", "'{\"a\": 1, \"b\": \"x\"}'", '"{a: 1, b: x}"', "'{a: 1, b: \"x\"}'"):
        assert p(f"dbt run --project-dir /p --vars {v}").vars == want
    assert p("dbt run --project-dir /p --vars='{a: 1}'").vars == {"a": 1}


def test_unknown_flags_go_to_extra_args_verbatim_with_their_values_in_order():
    c = p("dbt run --threads 4 --select a --fail-fast --warn-error-options '{\"error\": [\"X\"]}' --project-dir /p --no-partial-parse")
    assert c.select == "a" and c.project_dir == "/p"
    assert c.extra_args == ["--threads", "4", "--fail-fast", "--warn-error-options", '{"error": ["X"]}', "--no-partial-parse"]


def test_project_dir_comes_from_cd_project_dir_or_the_operator_cwd_and_relative_paths_resolve_against_it():
    assert p("cd /w/p && dbt run").project_dir == "/w/p"
    assert p("dbt run --project-dir /w/p").project_dir == "/w/p"
    assert p("dbt run", cwd="/w/p").project_dir == "/w/p"
    c = p("cd proj && dbt run --profiles-dir ../prof", cwd="/w")
    assert (c.project_dir, c.profiles_dir) == ("/w/proj", "/w/prof")
    c = p("cd /w && dbt run --project-dir sub/p")
    assert c.project_dir == "/w/sub/p" and c.cwd == "/w"                    # the command ran in /w: relative extra arguments keep meaning that directory
    assert p("cd /w/p && dbt run --project-dir /w/p").cwd is None


def test_jinja_is_carried_as_text_for_the_converters_own_templating():
    c = p("cd /p && dbt run --select {{ params.m }} --target {{ var.value.tgt }} --vars '{d: \"{{ ds }}\"}' --threads {{ var.value.n }}")
    assert (c.select, c.target) == ("{{ params.m }}", "{{ var.value.tgt }}")
    assert c.vars == '{d: "{{ ds }}"}' and c.extra_args == ["--threads", "{{ var.value.n }}"]       # text: rendered, then read as YAML, when the step runs
    assert p("dbt run --project-dir /p --select \"{{ ds }} x\"").select == "{{ ds }} x"             # a template is one piece of its word, whatever it contains
    assert D.has_jinja(c.vars) and not D.has_jinja("tag:x")


def test_not_a_dbt_command_is_none():
    assert p("echo hello && ls") is None
    assert p("python run_dbt.py --select a") is None


# ---- the parser: what keeps the shell command, with the reason ------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd,reason", [
    ("cd /p && dbt run | tee out.log", "shell operator `|`"),
    ("cd /p && dbt run > out.log", "shell operator `>`"),
    ("cd /p && dbt run; echo done", "shell operator `;`"),
    ("cd /p && dbt run || true", "shell operator `||`"),
    ("cd /p && dbt run &", "shell operator `&`"),
    ("cd /p && dbt run && echo done", "3 commands are chained"),
    ("dbt deps && dbt run --project-dir /p", "another command is chained before dbt (`dbt deps`)"),
    ("source venv/bin/activate && dbt run --project-dir /p", "another command is chained before dbt"),
    ("cd $PROJECT && dbt run", "shell variable"),
    ("dbt run --project-dir /p --select $(cat sel.txt)", "shell variable or command substitution"),
    ("dbt run --project-dir /p --select `cat sel`", "shell variable or command substitution"),
    ("dbt run --project-dir /p # nightly", "comment"),
    ("cd /p\ndbt run", "several lines"),
    ("dbt docs generate --project-dir /p", "`dbt docs` is not in the routed commands"),
    ("dbt run-operation clean --project-dir /p", "`dbt run-operation` is not in"),
    ("dbt compile --project-dir /p", "`dbt compile` is not in"),
    ("python -m dbt run --project-dir /p", "not `dbt` itself"),
    ("/usr/local/bin/dbt run --project-dir /p", "not `dbt` itself"),
    ("DBT_PROFILES_DIR=/x dbt run --project-dir /p", "not `dbt` itself"),
    ("dbt --no-use-colors run --project-dir /p", "flag comes before the dbt command"),
    ("dbt run --select a --select b --project-dir /p", "given twice"),
    ("dbt run --target", "no value"),
    ("dbt run --project-dir /p --vars '{a: 1'", "`--vars` is not YAML or JSON"),
    ("dbt run --project-dir /p --vars '[1, 2]'", "not a mapping"),
    ("dbt run --project-dir /p --vars 'when: 2024-01-01'", "not YAML or JSON the resource's dict can hold"),
    ("dbt run --project-dir {{ params.dir }}", "templated"),
    ("cd {{ params.dir }} && dbt run", "templated"),
    ("dbt run --project-dir /p --profiles-dir {{ var.value.pd }}", "templated"),
    ("dbt run --project-dir ~/proj", "`~`"),
    ("dbt run", "project directory is not named"),
    ("cd proj && dbt run", "relative"),
    ("dbt run --project-dir proj", "relative"),
    ("cd -P /p && dbt run", "another command is chained before dbt"),
])
def test_unparseable_lines_keep_the_shell_and_name_the_reason(cmd, reason):
    assert reason in why(cmd)


def test_a_templated_or_relative_operator_cwd_is_a_reason_not_a_guess():
    assert "templated" in why("dbt run", cwd="{{ params.d }}")
    assert "relative" in why("dbt run --project-dir x", cwd="work")


# ---- the plan and the emitted code ----------------------------------------------------------------------------------------------------------------

def bash(tid, cmd, up=(), **kw):
    tf = {"bash_command": cmd, "env": kw.pop("env", None), "cwd": kw.pop("cwd", None)}
    return op(tid, "BashOperator", up=up, args={"bash_command": cmd, "append_env": False, "skip_on_exit_code": [99]}, tf=tf, **kw)


def test_the_plan_names_the_resource_its_settings_and_the_call():
    t = bash("b", "cd /opt/proj && dbt build --select tag:x --exclude old -f --target dev --vars '{a: 1}' --threads 2 --profiles-dir /opt/prof", env={"K": "v"})
    plan, reason = RM.dbt_shell_plan(t, lambda v: repr(v))
    assert reason is None and plan.resource_type == "DbtCommandResourceComponent"
    assert plan.attrs == {"project_dir": "/opt/proj", "profiles_dir": "/opt/prof"}
    assert plan.resource_key.endswith("__dbt") and plan.resource_key.startswith("proj_")
    assert plan.body == ("_r = getattr(context.resources, %r).run(command='build', select='tag:x', exclude='old', target='dev', full_refresh=True, vars={'a': 1}, "
                         "extra_args=['--threads', '2'], env_vars={'K': 'v'})" % plan.resource_key)
    assert "DbtProjectComponent" in plan.caveats[0] and "PATH" in plan.caveats[0]
    other, _ = RM.dbt_shell_plan(bash("c", "cd /opt/other && dbt run"), repr)
    assert other.resource_key != plan.resource_key                          # one resource per project directory and profiles directory


def test_a_custom_skip_exit_code_keeps_the_shell():
    t = bash("b", "cd /p && dbt run")
    t["args"]["skip_on_exit_code"] = [1]
    plan, reason = RM.dbt_shell_plan(t, repr)
    assert plan is None and "skip_on_exit_code" in reason
    t["args"]["skip_on_exit_code"] = None
    assert RM.dbt_shell_plan(t, repr)[0] is not None


def test_a_vars_key_the_ir_encoding_reserves_keeps_the_shell():
    plan, reason = RM.dbt_shell_plan(bash("b", "cd /p && dbt run --vars '{x: {repr: 1}}'"), repr)
    assert plan is None and "repr" in reason


def test_the_plan_gives_the_reason_for_a_dbt_line_it_cannot_parse_and_nothing_for_other_tasks():
    plan, reason = RM.dbt_shell_plan(bash("b", "cd /p && dbt run | tail -1"), repr)
    assert plan is None and "shell operator `|`" in reason
    assert RM.dbt_shell_plan(bash("b", "echo hi"), repr) == (None, None)
    assert RM.dbt_shell_plan(op("h", "HttpOperator"), repr) == (None, None)
    assert RM.dbt_shell_call(bash("m", "dbt run --project-dir /p", is_mapped=True)) == (None, None)       # a mapped task keeps its command


def test_python_route_runs_dbt_through_the_resource_and_keeps_the_rest_shell(monkeypatch):
    monkeypatch.setattr(C, "OUTPUT", "python")
    out, summary = C.convert_dag(dag([bash("build", "cd /opt/proj && dbt build --select tag:x --target dev --vars '{a: 1}'"),
                                     bash("piped", "cd /opt/proj && dbt run | tail -n 1", up=["build"])], kind="once"), "note", {})
    assert "af_dbt_command(context, '/opt/proj', None, command='build', select='tag:x', target='dev', vars={'a': 1})" in out
    assert out.count("run_shell(") == 1 and "dbt run | tail -n 1" in out                                   # the pipe stays a command
    notes = [n for n in summary["notes"] if n.startswith("build:") or n.startswith("piped:")]
    assert "dbt_command_resource" in notes[0] and "DbtProjectComponent" in notes[0] and "PATH" in notes[0]
    assert "shell operator `|`" in notes[1] and "kept as written" in notes[1]
    assert "dagster-community-components>=0.10.210" in summary["requirements"]


def test_python_route_templated_values_go_through_the_converters_render():
    out, _ = C.convert_dag(dag([bash("t", "cd /opt/proj && dbt test --select {{ params.m }} --vars '{d: \"{{ ds }}\"}'")], kind="once"), "note", {})
    assert "select=render(ctx, '{{ params.m }}')" in out
    assert "vars=af_dbt_vars(render(ctx, '{d: \"{{ ds }}\"}'))" in out
    assert "run_shell(" not in out


def test_a_templated_project_directory_keeps_the_shell_with_the_reason():
    out, summary = C.convert_dag(dag([bash("t", "cd {{ params.d }} && dbt run")], kind="once"), "note", {})
    assert "run_shell(" in out and "af_dbt_command(" not in out
    assert any("templated" in n and "kept as written" in n for n in summary["notes"])
    assert "dagster-community-components>=0.10.210" not in summary["requirements"]


@pytest.mark.parametrize("line,command", [("dbt deps --project-dir /p", "deps"), ("dbt ls --project-dir /p", "ls"), ("dbt list --project-dir /p", "ls"), ("dbt parse --project-dir /p", "parse"),
                                         ("cd /p && dbt ls --select tag:x --exclude tag:y --target dev", "ls")])
def test_deps_ls_and_parse_are_commands_of_the_0_10_206_resource(line, command):
    c = p(line)
    assert c.command == command and c.project_dir == "/p"
    if command == "ls" and "--select" in line:
        assert (c.select, c.exclude, c.target) == ("tag:x", "tag:y", "dev")


def test_dbt_deps_and_docs_keep_the_shell_with_a_note():
    out, summary = C.convert_dag(dag([bash("a", "dbt deps && dbt run --project-dir /p"), bash("b", "dbt docs generate --project-dir /p")], kind="once"), "note", {})
    assert out.count("run_shell(") == 2 and "af_dbt_command(" not in out
    assert any(n.startswith("a:") and "another command is chained before dbt" in n for n in summary["notes"])
    assert any(n.startswith("b:") and "`dbt docs` is not in" in n for n in summary["notes"])


def test_do_xcom_push_false_and_the_timeout_are_kept():
    out, _ = C.convert_dag(dag([bash("a", "cd /p && dbt run", do_xcom_push=False, execution_timeout_s=600.0)], kind="once"), "note", {})
    assert "af_dbt_command(context, '/p', None, command='run', timeout_seconds=600)" in out and "return af_dbt_command" not in out


# ---- run it: a real dbt project on DuckDB ----------------------------------------------------------------------------------------------------------

def _dbt_project(root: Path) -> Path:
    proj = root / "shop_dbt"
    (proj / "models").mkdir(parents=True)
    (proj / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\nprofile: shop\nmodel-paths: ['models']\n")
    (proj / "profiles.yml").write_text(f"shop:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: {root / 'dev.duckdb'}\n    other:\n      type: duckdb\n      path: {root / 'other.duckdb'}\n")
    (proj / "models" / "m1.sql").write_text("{{ config(tags=['x'], materialized='table') }}\nselect {{ var('a', 0) }} as a\n")
    (proj / "models" / "m2.sql").write_text("{{ config(tags=['y'], materialized='table') }}\nselect 2 as b\n")
    (proj / "models" / "bad.sql").write_text("{{ config(tags=['z']) }}\nselect from from\n")
    return proj


@pytest.fixture
def dbt_env(tmp_path, monkeypatch):
    pytest.importorskip("dagster")
    pytest.importorskip("duckdb")
    dbt_bin = Path(sys.executable).parent / "dbt"
    if not dbt_bin.exists() and not shutil.which("dbt"):
        pytest.skip("dbt is not installed")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("DAGSTER_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    return _dbt_project(tmp_path)


def _rows(path, sql):
    import duckdb
    con = duckdb.connect(str(path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _py_project(tmp_path, ir, pkg="pkg_dbt_py"):
    (tmp_path / "ir.json").write_text(json.dumps(ir))
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "{pkg}"\nversion = "0.0.1"\n[tool.dg]\ndirectory_type = "project"\n[tool.dg.project]\nroot_module = "{pkg}"\ndefs_module = "{pkg}.defs"\n')
    (tmp_path / pkg).mkdir(exist_ok=True)
    (tmp_path / pkg / "__init__.py").write_text("")
    r = subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(tmp_path / "ir.json"), "--out-dir", str(tmp_path / pkg / "defs"), "--report", str(tmp_path / "r.json")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    from dagster.components import load_defs
    sys.path.insert(0, str(tmp_path))
    try:
        for m in [m for m in sys.modules if m == pkg or m.startswith(pkg + ".")]:
            del sys.modules[m]
        return load_defs(importlib.import_module(f"{pkg}.defs"), project_root=tmp_path), json.loads((tmp_path / "r.json").read_text())
    finally:
        sys.path.remove(str(tmp_path))


def test_python_route_runs_dbt_build_and_run_for_real_and_a_failing_command_fails_the_step(dbt_env, tmp_path):
    P = str(dbt_env)
    pytest.importorskip("dagster_community_components.resources.dbt_command_resource.component")
    ir = ir_of(bash("build", f"cd {P} && dbt build --select tag:x --target dev --vars '{{a: 7}}'"),
               bash("other", f"dbt run --project-dir {P} --profiles-dir {P} -s tag:y --target other --full-refresh --threads 2", up=["build"]), kind="once")
    defs, rep = _py_project(tmp_path, ir)
    assert "af_dbt_command" in (tmp_path / "pkg_dbt_py" / "defs" / "d1.py").read_text()
    res = defs.get_job_def("d1").execute_in_process(raise_on_error=False)
    assert res.success, [str(e.event_specific_data.error)[:500] for e in res.get_step_failure_events()]
    assert _rows(tmp_path / "dev.duckdb", "select a from main.m1") == [(7,)]                  # --select, --target and --vars reached dbt
    assert _rows(tmp_path / "other.duckdb", "select b from main.m2") == [(2,)]                # --target other, --profiles-dir, extra args


def test_python_route_failing_dbt_command_fails_the_asset_with_dbts_exit(dbt_env, tmp_path):
    P = str(dbt_env)
    pytest.importorskip("dagster_community_components.resources.dbt_command_resource.component")
    defs, _ = _py_project(tmp_path, ir_of(bash("bad", f"cd {P} && dbt run --select tag:z"), kind="once"), pkg="pkg_dbt_fail")
    res = defs.get_job_def("d1").execute_in_process(raise_on_error=False)
    assert not res.success
    assert "dbt run failed" in str(res.get_step_failure_events()[0].event_specific_data.error)


def test_components_route_runs_dbt_through_the_registered_resource_for_real(dbt_env, tmp_path, reg207):
    P = str(dbt_env)
    ir = ir_of(bash("build", f"cd {P} && dbt build --select tag:x --vars '{{a: 3}}'"), bash("run_y", f"dbt run --project-dir {P} --select tag:y", up=["build"]),
               bash("piped", f"cd {P} && dbt run --select tag:y | tail -n 1", up=["run_y"]), kind="once")
    rep = _convert(tmp_path, ir, "pkg_dbt_comp")["dags"]["d1"]
    assert rep["output"] == "components" and rep["resource_types"] == ["DbtCommandResourceComponent"] and len(rep["registry_resources"]) == 1       # one project directory, one resource
    assert "dagster-community-components>=0.10.210" in rep["requirements"]
    yml = (tmp_path / "pkg_dbt_comp" / "defs" / "registry_resources" / "defs.yaml").read_text()
    assert f'project_dir: "{P}"' in yml and "DbtCommandResourceComponent" in yml
    steps = (tmp_path / "pkg_dbt_comp" / "defs" / "d1_steps.py").read_text()
    assert ".run(command='build', select='tag:x', vars={'a': 3})" in steps and ".run(command='run', select='tag:y')" in steps
    assert "ShellCommandAssetComponent" in (tmp_path / "pkg_dbt_comp" / "defs" / "d1" / "defs.yaml").read_text()          # the piped line stays the shell component
    assert any("DbtProjectComponent" in c["reason"] for c in rep["caveats"])
    defs = _load(tmp_path, "pkg_dbt_comp")
    _run(defs)
    assert _rows(tmp_path / "dev.duckdb", "select a from main.m1") == [(3,)]
    assert _rows(tmp_path / "dev.duckdb", "select b from main.m2") == [(2,)]


def test_components_route_keeps_a_templated_dbt_dag_on_python():
    out = C.convert_dag(dag([bash("t", "cd /p && dbt run --select {{ params.m }}")], kind="once"), "note", {})[0]
    assert "af_dbt_command(" in out                                         # the Python route carries the template (the component YAML has its own Jinja)


def test_components_route_runs_dbt_deps_ls_and_parse_through_the_resource_for_real(dbt_env, tmp_path, reg207):
    """The three commands 0.10.206's `command` Literal added that the converter routes (0.10.194 had run, build, test, snapshot, seed, source): real dbt-core and dbt-duckdb."""
    P = str(dbt_env)
    ir = ir_of(bash("deps", f"cd {P} && dbt deps"), bash("parse", f"dbt parse --project-dir {P}", up=["deps"]), bash("ls", f"dbt list --project-dir {P} --select tag:x --output name", up=["parse"]),
               bash("build", f"cd {P} && dbt run --select tag:y", up=["ls"]), kind="once")
    rep = _convert(tmp_path, ir, "pkg_dbt_206")["dags"]["d1"]
    assert rep["output"] == "components" and rep["resource_types"] == ["DbtCommandResourceComponent"] and len(rep["registry_resources"]) == 1
    steps = (tmp_path / "pkg_dbt_206" / "defs" / "d1_steps.py").read_text()
    assert ".run(command='deps')" in steps and ".run(command='parse')" in steps and ".run(command='ls', select='tag:x', extra_args=['--output', 'name'])" in steps and "run_shell(" not in steps
    _run(_load(tmp_path, "pkg_dbt_206"))
    assert _rows(tmp_path / "dev.duckdb", "select b from main.m2") == [(2,)]                  # the run after them ran
