# Translate and Validate Workflow

Translate queries from the Athena engine version 3 dialect to the DuckDB dialect, and validate queries on both engines:

1. **Translate (no query runs).** `translate_query` with `mode` = `TRANSLATION` returns the translated SQL, a confidence level and the changes. It translates statically and does not run the query.
2. **Validate (needs confirmation, runs the query).** `translate_query` with `mode` = `TRANSLATION_AND_VALIDATION` translates the query, runs the original on Athena engine version 3 and the translation on DuckDB, and compares the results. A failed attempt is retried with an adjusted query, up to three attempts; each attempt is reported.
3. **Past results (read-only).** `manage_translations` lists past translations and gets one translation's details.

For a folder of `.sql` files, use [workspace-readiness.md](workspace-readiness.md): it translates every file and keeps the results by file name. Athena deletes translation results 45 days after it creates them.

## Reference Documentation

- [report-format.md](report-format.md) -- Plain labels and the translation and validation replies
- [run-on-duckdb.md](run-on-duckdb.md) -- The 3-case comparison after a validation
- [cli-setup.md](cli-setup.md) -- AWS CLI preflight, conventions and the helper script
- [mcp-configuration.md](mcp-configuration.md) -- Migration agent setup, IAM permissions
- [error-handling.md](error-handling.md) -- Failures and resolutions

## Preflight

1. Confirm that `translate_query` and `manage_translations` are in the tool list. If they are missing, stop and give the user the text in [mcp-configuration.md](mcp-configuration.md) "If the server is not connected". You MUST NOT translate a query yourself from general SQL knowledge.
2. For validation, or when the query comes from a saved query or a past execution, run `aws sts get-caller-identity --region <region> --no-cli-pager` and the check in [cli-setup.md](cli-setup.md) once per session.

## Translate

### Step T1: Get the query text

| Source | How |
|---|---|
| Pasted in the conversation | Use it as given |
| A local file the user names | Read the file. One file is one query unless the user says it holds several statements; then ask how they are separated |
| A folder of `.sql` files | Use [workspace-readiness.md](workspace-readiness.md) |
| A saved (named) query | `aws athena get-named-query --named-query-id <id> --region <region> --no-cli-pager --query "NamedQuery.{Name:Name,Database:Database,WorkGroup:WorkGroup,QueryString:QueryString}"`. To find the ID: `aws athena list-named-queries --work-group <workgroup> --region <region> --no-cli-pager` |
| A past execution | First check for an existing result: `manage_translations` `get` with `source_query_execution_id`. If none, read the text with `aws athena get-query-execution --query-execution-id <id> --region <region> --no-cli-pager --query "QueryExecution.{Query:Query,Workgroup:WorkGroup,Database:QueryExecutionContext.Database,Catalog:QueryExecutionContext.Catalog,Engine:EngineVersion.EffectiveEngineVersion}"` |

Check each query before calling the tool:
- Empty: say so and skip it.
- Larger than 100,000 bytes: say the tool's limit is 100,000 bytes and skip it.
- From a past execution whose `Engine` is not `Athena engine version 3`: say the source dialect is Athena engine version 3 only and skip it.

### Step T2: Translate

Call `translate_query` once per query with:
- `source_query`: the query text, byte for byte;
- `mode`: `TRANSLATION`;
- `kms_arn`: only a key ARN the user gave (never an alias ARN);
- `source_dialect` and `target_dialect`: omit them (defaults `AthenaV3` and `DuckDB`, the only supported values).

The response has `compatibility_id`, `target_query`, `query_changes`, `translation_status`, `confidence`, `summary`, `mode` and timestamps. `confidence` is one of `NO_TRANSLATION_NEEDED`, `TRANSLATED_TO_TARGET_DIALECT` or `TRANSLATION_NEEDS_REVIEW`. For a query that needs review, `summary` says why (for example "... no translation was produced. Details: TRANSLATION_REFUSED: CAST to VARCHAR needs its source type proven by a literal, a cast or the source schema").

**Constraints:**
- You MUST NOT change the query before sending it: no reformatting, no added `LIMIT`, no removed comments.
- For more than 3 queries, save each query as its own `.sql` file in a new output folder (one query per file, unchanged) and run `python3 <skill-dir>/scripts/readiness.py translate --out <output folder> --files <file> ...`, as in [workspace-readiness.md](workspace-readiness.md) Step W2, instead of calling the tool yourself. It sends many calls at a time and writes `translations/batch-<NNN>.jsonl`.
- One failed call MUST NOT stop the batch. Record the error and continue. When you call the tool yourself, retry a query at most once, and only after `CONCURRENCY_LIMIT_EXCEEDED` or `THROTTLING` ([error-handling.md](error-handling.md)); the script retries up to 5 times with backoff.

