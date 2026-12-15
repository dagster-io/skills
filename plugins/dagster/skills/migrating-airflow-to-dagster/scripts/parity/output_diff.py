"""Diff what the two sides of a parity run left behind: every file (text, with each side's data folder written as {data}), every SQLite table, every DuckDB table (when `duckdb` is importable).

    python output_diff.py AIRFLOW_DATA_DIR DAGSTER_DATA_DIR

Returns the differences as lines; a file or table only one side has, and a file or table whose content differs, are listed. Rows are compared as sorted sets (row order is not behaviour). A value that holds the
run's own timestamp (two runs started at different moments) differs by nature: the lines show the first differing rows so a reader can tell.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from pathlib import Path


_RUN_TS = re.compile(rb"(?:scheduled|manual|backfill|asset_triggered|dataset_triggered)__[0-9T:.+\-]+|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
NOTES: list[str] = []          # files whose only difference is a run timestamp or run id (two runs started at different moments): counted identical, named here


def _files(root: str) -> dict[str, str]:
    return {os.path.relpath(os.path.join(d, f), root): os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs}


def _rows_sqlite(path: str) -> dict[str, list[str]]:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {t: sorted(map(repr, c.execute('select * from "' + t.replace('"', '""') + '"').fetchall())) for (t,) in c.execute("select name from sqlite_master where type='table'").fetchall()}
    finally:
        c.close()


def _rows_duckdb(path: str) -> dict[str, list[str]] | None:
    try:
        import duckdb
    except ImportError:
        return None
    c = duckdb.connect(path, read_only=True)
    try:
        tabs = c.execute("select table_schema, table_name from information_schema.tables where table_schema not in ('information_schema','pg_catalog')").fetchall()
        return {f"{s}.{t}": sorted(map(repr, c.execute(f'select * from "{s}"."{t}"').fetchall())) for s, t in tabs}
    finally:
        c.close()


def _is_sqlite(path: str) -> bool:
    try:
        return Path(path).read_bytes()[:16] == b"SQLite format 3\x00"
    except OSError:
        return False


def diff(a: str, b: str) -> tuple[list[str], int]:
    """(difference lines, how many files and tables were compared and identical)."""
    fa, fb = _files(a), _files(b)
    NOTES.clear()
    out: list[str] = []
    same = 0
    for k in sorted(set(fa) | set(fb)):
        if k not in fa:
            out.append(f"only Dagster wrote {k}")
            continue
        if k not in fb:
            out.append(f"only Airflow wrote {k}")
            continue
        if k.endswith(".duckdb") or _is_sqlite(fa[k]):
            ra, rb = (_rows_sqlite(fa[k]), _rows_sqlite(fb[k])) if _is_sqlite(fa[k]) else (_rows_duckdb(fa[k]), _rows_duckdb(fb[k]))
            if ra is None or rb is None:
                out.append(f"{k}: not compared (duckdb is not installed here)")
                continue
            for t in sorted(set(ra) | set(rb)):
                if t not in ra or t not in rb:
                    out.append(f"{k} table {t}: only {'Dagster' if t not in ra else 'Airflow'} has it")
                elif ra[t] == rb[t]:
                    same += 1
                elif sorted(_RUN_TS.sub(b"<ts>", r.encode()) for r in ra[t]) == sorted(_RUN_TS.sub(b"<ts>", r.encode()) for r in rb[t]):
                    same += 1
                    NOTES.append(f"{k} table {t}: identical except run timestamps (the two runs started at different moments)")
                else:
                    out.append(f"{k} table {t}: differs (Airflow {len(ra[t])} rows, Dagster {len(rb[t])}); first Airflow row {ra[t][0] if ra[t] else None} vs Dagster {rb[t][0] if rb[t] else None}"[:400])
        else:
            ta = Path(fa[k]).read_bytes().replace(a.encode(), b"{data}")
            tb = Path(fb[k]).read_bytes().replace(b.encode(), b"{data}")
            if ta == tb:
                same += 1
            elif _RUN_TS.sub(b"<ts>", ta) == _RUN_TS.sub(b"<ts>", tb):
                same += 1
                NOTES.append(f"{k}: identical except run timestamps / run ids (the two runs started at different moments)")
            else:
                out.append(f"{k}: content differs")
    return out, same


if __name__ == "__main__":
    lines, n = diff(sys.argv[1], sys.argv[2])
    print(f"{n} file(s) / table(s) identical")
    for ln in lines:
        print("  -", ln)
    for ln in NOTES:
        print("  note:", ln)
