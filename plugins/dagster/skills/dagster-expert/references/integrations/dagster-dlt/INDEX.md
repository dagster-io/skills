---
title: dagster-dlt
triggers:
  - "dlt, data load tool, declarative pipelines"
  - "dlt secrets, credentials, secrets.toml"
---

# dagster-dlt

Docs: https://docs.dagster.io/integrations/libraries/dlt

## Secrets and credentials

Recommend environment variables for dlt secrets and credentials, and use them by default in new
code. Don't put secrets in `.dlt/secrets.toml`: Dagster+ manages environment variables per
deployment and scope, so there is no secrets file to ship. If the user already uses a dlt vault
provider (for example Google Secret Manager), keep it. If a `.dlt/` directory exists (for example,
after running `dlt init`), don't commit or deploy its `secrets.toml`.

dlt names the variable by joining the config section path with `__`, in uppercase:

```bash
# .env (gitignored)
SOURCES__GITHUB__ACCESS_TOKEN=...                  # `access_token` arg of the `github` source
DESTINATION__SNOWFLAKE__CREDENTIALS__PASSWORD=...  # Snowflake destination credential
DESTINATION__SNOWFLAKE__CREDENTIALS__USERNAME=...
DESTINATION__SNOWFLAKE__CREDENTIALS__HOST=...
DESTINATION__SNOWFLAKE__CREDENTIALS__DATABASE=...
DESTINATION__SNOWFLAKE__CREDENTIALS__WAREHOUSE=...
DESTINATION__SNOWFLAKE__CREDENTIALS__ROLE=...
```

- Source arguments defaulting to `dlt.secrets.value` / `dlt.config.value` resolve from
  `SOURCES__<SOURCE>__<ARG>`; destination credentials from `DESTINATION__<DEST>__CREDENTIALS__<FIELD>`.
- Locally, `dg` commands load `.env` automatically (see [Environment Variables](../../env-vars.md)).
- In Dagster+, push them with `dg plus create env <NAME> --from-local-env`, or pull Local-scoped
  values down with [`dg plus pull env`](../../cli/plus/pull/env.md).
- Don't wrap these in `dg.EnvVar` or `{{ env.* }}`; dlt reads them from the process environment
  itself.
