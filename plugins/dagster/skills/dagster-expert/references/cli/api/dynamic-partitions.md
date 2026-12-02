---
title: Dagster Plus dynamic partitions
triggers:
  - "adding or deleting dynamic partition keys on Dagster Plus"
---

Adding and deleting dynamic partitions is only available through the **Dagster Plus MCP server**. There is no `dg api` counterpart. See [general.md](./general.md) for how to tell whether the server is connected.

A dynamic partition key belongs to a **dynamic partitions definition**, not to one asset. Adding or deleting a key changes every asset partitioned by that definition, so say which definition you are changing, and which assets share it, before you do.

## Find the definition

`add_dynamic_partition` and `delete_dynamic_partitions` take the definition's name and the code location and repository that define it. Get all three from an asset that uses the definition:

1. Call `get_asset_partition_definition` with the asset's key.
2. Find the dimension whose `dynamic_partitions_definition_name` is set. A multi-partitioned asset can have more than one dynamic dimension; pick the one you mean.
3. Pass that name as `partitions_def_name`, along with the result's `code_location_name` and `repository_name`.

An asset with no dynamic dimension, such as a time-partitioned or static-partitioned one, has no keys to add or delete.

## Add or delete keys

- `add_dynamic_partition` — adds one `partition_key`. Adding a key that already exists fails with "Partition already exists" and changes nothing.
- `delete_dynamic_partitions` — deletes up to 100 `partition_keys` per call. By default the deleted partitions' materializations are kept; pass `wipe_materializations: true` to wipe them too, which cannot be undone.

Check the result with [`list_asset_partition_keys`](./asset/get-partition-status.md).
