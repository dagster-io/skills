# Run book: measuring both routes against real Airflow

How to reproduce the measurement behind [rewrite-route-evaluation.md](rewrite-route-evaluation.md) (a generated file: it holds no number typed by hand). Everything runs outside the repository in one work directory, `$WORK`. Commands run from `skills/migrating-airflow-to-dagster/scripts/`. The pipeline measures **behaviour** against real Airflow, not shape: see the report's first section for what is compared.

**Not run until you run it:** the measurement itself. Stage 1 up to the kit is ready; the report states "not run" for anything without a result file.

## 0. Once: interpreters and disk

```bash
export WORK=$HOME/airflow-eval-scratch ; mkdir -p $WORK/venvs && cd $WORK/venvs
# Airflow 2 and 3 (the extractor executes DAG files: scratch machine only), each with the providers the example DAGs import
uv venv --python 3.12 af210 && uv pip install --python af210/bin/python "apache-airflow==2.10.5" --constraint https://raw.githubusercontent.com/apache/airflow/constraints-2.10.5/constraints-3.12.txt   # the providers below pulled it to 2.11.0 in the measured setup; the manifest records the version
uv venv --python 3.12 af340 && uv pip install --python af340/bin/python "apache-airflow==3.4.0" --constraint https://raw.githubusercontent.com/apache/airflow/constraints-3.4.0/constraints-3.12.txt
# per venv, best effort (a provider that does not install only costs the DAGs that import it): standard (3.x), http, sqlite, common-sql, smtp, postgres, amazon, slack, docker,
# ssh, sftp, snowflake, cncf-kubernetes, mysql, astronomer-cosmos, dag-factory, airflow-blueprint, airflow-provider-duckdb, duckdb, deltalake, joblib, moto, flask, requests, pandas, numpy
# Airflow 2 only: apache-airflow-providers-http==4.13.3 (SimpleHttpOperator was removed in 5.0)
# Dagster side: the interpreter that runs the converter's output and the rewrites that have no virtualenv of their own
uv venv --python 3.12 dg && uv pip install --python dg/bin/python dagster dagster-dg-cli dagster-community-components croniter requests pandas numpy moto boto3 pytest pyyaml
export AF2=$WORK/venvs/af210/bin/python AF3=$WORK/venvs/af340/bin/python EVAL_DAGSTER_PYTHON=$WORK/venvs/dg/bin/python
```

Disk: the clones are about 370 MB, the three virtualenvs about 2.5 GB, IRs and converter output about 20 MB, a stage 1 kit about 5 MB, and a behaviour run keeps only each sandbox's working files (the Airflow and Dagster metadata databases are deleted after each run), so figure under 3 GB for stage 1 and under 10 GB for stage 2 including the workers' own project virtualenvs (about 400 MB each: that is the dominant cost of a stage 2). Workers need `uv` and network access for the registry.

## 1. Corpus (about 2 minutes with the clones present, about 10 with cloning)

```bash
python3 eval_corpus.py build --work $WORK --venv-2 $AF2 --venv-3 $AF3        # clones evals/corpus_repos.json, extracts IRs in both Airflow majors, converts, classifies
python3 eval_corpus.py summary --manifest $WORK/corpus/manifest.json
```

`$WORK/corpus/manifest.json` has one row per DAG (extracted or not and why, converter result, pattern, external systems, eligibility). A copy is committed as `evals/corpus/manifest.json` (with `baselines.json` and `sample_stage1`). The corpus is public example DAGs, not an estate.

## 2. Baselines: does the original even run? (about 10 to 25 minutes; resumable)

```bash
python3 eval_baseline.py --work $WORK --manifest $WORK/corpus/manifest.json --venv-2 $AF2 --venv-3 $AF3 --jobs 8 --timeout 150
```

Runs each eligible DAG in real Airflow twice and classifies it: `ok`, `by-design-failure`, `baseline-failed` (environment) or `unstable`. Only usable baselines are sampled, so no worker spends a rewrite on a DAG that cannot be measured. The dropped DAGs stay listed in `$WORK/corpus/baselines.json` with the reason.

