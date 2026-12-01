# AWS CLI and the Helper Script

The migration agent tools (`create_assessment`, `manage_assessments`, `translate_query`, `manage_translations`) go through the MCP server, called by you or, for many queries, by `readiness.py translate` through the same MCP configuration. Every other AWS call uses the AWS CLI from the shell, with the user's own credentials, either directly or through `scripts/readiness.py`. These are the only AWS CLI calls this skill makes:

| Call | Made by | Used for |
|---|---|---|
| `aws sts get-caller-identity` | you | Confirm the account |
| `aws athena get-work-group` | you, the script | Engine version, state, managed query results, enforced configuration, output location |
| `aws athena list-work-groups` | you | Find a DuckDB workgroup in the same account and Region when the engine override can't be used ([run-on-duckdb.md](run-on-duckdb.md) Inputs) |
| `aws athena get-named-query`, `list-named-queries` | you | Read a saved query's text |
| `aws athena get-query-execution`, `batch-get-query-execution` | you, the script | Read a past query's text, database, status and times, or its `CompatibilityResult` |
| `aws athena get-query-results` | the script | Read the first rows of a run, to show them side by side |
| `aws athena get-query-runtime-statistics` | the script (`run`, `compare --cases`) | Read how many rows a query returned, the row count the migration agent's validation also compares |
| `aws athena start-query-execution`, `stop-query-execution` | the script (`run`) only | Run read queries on the confirmed workgroup, with `--engine-version` to run them on the workgroup's other engine; stop a query still running after the timeout |
| `aws athena start-query-execution --generate-cli-skeleton input` | the script (`run`) | Check locally that the AWS CLI has the `EngineVersion` parameter; makes no AWS call |
| `aws s3 cp <s3 uri> -` and `aws s3 cp <s3 prefix> <folder> --recursive` | the script | Read an assessment's summary report (charts) and download its per-query results (Phase 4) |

Only `start-query-execution` runs anything, and only through `readiness.py run`, as [run-on-duckdb.md](run-on-duckdb.md) describes.

## Setup Check

Run once per session, before the first AWS CLI call other than `sts get-caller-identity`:

```bash
aws --version && aws athena get-work-group --generate-cli-skeleton > /dev/null && python3 --version
```

The skeleton check reads the AWS CLI's local service model; it makes no AWS call. If the command exits non-zero, or Python is older than 3.9, STOP and tell the user exactly:

> The AWS CLI or Python 3.9 or later is missing, or the AWS CLI cannot run Athena commands. Install or update them and retry.

Do not install, update or download the AWS CLI, Python or any other software yourself.

## Engine override parameter

`readiness.py run` runs a query on DuckDB from an Athena engine version 3 workgroup (and on Athena engine version 3 from a DuckDB workgroup) with the `EngineVersion` parameter of `StartQueryExecution`, passed as `--engine-version "DuckDB"`. It needs the latest AWS CLI (and the latest boto3, if you call the API yourself): [install or update the AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html), and for boto3 run `pip install --upgrade boto3`.

Check it once per session, before the first run (local, no AWS call):

```bash
aws athena start-query-execution --generate-cli-skeleton input | grep -q '"EngineVersion"'
```

The parameter is needed only for the override. Two workgroups, one per engine, need neither the parameter nor this check ([run-on-duckdb.md](run-on-duckdb.md) Inputs). If the check fails, the script stops with `ERROR: the AWS CLI's Athena model has no EngineVersion parameter ...`. If the account has an enabled DuckDB workgroup, use two workgroups instead and say so. Otherwise STOP and tell the user exactly:

> Your AWS CLI does not have the `EngineVersion` parameter of `start-query-execution`, which running a query on DuckDB from your Athena engine version 3 workgroup needs. Update the AWS CLI to the latest version, and retry.

Do not install or update the AWS CLI yourself, and do not write, download or edit a service model. The other subcommands do not need the parameter.

## The helper script

`python3 <skill-dir>/scripts/readiness.py <subcommand> ...`, standard library only:

| Subcommand | Does | AWS calls |
|---|---|---|
| `inventory` | Lists and checks the `.sql` files in a folder; creates the output folder | none |
| `translate` | Calls `translate_query` for every file (translation, or validation after the confirmation), many at a time, with retries; reads `IN_PROGRESS` results with `manage_translations` `get`; writes `translations/` or `validations/` | none through the AWS CLI. It starts the migration agent server command from the user's MCP configuration, which signs with the profile in that configuration |
| `report` | Workspace report (from the translation results) or assessment charts (from the summary report) | `s3 cp` of the summary report |
| `show` | Prints files of a workspace report with their changes and SQL | none |
| `reasons` | Groups the files (or selected queries) that need review by the service's reason text, with their names | none |
| `select` | Picks assessed queries by table and classification | `s3 cp` of the per-query results, `batch-get-query-execution` |
| `run` | Runs read queries on one workgroup, on either engine; every other statement (`CREATE TABLE ... AS`, `INSERT`, `CREATE VIEW`, other DML and DDL) as plain `EXPLAIN` only, as validation does; `--dry-run` prints the plan without running; above 100 queries it needs `--sample N` (a sample that covers every table, statement type and query shape) or `--all`; `--from-report` or `--selection` with `--classification` runs one class | `get-work-group`, `start-query-execution`, `batch-get-query-execution`, `get-query-results`, `get-query-runtime-statistics`, `stop-query-execution` |
| `validations` | Tables of validation results and attempts | none |
| `compare` | Athena engine version 3 vs DuckDB untranslated vs DuckDB translated; `--v3-run`, `--duckdb-run` and `--translated-run` take a run file or a run label (the newest `runs/<label>-<time>.json` in `--out`) | `get-query-execution`, `get-query-results`, `get-query-runtime-statistics` (with `--cases`) |

Pass `--region` (and `--profile` when the user named one) to every subcommand that calls AWS. The script prints tables in the formats of [report-format.md](report-format.md) and the paths it wrote. If it exits with `ERROR:`, show the line and follow [error-handling.md](error-handling.md).

## Conventions

- Pass `--region <region>` on every call; never rely on a default Region.
- Pass `--profile <profile>` on every call when the user named a profile.
- Pass `--no-cli-pager` (or set `AWS_PAGER=""`) on every call so the CLI never waits on a pager.
- Use `--query` projections; never print a whole `get-work-group` or `get-query-execution` response.
- Compare engine version strings and statuses as exact strings: `Athena engine version 3`, `DuckDB`. New values can appear.
