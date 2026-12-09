"""Tests for the rw1 experiment tooling: the kit's profile handling and the arm C reference, the paired comparison (exact McNemar, Newcombe paired interval, per-DAG table, hybrid policy) and the token-cost report,
on a tiny synthetic fake run. Pure functions and small fixtures: no Airflow, no Dagster."""
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).parent
SCRIPTS = HERE.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "parity"))
import eval_cost as EC  # noqa: E402
import eval_kit as K  # noqa: E402
import eval_paired as P  # noqa: E402


def write_run(work, run, rows, arm):
    """rows: {dag: (verdict, thin, baseline_class)} -> <work>/<run>-private/{kit_index.json, behavior/<dag>/behavior.json}"""
    priv = Path(work) / f"{run}-private"
    idx = {}
    for dag, (verdict, thin, cls) in rows.items():
        idx[f"r::{dag}"] = {"arm": arm, "dag_id": dag, "dir": dag, "group": None, "project": f"rw_{dag}", "pattern": "python", "repo": "r", "stratum": "clean", "module": dag, "local_deps": [], "source_file": f"{dag}.py"}
        d = priv / "behavior" / dag
        d.mkdir(parents=True, exist_ok=True)
        (d / "behavior.json").write_text(json.dumps({"key": f"r::{dag}", "dag_id": dag, "baseline": {"class": [cls, "x"]}, "routes": {"rewrite": {"rollup": {"verdict": verdict, "thin": thin, "why": "w"}, "dimensions": {}}}}))
    priv.mkdir(parents=True, exist_ok=True)
    (priv / "kit_index.json").write_text(json.dumps(idx))


def snap(rows):
    return {"dags": {f"r::{k}": {"verdict": v, "thin": t, "baseline": b} for k, (v, t, b) in rows.items()}}


A = {"d1": ("equivalent", False, "ok"), "d2": ("equivalent", False, "ok"), "d3": ("different", False, "ok"), "d4": ("equivalent", True, "ok"), "d5": ("no-output", None, "ok"), "d6": ("equivalent", False, "ok"), "d7": ("different", False, "baseline-failed")}
C = {"d1": ("equivalent", False, "ok"), "d2": ("different", False, "ok"), "d3": ("equivalent", False, "ok"), "d4": ("equivalent", False, "ok"), "d5": ("different", False, "ok"), "d6": ("equivalent", False, "ok"), "d7": ("different", False, "baseline-failed")}
CONV = {"d1": ("equivalent", False, "ok"), "d2": ("equivalent", False, "ok"), "d3": ("different", False, "ok"), "d4": ("equivalent", True, "ok"), "d5": ("no-output", None, "ok"), "d6": ("different", False, "ok"), "d7": ("equivalent", False, "baseline-failed")}


def fake(tmp_path):
    write_run(tmp_path, "ra", A, "A")
    write_run(tmp_path, "rc", C, "C")
    return P.build(tmp_path, "ra", tmp_path, "rc", snap(CONV), snap(CONV))


def test_mcnemar_is_exact_and_two_sided():
    assert P.mcnemar_exact(0, 0) == 1.0
    assert math.isclose(P.mcnemar_exact(1, 1), 1.0)
    assert math.isclose(P.mcnemar_exact(0, 5), 2 / 32)
    assert math.isclose(P.mcnemar_exact(5, 0), 2 / 32)
    assert math.isclose(P.mcnemar_exact(2, 8), 0.109375) and P.mcnemar_exact(1, 9) < 0.03


def test_paired_interval_contains_the_difference_and_matches_the_unpaired_when_uncorrelated():
    d, lo, hi = P.paired_diff_ci(10, 4, 2, 4)                # n = 20, A yes 14, C yes 12
    assert math.isclose(d, 0.1) and lo < d < hi
    d0, lo0, hi0 = P.paired_diff_ci(5, 0, 0, 5)              # identical results: no difference, interval symmetric around 0
    assert d0 == 0 and math.isclose(lo0, -hi0)
    assert P.paired_diff_ci(0, 0, 0, 0) == (0.0, 0.0, 0.0)


def test_pairing_drops_baseline_failed_and_unscored_dags(tmp_path):
    res = fake(tmp_path)
    assert [r["dag_id"] for r in res["rows"]] == ["d1", "d2", "d3", "d4", "d5", "d6"]      # d7: baseline failed in both
    assert [x["key"] for x in res["left_out"]] == ["r::d7"]
    # a DAG with no behaviour result in one run is left out, not counted as a failure
    (tmp_path / "rc-private" / "behavior" / "d6" / "behavior.json").unlink()
    res = P.build(tmp_path, "ra", tmp_path, "rc", snap(CONV))
    assert "d6" not in [r["dag_id"] for r in res["rows"]] and {x["key"]: x["b"] for x in res["left_out"]}["r::d6"] == "not run"


