#!/usr/bin/env python3
"""Paired comparison of two rewrite runs over the SAME DAGs (rw1: arm A against arm C), and the hybrid policy numbers.

    python3 eval_paired.py --a-work DIR --a-run rw1a --b-work DIR --b-run rw1c --conv-snapshot verdict-snapshot-pool2-9eb28db.json [--p11-snapshot verdict-snapshot-p11-pool2.json] [--out paired.md] [--json paired.json]

Per run the verdicts come from `<work>/<run>-private/behavior/<dag>/behavior.json` (route `rewrite`), read exactly as `eval_report.py` reads them. The converter columns come from verdict snapshots
(`verdict_snapshot.py`, keyed `<repo>::<dag_id>`): `--conv-snapshot` is the converter whose output arm C was shown (held out for these DAGs), `--p11-snapshot` is optional context.

Pairing: a DAG is PAIRED when both runs have a behaviour result for it and its Airflow baseline did not fail. A DAG with no behaviour result in a run is `not run` and left out (listed); a worker that produced no project
is already `no-output` in the behaviour file and counts as a failure. Measures (each a yes/no per DAG): strict (`equivalent`), substantive (`equivalent` with a substantive comparison: not thin), either form
(`equivalent`, `equivalent-with-differences` or `matches-baseline-failure`). Exact McNemar (two-sided binomial on the discordant pairs) and the paired difference with Newcombe's hybrid-score interval for paired
proportions (Newcombe 1998, method 10, without continuity correction: a small sample's interval is approximate, and is reported as such).

HYBRID policy: a DAG the converter converted strict-substantive (verdict `equivalent`, not thin, in `--conv-snapshot`) takes the converter's result at zero tokens; every other DAG takes the rewrite arm's result.
Reported for a fallback of run A, of run B, and of the per-DAG better of the two (an upper bound: it assumes you could pick after the fact), next to converter-only and each rewrite-only.
`--json` writes the per-DAG table that `eval_cost.py` joins to the token ledger.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

import eval_common as C
import eval_report as R

LENIENT = R.GOOD_LENIENT


def wilson(k: int, n: int) -> tuple[float, float]:
    return R.wilson(k, n)


def mcnemar_exact(b: int, c: int) -> float:
    """two-sided exact McNemar: binomial(b + c, 0.5) on the discordant pairs."""
    return R.sign_test(b, c)


def paired_diff_ci(a: int, b: int, c: int, d: int, z: float = 1.96) -> tuple[float, float, float]:
    """difference p1 - p2 of paired proportions (p1 = (a+b)/n: run A's yes, p2 = (a+c)/n: run B's yes) with Newcombe's hybrid-score interval, method 10, no continuity correction.
    a: yes in both, b: yes in A only, c: yes in B only, d: no in both."""
    n = a + b + c + d
    if n == 0:
        return 0.0, 0.0, 0.0
    p1, p2 = (a + b) / n, (a + c) / n
    l1, u1 = wilson(a + b, n)
    l2, u2 = wilson(a + c, n)
    den = math.sqrt((a + b) * (c + d) * (a + c) * (b + d))
    phi = (a * d - b * c) / den if den else 0.0
    phi = max(-1.0, min(1.0, phi))
    lo = (p1 - p2) - math.sqrt(max(0.0, (p1 - l1) ** 2 + (u2 - p2) ** 2 - 2 * phi * (p1 - l1) * (u2 - p2)))
    hi = (p1 - p2) + math.sqrt(max(0.0, (u1 - p1) ** 2 + (p2 - l2) ** 2 - 2 * phi * (u1 - p1) * (p2 - l2)))
    return p1 - p2, lo, hi


def outcome(rec: dict[str, Any] | None) -> dict[str, Any]:
    """What one run's rewrite of one DAG achieved, or `not run` when no behaviour result exists."""
    if not rec or not rec.get("behavior"):
        return {"state": "not run", "verdict": "not run", "thin": None}
    if rec.get("baseline_failed"):
        return {"state": "baseline-failed", "verdict": "baseline-failed", "thin": None}
    v = rec["verdicts"].get("rewrite", "no-output")
    return {"state": "scored", "verdict": v, "thin": R.thin(rec, "rewrite") if v == "equivalent" else None}


