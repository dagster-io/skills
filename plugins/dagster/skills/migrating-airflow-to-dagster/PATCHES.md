# Changes on top of upstream

This skill is vendored from
[eric-thomas-dagster/dagster-community-components-cli](https://github.com/eric-thomas-dagster/dagster-community-components-cli)
at commit `7ecf090`. The changes below were made in dagster-io/skills after review. Carry them forward,
or drop each one once upstream has an equivalent fix, when re-syncing.

| File | Change |
|---|---|
| `scripts/parity/compare.py` | Exits 1 when any DAG differs, failed on both sides, could not be compared, a repo has no Dagster results file, or no Airflow results were found; a results file for a repo not in `reports.json` is ignored. It used to always exit 0. |
| `scripts/parity_incremental.py` | Also exits nonzero when the output diff finds files or tables that differ. |
| `scripts/connections.py`, `scripts/connections_to_resources.py`, `scripts/convert_ir.py`, `scripts/cutover.py` | One Snowflake connection keeps the shared `SNOWFLAKE_*` names. Two or more each get `<CONN_ID>_SNOWFLAKE_*`, so two accounts no longer share one set of credentials. Every connection kind's ctor/env takes the `per_connection` flag. `convert_ir.py --connections <export>` counts the export's Snowflake connections too (it needs the export's `conn_type`; a names-only list cannot be counted), so partial runs name variables consistently. The report records `snowflake_per_connection` and the cutover checklist reads the names from the report. |
| `scripts/rewrite_project.py`, `scripts/accept_rewrite.py` | The rewrite gates (load, generated tests, summary, parity, behavior) run with the project's own `.venv` interpreter when it has the needed modules, matching the project's own `dg`. |
| `scripts/parity/parity_dg.py`, `scripts/parity/run_dagster.py`, `scripts/parity/project_resources.py` (new), `scripts/eval_kit.py` | Both parity paths collect the project's resources through one helper: `@dg.definitions` modules (such as `defs/resources.py`), components under `defs/registry_resources/`, registry components resolve `{{ project_root }}` to the folder with `pyproject.toml` (else the folder above `src/`), and only a definitions function that takes a load context is skipped. `project_resources.py` is added to the tools copied into rewrite kits. A `KeyboardInterrupt` while loading is no longer recorded as a per-DAG error. |
| `scripts/accept_rewrite.py` | The literal scanner is named `g_literal_scan` / `LITERAL_ASSIGNMENT_PATTERN` instead of `g_secrets` / `SECRET_LITERAL`. CodeQL treats a name containing "secret" as sensitive data, so printing the gate report was flagged as clear-text logging. The gate's behavior and its `no_secret_values` name are unchanged. |
| `scripts/tests/test_converter_pass9.py` | The fake Docker and Kubernetes engines only run allowlisted executables (`python`, `python3`, `sh`, `echo`), because they take commands from HTTP request bodies (CodeQL command-line injection). |
| `scripts/parity/output_diff.py`, `scripts/parity/sandbox.py` | SQLite table names are quoted with embedded double quotes escaped before being used in `select * from "..."` (SQL injection scanner finding). |
| `scripts/tests/test_review_fixes.py` | Regression tests for the changes above. |
| `reference/conversion.md`, `reference/converter-triage.md`, `reference/full-notes.md`, `README.md` | Documents the Snowflake naming rule and `--connections`; an internal ticket id in the field-test notes is replaced by "field-test". |
| `agents/openai.yaml` | Codex skill interface (starter prompt). |
| `LICENSE`, `PATCHES.md` | Added in dagster-io/skills. |