## 3. Sample

```bash
python3 eval_sample.py --manifest $WORK/corpus/manifest.json --baselines $WORK/corpus/baselines.json --stage 1 --out $WORK/samples/stage1.json   # about 40, every hard DAG up to 20
python3 eval_sample.py --manifest $WORK/corpus/manifest.json --baselines $WORK/corpus/baselines.json --stage 2 --out $WORK/samples/stage2.json   # the whole usable corpus; stage 1 is its prefix
```

`--n 120` gives a stratified sample of any size; `--seed` changes the draw. Same inputs, same file. `sample.md` lists the DAG ids by stratum.

## 4. Kit for the cold workers

```bash
python3 eval_kit.py make  --work $WORK --manifest $WORK/corpus/manifest.json --sample $WORK/samples/stage1.json --run stage1
python3 eval_kit.py check --work $WORK --run stage1          # fails if a folder holds converter output, another DAG's data or a local path
```

Each worker gets `$WORK/stage1/<dag>/` (see `eval_kit.py --help` for the layout) and writes its Dagster project to `$WORK/stage1/<dag>/out/<project>/`. Launch fresh general-purpose agents, a few DAGs each, with one instruction: *open only your own folder, read `TASK.md` first, load the `dagster-expert` and `dagster-community-components` skills, do what TASK.md says*. Do not give them anything else from this repository. Record each worker's token and tool-use counts in `$WORK/costs.json` as `{"<dag_id>": {"tokens": N, "tool_uses": N, "duration_s": N}}`.

## 5. After the workers finish

```bash
python3 eval_gates.py    --work $WORK --run stage1 --jobs 3                                  # the nine gates in each worker's project (task_states uses the kit's tools/baseline); reads WORKER_REPORT.md
python3 eval_behavior.py batch --work $WORK --run stage1 --manifest $WORK/corpus/manifest.json --venv-2 $AF2 --venv-3 $AF3 --jobs 3
python3 eval_report.py   --work $WORK --runs stage1 --writers cold --costs $WORK/costs.json --manifest $WORK/corpus/manifest.json
```

`eval_behavior.py` runs, for each DAG, the original in real Airflow twice, the converter's output and the rewrite, each in its own sandbox, and writes `$WORK/stage1-private/behavior/<dag>/behavior.json` with a verdict per dimension and the evidence. `eval_report.py` writes `reference/rewrite-route-evaluation.md` (use `--writers designer` only when the agent that designed the prompts wrote the rewrites: the report then says its numbers are not cold). `--sleep-cap 0.05` makes slow DAGs fast on every route at the price of execution timeouts no longer firing: leave it off for a measurement.

## 5b. A second measurement of the same DAGs after the prompt changed (`stage1b`)

Same manifest, sample and seed; the new prompts (pattern library, decision record, native-first wording) and kits that carry `tools/compare_behavior.py` and a baked baseline. The Airflow baseline of each DAG is copied from `stage1` (same DAG, same Airflow; nothing is re-run) and `stage1` is not touched:

```bash
python3 eval_kit.py make  --work $WORK --manifest $WORK/corpus/manifest.json --sample $WORK/samples/stage1.json --run stage1b --baseline-from stage1
python3 eval_kit.py check --work $WORK --run stage1b     # also verifies each kit is self-contained (tools import only from tools/, baseline is this DAG's only)
```

Launch workers on `$WORK/stage1b/<dag>/` as in section 4, then run section 5 with `--run stage1b`. `eval_report.py` then also counts the decision records: how many behaviours were declared `not preserved`, and how many rewrites used a fallback to plain Python and why.

## 5c. A fresh sample with two arms (`stage2a`)

A new measurement on DAGs the prompts were not tuned on. The harness features that change what a worker or the report sees: the gates find a rewrite through the project's own loader (module style and `defs.yaml` component style alike); `eval_gates.py` uses the kit's baseline for arm A and the harness's private copy (`<run>-private/baseline/<dag>/`) for arm B; the report separates a strict `equivalent` with a substantive comparison from a thin one, adds a printed-output (`stdout`) dimension, counts registry components used and searches reported, and splits every table, the paired converter test and the cost table by arm.

