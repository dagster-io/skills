---
title: dg api schedule
type: index
triggers:
  - "schedule operations, schedule details, schedule ticks"
  - "listing schedules, getting schedule info, schedule tick history"
---

# Schedule API Commands

Commands for interacting with Dagster schedules via `dg api schedule`.

When the Dagster Plus MCP server is connected, prefer its tools for the commands it covers. See [general.md](../general.md) for how to choose.

| Command                       | MCP tool             |
| ----------------------------- | -------------------- |
| [`list`](./list.md)           | `list_schedules`     |
| [`get`](./get.md)             | `get_schedule`       |
| [`get-ticks`](./get-ticks.md) | `get_schedule_ticks` |

The MCP server can also start and stop a schedule, which the CLI cannot:

- `start_schedule` / `stop_schedule` — Params: `schedule_name` (required); `code_location_name` and `repository_name` to pick one schedule when the name is used in more than one repository.

Starting a schedule makes it launch runs on its cron schedule. Confirm with the user before starting one.

<!-- BEGIN GENERATED INDEX -->

- [dg api schedule get-ticks](./get-ticks.md) — viewing schedule tick history; checking schedule evaluation results and failures
- [dg api schedule get](./get.md) — details about a specific schedule
- [dg api schedule list](./list.md) — listing schedules in Dagster Plus

<!-- END GENERATED INDEX -->
