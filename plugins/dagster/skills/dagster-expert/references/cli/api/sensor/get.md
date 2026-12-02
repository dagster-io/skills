---
title: dg api sensor get
triggers:
  - "details about a specific sensor"
---

```bash
dg api sensor get <SENSOR_NAME>
```

## MCP equivalent

`get_sensor` — prefer it when the Dagster Plus MCP server is connected. Pass `code_location_name` and `repository_name` (both or neither) when the name is used in more than one repository.

`next_tick_timestamp` is set only while the sensor is running, and stays null after a start until the sensor ticks once, since it is computed from the latest tick.