```bash
# the sample: the usable-baseline corpus MINUS every stage 1 DAG, 60 drawn by the same stratified sampler (new seed 20260202); arms assigned by --arms-seed (stratified by stratum and pattern), groups of 4 that never mix arms
python3 eval_sample.py --manifest $WORK/corpus/manifest.json --baselines $WORK/corpus/baselines.json --n 60 --seed 20260202 --exclude $WORK/samples/stage1.json --arms-seed 20260203 --group-size 4 --out $WORK/samples/stage2a.json
# the kits: arm A holds tools/compare_behavior.py and tools/baseline/, arm B holds neither; the baselines are copied from the corpus baselines, not re-run; GROUPS.md is written
python3 eval_kit.py make  --work $WORK --manifest $WORK/corpus/manifest.json --sample $WORK/samples/stage2a.json --run stage2a --baseline-dir $WORK/baselines
python3 eval_kit.py check --work $WORK --run stage2a     # also: no arm B kit holds a feedback tool, a baseline or an Airflow result file
```

After the workers finish (each worker takes one group of `$WORK/stage2a/GROUPS.md` and sees one arm only):

```bash
unset VIRTUAL_ENV
python3 eval_gates.py    --work $WORK --run stage2a --jobs 4
python3 eval_behavior.py batch --work $WORK --run stage2a --manifest $WORK/corpus/manifest.json --venv-2 $WORK/venvs/af210/bin/python --venv-3 $WORK/venvs/af340/bin/python --conv-dir $WORK/conv_stage2a --jobs 3
python3 eval_report.py   --work $WORK --runs stage2a --writers cold --manifest $WORK/corpus/manifest.json --baselines $WORK/corpus/baselines.json --costs $WORK/costs_stage2a.json --out $WORK/stage2a-report.md
```

`--conv-dir` points the converter's `--return-all` output at a folder converted with the current converter (`convert_ir.py <ir> --out-dir <dir>/<repo>.<airflow>.ra/src/pkg/defs --report <dir>/<repo>.<airflow>.ra/report.json --return-all`; `eval_behavior.py` does this itself when the folder is empty), so the paired converter comparison is available for the same DAGs. The arms are DIFFERENT DAGs: the A-against-B table is a between-DAG comparison (Newcombe interval, Fisher exact), with the strata balance next to it.