### Step T3: Present

- One query: the single-translation reply in [report-format.md](report-format.md).
- Several queries: the batch table in [report-format.md](report-format.md), then the per-query replies only on "details" or for a named query.

### Step T4: Save output (only on request)

Write translated SQL to a file only when the user asks. Write a new file next to the source, named `<source name>.duckdb.sql` (or a name the user gives); never overwrite the source or an existing file. Write only `target_query`, unchanged. Report each path written. For a folder, [workspace-readiness.md](workspace-readiness.md) writes these files itself.

## Validate

### Step V1: Inputs

| Input | Source |
|---|---|
| The query | Step T1, a workspace output folder ([workspace-readiness.md](workspace-readiness.md)), or a selection from an assessment ([assessment.md](assessment.md) Phase 4) |
| Workgroup | An Athena engine version 3 workgroup the user names. Check it with the `get-work-group` read in [assessment.md](assessment.md) Phase 0 step 4: `EffectiveEngine` must be `Athena engine version 3` |
| Database and catalog | From the user, the named query, the past execution, or the selection (`selection.json` has each query's database) |
| S3 result location | Only from the user (an `s3://` URI in a bucket owned by the account). Otherwise omit it and the workgroup's output location is used |
| Source query ID | Only for a past execution that was never translated (see below) |
| DuckDB workgroup | Required when the Athena engine version 3 workgroup enforces its configuration (`Enforced` is `true` in the same read). New workgroups enforce it by default. Then ask the user for a workgroup whose `EffectiveEngineVersion` is `DuckDB`; otherwise omit it |

Pass the inputs as follows:

| Input | Parameter |
|---|---|
| Athena engine version 3 workgroup | `config.athena_v3_workgroup` |
| Database, catalog | `config.database`, `config.catalog` |
| Source query ID | `config.original_query_id` |
| S3 result location | `config.result_location_path` |
| Dedicated DuckDB workgroup | `target_workgroup` (only when required, above) |

You MUST NOT pass the Athena engine version 3 workgroup as `target_workgroup`: that parameter is for a dedicated DuckDB workgroup.

**Already translated executions.** When `config.original_query_id` names an execution that was already translated (for example by an assessment, which translates every assessed execution), the tool returns that earlier translation instead of validating, and its `summary` says to call again without `original_query_id`. So for a query from an assessment, or any execution that `manage_translations` `get` with `source_query_execution_id` finds:
- do not pass `config.original_query_id`;
- pass the query text as `source_query`, and `config.athena_v3_workgroup` with the database and catalog: the tool runs the original query on that workgroup again, and that new execution is the baseline for the comparison.

### Step V2: Preview (needs confirmation)

Classify the statement by its first keyword, after comments, any leading `EXPLAIN [ANALYZE]` and any leading `(`:
- A statement that can change data or catalog objects: DML (`INSERT`, `UPDATE`, `DELETE`, `MERGE`), DDL (`CREATE`, `ALTER`, `DROP` and similar, plus `GRANT`, `REVOKE`, `COMMENT`, `REFRESH`), `EXECUTE`, `PREPARE`, `DEALLOCATE`, `CALL`, `LOAD`, `EXPORT`, `IMPORT`, and a `WITH` whose statement contains `INSERT`, `UPDATE`, `DELETE` or `MERGE`.
- Anything else is a read query that runs as-is: `SELECT`, a `WITH` that only reads, `SHOW`, `DESCRIBE`, and session statements such as `USE` or `SET`.

For workspace files and selections, the statement type is already in the inventory or the selection table.

If you cannot tell, say so in the preview and show both bullet texts below.

Show this preview, with the placeholders filled in:

> Ready to validate `<query name or first line>` on `<workgroup>` (`<account>` / `<region>`).
>
> - `<For a read query:>` The original query runs on Athena engine version 3 and the translated query runs on DuckDB, with your credentials. Athena compares the row count and schema of the two results and runs data-quality checks. If the translated query fails, up to three attempts are made, adjusting the query after each failed attempt.
> - `<For any other statement:>` This statement can change data or catalog objects, so it runs only as EXPLAIN on both engines. Athena checks the syntax and the query plan; it does not compare row count, column count, column names or column data types.
> - Validation never changes your data.
> - These queries run in your workgroup `<workgroup>`, so normal Athena charges apply.
>
> Reply "validate on `<workgroup>`" to run it.

For several queries, list each one with its statement type in one preview (a table: query, type, what runs); the reply covers exactly that list.

**Constraints:**
- You MUST show the preview and wait for a later reply that names the workgroup. "Yes", "go" or "validate it" without the workgroup is not a confirmation: repeat the last line of the preview.
- The confirmation covers only the queries in the preview. A query added later needs a new preview.
- Say that validation runs the original query on Athena engine version 3 and the translation on DuckDB in the user's workgroup, so normal Athena charges apply (the preview's charges line). You MUST NOT give a price or call it free.

