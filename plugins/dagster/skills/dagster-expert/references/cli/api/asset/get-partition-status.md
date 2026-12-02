---
title: dg api asset get-partition-status
triggers:
  - "partition materialization status or stats for an asset"
---

```bash
dg api asset get-partition-status <ASSET_KEY>
```

Returns partition materialization statistics (materialized, failed, missing counts) for a partitioned asset.

## MCP equivalent

`get_asset_partition_status` returns the same counts — prefer it when the Dagster Plus MCP server is connected.

The MCP server also has partition tools with no CLI counterpart:

- `list_asset_partition_statuses` — which partitions are materialized, failed, materializing, or unmaterialized. Static and dynamic partitions come back as lists of keys; time partitions as key ranges, where keys outside every range have not been materialized; multi-partitioned assets as ranges of the primary dimension. Pass `status` to return only one status — prefer it for assets with many partitions, since the full lists can be very large. `UNMATERIALIZED` fails for time partitions, including a time-based dimension of a multi-partitioned asset. For other multi-partitioned assets it only reports primary keys that already have a materialized, failed, or in-progress partition, so never-materialized primary keys are missing from the result.
- `list_asset_partition_keys` — the asset's partition keys, paginated with `limit`, `cursor`, and `ascending`.
- `get_asset_partition_definition` — the partition type and dimensions, plus the dynamic partitions definition name needed to [add or delete dynamic partitions](../dynamic-partitions.md).
