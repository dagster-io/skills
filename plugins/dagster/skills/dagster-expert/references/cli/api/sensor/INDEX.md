---
title: dg api sensor
type: index
triggers:
  - "sensor operations, sensor details, sensor ticks"
  - "listing sensors, getting sensor info, sensor tick history"
---

# Sensor API Commands

Commands for interacting with Dagster sensors via `dg api sensor`.

When the Dagster Plus MCP server is connected, prefer its tools for the commands it covers. See [general.md](../general.md) for how to choose.

| Command                       | MCP tool           |
| ----------------------------- | ------------------ |
| [`list`](./list.md)           | `list_sensors`     |
| [`get`](./get.md)             | `get_sensor`       |
| [`get-ticks`](./get-ticks.md) | `get_sensor_ticks` |

The MCP server can also start and stop a sensor, which the CLI cannot:

- `start_sensor` / `stop_sensor` — Params: `sensor_name` (required); `code_location_name` and `repository_name` to pick one sensor when the name is used in more than one repository.

Starting a sensor makes it evaluate on its interval, and its first evaluation can launch runs right away. Confirm with the user before starting one.

<!-- BEGIN GENERATED INDEX -->

- [dg api sensor get-ticks](./get-ticks.md) — viewing sensor tick history; checking sensor evaluation results and failures
- [dg api sensor get](./get.md) — details about a specific sensor
- [dg api sensor list](./list.md) — listing sensors in Dagster Plus

<!-- END GENERATED INDEX -->