def test_tests_count_discordant_pairs(tmp_path):
    t = P.tests(fake(tmp_path)["rows"])
    s = t["strict"]                                          # strict A: d1 d2 d4 d6 (4); C: d1 d3 d4 d6 (4)
    assert (s["a_yes"], s["b_yes"], s["both"], s["a_only"], s["b_only"], s["neither"]) == (4, 4, 3, 1, 1, 1) and s["p"] == 1.0
    u = t["substantive"]                                     # substantive A: d1 d2 d6 (d4 is thin); C: d1 d3 d4 d6
    assert (u["a_yes"], u["b_yes"], u["a_only"], u["b_only"]) == (3, 4, 1, 2)
    assert t["either"]["n"] == 6


def test_hybrid_takes_the_converter_where_strict_substantive_else_the_arm(tmp_path):
    res = fake(tmp_path)
    h = P.hybrid(res["rows"])
    # converter strict-substantive: d1, d2 (d4 is thin, d6 different, d3 different, d5 no-output)
    assert h["converter_covered"] == 2 and h["fallback_dags"] == 4
    # fallback A on d3 (different) d4 (thin equivalent) d5 (no-output) d6 (equivalent): strict 2 + 2 = 4, substantive 2 + 1 = 3
    assert (h["hybrid_a"]["strict"], h["hybrid_a"]["substantive"]) == (4, 3)
    # fallback C: d3 yes d4 yes (substantive) d5 no d6 yes: strict 2 + 3 = 5, substantive 5
    assert (h["hybrid_b"]["strict"], h["hybrid_b"]["substantive"]) == (5, 5)
    # the better of the two per DAG: d3 C, d4 C, d5 none, d6 both: 5 and 5
    assert (h["hybrid_best"]["strict"], h["hybrid_best"]["substantive"]) == (5, 5)
    assert h["converter_only"]["substantive"] == 2


def test_render_has_the_per_dag_table_and_the_hybrid_section(tmp_path):
    res = fake(tmp_path)
    md = P.render(res, P.tests(res["rows"]), P.hybrid(res["rows"]), "converter X")
    assert "| `d4` | equivalent (thin) | equivalent | equivalent (thin) | equivalent (thin) |" in md
    assert "McNemar" in md and "Hybrid policy" in md and "converter X" in md and "converted **2 of 6**" in md


def test_cli_writes_markdown_and_json(tmp_path, capsys):
    fake(tmp_path)
    (tmp_path / "s.json").write_text(json.dumps(snap(CONV)))
    assert P.main(["--a-work", str(tmp_path), "--a-run", "ra", "--b-work", str(tmp_path), "--b-run", "rc", "--conv-snapshot", str(tmp_path / "s.json"), "--out", str(tmp_path / "p.md"), "--json", str(tmp_path / "p.json")]) == 0
    j = json.loads((tmp_path / "p.json").read_text())
    assert len(j["rows"]) == 6 and j["hybrid"]["converter_covered"] == 2 and j["rows"][0]["kit_a"] == "d1"


def ledger(tmp_path, rows):
    p = tmp_path / "ledger.json"
    p.write_text(json.dumps(rows))
    return p


def test_cost_report_and_hybrid_saving(tmp_path):
    res = fake(tmp_path)
    paired = {**res, "tests": {}, "hybrid": {}}
    rows = [{"kit": f"/w/ra/{d}", "arm": "A", "run": "ra", "agent_id": f"a{d}", "tokens": 100_000, "tool_uses": 10, "duration_ms": 60_000} for d in ("d1", "d2", "d3", "d4", "d5", "d6")]
    rows += [{"kit": f"/w/rc/{d}", "arm": "C", "run": "rc", "agent_id": f"c{d}", "tokens": 50_000, "tool_uses": 5, "duration_ms": 30_000} for d in ("d1", "d2", "d3", "d4", "d5", "d6")]
    led, notes = EC.load_ledger(ledger(tmp_path, rows))
    assert notes == []
    md = EC.render(paired, led, notes)
    assert "100,000 / 100,000" in md and "600,000" in md and "300,000" in md
    hc = EC.hybrid_cost(paired, "ra", "a", led)
    assert hc["fallback_dags"] == 4 and hc["tokens"] == 400_000 and hc["strict"] == 4 and hc["substantive"] == 3
    assert "200,000 (33%)" in md                              # hybrid on A saves d1 and d2's 200,000 of 600,000
    # tokens per strict-substantive result for run A: 600,000 / 3
    assert "200,000 |" in md


