"""Pass 17: the move to registry 0.10.210, and `soda scan` in a BashOperator as the registry `soda_check` component.

* the release stamps (`registry_map.VERIFIED_IN`, the requirement, the mapping table) say 0.10.210, and every component the converter emits still loads from that release;
* `soda_shell.py` parses `soda scan -d <source> -c <configuration> [-v NAME=value] <checks files or directories>` (after `cd <dir> &&` or the operator's `cwd`) and keeps the shell command, with the precise reason, for
  anything it cannot parse safely, and for every checks file the component would report wrongly (`inspect_checks`: the files are read at conversion time);
* `--output components` writes a `SodaCheckComponent` (blocking asset checks on a gate asset); the Python route keeps the shell command and says so;
* the RUN tests convert a DAG, run it on Dagster against the real registry 0.10.210 and real soda-core 3.5.6 on DuckDB (`EVAL_DAGSTER_SODA_PYTHON`, default `venvs/dg2soda`: dagster, soda-core, soda-core-duckdb and
  duckdb, nothing else), and run the SAME DAG under real Airflow 2.10 (`dag.test()`, `EVAL_AIRFLOW_PYTHON`) with the same `soda` binary; the outcomes are compared (pass and fail cases);
* the `gap` tests pin what the registry component still does with the inputs the converter refuses (each is a run, so a registry fix turns the test red and the guard in `soda_shell.py` can be relaxed); the rest pin what 0.10.209 fixed and the converter now emits as a component;
* dbt: a relative `--profiles-dir` stays resolved against the command's own directory (the resource resolves a relative value against the Dagster PROCESS's cwd), and the commands that write no `run_results.json`
  return no counts (real dbt-core and dbt-duckdb).

The parse and plan tests need nothing installed; the RUN tests skip when their interpreters or the registry package are missing."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import convert_ir as C  # noqa: E402
import dbt_shell as D  # noqa: E402
import registry_map as RM  # noqa: E402
import soda_shell as S  # noqa: E402
from test_convert_ir import dag  # noqa: E402
from test_converter_dbt_shell import bash, dbt_env  # noqa: E402,F401
from test_converter_stage2a_v8 import SCRATCH, af_python  # noqa: E402
from test_provider_ops import ir_of  # noqa: E402
from test_registry_resources import _convert, _reg207_pkg, reg207  # noqa: E402,F401

SODA_PY = Path(os.environ.get("EVAL_DAGSTER_SODA_PYTHON") or SCRATCH / "venvs" / "dg2soda" / "bin" / "python")


# ---- 1. the release ---------------------------------------------------------------------------------------------------------------------------------

def test_the_verified_release_is_0_10_209_everywhere_the_converter_states_it():
    assert RM.VERIFIED_IN == "0.10.210" and RM.DCC_REQUIREMENT == "dagster-community-components>=0.10.210"
    assert not [r for r in RM.OPERATOR_MAP if "0.10.206" in r.get("run", "")]
    soda_rows = [r for r in RM.OPERATOR_MAP if r["uses"] == "soda_check"]
    assert len(soda_rows) == 1 and soda_rows[0]["run"].startswith("RUN 0.10.210")


def test_every_component_the_converter_emits_is_in_the_installed_release_with_the_fields_its_yaml_uses(reg207):
    import dagster_community_components as reg
    import inspect
    for typ in [*RM.RESOURCE_TYPE_IDS, *RM.COMPONENT_IDS]:
        assert hasattr(reg, typ), typ
    fields = set(reg.SodaCheckComponent.model_fields)
    assert {"asset_key", "data_source_name", "checks_yaml_paths", "soda_configuration_path", "variables", "working_directory", "blocking", "asset_key_map"} <= fields
    assert "Any" in str(reg.SodaCheckComponent.model_fields["variables"].annotation)                    # 0.10.206 was Dict[str, str]: a bare number was rejected
    from dagster_community_components.resources.dbt_command_resource.component import DbtCommandResource
    run = inspect.signature(DbtCommandResource.run)
    assert {"command", "select", "exclude", "full_refresh", "target", "vars", "extra_args", "cwd", "env_vars", "timeout_seconds", "project_dir", "profiles_dir"} <= set(run.parameters)
    assert {"deps", "ls", "parse"} <= set(run.parameters["command"].annotation.__args__)
    for t in RM.OPERATOR_MAP:
        for part in t["uses"].split():
            assert not part.endswith("_resource") or any(p.name == part for p in (Path(reg.__file__).parent / "resources").iterdir()), part


# ---- 2. soda_shell.parse: what is understood ----------------------------------------------------------------------------------------------------------

def sp(cmd, cwd=None):
    return S.parse(cmd, cwd)


def swhy(cmd, cwd=None):
    with pytest.raises(S.Unparsed) as e:
        S.parse(cmd, cwd)
    return str(e.value)


def test_cd_prefix_flags_variables_and_paths_become_fields():
    c = sp("cd /opt/soda && soda scan -d wh -c configuration.yml -v MIN_ROWS=1 -v DAY=2024-01-01 checks_a.yml checks_b.yml")
    assert (c.data_source, c.configuration, c.paths, c.variables, c.working_directory) == ("wh", "configuration.yml", ["checks_a.yml", "checks_b.yml"], {"MIN_ROWS": "1", "DAY": "2024-01-01"}, "/opt/soda")


@pytest.mark.parametrize("line", ["soda scan --data-source=wh --configuration=/c.yml --variable=A=b /checks", "soda scan -d wh -c /c.yml /checks -v A=b", "soda scan /checks -c /c.yml -d wh -v A=b",
                                  "soda scan -d wh -c /c.yml -V -v A=b /checks"])
def test_long_and_short_flags_in_any_order_give_the_same_call(line):
    c = sp(line)
    assert (c.data_source, c.configuration, c.paths, c.variables, c.working_directory) == ("wh", "/c.yml", ["/checks"], {"A": "b"}, None)


def test_a_variable_value_may_hold_equals_signs_and_quotes():
    assert sp("soda scan -d wh -c /c.yml -v 'F=a=b c' /x").variables == {"F": "a=b c"}


def test_the_operator_cwd_is_the_working_directory_and_a_cd_resolves_against_it():
    assert sp("soda scan -d wh -c c.yml checks.yml", cwd="/w").working_directory == "/w"
    assert sp("cd sub && soda scan -d wh -c c.yml checks.yml", cwd="/w").working_directory == "/w/sub"
    assert sp("soda scan -d wh -c /c.yml /checks.yml").working_directory is None                          # all paths absolute: no directory needed


def test_not_a_soda_scan_is_none():
    assert sp("echo hello") is None and sp("soda --version") is None and sp("python soda_run.py") is None


@pytest.mark.parametrize("cmd,reason", [
    ("soda scan -d wh -c /c.yml /x | tee out.log", "shell operator `|`"),
    ("soda scan -d wh -c /c.yml /x > out.log", "shell operator `>`"),
    ("soda scan -d wh -c /c.yml /x; echo done", "shell operator `;`"),
    ("soda scan -d wh -c /c.yml /x || true", "shell operator `||`"),
    ("cd /p && soda scan -d wh -c c.yml x.yml && echo done", "3 commands are chained"),
    ("python prep.py && soda scan -d wh -c /c.yml /x", "another command is chained before soda"),
    ("soda scan -d $SRC -c /c.yml /x", "shell variable"),
    ("soda scan -d wh -c /c.yml /x # nightly", "comment"),
    ("cd /p\nsoda scan -d wh -c c.yml x.yml", "several lines"),
    ("/usr/local/bin/soda scan -d wh -c /c.yml /x", "not `soda scan` itself"),
    ("SODA_X=1 soda scan -d wh -c /c.yml /x", "not `soda scan` itself"),
    ("soda scan -c /c.yml /x", "no `-d"),
    ("soda scan -d wh /x", "no `-c <configuration>`"),
    ("soda scan -d wh -c /c.yml", "no checks file"),
    ("soda scan -d wh -c /c.yml -c /d.yml /x", "given twice (soda accepts several `-c`"),
    ("soda scan -d wh -d other -c /c.yml /x", "given twice"),
    ("soda scan -d wh -c /c.yml -v A /x", "not NAME=value"),
    ("soda scan -d wh -c /c.yml -v A=1 -v A=2 /x", "given twice"),
    ("soda scan -d wh -c /c.yml -s prod /x", "scan definition"),
    ("soda scan -d wh -c /c.yml -t 2024-01-01 /x", "data timestamp"),
    ("soda scan -d wh -c /c.yml -srf out.json /x", "results file"),
    ("soda scan -d wh -c /c.yml -T tpl.yml /x", "check templates"),
    ("soda scan -d wh -c /c.yml --unknown /x", "not understood"),
    ("soda scan -d wh -c /c.yml -v D={{ ds }} /x", "templated"),
    ("soda scan -d wh -c {{ params.c }} /x", "templated"),
    ("cd {{ params.d }} && soda scan -d wh -c c.yml x.yml", "templated"),
    ("soda scan -d wh -c ~/c.yml /x", "`~`"),
    ("soda scan -d wh -c configuration.yml checks.yml", "relative and the command names no directory"),
    ("cd proj && soda scan -d wh -c c.yml x.yml", "relative"),
    ("soda scan -d wh -c /c.yml /x --verbose=yes", "not understood"),
])
def test_unparseable_lines_keep_the_shell_and_name_the_reason(cmd, reason):
    assert reason in swhy(cmd)


def test_a_templated_or_relative_operator_cwd_is_a_reason_not_a_guess():
    assert "templated" in swhy("soda scan -d wh -c c.yml x.yml", cwd="{{ params.d }}")
    assert "relative" in swhy("soda scan -d wh -c c.yml x.yml", cwd="work")


# ---- 3. inspect_checks: the files are read at conversion time ------------------------------------------------------------------------------------

def put(root, name, text):
    f = root / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(textwrap.dedent(text))
    return f


def call(root, *paths, variables=None):
    return S.SodaCall("wh", "configuration.yml", list(paths), variables or {}, str(root))


GOOD = """
checks for orders:
  - row_count > 0
  - missing_count(id) = 0:
      name: ids present
  - avg(amount) between 5 and 20
