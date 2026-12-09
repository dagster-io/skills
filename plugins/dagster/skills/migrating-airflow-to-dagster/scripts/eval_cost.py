#!/usr/bin/env python3
"""Token cost of the rewrite arms, and of the hybrid policy against rewrite-only (rw1).

    python3 eval_cost.py report --ledger ledger.json --paired paired.json [--out cost.md]
    python3 eval_cost.py emit   --ledger ledger.json --run rw1a --out costs_rw1a.json      (the costs file `eval_report.py --costs` reads: {"<kit dir>": {"tokens", "tool_uses", "duration_s"}})

The ledger (written by the coordinator from the agents' completion notices) is a JSON list, one row per worker agent:
    [{"kit": "/abs/path/to/rw1a/<dag>" (or just "<dag>"), "arm": "A", "run": "rw1a", "agent_id": "...", "tokens": 123456, "tool_uses": 41, "duration_ms": 380000}, ...]
A kit is identified by (run, last path component). Two rows for one kit (a relaunch) are SUMMED: the relaunch cost tokens too. A kit with no row has no cost and is listed, never counted as zero.
`paired.json` is `eval_paired.py --json`. In the report: tokens per DAG by run (mean, median), tokens per strict and per strict-substantive result, and for the hybrid the tokens spent only on the DAGs the converter did not convert
strict-substantive, against rewriting every DAG with the same arm. Tokens are model tokens as the agent runtime reports them; no price is assumed.
"""
from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any


def load_ledger(path: Path) -> tuple[dict[tuple[str, str], dict[str, float]], list[str]]:
    """(run, kit dir) -> summed tokens / tool_uses / duration_s, and notes (relaunches, rows missing a field)."""
    out: dict[tuple[str, str], dict[str, float]] = {}
    notes: list[str] = []
    for r in json.loads(Path(path).read_text()):
        k = (r["run"], Path(r["kit"]).name)
        e = out.setdefault(k, {"tokens": 0.0, "tool_uses": 0.0, "duration_s": 0.0, "rows": 0})
        if r.get("tokens") is None:
            notes.append(f"{k[0]}/{k[1]}: a ledger row has no tokens")
        e["tokens"] += float(r.get("tokens") or 0)
        e["tool_uses"] += float(r.get("tool_uses") or 0)
        e["duration_s"] += float(r.get("duration_ms") or 0) / 1000
        e["rows"] += 1
    notes += [f"{k[0]}/{k[1]}: {v['rows']} ledger rows summed (relaunched)" for k, v in sorted(out.items()) if v["rows"] > 1]
    return out, notes


def stats(xs: list[float]) -> str:
    return f"{statistics.mean(xs):,.0f} / {statistics.median(xs):,.0f}" if xs else "n/a"


def per_run(rows: list[dict[str, Any]], run: str, side: str, ledger: dict[tuple[str, str], dict[str, float]]) -> dict[str, Any]:
    """Cost and results of one run over the paired DAGs."""
    toks, missing, strict, subst, spent_strict = [], [], 0, 0, 0.0
    for r in rows:
        kit = r["kit_a" if side == "a" else "kit_b"]
        c = ledger.get((run, kit))
        o = r[side]
        s = o["verdict"] == "equivalent"
        strict += s
        subst += s and not o["thin"]
        if c is None:
            missing.append(r["dag_id"])
        else:
            toks.append(c["tokens"])
    return {"tokens": toks, "missing": missing, "strict": strict, "substantive": subst, "total": sum(toks)}


def hybrid_cost(paired: dict[str, Any], run: str, side: str, ledger: dict[tuple[str, str], dict[str, float]]) -> dict[str, Any]:
    """Tokens of the hybrid with this run as fallback: only DAGs where the converter was NOT strict-substantive are written by a model."""
    fb = [r for r in paired["rows"] if not (r["converter"]["verdict"] == "equivalent" and not r["converter"]["thin"])]
    toks = [ledger[(run, r["kit_a" if side == "a" else "kit_b"])]["tokens"] for r in fb if (run, r["kit_a" if side == "a" else "kit_b"]) in ledger]
    n = len(paired["rows"])
    covered = n - len(fb)
    subst = covered + sum(1 for r in fb if r[side]["verdict"] == "equivalent" and not r[side]["thin"])
    strict = covered + sum(1 for r in fb if r[side]["verdict"] == "equivalent")
    return {"fallback_dags": len(fb), "tokens": sum(toks), "costed": len(toks), "strict": strict, "substantive": subst, "n": n}


