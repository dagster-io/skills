"""Pattern: a custom operator class from `plugins/` (a `BaseOperator` subclass), including one that reads Airflow's metadata database through `@provide_session` / `session.query(Variable|Connection)`.

The spec prints the class source under "Custom operator classes" and the folder to put on the path ("import roots"): read the `execute` body, do not infer it from the arguments. The Dagster form:

  - the `execute` body becomes a PLAIN FUNCTION (arguments in, value out; `self.<arg>` becomes a parameter), called by the asset that produces the task's output. No `BaseOperator`, no shim.
  - `@provide_session` + `session.query(Variable).filter(Variable.key == k).one()`  ->  a Variable is an ENVIRONMENT VARIABLE (`AIRFLOW_VAR_<KEY>` or a name of your choosing) read with `os.environ`;
    `session.query(Connection)...`  ->  a Connection is a resource (`ConfigurableResource` fed from `EnvVar`) or `AIRFLOW_CONN_<ID>` JSON/URI. There is no metadata database on the Dagster side: nothing queries it.
  - the plugin folder is an import root of the Airflow project (Airflow adds `plugins/` and `dags/` to sys.path); in the Dagster project the helper is a normal module of the package (`from my_pkg.operators import ...`).
  - seed the SAME Variables and Connections on both sides before comparing (the spec's "Variables and Connections to seed" lists the names).
"""
import json
import os
import sqlite3

import dagster as dg


def variable(key: str) -> str:
    """Airflow's `Variable.get(key)` from the environment (what `session.query(Variable).filter(Variable.key == key).one().val` returned)."""
    name = "AIRFLOW_VAR_" + key.upper()
    if name not in os.environ:
        raise KeyError(f"Variable {key!r} is not set: export {name}")
    return os.environ[name]


def connection(conn_id: str) -> dict:
    """A Connection's fields (conn_type, host, extra...) from `AIRFLOW_CONN_<ID>` (JSON here; the URI form is parsed the same way by `airflow.models.Connection`)."""
    name = "AIRFLOW_CONN_" + "".join(c if c.isalnum() or c == "_" else "_" for c in conn_id).upper()
    if name not in os.environ:
        raise KeyError(f"Connection {conn_id!r} is not set: export {name}")
    return json.loads(os.environ[name])


def metadata_config(variable_key: str, conn_id: str) -> dict:
    """the body of `MetadataConfigOperator.execute` without the session: same keys, same values"""
    conn = connection(conn_id)
    return {"variable": variable(variable_key), "conn_type": conn["conn_type"], "conn_host": conn.get("host")}


def count_rows(db_path: str, table: str, where: str | None = None) -> int:
    """the body of an `OrderCountOperator.execute`: a plain function (sqlite here to keep the example dependency-free; the real one used DuckDB)"""
    sql = f"SELECT count(*) FROM {table}" + (f" WHERE {where}" if where else "")
    with sqlite3.connect(db_path) as con:
        return con.execute(sql).fetchone()[0]


@dg.asset
def read_config() -> dict:
    return metadata_config("revenue_alert_threshold", "warehouse_duckdb")


@dg.asset
def count_paid_orders() -> int:
    return count_rows(connection("warehouse_duckdb")["host"], "orders", "status = 'paid'")


defs = dg.Definitions(assets=[read_config, count_paid_orders])