def test_cost_missing_rows_are_listed_not_zero_and_relaunches_are_summed(tmp_path):
    res = fake(tmp_path)
    rows = [{"kit": "d1", "run": "ra", "tokens": 10, "tool_uses": 1, "duration_ms": 1000}, {"kit": "/x/ra/d1", "run": "ra", "tokens": 5, "tool_uses": 1, "duration_ms": 1000}]
    led, notes = EC.load_ledger(ledger(tmp_path, rows))
    assert led[("ra", "d1")]["tokens"] == 15 and any("relaunched" in n for n in notes)
    md = EC.render({**res}, led, notes)
    assert "No ledger row" in md and "`d2`" in md
    out = EC.emit(led, "ra")
    assert out == {"d1": {"tokens": 15.0, "tool_uses": 2.0, "duration_s": 2.0}}


# ---- the kit ---------------------------------------------------------------------------------------------------------------------------------------------
def test_profile_note_and_seed_dirs(tmp_path):
    assert K.profile_note({"retry_cap": True}).startswith("- The measurement's sandbox also provides") and "retry delays" in K.profile_note({"retry_cap": True})
    assert "`bkt`" in K.profile_note({"s3_buckets": ["bkt"]})
    assert K.profile_note({}) == ""
    root, dest = tmp_path / "repo", tmp_path / "kit_source"
    (root / "include").mkdir(parents=True)
    (root / "include" / "a.csv").write_text("x")
    (root / "include" / "__pycache__").mkdir()
    (root / "include" / "__pycache__" / "c.pyc").write_text("x")
    assert K.seed_profile_dirs(root, {"seed_dirs": ["include"]}, dest) == ["include/a.csv"] and (dest / "include" / "a.csv").exists()


def test_converter_reference_finds_a_module_with_a_digit_prefix_and_refuses_a_missing_one(tmp_path):
    conv = tmp_path / "conv" / "r.2.ra"
    (conv / "src" / "pkg" / "defs").mkdir(parents=True)
    (conv / "src" / "pkg" / "runtime.py").write_text("# runtime\n")
    (conv / "src" / "pkg" / "defs" / "_2_4_dag.py").write_text("# module\n")
    (conv / "report.json").write_text(json.dumps({"dags": {"2_4_dag": {"status": "converted"}, "other": {"status": "converted"}, "gone": {"status": "converted"}}}))
    dest = tmp_path / "kit" / "reference" / "converter"
    K.converter_reference(tmp_path / "conv", "r", {"dag_id": "2_4_dag"}, dest, tmp_path)
    assert (dest / "src" / "pkg" / "defs" / "_2_4_dag.py").exists() and list(json.loads((dest / "report.json").read_text())["dags"]) == ["2_4_dag"]
    try:
        K.converter_reference(tmp_path / "conv", "r", {"dag_id": "gone"}, tmp_path / "kit2", tmp_path)
        raise AssertionError("a converted DAG with no module must be refused")
    except FileNotFoundError:
        pass


def test_arm_c_check_does_not_flag_a_common_argument_name_in_generated_code_but_flags_a_dag_id_reference(tmp_path):
    d = tmp_path / "k"
    (d / "source").mkdir(parents=True)
    (d / "source" / "mine.py").write_text("x = 1\n")
    ref = d / "reference" / "converter" / "src" / "pkg" / "defs"
    ref.mkdir(parents=True)
    (d / "reference" / "converter" / "report.json").write_text(json.dumps({"dags": {"mine": {}}}))
    (ref / "mine.py").write_text("args = {'execution_timeout': None}\n")
    for f in (d / "reference" / "converter").rglob("*"):
        if f.is_file():
            f.chmod(0o444)
    assert K.check_dir(d, "mine", ["mine", "execution_timeout"], [], "", "C") == []
    f = ref / "mine.py"
    f.chmod(0o644)
    f.write_text("job = define_asset_job(job_name='execution_timeout')\n")
    f.chmod(0o444)
    assert any("execution_timeout" in p for p in K.check_dir(d, "mine", ["mine", "execution_timeout"], [], "", "C"))