checks for customers:
  - duplicate_count(name) = 0
"""


def test_plain_blocks_of_verified_check_types_with_a_name_are_accepted(tmp_path):
    put(tmp_path, "c.yml", GOOD)
    files, why = S.inspect_checks(call(tmp_path, "c.yml"), [])
    assert why is None and files == [str(tmp_path / "c.yml")]


def test_every_verified_metric_is_accepted(tmp_path):
    body = "\n".join(f"  - {m}(x) > 0" if m != "row_count" else "  - row_count > 0" for m in S.VERIFIED_METRICS)
    put(tmp_path, "m.yml", "checks for t:\n" + body + "\n")
    assert S.inspect_checks(call(tmp_path, "m.yml"), [])[1] is None


@pytest.mark.parametrize("body,reason", [
    ("checks for orders:\n  - row_count > 0:\n      attributes:\n        severity: WARN\n", "attribute(s) ['attributes']"),
    ("checks for orders:\n  - row_count > 0:\n      samples limit: 5\n", "attribute(s) ['samples limit']"),
    ("checks for orders:\n  - freshness(ts) < 1d\n", "not of a type verified"),
    ("checks for orders:\n  - invalid_count(x) = 0:\n      valid format: email\n", "not of a type verified"),
    ("for each dataset T:\n  datasets:\n    - orders\n  checks:\n    - row_count > 100\n  filter: x\n", "`for each dataset` over a `datasets:` list"),
    ("checks for orders [daily]:\n  - row_count > 0\n", "not defined in the same file"),
    ("filter orders [x]:\n  where: a = 1\n", "no `checks for orders [x]:` block uses it"),
    ("filter orders [x]:\n  where: a = 1\n  other: 1\nchecks for orders [x]:\n  - row_count > 0\n", "single `where:`"),
    ("filter orders [x]:\n  where: a = 1\nchecks for orders [x]:\n  - row_count:\n      warn: when < 5\n", "inside a filter-scoped or wildcard block"),
    ("checks for orders:\n  - row_count > 0\nfor each dataset T:\n  datasets:\n    - include ord%\n  checks:\n    - row_count:\n        warn: when < 5\n", "inside a filter-scoped or wildcard block"),
    ("checks for orders:\n  - row_count:\n      warn: when < 5\nfor each dataset T:\n  datasets:\n    - include ord%\n  checks:\n    - row_count > 1\n", "also has a filter-scoped or wildcard block"),
    ("filter orders [x]:\n  where: a = 1\nchecks for orders [x]:\n  - row_count > 0\nfor each dataset T:\n  datasets:\n    - include c%\n  checks:\n    - row_count > 1\n", "same scan"),
    ("variables:\n  X: 1\nchecks for orders:\n  - row_count > 0\n", "`variables`"),
    ("checks for orders:\n", "no list of checks"),
    ("just text\n", "not a mapping"),
    ("a: [unclosed\n", "does not read as YAML"),
])
def test_a_checks_file_the_component_would_not_report_keeps_the_shell(tmp_path, body, reason):
    put(tmp_path, "c.yml", body)
    assert reason in (S.inspect_checks(call(tmp_path, "c.yml"), [])[1] or "")


@pytest.mark.parametrize("body,warns", [
    ("checks for orders:\n  - row_count > 0\n  - schema:\n      warn:\n        when required column missing: [x]\n", True),
    ("checks for orders:\n  - row_count > 0:\n      warn: when < 5\n", True),
    ("checks for orders:\n  - row_count:\n      warn: when < 100\n      fail: when < 1\n", True),
    ("checks for orders:\n  - row_count:\n      fail: when < 100\n", False),
    ("checks for orders:\n  - schema:\n      fail:\n        when required column missing: [x]\n", False),
    ("checks for orders:\n  - failed rows:\n      name: fr\n      fail query: select 1 where 1 = 0\n", False),
    ("checks for orders:\n  - row_count > 0\n  - row_count > 0\n", False),
    ("checks for orders:\n  - row_count > 0\nchecks for customers:\n  - row_count > 0\n", False),
    ("for each dataset T:\n  datasets:\n    - orders\n    - customers\n  checks:\n    - row_count > 0\n", False),
    ("filter orders [big]:\n  where: amount > 8\nchecks for orders:\n  - row_count > 0\nchecks for orders [big]:\n  - row_count > 100\n", False),                           # 0.10.210: the catch-all reports it
    ("checks for orders:\n  - row_count > 0\nfor each dataset T:\n  datasets:\n    - include cust%\n    - exclude ord%\n  checks:\n    - row_count > 100\n", False),    # the aggregate check
])
def test_what_0_10_210_reports_faithfully_is_accepted_and_a_warn_threshold_is_flagged(tmp_path, body, warns):
    put(tmp_path, "c.yml", body)
    c = call(tmp_path, "c.yml")
    assert S.inspect_checks(c, [])[1] is None and c.warns is warns


def test_a_check_repeated_across_files_is_accepted_since_results_are_matched_by_file_line_and_table(tmp_path):
    put(tmp_path, "a.yml", "checks for orders:\n  - row_count > 0\n")
    put(tmp_path, "b.yml", "checks for orders:\n  - row_count > 0\n")
    assert S.inspect_checks(call(tmp_path, "a.yml", "b.yml"), [])[1] is None


def test_a_directory_is_read_recursively_like_soda_scan(tmp_path):
    put(tmp_path, "d/a.yml", "checks for orders:\n  - row_count > 0\n")
    put(tmp_path, "d/b.yaml", "checks for customers:\n  - row_count = 2\n")
    put(tmp_path, "d/readme.txt", "ignored")
    files, why = S.inspect_checks(call(tmp_path, "d"), [])
    assert why is None and [Path(f).name for f in files] == ["a.yml", "b.yaml"]
    put(tmp_path, "d/sub/c.yml", "checks for t:\n  - row_count > 0\n")
    files, why = S.inspect_checks(call(tmp_path, "d"), [])
    assert why is None and [Path(f).name for f in files] == ["a.yml", "b.yaml", "c.yml"]
    put(tmp_path, "d/sub/bad.yml", "filter t [x]:\n  where: a = 1\n")
    assert "`filter t [x]`" in S.inspect_checks(call(tmp_path, "d"), [])[1]                      # a nested file is checked like any other
    (tmp_path / "e").mkdir()
    assert "holds no .yml" in S.inspect_checks(call(tmp_path, "e"), [])[1]


def test_a_path_the_converter_cannot_find_keeps_the_shell_and_says_what_it_could_not_rule_out(tmp_path):
    _, why = S.inspect_checks(call(tmp_path, "missing.yml"), [])
    assert "was not found on this machine" in why and "check types" in why


def test_an_absolute_path_from_another_machine_is_found_under_the_dag_files_folders(tmp_path):
    put(tmp_path, "repo/dags/soda/checks.yml", GOOD)
    c = S.SodaCall("wh", "/opt/airflow/dags/soda/configuration.yml", ["/opt/airflow/dags/soda/checks.yml"], {}, None)
    files, why = S.inspect_checks(c, [tmp_path / "repo" / "dags", tmp_path / "repo"])
    assert why is None and files == [str(tmp_path / "repo/dags/soda/checks.yml")]


# ---- 4. the plan and the converter output -------------------------------------------------------------------------------------------------------

def scan_task(root, cmd=None, **kw):
    cmd = cmd or f"cd {root} && soda scan -d wh -c configuration.yml -v MIN_ROWS=1 c.yml"
    return bash("scan", cmd, **kw)


def test_the_plan_names_the_component_attributes_the_gate_key_the_files_read_and_the_requirements(tmp_path):
    put(tmp_path, "c.yml", GOOD)
    put(tmp_path, "configuration.yml", "data_source wh:\n  type: duckdb\n  path: wh.duckdb\n")
    attrs, why, files, reqs = RM.soda_shell_plan(scan_task(tmp_path), "d1__scan", [])
    assert why is None and files == [str(tmp_path / "c.yml")]
    assert attrs == {"asset_key": "d1__scan", "data_source_name": "wh", "checks_yaml_paths": ["c.yml"], "soda_configuration_path": "configuration.yml", "variables": {"MIN_ROWS": "1"},
                     "working_directory": str(tmp_path), "blocking": True}
    assert reqs == ["soda-core", "soda-core-duckdb"]
    assert "gate asset" in RM.SODA_CAV and "asset_key_map" in RM.SODA_CAV and "filter" in RM.SODA_CAV


@pytest.mark.parametrize("kw,reason", [({"env": {"K": "v"}}, "sets `env`"), ({"retries": 2}, "retries (2)"), ({"execution_timeout_s": 60.0}, "execution_timeout")])
def test_operator_settings_the_component_cannot_carry_keep_the_shell(tmp_path, kw, reason):
    put(tmp_path, "c.yml", GOOD)
    attrs, why, _, _ = RM.soda_shell_plan(scan_task(tmp_path, **kw), "d1__scan", [])
    assert attrs is None and reason in why


def test_a_custom_skip_exit_code_keeps_the_shell(tmp_path):
    put(tmp_path, "c.yml", GOOD)
    t = scan_task(tmp_path)
    t["args"]["skip_on_exit_code"] = [2]
    assert "skip_on_exit_code" in RM.soda_shell_plan(t, "k", [])[1]
    t["args"]["skip_on_exit_code"] = None
    assert RM.soda_shell_plan(t, "k", [])[0] is not None


def test_the_plan_gives_nothing_for_other_tasks_and_a_mapped_task_keeps_its_command(tmp_path):
    assert RM.soda_shell_plan(bash("b", "echo hi"), "k", [])[:2] == (None, None)
    assert RM.soda_shell_call(scan_task(tmp_path, is_mapped=True)) == (None, None)


def test_python_route_keeps_the_command_and_the_note_says_the_components_route_converts_it(tmp_path, monkeypatch):
    put(tmp_path, "c.yml", GOOD)
    monkeypatch.setattr(C, "OUTPUT", "python")
    out, summary = C.convert_dag(dag([scan_task(tmp_path)], kind="once"), "note", {})
    assert out.count("run_shell(") == 1 and "soda scan" in out and "type: dagster_community_components.SodaCheckComponent" not in out and "SodaCheckComponent(" not in out
    note = next(n for n in summary["notes"] if n.startswith("scan:"))
    assert "kept as written in this output" in note and "`--output components` converts it" in note and "passing run" in note and "c.yml" in note


def test_python_route_note_names_the_reason_a_scan_stays_a_command(tmp_path):
    put(tmp_path, "c.yml", "checks for orders:\n  - row_count > 0:\n      attributes:\n        severity: warn\n")
    _, summary = C.convert_dag(dag([scan_task(tmp_path), bash("piped", "soda scan -d wh -c /c.yml /x | tail -1", up=["scan"])], kind="once"), "note", {})
    notes = {n.split(":")[0]: n for n in summary["notes"] if n.startswith(("scan:", "piped:"))}
    assert "kept as written" in notes["scan"] and "attribute(s) ['attributes']" in notes["scan"] and "passing run" in notes["scan"]
    assert "shell operator `|`" in notes["piped"]


def _components_files(tmp_path, tasks, pkg="pkg_soda_plan"):
    rep = _convert(tmp_path, ir_of(*tasks, kind="once"), pkg)["dags"]["d1"]
    return rep, tmp_path / pkg / "defs"


def test_components_route_writes_the_component_a_gate_asset_the_requirements_the_caveats_and_a_note_that_replaces_the_python_one(tmp_path):
    put(tmp_path, "c.yml", GOOD)
    put(tmp_path, "configuration.yml", "data_source wh:\n  type: duckdb\n  path: wh.duckdb\n")
    rep, defs = _components_files(tmp_path, [bash("pre", "echo pre"), scan_task(tmp_path, up=["pre"]), bash("post", "echo post", up=["scan"])])
    yml = (defs / "d1" / "defs.yaml").read_text()
    assert "type: dagster_community_components.SodaCheckComponent" in yml and 'asset_key: "d1__scan"' in yml and "blocking: true" in yml and 'data_source_name: "wh"' in yml
    assert f'working_directory: "{tmp_path}"' in yml and "MIN_ROWS" in yml
    assert 'deps: ["d1__scan"]' in yml                                                                    # the task after the scan depends on the gate asset
    steps = (defs / "d1_steps.py").read_text()
    assert "key=dg.AssetKey('d1__scan')" in steps and "deps=[dg.AssetKey('d1__pre')]" in steps and "kinds={'soda'}" in steps and "run_shell" not in steps
    assert {"dagster-community-components>=0.10.210", "soda-core", "soda-core-duckdb"} <= set(rep["requirements"])
    notes = [n for n in rep["notes"] if n.startswith("scan:")]
    assert len(notes) == 1 and "through the registry component `soda_check`" in notes[0] and "kept as written" not in notes[0] and "d1__scan" in notes[0]
    assert any("soda_check" in c["reason"] and "gate asset" in c["reason"] and c["task"] == "scan" for c in rep["caveats"])
    assert any("real soda-core 3.5.6" in c["reason"] for c in rep["caveats"])


def test_components_route_writes_the_component_with_the_error_override_for_a_scan_with_a_warn_threshold(tmp_path):
    put(tmp_path, "c.yml", "checks for orders:\n  - row_count > 0:\n      warn: when < 5\n")
    rep, defs = _components_files(tmp_path, [scan_task(tmp_path)], pkg="pkg_soda_warn")
    yml = (defs / "d1" / "defs.yaml").read_text()
    assert "SodaCheckComponent" in yml and 'severity_override: "ERROR"' in yml and "ShellCommandAssetComponent" not in yml


def test_components_route_writes_the_component_for_a_filter_block_since_0_10_210_and_keeps_the_shell_for_one_without_its_filter(tmp_path):
    put(tmp_path, "c.yml", "filter orders [x]:\n  where: a = 1\nchecks for orders:\n  - row_count > 0\nchecks for orders [x]:\n  - row_count > 0\n")
    rep, defs = _components_files(tmp_path, [scan_task(tmp_path)], pkg="pkg_soda_filter")
    yml = (defs / "d1" / "defs.yaml").read_text()
    assert "SodaCheckComponent" in yml and "ShellCommandAssetComponent" not in yml
    assert "_unenumerated_soda_results" in next(n for n in rep["notes"] if n.startswith("scan:"))
    put(tmp_path, "c.yml", "checks for orders:\n  - row_count > 0\nchecks for orders [x]:\n  - row_count > 0\n")
    rep, defs = _components_files(tmp_path, [scan_task(tmp_path)], pkg="pkg_soda_nofilter")
    yml = (defs / "d1" / "defs.yaml").read_text()
    assert "ShellCommandAssetComponent" in yml and "SodaCheckComponent" not in yml and "soda scan" in yml
    note = next(n for n in rep["notes"] if n.startswith("scan:"))
    assert "kept as written" in note and "not defined in the same file" in note


def test_components_route_keeps_the_shell_component_when_the_checks_file_cannot_be_found(tmp_path):
    rep, defs = _components_files(tmp_path, [scan_task(tmp_path)], pkg="pkg_soda_nofile")
    assert "ShellCommandAssetComponent" in (defs / "d1" / "defs.yaml").read_text()
    assert "was not found on this machine" in next(n for n in rep["notes"] if n.startswith("scan:"))


# ---- 5. RUN: real soda-core 3.5.6 on DuckDB, Dagster on registry 0.10.210, and the same DAG on real Airflow 2.10 ----------------------------------------

RUNNER = r'''
import importlib, json, os, shutil, sys
from pathlib import Path
import dagster as dg
from dagster.components import load_defs
a = json.loads(sys.argv[1])
os.environ["DAGSTER_HOME"] = a["home"]; Path(a["home"]).mkdir(exist_ok=True)
if a["mode"] == "project":
    sys.path.insert(0, a["proj"])
    defs = load_defs(importlib.import_module(a["pkg"] + ".defs"), project_root=Path(a["proj"]))
    try:
        jd = defs.get_job_def(a["job"])
    except Exception:
        jd = defs.resolve_implicit_global_asset_job_def()
    mat = []
else:                                                                  # the component by hand, bypassing the converter's guard
    import yaml
    proj = Path(a["proj"]); shutil.rmtree(proj, ignore_errors=True); (proj / "pkg" / "defs" / "c").mkdir(parents=True)
    (proj / "pkg" / "__init__.py").touch(); (proj / "pkg" / "defs" / "__init__.py").touch()
    (proj / "pkg" / "defs" / "c" / "defs.yaml").write_text(yaml.safe_dump({"type": "dagster_community_components.SodaCheckComponent", "attributes": a["attrs"]}))
    sys.path.insert(0, str(proj))
    cd = load_defs(importlib.import_module("pkg.defs"), project_root=proj)
    defs = dg.Definitions(assets=[dg.AssetSpec(a["attrs"]["asset_key"])], asset_checks=cd.asset_checks)
    jd = defs.resolve_implicit_global_asset_job_def()
res = jd.execute_in_process(raise_on_error=False)
steps = [(e.step_key, e.event_type_value) for e in res.all_events if e.event_type_value in ("STEP_SUCCESS", "STEP_FAILURE")]
print("RESULT " + json.dumps({"success": res.success, "materialized": [e.asset_key.to_user_string() for e in res.get_asset_materialization_events()],
      "checks": {e.check_name: [e.passed, str((e.metadata.get("outcome") or e.metadata.get("error")).value) if (e.metadata.get("outcome") or e.metadata.get("error")) else None] for e in res.get_asset_check_evaluations() if e.check_name != "_unenumerated_soda_results"},
      "catch_all": [[e.passed, e.severity.value] for e in res.get_asset_check_evaluations() if e.check_name == "_unenumerated_soda_results"],      # 0.10.210: always present; fails when soda reports a result no per-check spec matches
      "steps": steps}))
'''

MAKE_DB = "import duckdb,sys; c=duckdb.connect(sys.argv[1]); c.execute(\"create table orders as select * from (values (1,'a',10.0),(2,'b',20.0),(3,NULL,5.0)) t(id,customer,amount)\"); c.execute(\"create table customers as select * from (values (1,'a'),(2,'b')) t(id,name)\"); c.close()"

CHECKS = {
    "checks_pass.yml": "checks for orders:\n  - row_count > 0\n  - missing_count(id) = 0\n  - max(amount) < 25:\n      name: amount below 25\nchecks for customers:\n  - row_count = 2\n",
    "checks_fail.yml": "checks for orders:\n  - row_count > 0\n  - missing_count(customer) = 0:\n      name: customer present\n  - max(amount) < 15:\n      name: amount below 15\n",
    "checks_vars.yml": "checks for orders:\n  - row_count > ${MIN_ROWS}:\n      name: rows above minimum\n",
    "checks_dirpass/a.yml": "checks for orders:\n  - row_count > 0\n  - min(amount) >= 5\n",
    "checks_dirpass/b.yml": "checks for customers:\n  - missing_count(name) = 0\n",
    "checks_dirfail/a.yml": "checks for orders:\n  - row_count > 0\n",
    "checks_dirfail/b.yml": "checks for orders:\n  - sum(amount) = 36\n",
    "checks_nested/a.yml": "checks for orders:\n  - row_count > 0\n",
    "checks_nested/sub/b.yml": "checks for orders:\n  - row_count > 100\n",
    "checks_foreach.yml": "checks for orders:\n  - row_count > 0\nfor each dataset T:\n  datasets:\n    - orders\n  checks:\n    - row_count > 100\n",
    "checks_warn.yml": "checks for orders:\n  - row_count > 0\n  - schema:\n      warn:\n        when required column missing: [nope]\n",
    "checks_failok.yml": "checks for orders:\n  - row_count:\n      fail: when < 1\n",
    "checks_dup_a.yml": "checks for orders:\n  - row_count > 0\n",
    "checks_dup_b.yml": "checks for orders:\n  - row_count > 0\n",
    "checks_dup_xds.yml": "checks for orders:\n  - row_count > 0\nchecks for customers:\n  - row_count > 0\n",
    "checks_failreal.yml": "checks for orders:\n  - row_count:\n      fail: when < 100\n",
    "checks_feboth.yml": "for each dataset T:\n  datasets:\n    - orders\n    - customers\n  checks:\n    - row_count > 0\n    - missing_count(id) = 0\n",
    "checks_mixfilter.yml": "filter orders [big]:\n  where: amount > 8\nchecks for orders:\n  - row_count > 0\nchecks for orders [big]:\n  - row_count > 100\n",
    "checks_mixwild.yml": "checks for orders:\n  - row_count > 0\nfor each dataset T:\n  datasets:\n    - include cust%\n  checks:\n    - row_count > 100\n",
}


@pytest.fixture(scope="module")
def soda_env(tmp_path_factory):
    pytest.importorskip("dagster")
    if not SODA_PY.exists():
        pytest.skip("no interpreter with dagster + soda-core + duckdb (set EVAL_DAGSTER_SODA_PYTHON)")
    src = _reg207_pkg()
    if src is None:
        pytest.skip("registry 0.10.207 is not installed (set EVAL_REGISTRY_207)")
    probe = subprocess.run([str(SODA_PY), "-c", "import soda.scan, duckdb, dagster; from soda.cli.cli import main"], capture_output=True, text=True)
    if probe.returncode:
        pytest.skip("the soda interpreter lacks soda-core / duckdb / dagster: " + probe.stderr[-200:])
    root = tmp_path_factory.mktemp("sodaenv")
    (root / "reg" / "dagster_community_components").parent.mkdir()
    (root / "reg" / "dagster_community_components").symlink_to(src)
    wh = root / "soda"
    wh.mkdir()
    (wh / "configuration.yml").write_text("data_source wh:\n  type: duckdb\n  path: wh.duckdb\n")
    for name, text in CHECKS.items():
        put(wh, name, text)
    r = subprocess.run([str(SODA_PY), "-c", MAKE_DB, str(wh / "wh.duckdb")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "PYTHONPATH")}
    env.update({"PYTHONPATH": str(root / "reg"), "PATH": str(SODA_PY.parent) + os.pathsep + env["PATH"], "PYTHONDONTWRITEBYTECODE": "1"})
    return {"root": root, "soda": wh, "env": env}


def run_runner(soda_env, tmp_path, **args):
    r = subprocess.run([str(SODA_PY), "-W", "ignore", "-c", RUNNER, json.dumps({"home": str(tmp_path / "dh"), **args})], env=soda_env["env"], capture_output=True, text=True, timeout=300, cwd=str(tmp_path))
    line = [x for x in r.stdout.splitlines() if x.startswith("RESULT ")]
    assert line, r.stderr[-1500:] + r.stdout[-500:]
    return json.loads(line[0][7:])


def dag_text(case, wh, command, cwd=None):
    full = command if cwd else f"cd {wh} && {command}"
    return textwrap.dedent(f"""
        from datetime import datetime
        from airflow import DAG
        from airflow.operators.bash import BashOperator
        with DAG("soda_{case}", start_date=datetime(2024, 1, 1), schedule=None, catchup=False) as dag:
            pre = BashOperator(task_id="pre", bash_command="echo pre")
            scan = BashOperator(task_id="scan", bash_command={full!r}{', cwd=' + repr(cwd) if cwd else ''})
            post = BashOperator(task_id="post", bash_command="echo post")
            pre >> scan >> post
    """)


def airflow_run(tmp_path, soda_env, case, text):
    """The DAG file under real Airflow 2.10 (`dag.test()`), with the same `soda` binary on PATH: {task id: state}."""
    d = tmp_path / "afdags"
    d.mkdir()
    (d / f"soda_{case}.py").write_text(text)
    script = tmp_path / "run_af.py"
    script.write_text(f"import sys, json\nsys.path.insert(0, {str(d)!r})\nfrom airflow.utils.db import initdb\ninitdb()\nimport soda_{case} as m\ndr = m.dag.test()\n"
                      "print('STATES ' + json.dumps({ti.task_id: str(ti.state) for ti in dr.get_task_instances()}))\n")
    e = dict(soda_env["env"])
    e.pop("PYTHONPATH", None)
    e.update({"AIRFLOW_HOME": str(tmp_path / "afhome"), "AIRFLOW__CORE__LOAD_EXAMPLES": "False", "AIRFLOW__CORE__DAGS_FOLDER": str(d)})
    r = subprocess.run([af_python(2), "-W", "ignore", str(script)], env=e, capture_output=True, text=True, timeout=300, cwd=str(tmp_path))
    line = [x for x in r.stdout.splitlines() if x.startswith("STATES ")]
    assert line, r.stderr[-1500:]
    return json.loads(line[0][7:]), d


def convert_real_dag(tmp_path, dags_dir, case, soda_env):
    """The IR from real Airflow, converted with `--output components` into a project the Dagster side loads."""
    ir = tmp_path / "ir.json"
    r = subprocess.run([af_python(2), str(HERE.parent / "airflow_ir.py"), str(dags_dir), "--out", str(ir)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-800:]
    pkg = f"pkg_soda_{case}"
    rep = _convert_ir_file(tmp_path, ir, pkg)
    return pkg, rep["dags"][f"soda_{case}"]


def _convert_ir_file(tmp_path, ir, pkg):
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname="{pkg}"\nversion="0"\n')
    (tmp_path / pkg / "defs").mkdir(parents=True)
    (tmp_path / pkg / "__init__.py").touch()
    (tmp_path / pkg / "defs" / "__init__.py").touch()
    subprocess.run([sys.executable, str(HERE.parent / "convert_ir.py"), str(ir), "--out-dir", str(tmp_path / pkg / "defs"), "--report", str(tmp_path / "r.json"), "--output", "components"], check=True, capture_output=True)
    return json.loads((tmp_path / "r.json").read_text())


# case -> (soda command, the operator cwd or None, expected Airflow task states, expected Dagster: run success, checks that failed)
RUN_CASES = {
    "pass": ("soda scan -d wh -c configuration.yml checks_pass.yml", None, {"pre": "success", "scan": "success", "post": "success"}, True, []),
    "fail_named": ("soda scan -d wh -c configuration.yml checks_fail.yml", None, {"pre": "success", "scan": "failed", "post": "upstream_failed"}, False, ["orders__missing_count_customer", "orders__max_amount"]),
    "vars_pass": ("soda scan -d wh -c configuration.yml -v MIN_ROWS=1 checks_vars.yml", None, {"pre": "success", "scan": "success", "post": "success"}, True, []),
    "vars_fail": ("soda scan -d wh -c configuration.yml -v MIN_ROWS=99 checks_vars.yml", None, {"pre": "success", "scan": "failed", "post": "upstream_failed"}, False, ["orders__row_count"]),
    "dir_pass": ("soda scan -d wh -c configuration.yml checks_dirpass", None, {"pre": "success", "scan": "success", "post": "success"}, True, []),
    "dir_fail": ("soda scan -d wh -c configuration.yml checks_dirfail", None, {"pre": "success", "scan": "failed", "post": "upstream_failed"}, False, ["orders__sum_amount"]),
    "error_source": ("soda scan -d nope -c configuration.yml checks_pass.yml", None, {"pre": "success", "scan": "failed", "post": "upstream_failed"}, False, "all"),
    "operator_cwd": ("soda scan -d wh -c configuration.yml checks_pass.yml", "WH", {"pre": "success", "scan": "success", "post": "success"}, True, []),
}


@pytest.mark.parametrize("case", list(RUN_CASES))
def test_converted_soda_scan_on_dagster_and_the_same_dag_on_real_airflow_end_the_same_way(tmp_path, soda_env, case):
    cmd, cwd, af_expected, dg_success, failed = RUN_CASES[case]
    wh = soda_env["soda"]
    cwd = str(wh) if cwd == "WH" else cwd
    states, dags_dir = airflow_run(tmp_path, soda_env, case, dag_text(case, wh, cmd, cwd))
    assert states == af_expected, states                                                                    # real Airflow: a failed or errored scan fails the task, and `post` never runs
    pkg, rep = convert_real_dag(tmp_path, dags_dir, case, soda_env)
    assert "SodaCheckComponent" in (tmp_path / pkg / "defs" / f"soda_{case}" / "defs.yaml").read_text(), rep["notes"]
    out = run_runner(soda_env, tmp_path, mode="project", proj=str(tmp_path), pkg=pkg, job=f"soda_{case}")
    assert out["success"] is dg_success, out
    bad = sorted(k for k, (passed, _) in out["checks"].items() if not passed)
    assert bad == (sorted(out["checks"]) if failed == "all" else sorted(failed)), out["checks"]
    post_ran = f"soda_{case}__post" in out["materialized"]
    assert post_ran == (states["post"] == "success")                                                         # the task after the scan ran exactly when Airflow ran it
    assert f"soda_{case}__pre" in out["materialized"]


def test_the_variable_is_what_decides_the_outcome_on_both_sides(tmp_path, soda_env):
    """MIN_ROWS=1 and MIN_ROWS=99 on the same checks file: each side's outcome follows the variable (the pass and fail rows above), and the check text carries the substituted value."""
    states, dags_dir = airflow_run(tmp_path, soda_env, "vars_pass", dag_text("vars_pass", soda_env["soda"], RUN_CASES["vars_pass"][0]))
    assert states["scan"] == "success"
    pkg, _ = convert_real_dag(tmp_path, dags_dir, "vars_pass", soda_env)
    out = run_runner(soda_env, tmp_path, mode="project", proj=str(tmp_path), pkg=pkg, job="soda_vars_pass")
    assert out["checks"]["orders__row_count"] == [True, "pass"]


