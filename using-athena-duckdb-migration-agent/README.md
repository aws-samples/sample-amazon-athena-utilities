# Migrating Athena Queries to DuckDB: Athena migration agent skill

> **Skill file:** [`SKILL.md`](./SKILL.md). The agent reads this file when you invoke the skill. This README is for people.

> **Customize for your environment: shared responsibility.** `SKILL.md` and the files next to it are a starting template, provided as-is as sample code under the repository license. They aren't a managed service. Review them, and adapt the workgroups and accounts in scope, IAM boundaries, change-management and approval rules, and any other constraints of your organization before you use them. Any edits you make are yours to own and maintain.

An AI-agent skill that gets Amazon Athena engine version 3 queries ready for DuckDB. It uses the Athena migration agent, a managed MCP server, and follows [Migrate queries in bulk with an AI assistant](https://docs.aws.amazon.com/athena/latest/ug/duckdb-migration-agent-skill.html) in the Amazon Athena User Guide. It works in Kiro and Claude Code.

You ask in plain words, and the skill picks the workflow:

| You say | The skill does |
|---|---|
| "Assess my workgroup sales-wg for DuckDB" | **Admin:** assesses the workgroup's past queries and shows a readiness report with a pie chart of classifications |
| "Show queries operating on table orders" | **Admin:** picks assessed queries by table and classification |
| "Convert the SQL files in ./queries to DuckDB" | **Analyst:** translates every `.sql` file and shows each file's classification, a pie chart and a table of changes |
| "Run the no-translation queries on DuckDB and compare with engine version 3" | Runs them on both engines, times them in ms, and shows the rows side by side |
| "Validate the translated queries" | Runs each translated query on both engines and shows the validation's attempts |

The skill never changes a workgroup's engine version. When your queries are ready, you switch the workgroup to DuckDB in Athena yourself.

---

## Quick start

**1. Install the skill.** Copy this directory into your AI agent's skills folder. For example, for Claude Code:

```bash
git clone https://github.com/aws-samples/sample-amazon-athena-utilities.git
mkdir -p ~/.claude/skills
cp -R sample-amazon-athena-utilities/using-athena-duckdb-migration-agent ~/.claude/skills/
```

For Kiro, use `~/.kiro/skills/` (all projects) or `.kiro/skills/` (one project), then start a new chat:

```bash
mkdir -p ~/.kiro/skills
cp -R sample-amazon-athena-utilities/using-athena-duckdb-migration-agent ~/.kiro/skills/
```

For other agents, use their skills folder, or point the agent at `SKILL.md`. If the agent answers without opening `SKILL.md`, the skill isn't installed where the agent looks.

**2. Connect the migration agent.** Add the example for your client to your user-level MCP configuration, then restart the session:

- Claude Code (`~/.claude.json`) and clients that use the same format: [`mcp.json.example`](./mcp.json.example)
- Kiro (`~/.kiro/settings/mcp.json`): [`kiro-mcp.json.example`](./kiro-mcp.json.example)

Replace `<region>` in both the endpoint URL and `--region`, and `<profile>` with your AWS CLI profile. The helper script reads only these two user-level files. For a project-level file, pass `--mcp-config <file>`.

**3. Ask your agent.** These are sample prompts. Replace the workgroup, folder, Region and profile:

```text
Give me an assessment of Athena engine version 3 workgroup my-v3-workgroup in us-east-1. Use AWS profile my-profile.

OR

assess the queries in ./sql for their readiness to migrate to DuckDB.
```

The agent asks before it starts an assessment or a validation. A run of your queries starts when you ask for it. Read queries run as they are, and other statements run as `EXPLAIN` only.

---

## Sample session

The replies below are condensed examples. Workgroup names, the account, IDs and counts are examples. Between turns, the agent also runs AWS CLI calls and the helper script, and your agent client may ask you to allow each command.

### Analyst: assess a folder

**You:**

```text
Given my workspace, can you assess these queries for their readiness to migrate to DuckDB?
```

**Agent** (after translating each file; nothing runs on Athena):

```text
DuckDB readiness of sql: 100 SQL files

| Result                | Files | Share |
|-----------------------|-------|-------|
| No translation needed | 46    | 46%   |
| Translated            | 17    | 17%   |
| Needs review          | 37    | 37%   |

| File name                    | Classification        | Target query                                    | Query changes                                    |
|------------------------------|-----------------------|-------------------------------------------------|--------------------------------------------------|
| events/p50_score_by_type.sql | Translated            | SELECT ... APPROX_QUANTILE(score, 0.5) AS p50 … | APPROX_PERCENTILE(score, 0.5) -> APPROX_QUANTILE |
| reports/orders_by_region.sql | No translation needed | (same as source)                                | —                                                |
| ...                          |                       |                                                 |                                                  |

Charts and the full table: ./sql/duckdb-readiness/readiness.html (open in a browser) and readiness.md.
Per-file results: ./sql/duckdb-readiness/files/.

Next, I can:
1. Compare no-translation files on both engines (46 files)
2. Verify translated files on DuckDB (17 files)
3. Explain the Needs review files (37 files)
```

The agent also shows the pie chart of classifications as a Mermaid chart, and a closing line that says the translation is static and must be reviewed and tested before production.

### Run on DuckDB

**You:**

```text
Can you run the queries which require no translation on DuckDB?
```

**Agent:** runs the 45 read queries on DuckDB in `my-v3-wg` and the 1 write statement as `EXPLAIN` only. It then shows each query's status, engine time and total time in ms, and asks whether to run the same queries on Athena engine version 3 in the same workgroup to compare times and rows.

### Admin: assess a workgroup, then pick queries by table

**You:**

```text
Give me an assessment on Athena engine version 3 workgroup analytics-v3 in us-east-1
```

**Agent** (after a read-only check of the workgroup and its existing assessments): shows what the assessment will do (queries, time, where results go, the one-at-a-time rule) and asks you to reply "assess analytics-v3". After your reply, it starts the assessment. When you ask again later, it shows the classification table, the pie chart, the paths of the chart files and the three next steps.

**You:**

```text
Can you pick queries operating on table orders which do not require any translation and run them on DuckDB?
```

**Agent:** lists the assessed queries that reference `orders` and need no translation, and runs them on DuckDB in `analytics-v3`.

---

## Important constraints: read before running

1. **Translation results are static.** A confidence level comes from a static translation. It doesn't confirm that the translated query returns the same data. Review every translated query, especially those that need review, and test it before production use. The skill never calls a translation, a query or a workgroup safe or ready.
2. **Running without errors isn't the same data.** A query can run on both engines and return different values, for example with integer division or a function that behaves differently. Compare or validate the queries you rely on.
3. **Query executions and validation attempts run** with your credentials, on the workgroups you name: a validation after you confirm, a run when you ask for it. A run executes read queries only. Every other statement, including `CREATE TABLE ... AS`, `INSERT INTO ... SELECT` and `CREATE VIEW ... AS`, is sent as plain `EXPLAIN`, which plans it and changes nothing. Validation never changes your data either, and some statements, for example some Hive DDL, can't be validated this way.
4. **One assessment per workgroup.** A workgroup can have one assessment that is in progress or complete. You can start a new one only after the earlier one fails.
5. **The skill never switches engines or creates workgroups.** To run queries on DuckDB, it uses Athena's query-level engine override on your Athena engine version 3 workgroup, so you don't need a separate DuckDB workgroup. Athena doesn't accept the override on a workgroup that enforces its workgroup configuration, and the override is turned on per AWS account.
6. **Try the skill on a non-production workgroup** first, and review each translated query and each report before you rely on it.


---

## Prerequisites

- **An Athena engine version 3 workgroup.** See [Migrate from Athena engine version 3 to DuckDB](https://docs.aws.amazon.com/athena/latest/ug/duckdb-migration-agent.html) in the Amazon Athena User Guide. Translating `.sql` files needs no workgroup.
- **For validation:** turn on the **Athena migration agent** setting for the workgroup (see [Before you start](https://docs.aws.amazon.com/athena/latest/ug/duckdb-migration-agent.html#athena-duckdb-migration-agent-before-you-start)). The skill never changes a workgroup setting, so you turn it on yourself.
- **For an assessment:** a workgroup that doesn't use Athena managed query results. The assessment covers up to 50,000 of the workgroup's most recent queries from the last 45 days (10,000 by default) and takes up to 30 minutes.
- **For running queries on DuckDB:** a workgroup that doesn't enforce its workgroup configuration, and the latest AWS CLI, which has the `EngineVersion` parameter of `start-query-execution` (see [`references/cli-setup.md`](./references/cli-setup.md#engine-override-parameter)).
- **The latest AWS CLI** (and the latest boto3, if you use it): [install or update the AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html), or run `pip install --upgrade boto3`. You also need **AWS credentials** for the account and Region, configured as an AWS CLI profile.
- **Python 3.9 or later** for the helper script, and **Python 3.10 or later with `uv`** for the MCP Proxy for AWS.
- **An MCP-compatible AI assistant,** such as Kiro or Claude Code.

### IAM permissions

[`references/mcp-configuration.md`](./references/mcp-configuration.md#iam-permissions) lists the permissions for each workflow. The skill doesn't create or change IAM roles, policies or KMS keys.

---

## What the skill changes, and what it never does

**Changes** (only after your confirmation, a reply that names the workgroup):

- Starts a readiness assessment, which writes to your S3 result location.
- Validates queries, which runs them on both engines.

**Without a separate confirmation:**

- Runs queries on the workgroup you name when you ask for a run (`scripts/readiness.py run`): read queries as they are, other statements as `EXPLAIN` only. Results go to that workgroup's query result location.
- Translates queries and writes reports, charts and per-file results into a new output folder: `duckdb-readiness*` in your SQL folder, or `duckdb-readiness-<workgroup>` in the current directory.

**Never:**

- changes a workgroup's engine version or any other workgroup setting;
- creates or deletes workgroups;
- creates or modifies IAM roles, policies, KMS keys, key policies or VPC endpoints;
- runs a statement that can change data or catalog objects outside validation, where it runs as `EXPLAIN` only;
- edits your SQL, overwrites your files, or calls a translation safe or guaranteed;
- installs or updates software.

---

## Reference

| | |
|---|---|
| Skill | [`SKILL.md`](./SKILL.md) |
| Assess a workgroup (admin) | [`references/assessment.md`](./references/assessment.md) |
| Assess a folder (analyst) | [`references/workspace-readiness.md`](./references/workspace-readiness.md) |
| Run on DuckDB, compare engines | [`references/run-on-duckdb.md`](./references/run-on-duckdb.md) |
| Translate and validate | [`references/translate-and-validate.md`](./references/translate-and-validate.md) |
| Report format | [`references/report-format.md`](./references/report-format.md) |
| AWS CLI and the helper script | [`references/cli-setup.md`](./references/cli-setup.md), [`scripts/readiness.py`](./scripts/readiness.py) |
| MCP setup, IAM, KMS | [`references/mcp-configuration.md`](./references/mcp-configuration.md) |
| Errors | [`references/error-handling.md`](./references/error-handling.md) |
| Amazon Athena User Guide | [Migrate queries in bulk with an AI assistant](https://docs.aws.amazon.com/athena/latest/ug/duckdb-migration-agent-skill.html), [Migrate from Athena engine version 3 to DuckDB](https://docs.aws.amazon.com/athena/latest/ug/duckdb-migration-agent.html), [Security for the migration agent](https://docs.aws.amazon.com/athena/latest/ug/duckdb-migration-agent-security.html) |

---
