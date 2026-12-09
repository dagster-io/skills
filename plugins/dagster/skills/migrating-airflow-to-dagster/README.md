# airflow-to-dagster

Move Apache Airflow DAGs to Dagster and prove they still behave the same. `SKILL.md` is the method an agent follows; the scripts in `scripts/` do the deterministic work.

## How the DAGs get converted

Three routes, pick per DAG. Run the converter first.

| Route | Use it when | What you get |
|---|---|---|
| **Converter** (`convert_ir.py`) | Always, first. It is deterministic and free. | Dagster code for every DAG it can map, a report of what it stubbed or degraded, and generated tests. |
| **Hybrid** | The converter left a stub or a `degraded` caveat. | The converter's project as read-only reference. A worker (Claude) fixes only what the converter could not, with the original DAG as the source of truth. |
| **Spec rewrite** (`dag_spec.py`, `rewrite_prompt.py`) | The converter deferred the DAG, or you want idiomatic output. | A spec and prompt from which Claude writes Dagster, gated the same way as converter output. Costs model effort per DAG. |

A DAG with no stub or degraded caveat that passes `validate_defs.py` and parity is done.

## Quick start

```bash
# 0. Install (the scripts read YAML; converted code imports jinja2 and croniter). Airflow goes in a SEPARATE venv, same version as the DAGs.
uv pip install dagster dagster-webserver dagster-dg-cli jinja2 croniter pyyaml

# 1. Inventory (read-only, never imports DAG code)
python3 scripts/inventory.py path/to/airflow_repo --out manifest.json

# 2. Extract what Airflow actually built. EXECUTES the DAG files: trusted code, a sandbox, the project's Airflow version.
python3 scripts/airflow_ir.py path/to/dags --out ir.json        # dags/ and plugins/ are added for you; --pythonpath for other roots
python3 scripts/airflow_truth.py path/to/dags --out truth.json
python3 scripts/reconcile.py manifest.json truth.json --out manifest.json

# 3. Convert, then record the outcome
python3 scripts/convert_ir.py ir.json --out-dir my_project/src/my_pkg/defs --report report.json
python3 scripts/apply_conversion.py manifest.json ir.json report.json --out manifest.json

# 4. Gates
python3 scripts/validate_defs.py my_project --manifest manifest.json --advance
python3 scripts/status.py summary manifest.json                 # exits nonzero while any unit is pending

# 5. Side by side with Airflow, then cutover checklists
python3 scripts/parity_incremental.py parity_config.json --all
python3 scripts/cutover.py manifest.json report.json --ir ir.json --out-dir cutover
```

Create the target project first with `uvx create-dagster project <name> --uv-sync`. `convert_ir.py --help` lists the options. Hybrid and spec-rewrite commands are in `SKILL.md` (Phase 4).

## What to expect

- **Unconvertible parts are loud.** A task the converter cannot translate becomes a stub that names the Dagster equivalent. A translated task with a stated difference is `degraded`. Both show in `report.json`. The converter never guesses silently.
- **Connections move by name only**, never by value (`connections_to_resources.py`).
- **Services map to resources.** An operator that calls a service becomes plain Python inside an asset that uses a registry resource, not a separate component.
- **Tests are generated** per DAG: load, shape, schedule, and a materialize run when the DAG touches no external system.

## How good is it (honest numbers)

Scored against real Airflow, comparing behavior (outcome, task states, values, calls), not just that the code loads.

| Blind set | DAGs | Strict equivalent (measured before any fix) |
|---|---|---|
| `ho3` | 83 | 40.6% |
| `ho4` | 158 | 63% |
| `ho5` | 177 (128 scorable) | 40.6% (52 of 128) |

- Every one of these sets is now **training data**: each drove converter fixes, so a rerun is not a held-out number. No held-out set remains; a fresh sample from an unread corpus is needed for a new estimate.
- The spread between draws (63% vs 40.6%) is itself a finding: expect roughly 40 to 60% of unseen DAGs to convert to something behaviorally equivalent, and the rest to need the hybrid or rewrite route.
- An outside field test (MAR-322, 9 DAGs) found one high-severity bug and ten smaller ones; all are fixed and all 9 DAGs reach a valid parity verdict. That project is training data too.
- Nothing here has run against real external systems (cloud warehouses, Kubernetes clusters, SMTP, hosted Airflow services). Parity covers DAGs without external systems; operator-based tasks and sensors need a side-by-side run on the same logical window.

- Sixth pass: `AirflowFailException` and `AirflowSensorTimeout` are never retried in any form (checked against real Airflow 2.11 attempt counts), `--output components` carries owners, tags and description where the registry component has the field (the rest are gap rows 5 to 7), and `SKILL.md` is 139 lines with the long text in `reference/skill-notes.md`. See `reference/converter-triage.md`.
- Fifth pass (idiom review of the MAR-322 output against `dagster-expert`; training data): sensor timeouts are no longer retried, assets carry owners/tags/description, shared callback and structural-check code, the report names the right SQL component. Parity on that project is unchanged (9/9 identical, 13 files and tables identical). See `reference/converter-triage.md`.

Per-set detail, the verdict snapshot and the rewrite-route measurements are in [reference/full-notes.md](reference/full-notes.md) and [reference/converter-triage.md](reference/converter-triage.md).

## Limits to know first

- `airflow_ir.py` and `airflow_truth.py` execute DAG code. Run them only on trusted code in a sandbox.
- Operators outside the provider tables (Dataproc, EMR, Glue, Athena, Dataflow, BigQuery dataset operators, and others) become stubs; the report names the integration that fits.
- Not enforced in Dagster, reported as degraded or deferred: `pool_slots` above 1, `fail_stop`, and a few schedule shapes. `catchup=True` defers the DAG unless `--catchup ignore`.
- A source on Airflow 3 needs the converter; `dagster-airlift` reads only Airflow 2's REST API.
- Airflow's run history does not migrate.

The full list is under "Limitations" in [reference/full-notes.md](reference/full-notes.md).

## Where things are

- `SKILL.md`: the workflow (phases 0 to 7), hard rules, the tier choice (observe, bridge, native).
- `scripts/`: the converter, extractors, manifest and gates, parity harness, rewrite-route tooling. `scripts/tests/` has the suite (1242 passed, 3 skipped on registry 0.10.210).
- `reference/`: `conversion.md` and `mapping.md` (what maps to what), `parity.md`, `cutover-checklist.md`, `rewrite-route.md` and `rewrite-patterns/`, `converter-triage.md` (what changed and why, pass by pass), `component-wishlist-open.md` (open registry gaps), and `full-notes.md`, `skill-notes.md` (long-form text moved out of `SKILL.md`).
- `examples/`: completed trials, a wave plan with cutover checklists, and the rewrite route on sample DAGs.
