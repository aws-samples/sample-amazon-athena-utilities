---
name: using-athena-duckdb-migration-agent
description: "Prepares Athena engine version 3 queries and workgroups for DuckDB with the Athena migration agent (MCP server). Admin: assesses a workgroup's past queries, with a pie chart, and picks assessed queries by table. Analyst: translates every .sql file in a folder in one parallel command and reports each file's classification, with charts and a table of changes. Both: runs and times queries that need no translation on DuckDB from your Athena engine version 3 workgroup (engine override), validates translated queries on both engines, compares Athena engine version 3 results with untranslated and translated DuckDB results. Triggers on: assess or migrate my workgroup to duckdb, translate, convert or port my sql to duckdb, duckdb readiness of my sql files, run queries on duckdb, validate on duckdb, compare engine version 3 and duckdb results; follow-ups: validate them, run them, show changes. Not for switching engine versions, writing queries, tuning, other workgroup settings or IAM setup."
argument-hint: "[workgroup-name or folder] [region]"
---

# Migrating Athena Workgroups to DuckDB

Covers preparing Athena engine version 3 queries and workgroups for DuckDB with the Athena migration agent tools (`create_assessment`, `manage_assessments`, `translate_query`, `manage_translations`) and the helper script `scripts/readiness.py` (Python 3.9+, standard library only), which translates folders of `.sql` files through the same MCP configuration, builds reports and charts, and runs queries through the AWS CLI.

**IMPORTANT**: When this skill is loaded, you MUST read the matching workflow file before responding, even when the answer seems clear from this file. The guardrails below are not sufficient to answer: the steps, reply wording and constraints each answer needs are only in the workflow files.

## Names used in this skill

| Name | Means |
|---|---|
| DuckDB | The target query engine |
| migration agent | The managed MCP server that provides the four tools |
| admin | A user with full access to an Athena engine version 3 workgroup, who can assess its whole query history |
| analyst | A user with only some of the queries, as `.sql` files in a folder, who assesses those files instead of the workgroup |
| output folder | The new folder where this skill writes reports, charts, per-file results and run results |

Keep these names distinct in every reply.

## Personas

Pick the persona from the request; do not ask the user which one they are.

| The request names | Persona | Starts with |
|---|---|---|
| A workgroup to assess ("assess my workgroup X", "assessment on Athena engine version 3 workgroup X") | admin | [assessment.md](references/assessment.md) |
| Queries of an assessment by table ("queries operating on table X") | admin | [assessment.md](references/assessment.md) Phase 4 |
| A folder or `.sql` files ("my workspace", "the queries in ./sql") | analyst | [workspace-readiness.md](references/workspace-readiness.md) |

If a workgroup assessment is denied for the caller, offer the analyst workflow for their own files.

## Routing

You MUST read the files listed for the intent before acting or answering, and follow them as the primary source of truth:

| User intent | Read |
|---|---|
| Assess a workgroup, DuckDB readiness of a workgroup, start, check or read an assessment, list assessments, charts of an assessment | [assessment.md](references/assessment.md) and [report-format.md](references/report-format.md) |
| Pick assessed queries by table and classification | [assessment.md](references/assessment.md) Phase 4 |
| Assess the `.sql` files in a folder, classification per file name, charts, "show me the translated queries with their changes" | [workspace-readiness.md](references/workspace-readiness.md) and [report-format.md](references/report-format.md) |
| Run queries (usually those that need no translation) on DuckDB, their times in ms, Athena engine version 3 vs DuckDB times, compare the Athena engine version 3 result with the DuckDB results (3 cases) | [run-on-duckdb.md](references/run-on-duckdb.md) and [report-format.md](references/report-format.md) |
| Translate one or a few queries, list or get past translations, what a confidence level means | [translate-and-validate.md](references/translate-and-validate.md) and [report-format.md](references/report-format.md) |
| Validate queries on both engines, the attempts of a validation, a write statement that cannot be validated | [translate-and-validate.md](references/translate-and-validate.md) and [report-format.md](references/report-format.md) |
| Migration agent tools missing, MCP server fails to load, IAM permissions, VPC endpoint | [mcp-configuration.md](references/mcp-configuration.md) |
| Any tool, script or AWS CLI error | [error-handling.md](references/error-handling.md) |

