---
title: dg api schedule get-ticks
triggers:
  - "viewing schedule tick history; checking schedule evaluation results and failures"
---

```bash
dg api schedule get-ticks <SCHEDULE_NAME>
```

- `--status` — filter by tick status: STARTED, SKIPPED, SUCCESS, FAILURE. Repeatable.
- `--limit` — maximum number of ticks to return (default: 25).
- `--cursor` — pagination cursor.
- `--before` — filter ticks before this Unix timestamp.
- `--after` — filter ticks after this Unix timestamp.
- `--json` — output in JSON format.

## MCP equivalent

`get_schedule_ticks` — prefer it when the Dagster Plus MCP server is connected. Pass `code_location_name` and `repository_name` (both or neither) when the name is used in more than one repository.

| CLI flag              | MCP param                             |
| --------------------- | ------------------------------------- |
| `--status`            | `statuses` (a list)                   |
| `--limit`             | `limit` (default 25, max 100)         |
| `--cursor`            | `cursor`                              |
| `--before`, `--after` | `before_timestamp`, `after_timestamp` |

`cursor` cannot be combined with `before_timestamp`. Failed ticks keep their error message but not its stack trace; use the CLI with `--json` when you need the stack.