def flags(o: dict[str, Any]) -> dict[str, bool]:
    ok = o["state"] == "scored"
    return {"strict": ok and o["verdict"] == "equivalent", "substantive": ok and o["verdict"] == "equivalent" and not o["thin"], "either": ok and o["verdict"] in LENIENT}


def snap_outcome(snap: dict[str, Any] | None, key: str) -> dict[str, Any]:
    e = (snap or {}).get("dags", {}).get(key)
    if not e:
        return {"state": "not run", "verdict": "n/a", "thin": None}
    if e.get("baseline") == "baseline-failed":
        return {"state": "baseline-failed", "verdict": "baseline-failed", "thin": None}
    return {"state": "scored", "verdict": e["verdict"], "thin": bool(e.get("thin")) if e["verdict"] == "equivalent" else None}


def label(o: dict[str, Any]) -> str:
    return o["verdict"] + (" (thin)" if o.get("thin") else "")


def build(a_work: Path, a_run: str, b_work: Path, b_run: str, conv_snap: dict[str, Any], p11_snap: dict[str, Any] | None = None) -> dict[str, Any]:
    ga, gb = R.gather(a_work, a_run), R.gather(b_work, b_run)
    keys = sorted(set(ga) | set(gb))
    rows, left_out = [], []
    for k in keys:
        oa, ob = outcome(ga.get(k)), outcome(gb.get(k))
        co, p11 = snap_outcome(conv_snap, k), snap_outcome(p11_snap, k)
        r = {"key": k, "dag_id": (ga.get(k) or gb.get(k))["dag_id"], "kit_a": (ga.get(k) or {}).get("dir"), "kit_b": (gb.get(k) or {}).get("dir"), "a": oa, "b": ob, "converter": co, "p11": p11}
        if oa["state"] == "scored" and ob["state"] == "scored":
            rows.append(r)
        else:
            left_out.append({"key": k, "a": oa["state"], "b": ob["state"]})
    return {"a_run": a_run, "b_run": b_run, "rows": rows, "left_out": left_out}