- "Translate", "migrate", "convert" and "port" to DuckDB all mean the same request: get the queries ready for DuckDB. Route by what the request names, as in Personas: a workgroup goes to the assessment, a folder or `.sql` files go to the analyst workflow, and one or a few pasted queries go to translate. "Migrate my workgroup to DuckDB" is an assessment, not an engine switch. Treat it as a switch only when the user asks to change the workgroup's engine version setting.
- A request that mixes workflows (for example "assess my-wg and validate my top queries"): run only the first workflow up to its first confirmation point, then stop, explain that the other part is a separate step, and ask before starting it.
- If the intent is unclear, or the skill is invoked without a request, show this menu before calling AWS, and ask which one the user wants:
  1. **Assess a workgroup (admin):** a readiness report of how the workgroup's past queries translate to the DuckDB dialect, with charts.
  2. **Assess my SQL files (analyst):** translate each `.sql` file in a folder and report the classification per file, with a pie chart of classifications and a table of each file's changes.
  3. **Run, validate or compare queries:** run queries on DuckDB from your Athena engine version 3 workgroup, validate them on both engines, or compare the Athena engine version 3 and DuckDB results.
- A request to switch a workgroup to DuckDB, or back to Athena engine version 3: say that this skill does not change a workgroup's engine version, and that the user changes it in Athena when they are ready (Athena console: **Workgroups** > the workgroup > **Edit** > **Query engine version**). Offer to assess the workgroup or validate its queries first. Do not run the change.
- Out of scope (switching engine versions, writing new queries, performance tuning, other workgroup settings, creating workgroups, IAM setup): say no bundled workflow covers it.

## Follow-up steps

After a translation report (`readiness.py report`, workspace or assessment) or `readiness.py show`, offer exactly these steps, in this order, and no others. `readiness.py` prints them under `NEXT STEPS`, numbered, with the reference and every command written out. A step whose class has 0 files is not printed: do not offer it. When the user picks one, or asks for one in a later turn ("compare them", "verify the translated ones", "why do these need review"), the request is still in this skill:

1. Open the reference the step names, even if you read it earlier in the session.
2. Run its commands in the printed order, with the placeholders filled in. Once the user has picked the step and you know the workgroup and database, run them straight through: no `--dry-run` preview, and do not ask again between the commands of the step (for example before the Athena engine version 3 run or the comparison). The user's request is the consent. Read queries run as they are; any other statement runs as plain `EXPLAIN` only. The one other question: when a step has more than 100 queries, its commands carry `--sample <N>`; ask once how many to run (a sample of 100, of 1,000, or all) unless the user already said, then put the same number in every run of the step, or replace `--sample <N>` with `--all` ([run-on-duckdb.md](references/run-on-duckdb.md) Step R1).
3. You MUST NOT write your own scripts or loops, or make raw MCP or AWS calls, for a step that has a `readiness.py` command.

| # | Label (user voice) | Files | Read | Run, in order |
|---|---|---|---|---|
| 1 | Compare no-translation files on both engines | No translation needed | [run-on-duckdb.md](references/run-on-duckdb.md) Steps R1 to R3 | `readiness.py run ... --classification NO_TRANSLATION_NEEDED --engine "DuckDB" --label duckdb-ntn`; the same with `--engine "Athena engine version 3" --label v3-ntn`; `readiness.py compare --v3-run v3-ntn --duckdb-run duckdb-ntn --out <output folder>` |
| 2 | Verify translated files on DuckDB | Translated | [run-on-duckdb.md](references/run-on-duckdb.md) "Compare engines" | `readiness.py run ... --classification TRANSLATED_TO_TARGET_DIALECT --engine "Athena engine version 3" --label v3-translated`; the same with `--translated --engine "DuckDB" --label duckdb-translated`; `readiness.py compare --v3-run v3-translated --translated-run duckdb-translated --out <output folder>` |
| 3 | Explain the Needs review files | Needs review | [workspace-readiness.md](references/workspace-readiness.md) Step W4 | `readiness.py reasons --out <output folder>` (or `--selection <selection folder>`). Runs no query |