# ---- 6. GAP: what the component does with the inputs the converter refuses (each one RUN; a registry fix turns these red) ------------------------------

def hand(soda_env, tmp_path, checks, **extra):
    attrs = {"asset_key": "g", "data_source_name": "wh", "checks_yaml_paths": checks if isinstance(checks, list) else [checks], "soda_configuration_path": "configuration.yml",
             "working_directory": str(soda_env["soda"]), "blocking": True, **extra}
    return run_runner(soda_env, tmp_path, mode="hand", proj=str(tmp_path / "hand"), attrs=attrs)


def cli_exit(soda_env, *paths):
    r = subprocess.run([str(SODA_PY.parent / "soda"), "scan", "-d", "wh", "-c", "configuration.yml", *paths], cwd=str(soda_env["soda"]), env=soda_env["env"], capture_output=True, text=True)
    return r.returncode


def test_nested_directory_is_scanned_by_soda_and_by_the_component_alike(tmp_path, soda_env):
    assert cli_exit(soda_env, "checks_nested") == 2                                                         # soda scans the directory recursively: the nested check fails
    out = hand(soda_env, tmp_path, "checks_nested")
    assert out["success"] is False and out["checks"] == {"orders__row_count": [True, "pass"], "orders__row_count__2": [False, "fail"]}       # 0.10.209 expands recursively (0.10.207: a silent pass)