def render(paired: dict[str, Any], ledger: dict[tuple[str, str], dict[str, float]], notes: list[str]) -> str:
    rows = paired["rows"]
    runs = [(paired["a_run"], "a"), (paired["b_run"], "b")]
    L = ["# Token cost", "", f"{len(rows)} paired DAGs. Tokens per worker (one worker per DAG per run), as reported in the ledger. Mean / median.", ""]
    for n in notes:
        L.append(f"- note: {n}")
    L += ["", "| run | DAGs costed | tokens per DAG (mean / median) | total tokens | strict | strict-substantive | tokens per strict result | tokens per strict-substantive result |", "|---|---|---|---|---|---|---|---|"]
    res = {}
    for run, side in runs:
        x = per_run(rows, run, side, ledger)
        res[run] = x
        ps = f"{x['total'] / x['strict']:,.0f}" if x["strict"] and not x["missing"] else "n/a"
        pu = f"{x['total'] / x['substantive']:,.0f}" if x["substantive"] and not x["missing"] else "n/a"
        L.append(f"| {run} | {len(x['tokens'])}/{len(rows)} | {stats(x['tokens'])} | {x['total']:,.0f} | {x['strict']} | {x['substantive']} | {ps} | {pu} |")
    miss = {run: res[run]["missing"] for run, _ in runs if res[run]["missing"]}
    if miss:
        L += ["", "No ledger row (so no cost; the per-result figures are `n/a` for these runs): " + "; ".join(f"{r}: " + ", ".join(f"`{d}`" for d in v) for r, v in miss.items()) + "."]
    L += ["", "## Hybrid against rewrite-only", "", "The hybrid takes the converter's result where it converted the DAG strict-substantive (zero tokens) and rewrites only the rest with the fallback run's arm.", "",
          "| policy | DAGs written by a model | tokens | strict | strict-substantive | tokens per strict-substantive result | tokens saved against rewrite-only |", "|---|---|---|---|---|---|---|"]
    for run, side in runs:
        x = res[run]
        hc = hybrid_cost(paired, run, side, ledger)
        full = not x["missing"] and hc["costed"] == hc["fallback_dags"]
        pu_r = f"{x['total'] / x['substantive']:,.0f}" if x["substantive"] and not x["missing"] else "n/a"
        L.append(f"| {run} only | {len(rows)} | {x['total']:,.0f} | {x['strict']} | {x['substantive']} | {pu_r} | |")
        pu_h = f"{hc['tokens'] / hc['substantive']:,.0f}" if hc["substantive"] and full else "n/a"
        saved = f"{x['total'] - hc['tokens']:,.0f} ({100 * (x['total'] - hc['tokens']) / x['total']:.0f}%)" if full and x["total"] else "n/a"
        L.append(f"| hybrid, fallback {run} | {hc['fallback_dags']} | {hc['tokens']:,.0f} | {hc['strict']} | {hc['substantive']} | {pu_h} | {saved} |")
    L.append("")
    return "\n".join(L)


def emit(ledger: dict[tuple[str, str], dict[str, float]], run: str) -> dict[str, dict[str, float]]:
    return {kit: {"tokens": v["tokens"], "tool_uses": v["tool_uses"], "duration_s": v["duration_s"]} for (r, kit), v in sorted(ledger.items()) if r == run}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report")
    r.add_argument("--ledger", type=Path, required=True)
    r.add_argument("--paired", type=Path, required=True)
    r.add_argument("--out", type=Path)
    e = sub.add_parser("emit")
    e.add_argument("--ledger", type=Path, required=True)
    e.add_argument("--run", required=True)
    e.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    ledger, notes = load_ledger(a.ledger)
    if a.cmd == "emit":
        a.out.write_text(json.dumps(emit(ledger, a.run), indent=1, sort_keys=True) + "\n")
        print(f"wrote {a.out}: {sum(1 for k in ledger if k[0] == a.run)} kits")
        return 0
    md = render(json.loads(a.paired.read_text()), ledger, notes)
    if a.out:
        a.out.write_text(md + "\n")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