All runs use the user's one Athena engine version 3 workgroup; DuckDB runs use the engine override on it. For an assessment, each step starts with `readiness.py select --table <table> --classification <class>` ([assessment.md](references/assessment.md) Phase 3), and the runs use `--selection <selection folder>` instead of `--from-report`. Other requests (translate more files, validate, pick queries by table) follow the workflow file in the routing table above. If your client shows choices as buttons, use the labels in quotes as printed.

## Where this skill's files live

Read the files from this skill's directory with relative paths (for example `references/assessment.md`). Run the helper script as `python3 <skill-dir>/scripts/readiness.py`, where `<skill-dir>` is this skill's directory.

User data (queries, translated SQL, reports, run results) is never written to this skill's directory. It goes only to the output folder: `duckdb-readiness*` inside the user's SQL folder (analyst), or `duckdb-readiness-<workgroup>` in the current directory (admin).

## Guardrails (not a substitute for the workflow)

These hold at all times, including before the workflow file is read. They are guardrails only: you MUST still read the matching workflow file before answering.

- Running queries with `readiness.py run` needs no preview or separate confirmation: when the user asks for a run (or picks a step that runs queries) and the workgroup and database are known, run it ([run-on-duckdb.md](references/run-on-duckdb.md)). Ask only for a missing workgroup or database.
- You MUST get a confirmation before these steps that start work:
  - `create_assessment`: a reply that names the workgroup ("assess my-wg"), after the start preview in [assessment.md](references/assessment.md) Phase 1.
  - `translate_query` with `mode` = `TRANSLATION_AND_VALIDATION`: a reply that names the workgroup ("validate on my-wg"), after the validation preview in [translate-and-validate.md](references/translate-and-validate.md). The reply covers exactly the queries listed in that preview.
  A request that names the workgroup before the preview ("assess my-wg") is not the confirmation: show the preview, stop, and wait for the later reply.
- You MUST run queries on Athena only through `translate_query` validation or `readiness.py run`. You MUST NOT call `start-query-execution` yourself. You MUST NOT run a statement that can change data or catalog objects: `readiness.py run` sends every statement that is not a read (`CREATE TABLE ... AS`, `INSERT`, `CREATE VIEW`, other DML and DDL) as plain `EXPLAIN` (never `EXPLAIN ANALYZE`, which it skips), as the migration agent's validation does.
- You MUST NOT change a workgroup's engine version, and MUST NOT call `aws athena update-work-group` or any other call that changes a workgroup.
- You MUST NOT call a translation, a query or a workgroup safe, correct, guaranteed or ready for production. A confidence level comes from a static translation, and a query that runs without errors on DuckDB can still return different data. Use the closing lines in [report-format.md](references/report-format.md) exactly as written.
- You MUST NOT create, delete or modify workgroups, IAM roles, policies, KMS keys or key policies, or VPC endpoints.
- You MUST NOT start a second assessment for a workgroup whose latest assessment is `STARTED`, `PROCESSING` or `COMPLETED`.
- You MUST NOT edit, rewrite or "fix" the user's SQL yourself. Pass it to `translate_query` byte for byte. For a folder of `.sql` files, run `readiness.py translate` ([workspace-readiness.md](references/workspace-readiness.md) Step W2), which sends each file's bytes unchanged, and each distinct content once, instead of calling `translate_query` once per file yourself. You MAY explain the `query_changes` the tool returned. You MUST NOT overwrite or change a user's file; write only new files, only in the output folder (or, for a single translation on request, next to the source as in [translate-and-validate.md](references/translate-and-validate.md) Step T4).
- You MUST NOT install, update or download the AWS CLI, Python, `uv`, `mcp-proxy-for-aws` or any other software; tell the user what is missing and stop.
- Every AWS call outside the four migration agent tools uses the AWS CLI with the user's own credentials, with the conventions in [cli-setup.md](references/cli-setup.md). The only calls that run queries are made by `readiness.py run`.
- The four migration agent tools, and `readiness.py translate`, sign with the AWS profile in the MCP configuration; the profile the user names applies only to AWS CLI calls and the other subcommands. Make the first migration agent call a read-only one, `manage_translations` with `operation` = `list` and `max_results` = 1, and compare its `account_id` with the account from `aws sts get-caller-identity`. If they differ, tell the user and stop before any other tool call. Pass that account to `readiness.py translate` as `--account`, so the script stops too if the accounts differ. In the admin workflow, if this call fails with "is not yet supported by the SQL MCP" (an account can have assessment turned on without translation and validation), say that the migration agent's account could not be compared, show the identity from `aws sts get-caller-identity`, and ask the user to confirm it in the same reply as the assessment preview; continue with `manage_assessments` only.

