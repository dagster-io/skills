<div align="center">
  <img width="auto" height="38px" alt="dagster-hearts-claude" src="https://github.com/user-attachments/assets/b162dddf-6a7e-459e-be06-29d34d637650" />
</div>

# Dagster Skills

AI assistant skills for building workflows and data pipelines using Dagster. It bundles the `dagster-expert` skill for authoring pipelines, the `migrating-airflow-to-dagster` skill for moving off Airflow, the `dagster-community-components` skill for the community component registry, and the [Dagster+ MCP server](https://docs.dagster.io/getting-started/ai-tools/dagster-mcp) for access to your Dagster+ deployment.

**Compatible with Claude Code, Cursor, OpenAI Codex, GitHub Copilot, OpenCode, Pi, and other Agent Skills-compatible tools.**

All install paths below deliver the `release-stable` branch, which moves to each weekly Dagster
release. The `dagster` marketplace entry itself points at that branch, so the marketplace can be
added from `master` and still install released content.

## Installation

### Claude Code

Install using the
[Claude plugin marketplace](https://code.claude.com/docs/en/discover-plugins#add-from-github):

```
/plugin marketplace add dagster-io/skills

/plugin install dagster@dagster

/dagster-expert "What's an asset?"
```

Auto-update is off by default for third-party marketplaces. To pick up new releases without
reinstalling, run `/plugin`, open **Marketplaces**, select `dagster`, and enable auto-update.

The plugin includes the
[Dagster+ MCP server](https://docs.dagster.io/getting-started/ai-tools/dagster-mcp), giving the skill direct
access to your deployed organization: runs, assets, deployments, code locations, alert policies,
Issues, and insights metrics. Run `/mcp` to authenticate.

```
/mcp
# authenticate dagster-plus

Fetch the run logs for the most recent run failure.
```

The MCP URL points at the US region by default. If your organization is in the EU region, run the following before launching Claude Code to configure the Dagster+ MCP server to use the EU region:

```bash
claude mcp add --transport http dagster-plus https://mcp.agent.eu.dagster.cloud/mcp
```

### Using `npx skills`

Install using the [`npx skills`](https://skills.sh/) command-line:

```bash
npx skills add dagster-io/skills#release-stable
```

This installs the skill into every agent it detects (Claude Code, Codex, Cursor, Copilot, OpenCode,
Pi, and others). It copies skills only; the bundled MCP server is not configured this way.

### OpenAI Codex

Codex reads the same marketplace manifest as Claude Code:

```bash
codex plugin marketplace add dagster-io/skills --ref release-stable
codex plugin add dagster@dagster
```

### GitHub Copilot CLI

Copilot's marketplace schema has no `git-subdir` source, so install the plugin directly:

```bash
copilot plugin install dagster-io/skills:plugins/dagster
```

This tracks `master`; Copilot has no documented way to target a branch.

### Manual Installation

<details>
<summary>See full instructions...</summary>

Clone the repository and copy skills to your tool's skills directory:

**OpenCode:**

```bash
git clone --branch release-stable https://github.com/dagster-io/skills.git
cp -r skills/plugins/dagster/skills/* ~/.config/opencode/skill/
```

**Pi Agent:**

```bash
git clone --branch release-stable https://github.com/dagster-io/skills.git
cp -r skills/plugins/dagster/skills/* ~/.pi/agent/skills/
```

</details>

## Upgrading from `dagster-expert`

The Dagster skill now ships in a plugin named `dagster` rather than `dagster-expert`. The skill
itself is unchanged and is still invoked with `/dagster-expert`.

`dagster-expert` remains installable for now, but has become a stub that carries no Dagster guidance and only points here. To migrate:

```
/plugin install dagster@dagster

/plugin uninstall dagster-expert
```

If you install `dagster` without uninstalling `dagster-expert`, two plugins
provide a skill named `dagster-expert` and the deprecated stub may be used instead of the real one.

The `dagster-expert` plugin will be removed in a future release. After that, installations of it
report `Plugin dagster-expert not found in marketplace dagster` and stop loading.

## Skills

### `dagster-expert`

Expert guidance for building production-quality Dagster projects, covering CLI commands, asset patterns, automation strategies, and implementation workflows.

**What you can do:**

- Create and scaffold projects, assets, schedules, and sensors
- Understand asset patterns (dependencies, partitions, multi-assets, metadata)
- Implement automation (declarative automation, schedules, sensors)
- Use CLI commands (launch, list, check, scaffold, logs)
- Design project structure and configure environments
- Follow implementation workflows and best practices
- Debug issues and validate project configuration

**Example prompts:**

```
Create a new Dagster project called analytics
How do I scaffold a new asset?
Show me how to set up declarative automation
What's the proper way to partition my assets?
Help me debug why my materialization failed
How should I structure my project for multiple pipelines?
Launch all assets tagged with priority=high
```

### `migrating-airflow-to-dagster`

A method and toolkit for migrating Apache Airflow DAGs (self-managed, MWAA, Cloud Composer or
Astronomer) to Dagster, and showing that they still behave the same. Load it alongside
`dagster-expert`, which stays the authority for Dagster APIs.

**What you can do:**

- Inventory an Airflow project without importing its code, then plan the migration in waves
- Choose per DAG between observing (Airlift), bridging, and a native rewrite
- Convert DAGs to Dagster assets, schedules and sensors with a deterministic converter, or rewrite
  them from a generated spec, with both routes checked by the same gates
- Map Connections, Variables, pools, callbacks and Cosmos dbt DAGs to their Dagster equivalents
- Run Airflow and Dagster side by side, compare results, and write a cutover checklist per DAG

The scripts need Python with `dagster`, `dagster-dg-cli`, `jinja2`, `croniter` and `pyyaml`, and a
separate virtual environment with the project's Airflow version for extraction. The skill is
maintained upstream in
[eric-thomas-dagster/dagster-community-components-cli](https://github.com/eric-thomas-dagster/dagster-community-components-cli)
under the MIT license. The copy here tracks upstream, with the fixes listed in its `PATCHES.md`. Its rewrite route
also uses the `dagster-community-components` skill below.

**Example prompts:**

```
Assess our Airflow repo for a migration to Dagster
What does a TaskFlow DAG with dynamic task mapping become in Dagster?
Convert the DAGs in ./dags to a Dagster project and tell me what you could not convert
Write the cutover checklist for the orders_daily DAG
```

### `dagster-community-components`

Discover and use components from the
[Dagster Community Components](https://dagster-component-ui.vercel.app) registry, a catalog of
higher-level building blocks for ingestion, vendor integrations, sensors, reverse ETL, ML scoring and
more. Load it alongside `dagster-expert`.

**What you can do:**

- Search the registry by vendor or capability before writing an asset, resource or sensor by hand
- Read a component's real schema and write a correct `defs.yaml` for it
- Add, update and pin components with the `dagster-component` CLI
- Decide between a registry component, an official `dagster-<vendor>` integration and custom code

The CLI runs without an install through
`uvx --from dagster-community-components-cli dagster-component`. The skill is maintained upstream in
[eric-thomas-dagster/dagster-community-components-cli](https://github.com/eric-thomas-dagster/dagster-community-components-cli)
under the MIT license, and the copy here matches upstream exactly.

**Example prompts:**

```
Is there a component for reverse ETL into HubSpot?
Build a demo pipeline from Salesforce to Snowflake using registry components
Write the defs.yaml for the snowflake_workspace component
```

## Dagster+ MCP

Direct access to Dagster+ data about your deployment, including run logs, Insights, and select actions to remediate failures.

The MCP server uses your user permissions when determining the MCP server permissions. To use custom permissions, see the documentation for alternative authentication methods [here](https://docs.dagster.io/getting-started/ai-tools/dagster-mcp#connecting-to-the-mcp-server)

**What you can do:**

- Launch runs, materialize assets, re-run runs and backfills
- Fetch run logs
- Fetch asset definitions and metadata
- Fetch deployments and deployment information.
- Create and update alert policies and fetch their notifications
- Fetch Insights metrics for assets, jobs, and deployments

**Example prompts:**

```
Fetch the logs for run <run id>, investigate why it failed, and propose a solution.
What is the materialization success rate over the past month?
How often has the customer_returns_job failed in the past quarter?
What assets in my deployment are not covered by an alert policy?
```

## Contributing

See [CONTRIBUTING.md](./CONTRIBUTING.md).

<div align="center">
  <img alt="dagster logo" src="https://github.com/user-attachments/assets/6fbf8876-09b7-4f4a-8778-8c0bb00c5237" width="auto" height="16px">
</div>