def test_for_each_dataset_with_a_literal_list_is_reported_check_by_check(tmp_path, soda_env):
    assert cli_exit(soda_env, "checks_foreach.yml") == 2
    out = hand(soda_env, tmp_path, "checks_foreach.yml")
    assert out["success"] is False and out["checks"] == {"orders__row_count": [True, "pass"], "orders__row_count__2": [False, "fail"]}
    assert cli_exit(soda_env, "checks_feboth.yml") == 0
    out = hand(soda_env, tmp_path, "checks_feboth.yml")
    assert out["success"] is True and sorted(out["checks"]) == ["customers__missing_count_id", "customers__row_count", "orders__missing_count_id", "orders__row_count"]


def test_warn_and_schema_checks_report_their_real_outcome_and_a_warning_fails_only_with_the_error_override(tmp_path, soda_env):
    assert cli_exit(soda_env, "checks_warn.yml") == 1                                                       # soda: a warning, exit 1 (a BashOperator task fails on it)
    out = hand(soda_env, tmp_path, "checks_warn.yml")
    assert out["checks"] == {"orders__row_count": [True, "pass"], "orders__schema": [False, "warn"]} and out["success"] is True       # WARN severity: the run does not fail
    out = hand(soda_env, tmp_path, "checks_warn.yml", severity_override="ERROR")
    assert out["success"] is False                                                                          # what the converter writes for a file with `warn:`: the run fails as exit code 1 failed the task


