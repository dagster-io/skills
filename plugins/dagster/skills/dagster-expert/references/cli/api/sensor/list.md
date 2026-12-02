---
title: dg api sensor list
triggers:
  - "listing sensors in Dagster Plus"
---

```bash
dg api sensor list
```

`--status` — filter sensors by status (e.g. RUNNING, STOPPED).

## MCP equivalent

`list_sensors` — prefer it when the Dagster Plus MCP server is connected.

It has no status filter; read each sensor's `status` instead of passing `--status`. It can narrow to one repository with `code_location_name` and `repository_name`, which the CLI cannot.
