---
title: dg api schedule list
triggers:
  - "listing schedules in Dagster Plus"
---

```bash
dg api schedule list
```

`--status` — filter schedules by status (e.g. RUNNING, STOPPED).

## MCP equivalent

`list_schedules` — prefer it when the Dagster Plus MCP server is connected.

It has no status filter; read each schedule's `status` instead of passing `--status`. It can narrow to one repository with `code_location_name` and `repository_name`, which the CLI cannot.