def test_a_passing_fail_threshold_passes_and_a_real_one_fails(tmp_path, soda_env):
    assert cli_exit(soda_env, "checks_failok.yml") == 0
    out = hand(soda_env, tmp_path, "checks_failok.yml")
    assert out["success"] is True and out["checks"] == {"orders__row_count": [True, "pass"]}                # 0.10.207: reported FAILED with no result
    assert cli_exit(soda_env, "checks_failreal.yml") == 2
    out = hand(soda_env, tmp_path, "checks_failreal.yml")
    assert out["success"] is False and out["checks"] == {"orders__row_count": [False, "fail"]}


def test_the_same_check_text_twice_or_on_two_datasets_is_matched_by_file_line_and_table(tmp_path, soda_env):
    assert cli_exit(soda_env, "checks_dup_a.yml", "checks_dup_b.yml") == 0
    out = hand(soda_env, tmp_path, ["checks_dup_a.yml", "checks_dup_b.yml"])
    assert out["success"] is True and sorted(v[1] for v in out["checks"].values()) == ["pass", "pass"]      # 0.10.207: one of them FAILED with no result
    assert cli_exit(soda_env, "checks_dup_xds.yml") == 0
    out = hand(soda_env, tmp_path, "checks_dup_xds.yml")
    assert out["success"] is True and sorted(out["checks"]) == ["customers__row_count", "orders__row_count"]