def tests(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out = {}
    for m in ("strict", "substantive", "either"):
        fa, fb = [flags(r["a"])[m] for r in rows], [flags(r["b"])[m] for r in rows]
        a = sum(x and y for x, y in zip(fa, fb)); b = sum(x and not y for x, y in zip(fa, fb)); c = sum(y and not x for x, y in zip(fa, fb)); d = sum((not x) and (not y) for x, y in zip(fa, fb))
        diff, lo, hi = paired_diff_ci(a, b, c, d)
        out[m] = {"n": len(rows), "a_yes": a + b, "b_yes": a + c, "both": a, "a_only": b, "b_only": c, "neither": d, "diff": diff, "lo": lo, "hi": hi, "p": mcnemar_exact(b, c)}
    return out


def hybrid(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Converter when it converted the DAG strict-substantive (zero tokens), else the rewrite arm. Rates over the paired DAGs."""
    n = len(rows)
    conv_ok = [flags(r["converter"])["substantive"] for r in rows]
    covered = sum(conv_ok)

    def policy(pick):                                        # pick(row) -> the outcome used when the converter is not strict-substantive
        strict = subst = 0
        for r, ok in zip(rows, conv_ok):
            f = flags(r["converter"]) if ok else pick(r)
            strict += f["strict"]; subst += f["substantive"]
        return {"strict": strict, "substantive": subst, "n": n}
    def best(r):
        fa, fb = flags(r["a"]), flags(r["b"])
        return {m: fa[m] or fb[m] for m in fa}
    return {"n": n, "converter_covered": covered, "fallback_dags": n - covered,
            "converter_only": {"strict": sum(flags(r["converter"])["strict"] for r in rows), "substantive": covered, "n": n},
            "a_only": {"strict": sum(flags(r["a"])["strict"] for r in rows), "substantive": sum(flags(r["a"])["substantive"] for r in rows), "n": n},
            "b_only": {"strict": sum(flags(r["b"])["strict"] for r in rows), "substantive": sum(flags(r["b"])["substantive"] for r in rows), "n": n},
            "hybrid_a": policy(lambda r: flags(r["a"])), "hybrid_b": policy(lambda r: flags(r["b"])), "hybrid_best": policy(best)}


def pct(k: int, n: int) -> str:
    return R.pct(k, n)


def render(res: dict[str, Any], t: dict[str, Any], h: dict[str, Any], conv_name: str) -> str:
    A_, B_ = res["a_run"], res["b_run"]
    rows = res["rows"]
    L = [f"# Paired comparison: `{A_}` against `{B_}`", "",
         f"{len(rows)} DAGs are paired (both runs scored, Airflow baseline ran). Left out (no behaviour result in a run, or baseline failed): {len(res['left_out'])}"
         + (": " + ", ".join(f"`{x['key']}` ({A_}: {x['a']}, {B_}: {x['b']})" for x in res["left_out"]) if res["left_out"] else "") + ".", "",
         "Each DAG was rewritten once per run by an independent worker; the same DAG, so the test is paired. The prompt differs between runs (arm C's carries the converter section) and workers are stochastic: a difference mixes the two. "
         "Small sample: read the intervals, not the point estimates.", "",
         f"| measure | {A_} yes | {B_} yes | both | {A_} only | {B_} only | neither | {A_} minus {B_} (Newcombe paired 95% CI) | exact McNemar p |", "|---|---|---|---|---|---|---|---|---|"]
    names = {"strict": "strictly equivalent", "substantive": "strictly equivalent, substantive comparison", "either": "either form (strict, with differences, matches a by-design failure)"}
    for m in ("strict", "substantive", "either"):
        x = t[m]
        L.append(f"| {names[m]} | {pct(x['a_yes'], x['n'])} | {pct(x['b_yes'], x['n'])} | {x['both']} | {x['a_only']} | {x['b_only']} | {x['neither']} | {100 * x['diff']:+.0f} points ({100 * x['lo']:+.0f} to {100 * x['hi']:+.0f}) | {x['p']:.3f} |")
    n = h["n"]
    L += ["", f"## Per DAG", "", f"| DAG | {A_} | {B_} | converter ({conv_name}) | converter p11 |", "|---|---|---|---|---|"]
    for r in rows:
        L.append(f"| `{r['dag_id']}` | {label(r['a'])} | {label(r['b'])} | {label(r['converter'])} | {label(r['p11'])} |")
    L += ["", "## Hybrid policy: the converter where it is strict-substantive, a rewrite elsewhere", "",
          f"The converter ({conv_name}, held out for these DAGs) converted **{h['converter_covered']} of {n}** DAGs strict-substantive ({pct(h['converter_covered'], n)}): those cost zero model tokens. The other {h['fallback_dags']} DAGs take a rewrite.", "",
          "| policy | strict | strict-substantive | DAGs written by a model |", "|---|---|---|---|"]
    for name, key, w in ((f"converter only", "converter_only", 0), (f"{A_} only (rewrite every DAG)", "a_only", n), (f"{B_} only (rewrite every DAG)", "b_only", n),
                         (f"hybrid, fallback {A_}", "hybrid_a", h["fallback_dags"]), (f"hybrid, fallback {B_}", "hybrid_b", h["fallback_dags"]), (f"hybrid, fallback the better of {A_}/{B_} per DAG (upper bound: chosen after the fact)", "hybrid_best", h["fallback_dags"])):
        x = h[key]
        L.append(f"| {name} | {pct(x['strict'], x['n'])} | {pct(x['substantive'], x['n'])} | {w} |")
    L += ["", "The hybrid's strict count takes the converter's result (strict-substantive) on covered DAGs and the arm's strict result (substantive or thin) on the rest; its strict-substantive count takes the arm's substantive result on the rest.", ""]
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a-work", type=Path, required=True)
    ap.add_argument("--a-run", required=True)
    ap.add_argument("--b-work", type=Path, required=True)
    ap.add_argument("--b-run", required=True)
    ap.add_argument("--conv-snapshot", type=Path, required=True)
    ap.add_argument("--conv-name", default="converter 9eb28db")
    ap.add_argument("--p11-snapshot", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--json", type=Path, dest="json_out")
    a = ap.parse_args(argv)
    res = build(a.a_work.resolve(), a.a_run, a.b_work.resolve(), a.b_run, json.loads(a.conv_snapshot.read_text()), json.loads(a.p11_snapshot.read_text()) if a.p11_snapshot else None)
    t, h = tests(res["rows"]), hybrid(res["rows"])
    md = render(res, t, h, a.conv_name)
    if a.out:
        a.out.write_text(md + "\n")
    if a.json_out:
        a.json_out.write_text(json.dumps({**res, "tests": t, "hybrid": h}, indent=1, sort_keys=True) + "\n")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
