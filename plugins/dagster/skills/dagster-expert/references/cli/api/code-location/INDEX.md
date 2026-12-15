---
title: dg api code-location
type: index
triggers:
  - "managing code locations in Dagster Plus (add, delete, list, inspect)"
---

# dg api code-location Reference

Commands for managing code locations in a Dagster Plus deployment.

When the Dagster Plus MCP server is connected, prefer `list_code_locations` over `dg api code-location list`. See [general.md](../general.md) for how to choose.

The MCP server can also redeploy a code location, which the CLI cannot:

- `redeploy_code_location` — restarts the code location's server on its current image so it reloads its definitions, like the Redeploy button in the UI. Params: `code_location_name` (required). It returns as soon as the redeploy is requested, before the location has loaded; poll `list_code_locations` for its status, which also shows the load error if it fails. Sensor and schedule evaluations and run launches the code server is handling at that moment are interrupted. Confirm with the user before redeploying.

To deploy a new image or change a location's configuration, use [`dg api code-location add`](./add.md) instead.

To find which code location defines a given **asset**, use the MCP server's `get_asset_location` or `get_assets_locations` instead; those answer a different question and have no CLI counterpart.

## Reference Files Index

<!-- BEGIN GENERATED INDEX -->

- [dg api code-location add](./add.md) — adding or updating a code location in Dagster Plus
- [dg api code-location delete](./delete.md) — deleting a code location from Dagster Plus
- [dg api code-location get](./get.md) — details about a specific code location
- [dg api code-location list](./list.md) — listing code locations in Dagster Plus

<!-- END GENERATED INDEX -->