def test_a_filter_block_beside_a_plain_block_is_reported_by_the_catch_all_check_since_0_10_210(tmp_path, soda_env):
    """Open in 0.10.209 (a silent pass: soda exit 2, component run succeeded with one check), closed in 0.10.210 (RUN, soda-core 3.5.6 on DuckDB): the filter-scoped result is not enumerated but the
    component's `_unenumerated_soda_results` check fails with it, so the run fails like the scan did. The per-check detail of the scoped block is only in that check's metadata."""
    assert cli_exit(soda_env, "checks_mixfilter.yml") == 2
    out = hand(soda_env, tmp_path, "checks_mixfilter.yml")
    assert out["success"] is False and out["checks"] == {"orders__row_count": [True, "pass"]} and out["catch_all"] == [[False, "ERROR"]]
    put(soda_env["soda"], "checks_mixfilter_ok.yml", "filter orders [big]:\n  where: amount > 8\nchecks for orders:\n  - row_count > 0\nchecks for orders [big]:\n  - row_count > 1\n")
    assert cli_exit(soda_env, "checks_mixfilter_ok.yml") == 0
    out = hand(soda_env, tmp_path, "checks_mixfilter_ok.yml")
    assert out["success"] is True and out["catch_all"] == [[True, "ERROR"]]