### Step V3: Run and read the final result

1. Call `translate_query` with `mode` = `TRANSLATION_AND_VALIDATION` and the inputs from Step V1, one query per call. Each call returns once the validation has started (`translation_status` `IN_PROGRESS`), with a `compatibility_id`. For two or more queries that are files (workspace files or a selection), run the script instead of calling the tool yourself; it covers steps 1 to 4:

   ```bash
   python3 <skill-dir>/scripts/readiness.py translate --mode TRANSLATION_AND_VALIDATION --out <output folder> \
     --workgroup <engine version 3 workgroup> [--database <db>] [--catalog <catalog>] [--target-workgroup <DuckDB workgroup>] \
     (--from-report <output folder> --classification TRANSLATED_TO_TARGET_DIALECT [--only <file> ...] | --selection <selection folder> | --files <file> ...)
   ```

   It runs at most 5 validations at a time (a validation counts from its start until its result is final, and the next one starts only then), reads each result with `manage_translations` `get` until it is no longer `IN_PROGRESS` (waits of 5 s doubling to 60 s, at most 30 minutes), and writes one line per query to `validations/batch-<NNN>.jsonl`. A query still running at 30 minutes is written with `"still_in_progress": true` and listed in a `STILL IN PROGRESS` line. Running it again on the same output folder reads those again instead of starting new validations. The `--only` or `--files` list MUST be exactly the queries in the confirmed preview.
