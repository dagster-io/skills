"""SKILL.md is short for an agent reader (under 150 lines) and still carries every hard rule, every phase's required command and decision criterion, the companion-skill table, the route-choice
paragraph and the idiom-check step; the long explanatory text lives in reference/skill-notes.md (verbatim) and every file SKILL.md points at exists."""
import re
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[2]
TEXT = (SKILL / "SKILL.md").read_text()
NOTES = (SKILL / "reference" / "skill-notes.md").read_text()

HARD_RULES = ["**Stubs must be loud.**", "A body that just returns success is a failure.", "`AIRFLOW-CAVEAT: <reason>`", "`--caveats skip` returns nothing instead",
              "a DAG with caveats counts as converted only for its shape",
              "**No silent omissions.**", "`scripts/status.py summary` exits nonzero otherwise; run it before claiming done.",
              "**Equivalence rows for every trigger.**", "The sin is not the delta, it is the undocumented delta.",
              "**Fix classes, not instances.**", "do not hand-patch one unit",
              "**Do not invent APIs.**", "Never claim \"no component exists\" without searching."]
COMMANDS = ["python3 scripts/inventory.py <airflow_repo> --out manifest.json", "python3 scripts/airflow_truth.py <dags_folder> --out truth.json", "python3 scripts/reconcile.py manifest.json truth.json",
            "python3 scripts/plan.py manifest.json", "uv pip install dagster dagster-webserver dagster-dg-cli jinja2 croniter pyyaml", "uvx create-dagster project <name> --uv-sync",
            "python3 scripts/dag_spec.py ir.json", "python3 scripts/rewrite_prompt.py rewrite/<dag>.spec.json", "python3 scripts/accept_rewrite.py --spec", "airflow_ir.py", "convert_ir.py",
            "python3 scripts/validate_defs.py <dagster_project> --manifest manifest.json --advance", "python3 scripts/status.py advance manifest.json", "python3 scripts/status.py defer",
            "python3 scripts/cutover.py manifest.json report.json", "`dagster-component search \"<term>\" --json`", "scripts/connections_to_resources.py"]
CRITERIA = ["## Pick a tier first", "**Which route, in one rule.**", "a DAG with no `stub` and no `degraded` caveat that passes `validate_defs.py` and the parity run is done",
            "use the **hybrid**", "`rewrite_prompt.py --converter-project DIR`", "**When to use the rewrite route.**", "**Never mark a rewritten unit complete without the gates.**",
            "cap around ten attempts, then defer", "`--advance` only marks MECH units that load and match their plan; it does not prove behavior",
            "**loading proves nothing about behavior**", "Spot-check ten `complete` claims", "A guide that cannot say \"not yet\"", "**It never pauses, starts, stops or deletes anything.**",
            "Do not cut over a DAG with an open blocker or an unreplaced alert", "Airflow stays authoritative until parity is shown", "UNVERIFIED caveat",
            "### Phase 0: Preflight", "### Phase 1: Inventory", "### Phase 1.25: Plan in waves", "### Phase 1.5: Go/no-go", "### Phase 2: Plan", "### Phase 3: Trial",
            "### Phase 4: Migrate, domain by domain", "### Idiom check (after conversion, before Phase 5)", "### Phase 5: Platform layer", "### Phase 6: Side by side, then cutover", "### Phase 7: Report",
            "owners/tags/description on assets, hooks (`failure_hook`, `@on_hooks`), sensors vs in-run polling, and registry components", "Do not churn what the converter already does idiomatically",
            "Opt-in alternatives", "`dagster-airlift` 0.29.31 cannot read an Airflow 3 REST API"]
COMPANION_ROWS = ["| New project, layout |", "| Assets, deps, metadata, partitions", "| Schedules, timezones |", "| Dataset triggers, sensors", "| Provider operators (Snowflake, S3, dbt, Spark, ...) |",
                  "| Variables, Connections, secrets |", "| Gates (`dg check defs`, `dg list defs --json`, `dg launch`) |", "| Components for repeated DAG shapes (dag-factory) |",
                  "**`dagster-expert` (required).**", "**An Airflow skill (optional, source side).**", "`af dags list`", "`af dags pause` / `unpause`", "`migrating-airflow-2-to-3`"]


def test_skill_md_is_short():
    assert len(TEXT.splitlines()) < 150 and len(TEXT) < 26000


@pytest.mark.parametrize("needle", HARD_RULES + COMMANDS + CRITERIA + COMPANION_ROWS)
def test_skill_md_keeps_the_instruction(needle):
    assert needle in TEXT, needle


def test_the_five_hard_rules_are_numbered_in_order():
    rules = re.findall(r"^(\d)\. \*\*([^*]+)\*\*", TEXT.split("## Hard rules")[1].split("## Workflow")[0], flags=re.M)
    assert [r[0] for r in rules] == ["1", "2", "3", "4", "5"] and [r[1] for r in rules][0] == "Stubs must be loud."


@pytest.mark.parametrize("needle", ["## 1. Rewrite route: expectations and evidence", "the 60 stage 2a rewrites re-scored with the call and command trace were 39 of 57 strict equivalent (68%)",
                                    "## 3. Phase 4, the rewrite route in detail", "nine", "## 4. Phase 4, what the converter converts", "`NEVER_EXPIRE` and the async task state store",
                                    "## 5. Reference table (full)", "## 6. Scripts table (full)", "`scripts/verdict_snapshot.py`", "## 2. Phase 1.25"])
def test_the_moved_text_lives_in_the_notes(needle):
    assert needle in NOTES, needle


def test_every_file_skill_md_and_the_notes_point_at_exists():
    ok = {"reference", "examples", "scripts"}
    for doc in (TEXT, NOTES):
        for m in re.finditer(r"`((?:reference|examples|scripts)/[A-Za-z0-9_./-]+?)(?:[`:,)]|\s)", doc):
            p = m.group(1).rstrip("/.")
            if "<" in p or "*" in p or p.split("/")[0] not in ok:
                continue
            assert (SKILL / p).exists() or (SKILL / p).with_suffix(".py").exists(), p