def test_a_wildcard_for_each_beside_a_plain_block_is_reported_as_one_aggregate_check_with_the_scans_outcome(tmp_path, soda_env):
    """Unchanged since 0.10.209 (run): a wildcard `for each dataset` cannot be enumerated, so the component falls back to ONE aggregate check (right outcome, no per-check detail); a passing one passes."""
    assert cli_exit(soda_env, "checks_mixwild.yml") == 2
    out = hand(soda_env, tmp_path, "checks_mixwild.yml")
    assert out["success"] is False and list(out["checks"]) == ["soda_check_aggregate"]
    put(soda_env["soda"], "checks_mixwild_ok.yml", "checks for orders:\n  - row_count > 0\nfor each dataset T:\n  datasets:\n    - include cust%\n  checks:\n    - row_count > 0\n")
    assert cli_exit(soda_env, "checks_mixwild_ok.yml") == 0
    out = hand(soda_env, tmp_path, "checks_mixwild_ok.yml")
    assert out["success"] is True and list(out["checks"]) == ["soda_check_aggregate"]


def test_gap_a_scoped_header_without_its_filter_is_a_soda_error_the_component_reports_as_a_pass(tmp_path, soda_env):
    """STILL OPEN in 0.10.210 (run): `checks for orders [daily]:` with no `filter orders [daily]:` is soda exit 3, the component run SUCCEEDS (catch-all passes). The converter keeps the shell command."""
    put(soda_env["soda"], "checks_nofilter.yml", "checks for orders:\n  - row_count > 0\nchecks for orders [daily]:\n  - row_count > 100\n")
    assert cli_exit(soda_env, "checks_nofilter.yml") == 3
    out = hand(soda_env, tmp_path, "checks_nofilter.yml")
    assert out["success"] is True and out["catch_all"] == [[True, "ERROR"]]


def test_gap_a_warn_inside_a_filter_scoped_block_does_not_fail_the_run_even_with_the_error_override(tmp_path, soda_env):
    """STILL OPEN in 0.10.210 (run): `warn:` in a filter-scoped block is soda exit 1; the catch-all fails with WARN severity and `severity_override: ERROR` does not change it, so the run succeeds.
    The converter keeps the shell command for a scan that has both a `warn:` and a filter-scoped or wildcard block."""
    put(soda_env["soda"], "checks_filterwarn.yml", "filter orders [big]:\n  where: amount > 8\nchecks for orders:\n  - row_count > 0\nchecks for orders [big]:\n  - row_count:\n      warn: when < 100\n")
    assert cli_exit(soda_env, "checks_filterwarn.yml") == 1
    for extra in ({}, {"severity_override": "ERROR"}):
        out = hand(soda_env, tmp_path, "checks_filterwarn.yml", **extra)
        assert out["success"] is True and out["catch_all"] == [[False, "WARN"]]


def test_soda_check_closed_gaps_named_checks_bare_number_variables_working_directory_and_two_datasets(tmp_path, soda_env):
    out = hand(soda_env, tmp_path, "checks_fail.yml")                                                       # named checks report their real outcome (0.10.206: no result returned)
    assert out["checks"] == {"orders__row_count": [True, "pass"], "orders__missing_count_customer": [False, "fail"], "orders__max_amount": [False, "fail"]}
    out = hand(soda_env, tmp_path, "checks_vars.yml", variables={"MIN_ROWS": 1})                           # a bare number (0.10.206 rejected it)
    assert out["checks"] == {"orders__row_count": [True, "pass"]}
    out = hand(soda_env, tmp_path, ["checks_pass.yml"], asset_key_map={"orders": "o", "customers": "c"})   # several datasets routed to their own assets: no `didn't specify an asset key`
    assert out["success"] is True and len(out["checks"]) == 4


# ---- 7. dbt on 0.10.207 ---------------------------------------------------------------------------------------------------------------------------