## Prerequisites

- An Athena engine version 3 workgroup, in a Region where the migration agent is available: US East (N. Virginia) `us-east-1`, US East (Ohio) `us-east-2`, US West (Oregon) `us-west-2`, Asia Pacific (Tokyo) `ap-northeast-1`, Europe (Ireland) `eu-west-1`. Translating `.sql` files needs no workgroup.
- For an assessment: a workgroup that does not use Athena managed query results.
- For validation: the **Athena migration agent** setting turned on for the workgroup ([translate-and-validate.md](references/translate-and-validate.md) Gotchas).
- For running queries on DuckDB: the same Athena engine version 3 workgroup, not set to enforce its workgroup configuration. Each query runs on DuckDB with Athena's query-level engine override, which is turned on per AWS account and needs an AWS CLI with the `EngineVersion` parameter ([cli-setup.md](references/cli-setup.md#engine-override-parameter)). No separate DuckDB workgroup is needed. Alternatively, two workgroups (one per engine) run each pass on its own engine with no override, so enforcement and the `EngineVersion` parameter do not matter ([run-on-duckdb.md](references/run-on-duckdb.md) Inputs).
- The migration agent MCP server connected ([mcp-configuration.md](references/mcp-configuration.md)).
- AWS CLI and Python 3.9 or later ([cli-setup.md](references/cli-setup.md)), and credentials with the permissions in [mcp-configuration.md](references/mcp-configuration.md#iam-permissions).
- Translation, validation and assessment are each turned on per AWS account. An account that is not enrolled gets a "not yet supported" message ([error-handling.md](references/error-handling.md)).

## References

| File | Used by | Contents |
|---|---|---|
| [assessment.md](references/assessment.md) | admin | Phases 0-4: preflight, start, status, explain with charts, pick queries by table |
| [workspace-readiness.md](references/workspace-readiness.md) | analyst | Inventory, translation per file, the report with charts, per-file outputs |
| [run-on-duckdb.md](references/run-on-duckdb.md) | admin, analyst | Running queries on DuckDB, timing, Athena engine version 3 vs DuckDB, the 3-case comparison |
| [translate-and-validate.md](references/translate-and-validate.md) | admin, analyst | Translation, validation with its attempts, past results, saving output |
| [report-format.md](references/report-format.md) | all | Plain labels, every reply format, closing lines |
| [mcp-configuration.md](references/mcp-configuration.md) | all | MCP client setup, IAM permissions, VPC endpoint, verification |
| [cli-setup.md](references/cli-setup.md) | all | AWS CLI and Python preflight, conventions, the helper script |
| [error-handling.md](references/error-handling.md) | all | Failures and resolutions |

## Troubleshooting

| Symptom | See |
|---|---|
| The four tools are missing, the MCP server fails to load | [mcp-configuration.md](references/mcp-configuration.md), [error-handling.md](references/error-handling.md) |
| "... is not yet supported by the SQL MCP." | [error-handling.md](references/error-handling.md) (account enrollment) |
| `create_assessment` returns `INVALID_INPUT` with an assessment ID | [assessment.md](references/assessment.md) Phase 0 step 5 |
| Validation returns the earlier translation and says to call again without `original_query_id` | [translate-and-validate.md](references/translate-and-validate.md) Step V1 |
| Validation returns "Validation only checks write statements with EXPLAIN ..." | [translate-and-validate.md](references/translate-and-validate.md) Step V4 |
| The script says the workgroup uses another engine, enforces its configuration, or the AWS CLI has no `EngineVersion` | [run-on-duckdb.md](references/run-on-duckdb.md) Inputs, [error-handling.md](references/error-handling.md) |
| `CONCURRENCY_LIMIT_EXCEEDED`, `THROTTLING` | [error-handling.md](references/error-handling.md) |
| An assessment or translation ID is not found | [error-handling.md](references/error-handling.md) (45-day retention) |
