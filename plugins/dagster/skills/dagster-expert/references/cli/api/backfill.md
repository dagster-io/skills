---
title: Dagster Plus backfills
triggers:
  - "launching a backfill of partitioned assets or a partitioned job on Dagster Plus"
  - "checking a backfill's status or progress; canceling a backfill"
---

Backfills are only available through the **Dagster Plus MCP server**. There is no `dg api` counterpart, so they cannot be launched, followed, or canceled when the server is not connected. See [general.md](./general.md) for how to tell whether it is.

| Tool                    | Use                                       |
| ----------------------- | ----------------------------------------- |
| `launch_asset_backfill` | Backfill partitions of one or more assets |
| `launch_job_backfill`   | Backfill partitions of a partitioned job  |
| `get_backfill_status`   | A backfill's status and progress          |
| `cancel_backfill`       | Cancel a backfill in `REQUESTED` status   |

To re-execute an existing backfill, for example from failure, use `rerun_backfill`; see [`dg api run`](./run/INDEX.md).

## Launching

Choose the partitions with **exactly one** of:

- `partition_keys` — specific keys. In an asset backfill they apply to the root assets of the selection, which must share a partitions definition; downstream assets follow their partition mappings.
- `partition_ranges` — inclusive ranges as `{"start": ..., "end": ...}` objects, applied to every asset in `asset_keys`, so all of them must share a partitions definition. Asset backfills only.
- `all_partitions` — every partition.

`launch_asset_backfill` takes `asset_keys` as a list of path segment lists (`[["warehouse", "orders"]]`). `launch_job_backfill` takes a `job_name` and finds the job's repository and partition set itself; the call fails if the job name exists in more than one repository, the job isn't partitioned, or it has more than one partition set. Both accept optional `tags` and `run_config` for the backfill's runs.

Use [`list_asset_partition_keys`](./asset/get-partition-status.md) to find valid keys before launching, and confirm the partitions with the user before launching a large backfill. Both tools return a `backfill_id`.

## Following progress

`get_backfill_status` reports the backfill's `status` — `REQUESTED` while it is running, `FAILING` or `CANCELING` while its runs are being stopped, then a final status: `COMPLETED_SUCCESS`, `COMPLETED_FAILED`, `COMPLETED`, `FAILED`, or `CANCELED` — and its progress in one of two shapes:

- **Asset backfills** report `asset_statuses`: per asset, how many targeted partitions are in progress, materialized, and failed.
- **Job backfills** report `run_status_counts`: how many partitions are in each run status.

A backfill can sit in `REQUESTED` with nothing in progress for a short time after launch, until the backfill daemon picks it up. A `FAILED` backfill carries an `error` explaining why, such as invalid run config. Keep polling until the status is final.

## Canceling

`cancel_backfill` only accepts a backfill in `REQUESTED` status. The backfill moves to `CANCELING` while its in-progress runs are canceled, then to `CANCELED`; no new runs are launched. Runs that finish before they are canceled keep their results.