def _dbt_project_with_outside_profiles(root: Path):
    proj = root / "w" / "proj"
    (proj / "models").mkdir(parents=True)
    prof = root / "w" / "prof"
    prof.mkdir()
    (proj / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\nprofile: shop\nmodel-paths: ['models']\n")
    (proj / "models" / "m1.sql").write_text("{{ config(materialized='table') }}\nselect 1 as a\n")
    (prof / "profiles.yml").write_text(f"shop:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: {root / 'dev.duckdb'}\n")
    return proj, prof


def test_a_relative_profiles_dir_is_resolved_against_the_commands_directory_and_written_absolute(tmp_path):
    proj, prof = _dbt_project_with_outside_profiles(tmp_path)
    c = D.parse(f"cd {proj} && dbt run --profiles-dir ../prof")
    assert c.profiles_dir == str(prof) and c.project_dir == str(proj)
    plan, _ = RM.dbt_shell_plan(bash("b", f"cd {proj} && dbt run --profiles-dir ../prof"), repr)
    assert plan.attrs == {"project_dir": str(proj), "profiles_dir": str(prof)}                             # not "../prof": see the run below


def test_the_0_10_207_resource_resolves_a_relative_profiles_dir_against_the_process_cwd_so_as_given_would_be_wrong(tmp_path, monkeypatch, dbt_env, reg207):
    """Real dbt-core and dbt-duckdb. The resource takes a relative profiles_dir now, but against ITS PROCESS's cwd: `../prof` is the profiles folder only from the project directory, which is what Airflow's `cd` gave it."""
    pytest.importorskip("dagster_community_components.resources.dbt_command_resource.component")
    from dagster_community_components.resources.dbt_command_resource.component import DbtCommandResource
    proj, prof = _dbt_project_with_outside_profiles(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    absolute = DbtCommandResource(project_dir=str(proj), profiles_dir=str(prof)).run(command="run")
    assert absolute["exit_code"] == 0                                                                       # what the converter writes
    with pytest.raises(Exception):                                                                          # `../prof` as given: from `elsewhere` it is tmp_path/prof, which does not exist
        DbtCommandResource(project_dir=str(proj), profiles_dir="../prof").run(command="run")
    monkeypatch.chdir(proj)
    assert DbtCommandResource(project_dir=str(proj), profiles_dir="../prof").run(command="run")["exit_code"] == 0       # only from the project directory does the relative value name the same folder


def test_deps_ls_and_parse_return_no_counts_after_a_run_so_nothing_has_to_discount_them(tmp_path, dbt_env, reg207):
    pytest.importorskip("dagster_community_components.resources.dbt_command_resource.component")
    from dagster_community_components.resources.dbt_command_resource.component import DbtCommandResource
    r = DbtCommandResource(project_dir=str(dbt_env), profiles_dir=str(dbt_env))
    ran = r.run(command="run", select="tag:x")
    assert ran["dbt_node_count"] == 1 and "dbt_status_counts" in ran
    for command in ("ls", "parse"):
        out = r.run(command=command)
        assert out["exit_code"] == 0 and not [k for k in out if k.startswith("dbt_")], (command, out.keys())
    assert r.run(command="run", select="tag:y")["dbt_node_count"] == 1                                       # a later run has its own fresh count
    src = "\n".join((HERE.parent / f).read_text() for f in ("dbt_shell.py", "registry_map.py", "convert_ir.py"))
    assert "node_count" not in src and "status_counts" not in src                                              # no converter code carries a rule about these counts


def test_the_dbt_lines_of_the_converter_are_unchanged_by_the_move(tmp_path):
    """The parse and the plan of the dbt shell lines do not depend on the release: the same fields as on 0.10.206."""
    c = D.parse("cd /opt/proj && dbt build --select tag:x --target dev --vars '{a: 1}' --profiles-dir /opt/prof")
    assert (c.command, c.project_dir, c.profiles_dir, c.select, c.target, c.vars) == ("build", "/opt/proj", "/opt/prof", "tag:x", "dev", {"a": 1})
    assert D.COMMANDS == ("run", "build", "test", "seed", "snapshot", "deps", "ls", "parse")


# ---- 8. sql_url_resource on 0.10.210 (RUN on SQLite) ------------------------------------------------------------------------------------------------

def test_sql_url_resource_returns_none_for_a_statement_without_a_result_set_and_binds_pyformat_dict_params(tmp_path, reg207):
    """Open row 1 of 0.10.207, fixed in 0.10.209: DDL/INSERT give None, an empty SELECT gives [], a dict binds %(x)s. Without a handler `run` still returns dicts."""
    from dagster_community_components.resources.sql_url_resource.component import SQLUrlResource
    r = SQLUrlResource(connection_url=f"sqlite:///{tmp_path}/x.db")
    assert r.execute("CREATE TABLE t (a int)") is None and r.run("CREATE TABLE u (a int)") is None
    assert r.execute("INSERT INTO t VALUES (1)") is None and r.get_records("CREATE TABLE v (a int)") is None
    assert r.execute("SELECT a FROM t WHERE 0") == [] and r.get_records("SELECT a FROM t WHERE 0") == []
    assert r.get_records("SELECT %(x)s", params={"x": 1}) == [(1,)]
    assert r.run("SELECT a FROM t") == [{"a": 1}]                          # no handler: dict rows, as before


def test_sql_url_resource_run_takes_a_handler_since_0_10_210_and_the_hook_shim_runs_on_it(tmp_path, reg207):
    """Open row 4 of 0.10.209 (run returned dicts, no `handler`), closed in 0.10.210 (RUN on SQLite): `run(..., handler=)` gives the cursor to the handler, so `fetch_all_handler` gives tuples;
    the converter's `_SqlHook.run` is now a thin wrapper on it (descriptions kept, one commit at the end). Only `autocommit=True` with several statements (a commit after each) keeps the cursor loop."""
    import inspect
    from dagster_community_components.resources.sql_url_resource.component import SQLUrlResource
    assert "handler" in inspect.signature(SQLUrlResource.run).parameters
    url = f"sqlite:///{tmp_path}/y.db"
    r = SQLUrlResource(connection_url=url)
    assert r.run(["CREATE TABLE t (a int, b text)", "INSERT INTO t VALUES (1, 'x')", "SELECT a, b FROM t"], handler=lambda cur: cur.fetchall() if cur.description else None, return_last=False) == [None, None, [(1, "x")]]
    assert r.run("SELECT a, b FROM t", handler=lambda cur: cur.fetchall()) == [(1, "x")]                   # tuples, as Airflow's fetch_all_handler
    ns: dict = {"__name__": "converted_runtime"}
    exec(C.RUNTIME, ns)                                                                                     # the helper module the converter writes next to the DAGs
    hook = ns["_SqlHook"]("x")
    hook._resource = SQLUrlResource(connection_url=url)
    assert hook.run("SELECT a, b FROM t", handler=ns["fetch_all_handler"]) == [(1, "x")] and [d[0] for d in hook.descriptions[0]] == ["a", "b"]
    assert hook.run(["INSERT INTO t VALUES (2, 'y')", "SELECT count(*) FROM t"], handler=ns["fetch_all_handler"]) == [None, [(2,)]]                  # a list of statements: one result each (None for the INSERT, as Airflow's handler)
    assert hook.run("INSERT INTO t VALUES (9, 'q'); SELECT count(*) FROM t", handler=ns["fetch_all_handler"], split_statements=True) == [(3,)]      # a string split into statements: the last result
    assert hook.run("DELETE FROM t WHERE a = 9") is None and hook.run("DELETE FROM t WHERE a = 2") is None
    assert hook.run(["INSERT INTO t VALUES (3, 'z')", "SELECT count(*) FROM t"], handler=ns["fetch_all_handler"], autocommit=True) == [None, [(2,)]]          # the per-statement-commit path
    assert hook.run("SELECT a FROM t ORDER BY a", handler=lambda cur: cur.fetchone()) == (1,)
