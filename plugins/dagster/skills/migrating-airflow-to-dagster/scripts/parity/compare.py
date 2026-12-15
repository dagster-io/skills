"""Compare Airflow's and Dagster's parity results.

  python3 compare.py <results dir>

<results dir> holds af_<repo>.json and dg_<repo>.json and reports.json (repo name -> the converter's report.json). A DAG is
"identical" when the overall outcome and every converted task's outcome match, and every returned value that both sides recorded
matches. A DAG that FAILS on both sides is reported separately ("both failed"): the two sides agree that something is wrong, which says nothing about whether the conversion is faithful. Mapped tasks: Airflow records one instance, Dagster the collected list, so the value passes if Airflow's appears in it.

Exit status: 0 only when every compared DAG is identical; 1 when any DAG differs, failed on both sides, or could not be compared.
"""
import collections, glob, json, os, sys


def dag_issues(a, d, rep_dag):
    """What differs between one DAG's Airflow result `a` and Dagster result `d` (empty: identical outcome). `rep_dag` is the DAG's entry in the converter's report."""
    issues = []
    if ("success" in a["state"].lower()) != (d["state"] == "success"):
        issues.append(f"overall: airflow {a['state']} vs dagster {d['state']}")
    for tid in rep_dag["task_keys"]:
        at, dt = a["tasks"].get(tid), d["tasks"].get(tid)
        if at is None or dt is None:
            issues.append(f"{tid}: missing"); continue
        a_s = "success" in at["state"].lower(); d_s = dt["state"] == "success"
        if a_s != d_s:
            issues.append(f"{tid}: airflow {at['state']} vs dagster {dt['state']}")
        elif tid in (rep_dag.get("folded") or {}):
            pass                                                # a step folded into another task's asset (--granularity product): its outcome is the asset's, and it has no value of its own
        elif dt["value"] != "None" and not any(m in dt["value"] for m in ("Skipped", "BranchResult", "ShortCircuit", "Failed(", "UpstreamFailed")) and not at["value"].startswith("'xcom") and at["value"] != "'xcom-unavailable-3x'" and at["value"] != dt["value"] \
                and not (dt["value"].startswith("[") and at["value"] in dt["value"]):
            issues.append(f"{tid}: value airflow {at['value'][:60]} vs dagster {dt['value'][:60]}")
    return issues


def both_failed(a, d):
    """True when the DAG run failed on both sides (the outcomes then 'match' only in the sense that neither ran to the end)."""
    return ("success" not in a["state"].lower()) and d["state"] != "success"


NOT_COMPARED = [
    "files the tasks write (only each task's returned value is compared, not the files, tables or objects it creates)",
    "tables and rows in databases and warehouses, calls to external services (the run is in a sandbox; use a trace / behavior comparison for those)",
    "dates on a SCHEDULED run: the parity run is a manual / test run, so ds, prev_ds, next_ds and execution_date values are compared for that one run only (the schedule's own arithmetic is not exercised)",
    "callbacks: on_failure_callback / on_success_callback and task callbacks are not fired, so a callback the converter dropped or changed is not seen here",
    "retries and timing (a retry that succeeds is a success; waits and sensors are shortened or skipped)",
]


def dropped_callbacks(rep):
    """DAGs whose conversion report says a callback was not converted (their caveats name a callback): the comparison cannot see what the callback would have done."""
    out = {}
    for did, v in rep.items():
        if v.get("status") != "converted":
            continue
        hits = [c.get("reason", "") for c in v.get("caveats") or [] if "callback" in c.get("reason", "").lower() and any(w in c.get("reason", "").lower() for w in ("not converted", "not applied", "dropped", "not copied"))]
        if hits:
            out[did] = hits[0][:140]
    return out


def main(results):
    reports = json.load(open(f"{results}/reports.json"))
    tot = collections.Counter(); problems = []; callbacks = []
    for af_path in sorted(glob.glob(f"{results}/af_*.json")):
        repo = os.path.basename(af_path)[3:-5]; dg_path = f"{results}/dg_{repo}.json"
        if repo not in reports:                                   # a results file left from another run
            continue
        A = json.load(open(af_path)); rep = json.load(open(reports[repo]))["dags"]
        c = collections.Counter()
        if not os.path.exists(dg_path):
            n = max(1, sum(1 for did in A if rep.get(did, {}).get("status") == "converted"))
            c["no comparison (error on a side)"] += n
            problems.append((repo, "*", f"no Dagster results file ({os.path.basename(dg_path)}): the Dagster run did not write one"))
            tot.update(c); print(f"{repo:34} {dict(c)}")
            continue
        D = json.load(open(dg_path))
        for did in A:
            if rep.get(did, {}).get("status") != "converted":      # a result for a DAG that is no longer converted
                continue
            a, d = A[did], D.get(did, {"error": "missing in dagster run"})
            if "error" in a or "error" in d:
                c["no comparison (error on a side)"] += 1; problems.append((repo, did, f"airflow: {a.get('error', 'ok')} | dagster: {d.get('error', 'ok')}")); continue
            issues = dag_issues(a, d, rep[did])
            if not issues and both_failed(a, d):
                c["both failed (not a parity result)"] += 1
                problems.append((repo, did, f"failed on BOTH sides (airflow {a['state']}, dagster {d['state']}): fix the run (a missing connection, variable or file in the sandbox?) before reading this as parity"))
            elif not issues:
                c["identical outcome"] += 1
            else:
                c["differs"] += 1; problems.append((repo, did, "; ".join(issues)[:300]))
        tot.update(c); print(f"{repo:34} {dict(c)}")
        for did, why in dropped_callbacks(rep).items():
            callbacks.append((repo, did, why))
    print("\nTOTAL", dict(tot))
    for p in problems:
        print("  ", p[0][:18], p[1][:36], "::", p[2])
    if tot.get("both failed (not a parity result)"):
        print(f"\n{tot['both failed (not a parity result)']} DAG(s) failed on both sides: they are NOT counted as identical.")
    print("\nNOT COMPARED (a green result here does not cover):")
    for line in NOT_COMPARED:
        print("  -", line)
    for repo, did, why in callbacks:
        print(f"  - callback not converted, so not compared: {repo[:18]} {did[:36]} :: {why}")
    if not tot:
        print("\nPARITY FAILED: nothing was compared (no Airflow results were found).")
        return 1
    failed = tot["differs"] + tot["no comparison (error on a side)"] + tot["both failed (not a parity result)"]
    if failed:
        print(f"\nPARITY FAILED: {failed} DAG(s) differ, failed on both sides, or could not be compared.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