2. The `confidence` in this response can change when validation finishes. Read the final result with `manage_translations` `operation` = `get` and the `compatibility_id`.
3. If `validation_status` is `IN_PROGRESS`, say validation is still running and give the `compatibility_id`s. Read them again only when the user asks; you do not poll in a loop yourself (the script's bounded wait in step 1 is the only polling).
4. For two or more queries, or whenever the user asks for the attempts or a comparison, the results must be in `<output folder>/validations/batch-<NNN>.jsonl` (the script in step 1 writes them; when you called the tool yourself, append one JSON line per `get` response: `{"file": "<query name>", ...the response fields, copied without changes...}`). Use the file path for workspace files and the query execution ID for a selection. Then:

   ```bash
   python3 <skill-dir>/scripts/readiness.py validations --out <output folder>
   ```

   It prints a summary table and, per query, the table of attempts (attempt, status, target query execution, error) and the data-quality checks, and writes `validations-<time>.md` and `cases-<time>.json` (the Athena engine version 3 baseline and translated executions, for the 3-case comparison in [run-on-duckdb.md](run-on-duckdb.md)).
5. Present it with the validation reply in [report-format.md](report-format.md).
6. Offer the 3-case comparison ([run-on-duckdb.md](run-on-duckdb.md) "Compare engines") for the validated read queries: it adds a run of the original query, not translated, on DuckDB. On a yes, follow "Compare engines" steps 1 to 3: the case 2 run with `readiness.py run ... --engine "DuckDB"` (Step R1, no `--dry-run`, so the queries run), then add each query's execution ID from that run's JSON (`id`) as `"duckdb"` to its entry in the cases file, writing a new file, then `readiness.py compare --out <output folder> --region <region> --cases <new cases file>`. `readiness.py validations` prints these under `NEXT STEPS`.

### Validate queries from a selection or a workspace

- **Selection** (admin, [assessment.md](assessment.md) Phase 4): for each query in `selection.json`, read `<id>.sql` and pass it as `source_query`, with `config.athena_v3_workgroup` = the assessed workgroup and `config.database` (and `config.catalog`) from the selection. Do not pass `config.original_query_id` (see "Already translated executions").
- **Workspace** (analyst, [workspace-readiness.md](workspace-readiness.md)): for each translated file, pass the file content as `source_query`. Ask the user for the Athena engine version 3 workgroup and the database once for all files.
- By default validate the queries classified "Translated". Queries that need review are validated only when the user asks; a query refused with no candidate translation stays refused.

### Step V4: A write statement that Athena engine version 3 cannot EXPLAIN

If the tool returns `INVALID_INPUT` with "Validation only checks write statements with EXPLAIN, and Athena V3 rejected the EXPLAIN for this statement ... Nothing was run.", tell the user nothing was run and offer two options:

> 1. **Validate against an earlier run.** Give me the query execution ID of an earlier Athena engine version 3 run of this statement, and I'll pass it as `config.original_query_id`. The tables it references must still exist.
> 2. **Translate only.** I'll translate the statement without running anything.

## Past Results (read-only)

- `manage_translations` `operation` = `list`: returns translation IDs only (`compatibility_id`, newest first), optionally filtered by `workgroup` or `original_query_id`. Page with `max_results` and `next_token`; say when `has_more` is true. For the result of each one, call `get`. For more than 10 IDs, ask which ones to open instead of calling `get` for all of them.
- `manage_translations` `operation` = `get`: pass either `compatibility_id` or `source_query_execution_id`, never both. Present with the validation reply (or the single-translation reply when there was no validation).
- For an executed query that Athena translated, `aws athena get-query-execution` also returns a `CompatibilityResult` object with the translated query, its status, its confidence and the execution IDs of the source and translated queries.

## Gotchas

- Validating with this skill needs the **Athena migration agent** setting turned on for the Athena engine version 3 workgroup (Athena console: **Workgroups** > the workgroup > **Edit** > **Athena migration agent** > **Turn on**). Assessment and translation work with it off. This skill does not change workgroup settings: if validation needs the setting, tell the user to turn it on.
- `TRANSLATION` mode does not run anything and does not need a workgroup. Validation mode without `config.athena_v3_workgroup` returns `INVALID_INPUT`, unless both `target_workgroup` and `config.original_query_id` are given.
- While validation runs, `manage_translations` `get` shows `confidence` as `N/A` and `validation_status` as `IN_PROGRESS`, also while a failed attempt is being retried; `validation_attempts` shows each attempt's own status.
- The confidence comes from a static translation. Even `NO_TRANSLATION_NEEDED` does not confirm that the query returns the same data on DuckDB.
- `target_query` is empty when the translation itself failed, and when a query that needs review was refused ("no translation was produced"). A query that needs review can also come with a candidate `target_query`: show it labeled "needs review". After a failed validation, `translation_status` is `FAILED` but `target_query` can still hold the translation: show it with `error_message`, and say it was not validated.
- For a query that needs no translation, `target_query` is the same query reformatted (whitespace, `--` comments written as `/* */`).
- The confidence can change during validation, for example from `NO_TRANSLATION_NEEDED` to `TRANSLATION_NEEDS_REVIEW` when validation fails. Always report the value from `manage_translations` `get`. Older records can show `TRANSLATION_NEEDS_HUMAN_REVIEW`: the same as `TRANSLATION_NEEDS_REVIEW`.
- A query with the same structure as one validated before can reuse that validation: `validation_status` is `SKIPPED`, `validation_attempts` is empty, and `query_changes` says "This query has the same structure as the previously validated query `<id>` ... This query was not validated separately."
- A `kms_arn` must be a key ARN; alias ARNs are rejected.
- A result older than 45 days is deleted; a "not found" ID may be older than that.

## Security Considerations

- **Validation runs with the user's credentials.** The migration agent calls Athena as the caller, and CloudTrail records the migration agent calls with event source `sagemaker-unified-studio-mcp.amazonaws.com`, and the Athena calls a validation makes, such as `StartQueryExecution`, with `invokedBy` = `<region>.dataprocessing-mcp.amazonaws.com`. Validation needs the caller's own Athena permissions on the workgroup.
- **Validation never changes data.** Statements that can change data or catalog objects run only as EXPLAIN.
- **Stored translations.** The service stores the source query, the translated query and the changes for 45 days, encrypted with an AWS managed key or the key passed as `kms_arn`.
- **Query results.** A validation result preview can contain rows from the user's tables. Show it only to the user; write it only to the output folder.