Tasks whose Airflow state differs between the recorded baseline runs (this measurement's two runs and the two the kit baked in) are classified `nondeterministic: not compared` and listed in the report; the rest of the DAG is still compared.

## 6. Stage 2 (the whole usable corpus)

Repeat 4 and 5 with `--sample $WORK/samples/stage2.json --run stage2`; the stage 1 DAGs are its first 40 entries, so make a kit only for the rest if you prefer (`--sample` accepts any sample file). Report both runs together with `--runs stage1 stage2`. There is no cap in the sampler: 100 or 280 DAGs work the same; the cost is the workers (a rewrite per DAG) and about 10 to 60 seconds of harness time per DAG.

## 7. A second independent pass, for variance

```bash
python3 eval_sample.py --subset-of $WORK/samples/stage1.json --n 12 --seed 5 --out $WORK/samples/stage1b.json
python3 eval_kit.py make --work $WORK --manifest $WORK/corpus/manifest.json --sample $WORK/samples/stage1b.json --run stage1b
```

Give those folders to a different set of fresh workers (not the ones who did stage 1), then run step 5's gates and behavior commands with `--run stage1b` and add `--variance-run stage1b` to `eval_report.py`.

## Expected runtime

Corpus 2 to 10 minutes; baselines 10 to 25 minutes for the whole eligible corpus; the behavior comparison about 5 to 15 seconds per DAG for a DAG with no waits (four executions run concurrently; the cost is Airflow's own start-up) and up to the timeout (default 300 s) for a DAG that sleeps or polls; a stage 1 batch at 3 DAGs at a time is under 15 minutes. The workers are the long part.

## An arm with the converter's project as reference (arm C)

Arm C is arm A (feedback tool and baseline) plus the converter's project for that DAG, read-only, under `reference/converter/` (its `report.json` reduced to this DAG's entry, the generated module, the shared runtime), and the prompt built with `--converter-mode reference`. Set it up with a sample entry `"arm": "C"` and `--converter-dir <the converter's output directories, <repo>.<airflow>.ra/>` on `eval_kit.py make`. `TASK.md` of that kit alone relaxes rule 2 (converter output may be read, in `reference/converter/` only) and rule 6 (there is converter output) and says so; every other kit keeps the cold text. `eval_kit.py check` fails a cold arm that holds `reference/` or any converter output, and for arm C verifies the folder holds exactly its own DAG's entry and is read-only.

What an arm C result must NOT be compared to: the cold arms on the whole sample. It is built for, and measured on, the residue (the DAGs the converter stubbed, deferred or got wrong); the sample is small, so report counts and per-DAG outcomes, not rates, and do not read a difference between arms as a ranking. Say that the prompt text differs (converter section) next to the numbers. Do not build or run workers for it without the user's go-ahead.

## Prompt version

The kits of `stage1`, `stage1b` and `stage2a` were built with the previous `rewrite_prompt.py`. The prompt now has the resource-first rule, per-family registry-resource tables, a registry-search checklist and is smaller (`reference/rewrite-route.md`, "The prompt after stage 2a"). A run built after that change must say so next to its numbers; do not compare it to stage 2a as if only the workers differed. `eval_kit.py make` still calls `rewrite_prompt.render` with the default options (no converter project, spec pasted).

## Note after the stage 2a re-score

The pattern library gained `mapped_skip`, an `all_done_tail` form, a call-counting short-circuit factory and wider mapped-group detection after the call/command re-score (`rewrite-route.md`, last section). The five DAGs named there are the only evidence; no worker has run on the changed prompt. A later run should re-render those five prompts and compare `calls`, `values` and `dependencies` first.

## rw1: the new prompt, with and without the converter as reference, and a fresh sample

Three runs, one worker per DAG per run (so tokens are measured per DAG). Kits are built outside the repository by `$WORK/rw1/build_rw1.py` with the current scripts; the generic worker text is `$WORK/rw1/WORKER_PROMPT.md` (one kit path per worker); `$WORK/rw1/manifest.json` lists every kit (run, arm, DAG key, path, group, launch batch) and `$WORK/rw1/launch_order.txt` the kit paths interleaved so a batch of 8 mixes the runs.

| run | DAGs | arm | what |
|---|---|---|---|
| `rw1a` | the second pool (31: baselines ok 26, by design 5; none hung or baseline-failed) | A | feedback tool and baseline, no converter reference |
| `rw1c` | the same 31 | C | arm A plus the converter at 9eb28db, held out for these DAGs (`conv_pool2/`), read-only in `reference/converter/` |
| `rw1f` | 20 drawn at random (seed 20261202) from the fresh1 and fresh2 DAGs with a usable baseline, stratified by the pass 11 converter verdict: 8 strict-substantive, 6 strict-thin or equivalent-with-differences, 6 non-strict | A | prompts and patterns were never tuned on them |

Kit changes for this experiment (`eval_kit.py`): `make --profile <harness_profile.json>` puts a DAG's `seed_dirs` into its `source/` and adds one line to TASK.md saying what the measured sandbox provides that the kit's runner does not (pre-created S3 buckets, response shapes, retry delays 0); the profile itself is applied only by the scoring harness, since `tools/compare_behavior.py` has no profile option; the arm C reference finds a module whose name starts with an underscore (a dag id starting with a digit) and refuses a `converted` DAG with no module; `check` no longer reads a DAG id that is also an Airflow argument name (`execution_timeout`) in generated reference code as a leak (it still flags a `dag_id=` / `job_name=` value or a `defs/<id>.py` path). The pool2 runs use `--work $WORK/work_p11_pool2` (its manifest, extracted IRs, harness profile), with `rw1a`, `rw1c` and their `-private` folders linked there; `rw1f` uses `--work $WORK`.

Scoring, no tokens (`$WORK/rw1/score.sh`):

```bash
$WORK/rw1/score.sh rw1a ; $WORK/rw1/score.sh rw1c ; $WORK/rw1/score.sh rw1f   # gates, behaviour (rewrite route, trace on, dg2 interpreter, pool2 harness profile), per-run report in $WORK/rw1/report_<run>.md
$WORK/rw1/score.sh paired                                                       # eval_paired.py (+ eval_cost.py when ledger.json exists): $WORK/rw1/paired_rw1a_rw1c.{md,json}, cost_rw1a_rw1c.md
```

`eval_paired.py` pairs two runs over the same DAGs (a DAG counts when both runs scored it and its baseline ran): exact two-sided McNemar on strict, strict-substantive and either-form equivalence, Newcombe's paired interval for the difference (method 10, no continuity correction: approximate at this size), a per-DAG table (run A, run C, the converter's verdict from `--conv-snapshot`, the pass 11 verdict from `--p11-snapshot`) and the HYBRID policy: converter where it is strict-substantive (zero tokens), else the rewrite arm; shares covered at zero tokens and overall strict and strict-substantive rates for a fallback of A, of C, and of the better of the two per DAG (an upper bound chosen after the fact), next to converter-only and each arm alone.

