# Custom operators from `plugins/` (including `@provide_session` and the metadata database)

An operator class defined in the project (not a provider's) is the task's behaviour; its `execute` body is in the spec under "Custom operator classes". The task's `resolved arguments` are only its constructor arguments.

1. **The `execute` body becomes a plain function** called by the asset that owns the task's output (`count_rows`, `metadata_config` in the code). `self.x` becomes a parameter. No `BaseOperator` subclass, no shim: an
   asset is a data product, the body is plain Python inside it. If an official provider operator or a registry component does the same call, use that instead (search first, as in section 1).
2. **Reading the metadata database**: `@provide_session` + `session.query(Variable)` / `session.query(Connection)` has no Dagster counterpart. A Variable becomes an environment variable (`AIRFLOW_VAR_<KEY>`, read by
   `variable()`); a Connection becomes `AIRFLOW_CONN_<ID>` (`connection()`) or a resource built from `EnvVar`. Say in the decision record: `templating / connections: preserved` (values from the environment).
3. **Seeding**: the spec's "Variables and Connections to seed" lists the names the DAG, its operators and its callbacks read. The values are not in the IR: take them from the Airflow deployment, set them on the
   Dagster side, and for any comparison seed BOTH sides with the same ones (an Airflow reading an empty metadata database fails or reads a different value; that is a harness difference, not a conversion difference).
4. **Import roots**: the class lives in an Airflow import root (`plugins/` or `dags/`, listed under "import roots"). In the Dagster project put the helper in the package (`my_pkg/operators.py`); if the original
   project must keep running beside it, add the root to `PYTHONPATH` rather than copying.
5. **Templated fields** (`template_fields = ("table", "where")`): their values arrive rendered in Airflow. The spec's resolved arguments hold the template text; render it (`{{ ds }}`, `{{ params.x }}`) with the
   run's date/params as the `templating_config` pattern shows, before calling the function.

Header: `<task_id>: replaced by asset `<key>`` with the operator named, and the decision record notes the metadata-database read as `templating / connections: preserved` (environment) or `not preserved: <why>`.
