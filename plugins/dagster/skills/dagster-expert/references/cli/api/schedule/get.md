---
title: dg api schedule get
triggers:
  - "details about a specific schedule"
---

```bash
dg api schedule get <SCHEDULE_NAME>
```

## MCP equivalent

`get_schedule` — prefer it when the Dagster Plus MCP server is connected. Pass `code_location_name` and `repository_name` (both or neither) when the name is used in more than one repository.

`next_tick_timestamp` is set only while the schedule is running.