`eval_cost.py` reads `$WORK/rw1/ledger.json`, a list with one row per worker agent: `{"kit": "<kit path or folder name>", "arm": "A|C", "run": "rw1a|rw1c|rw1f", "agent_id": "...", "tokens": N, "tool_uses": N, "duration_ms": N}`. A kit is (run, folder name); two rows for one kit (a relaunch) are summed; a kit without a row is listed, never counted as zero. `eval_cost.py report --ledger ... --paired paired.json` gives tokens per DAG by run (mean / median), tokens per strict and per strict-substantive result, and the hybrid's tokens (only the DAGs the converter did not convert strict-substantive) against rewriting every DAG; `eval_cost.py emit --ledger ... --run rw1f --out costs.json` writes the file `eval_report.py --costs` reads.

Do not read the arm C number as a ranking of the converter: the arms differ in prompt text as well as in the reference, and workers vary. Say next to any number that the prompt is the one at the commit the kits were built from.


## rwm1: one DAG, one worker, a project that needs Variables, Connections and a database file

A harness profile can now carry an `environment` (`parity/harness_cfg.py`): real Variables and Connections (`{cwd}` and `{data}` are the sandbox's folders), set as `AIRFLOW_VAR_*` / `AIRFLOW_CONN_*` JSON on every side and also written as rows of the throwaway Airflow metadata database on the Airflow side (a `@provide_session` operator reads rows, never the environment), with `seed_dirs: ["data"]` for a prebuilt database file. The kit puts the profile in `tools/profile.json` (the worker's own sandbox runs reproduce it), TASK.md names the Variables and Connections, and the kit's Airflow baseline is run with the profile. `eval_gates.py` runs the `task_states` gate with the kit's `tools/profile.json` (`EVAL_KIT_TOOLS`). A local project is a corpus of one: `eval_corpus.py build --repos <json with the project's folder and dag_folders> --no-clone` with the project under `$WORK/repos/<name>`, then set the DAG's `eligible` in the manifest when the profile supplies what its eligibility check could not (it was classed "needs database"), `eval_kit.py make --sample <one entry> --profile <profile> --venv-2 ... --venv-3 ...`, one worker with `WORKER_PROMPT.md`, `eval_gates.py`, `eval_behavior.py batch --profile <profile> --conv-dir <fresh>`. The `warehouse_audit` run of the fourth pass (one DAG, one worker) is in `converter-triage.md`.
