# Readiness Assessment Workflow (admin)

Assess how an Athena engine version 3 workgroup's past queries translate to the DuckDB dialect. This is the workflow for a user with full access to the workgroup (an admin): the assessment reads the workgroup's query history. A user with only some of the queries, in local `.sql` files, uses [workspace-readiness.md](workspace-readiness.md) instead.

1. **Phase 0 — Preflight (read-only).** Check the workgroup, the account and any existing assessment.
2. **Phase 1 — Start (needs confirmation).** Show what the assessment will do, then call `create_assessment` after a reply that names the workgroup.
3. **Phase 2 — Status (read-only).** Read the assessment status when the user asks.
4. **Phase 3 — Explain (read-only).** Present a completed assessment with [report-format.md](report-format.md), with a pie chart of classifications, then offer the three next steps.
5. **Phase 4 — Pick queries (read-only).** Select assessed queries by table and classification, to run them on DuckDB ([run-on-duckdb.md](run-on-duckdb.md)) or validate them ([translate-and-validate.md](translate-and-validate.md)).

A readiness assessment evaluates up to 50,000 of the workgroup's most recent queries from the last 45 days (10,000 when no count is set), translates them to the DuckDB dialect, and classifies each one. It can take up to 30 minutes. It does not run the queries and does not change the workgroup. It writes a check object, one result file per query and its summary report to the S3 result location with the caller's credentials. Athena deletes assessment results 45 days after it creates them.

## Reference Documentation

- [report-format.md](report-format.md) -- Plain labels and the assessment report
- [run-on-duckdb.md](run-on-duckdb.md) -- Running selected queries on DuckDB
- [translate-and-validate.md](translate-and-validate.md) -- Validating selected queries
- [cli-setup.md](cli-setup.md) -- The helper script and the AWS CLI
- [mcp-configuration.md](mcp-configuration.md) -- Migration agent setup, IAM permissions
- [error-handling.md](error-handling.md) -- Failures and resolutions

## Workflow

### Phase 0: Preflight (read-only)

1. **MCP server**: Confirm that `create_assessment` and `manage_assessments` are in the tool list. If they are missing, stop and give the user the text in [mcp-configuration.md](mcp-configuration.md) "If the server is not connected". You MUST NOT produce a readiness verdict from the query text or general SQL knowledge.
2. **Credentials and scope**: Run `aws sts get-caller-identity --region <region> --no-cli-pager`. Take the workgroup, account and Region from the request; ask only for what is missing, in one question. If the Region is not one of the five supported Regions in [SKILL.md](../SKILL.md#prerequisites), say so and stop.
3. **AWS CLI**: Run the check in [cli-setup.md](cli-setup.md) once per session.
4. **Workgroup**: Read the workgroup with one projected call:

   ```bash
   aws athena get-work-group --work-group <workgroup> --region <region> --no-cli-pager --output json \
     --query "WorkGroup.{Name:Name,State:State,SelectedEngine:Configuration.EngineVersion.SelectedEngineVersion,EffectiveEngine:Configuration.EngineVersion.EffectiveEngineVersion,ManagedResults:Configuration.ManagedQueryResultsConfiguration.Enabled,Enforced:Configuration.EnforceWorkGroupConfiguration,OutputLocation:Configuration.ResultConfiguration.OutputLocation}"
   ```

   Stop with the reason, and make no tool call, when:
   - `EffectiveEngine` is not `Athena engine version 3`: "Only Athena engine version 3 workgroups can be assessed. `<workgroup>` uses `<EffectiveEngine>`."
   - `ManagedResults` is `true`: "`<workgroup>` uses Athena managed query results, so it cannot run a one-time assessment."
   - `State` is `DISABLED`: say the workgroup is disabled and stop.
5. **Existing assessment**: Call `manage_assessments` with `operation` = `list` and the workgroup filter. Use the most recent entry:

   | Latest assessment | Action |
   |---|---|
   | None | Continue to Phase 1 |
   | `FAILED` | Show its ID and message, then continue to Phase 1 |
   | `STARTED` or `PROCESSING` | Do not start another. Say an assessment is in progress, give its ID, and go to Phase 2 |
   | `COMPLETED` | Do not start another. Say the workgroup already has a completed assessment, give its ID, and go to Phase 3. Explain once that a new assessment can start only after the earlier one is `FAILED` |

**Constraints:**
- Phase 0 is read-only. You MUST NOT call `create_assessment` or any write call during Phase 0.
- If `get-work-group` returns `InvalidRequestException` (workgroup not found), report it verbatim and stop.
- If `manage_assessments` or `create_assessment` is denied for the caller, say so verbatim and offer the workspace workflow ([workspace-readiness.md](workspace-readiness.md)) for the user's own `.sql` files.

### Phase 1: Start (needs confirmation)

1. Resolve the inputs:
   - `max_queries`: the number the user gave (1 to 50,000), otherwise omit it (10,000).
   - `customer_s3_path`: the S3 URI or bucket name the user gave. If the user gave none, omit it: the workgroup's output location (`OutputLocation` from step 4) is used. If both are empty, ask for a location. The bucket must be owned by the caller's account.
   - `kms_arn`: only the key ARN the user gave. If it is an alias ARN (`:alias/`), say that the tool rejects alias ARNs and ask for the key ARN. If omitted, the workgroup's SSE_KMS key is used if it has one, otherwise an AWS managed key.
2. Show this preview, with the placeholders filled in, and nothing that changes it:

   > Ready to assess `<workgroup>` in `<account>` / `<region>`. Nothing has been changed so far.
   >
   > - **Queries:** up to `<max_queries or "10,000 (default)">` of the workgroup's most recent queries from the last 45 days. The queries are translated, not run.
   > - **Time:** up to 30 minutes.
   > - **Results:** written to `<customer_s3_path or the workgroup's OutputLocation>` with your credentials, `<"encrypted with <kms_arn>" or "encrypted with the workgroup's KMS key, or an AWS managed key if it has none">`. The assessment record expires after 45 days. The files in your bucket stay until you delete them.
   > - **One at a time:** `<workgroup>` can have only one assessment that is in progress or complete. You can start another only if this one fails.
   >
   > Reply "assess `<workgroup>`" to start.

3. After a reply that names the workgroup, call `create_assessment` with `workgroup` and the resolved optional inputs only.
4. Report the result in two lines:

   > Assessment `<assessment_id>` started for `<workgroup>` (status `STARTED`). It can take up to 30 minutes.
   > Ask me "check the assessment for `<workgroup>`" to see its status.

**Constraints:**
- You MUST show the preview before `create_assessment`, also when the request already named the workgroup, and then stop. Only a later reply that names the workgroup confirms it; the request that came before the preview never does. A workgroup can have only one assessment, so a wrong input cannot be redone.
- A reply that does not name the workgroup ("yes", "go", "start it") is not a confirmation: repeat the last line of the preview.
- You MUST assess one workgroup per confirmation. For several workgroups, run Phase 0 for each and show one preview per workgroup.
- You MUST NOT retry `create_assessment` after `INVALID_INPUT`. Read the message: if it carries an assessment ID, go to Phase 0 step 5 with that ID.

### Phase 2: Status (read-only)

Call `manage_assessments` with `operation` = `get` and the assessment ID. Report one line:

| Status | Line |
|---|---|
| `STARTED` or `PROCESSING` | "The assessment of `<workgroup>` is in progress (`<status>`, `<progress.processed>` of `<progress.total>` queries). It can take up to 30 minutes from the start." |
| `COMPLETED` | Go to Phase 3 |
| `FAILED` | "The assessment of `<workgroup>` failed: `<message, verbatim>`." Then the matching row in [error-handling.md](error-handling.md), and the offer to start a new one (Phase 1) |

**Constraints:**
- You MUST NOT wait, sleep or poll in a loop. Read the status once per user request.

### Phase 3: Explain (read-only)

For a `COMPLETED` assessment, `manage_assessments` `get` returns `queries_assessed`, `confidence_breakdown`, `top_query_changes` and `summary_report_path`. Do not show `top_query_changes` (query patterns): the report has no pattern list or chart.

1. Draw the chart. Use the output folder `duckdb-readiness-<workgroup>` in the current directory (the script creates it):

   ```bash
   python3 <skill-dir>/scripts/readiness.py report --summary-report <summary_report_path> \
     --out duckdb-readiness-<workgroup> --region <region> [--profile <profile>]
   ```

   The script reads the summary report from S3 and writes `assessment-<id>.html` (a pie chart of the classifications, in SVG) and `assessment-<id>.md` (the same as a Mermaid pie chart). It prints the Mermaid pie block, a text line with counts and percents, and the `NEXT STEPS` block. If the script fails, say so in one line and continue without the chart.
2. Present the assessment report in [report-format.md](report-format.md) "Assessment Report", exactly in that order and wording, with the two chart paths and the next steps before the closing line.
3. Offer the next steps the script printed, in this order, as choices, without recommending one. A step with 0 queries is not printed: do not offer it. Each step starts with Phase 4 for one table the user names. `select` then prints that step's own `NEXT STEPS` with the selection folder filled in; follow them exactly as printed (see the table). Run them straight through, without a `--dry-run` preview or a separate confirmation: read queries run as they are, other statements run as plain `EXPLAIN` only. The one question: when a selection has more than 100 queries, ask once how many to run ([run-on-duckdb.md](run-on-duckdb.md) Step R1, "How many to run").

   | # | Label (user voice) | Queries | Read | Run, in order |
   |---|---|---|---|---|
   | 1 | Compare no-translation files on both engines | No translation needed | Phase 4, then [run-on-duckdb.md](run-on-duckdb.md) Steps R1 to R3 | `readiness.py select ... --table <table> --classification NO_TRANSLATION_NEEDED`; then a) `readiness.py run --selection <selection folder> --classification NO_TRANSLATION_NEEDED --workgroup <workgroup> --engine "DuckDB" --out duckdb-readiness-<workgroup> --region <region> --label duckdb-ntn`; b) the same with `--engine "Athena engine version 3" --label v3-ntn`; c) `readiness.py compare --v3-run v3-ntn --duckdb-run duckdb-ntn --out duckdb-readiness-<workgroup>` |
   | 2 | Verify translated files on DuckDB | Translated | Phase 4, then [run-on-duckdb.md](run-on-duckdb.md) "Compare engines" (cases 1 and 3) | `readiness.py select ... --table <table> --classification TRANSLATED_TO_TARGET_DIALECT`; then a) `readiness.py run --selection <selection folder> --classification TRANSLATED_TO_TARGET_DIALECT --workgroup <workgroup> --engine "Athena engine version 3" --out duckdb-readiness-<workgroup> --region <region> --label v3-translated`; b) the same with `--translated --engine "DuckDB" --label duckdb-translated`; c) `readiness.py compare --v3-run v3-translated --translated-run duckdb-translated --out duckdb-readiness-<workgroup>` |
   | 3 | Explain the Needs review files | Needs review | Phase 4 | `readiness.py select ... --table <table> --classification TRANSLATION_NEEDS_REVIEW`; then `readiness.py reasons --selection <selection folder>`. It runs no query. Show its table as printed: the query changes from each query's assessment result, grouped, with the query execution IDs. Say that these queries need a person to decide how to change them |

**Constraints:**
- You MUST NOT add your own verdict ("ready", "safe to switch", a percentage threshold). Present the counts only.
- If the user asks whether to switch the workgroup to DuckDB, say the decision is theirs and that this skill does not change the engine version; they change it in Athena when ready.
- You MUST NOT print the full summary report. Give its S3 location; read other parts only if the user asks, and show only the part they asked about.

### Phase 4: Pick queries by table and classification (read-only)

For a request such as "pick the queries that use table `<table>` and need no translation", or "... that require translation":

| The user asks for queries that | `--classification` |
|---|---|
| need no translation | `NO_TRANSLATION_NEEDED` |
| require translation, were translated | `TRANSLATED_TO_TARGET_DIALECT` |
| need review | `TRANSLATION_NEEDS_REVIEW` |

```bash
python3 <skill-dir>/scripts/readiness.py select --summary-report <summary_report_path> \
  --table <table> --classification <value> --out duckdb-readiness-<workgroup> --region <region> [--profile <profile>]
```

The script downloads the assessment's per-query results (the `results/` folder next to `summary_report.json`) into the output folder once, keeps the queries whose SQL references the table (by name, with or without database and catalog, outside comments and string literals) and whose classification matches, reads each query's database, and the data it scanned and its engine time when it ran, with `aws athena batch-get-query-execution`, and writes a new folder `selection-<table>-<classification>` with one `<query execution id>.sql` per query (and `<id>.duckdb.sql` with the assessment's translation for translated queries) and `selection.json`. It prints the selected queries in a table.

- If nothing matches, the script lists table names from the assessed queries that contain the words the user gave. If exactly one name is listed (for example the user said "low risk table" and the queries use `low_risk_table`), run `select` again with that name and say which name you used. If several are listed, ask which one.
- Show the printed table and the count in your reply (the user may not see command output), then go on with the user's request: for a step picked in Phase 3, run the commands of the `NEXT STEPS` block that `select` prints, in order; to validate the queries instead, use [translate-and-validate.md](translate-and-validate.md) "Validate queries from a selection".
- A query matches a table when the table is named where a statement reads or writes it: every item of a `FROM` list (comma joins included), `JOIN`, `INSERT INTO`, `UPDATE`, `MERGE INTO ... USING`, `DELETE FROM`, and `CREATE` / `ALTER` / `DROP TABLE` or `VIEW`. A column, an alias or a `WITH` name of the same name does not count. With `db.table`, the database must match too. A query that reads the table only through a view does not match: say so in one line.

## Argument Routing

These conditions are additive:

- **No args**: ask for the workgroup and Region (and the profile if no default credentials)
- **Workgroup given**: skip the workgroup prompt
- **Region or profile given**: skip that prompt
- **Query count given**: use it as `max_queries` after checking it is 1 to 50,000

## Gotchas

- `create_assessment` returns `STARTED` right away; the result is not ready in the same call.
- The `list` status filter accepts `STARTED`, `COMPLETED` and `FAILED`. `PROCESSING` can appear in results but is not a filter value.
- Failed queries in the workgroup's history are excluded from the assessment (`excluded_not_succeeded`).
- `confidence_breakdown` names the needs-review count `translation_needs_review`; older assessments name it `translation_needs_human_review`. Treat both as "Needs review".
- An assessment includes every successful query in the history, including statements that change data (for example `INSERT`). The run workflow never runs those directly.
- The assessment record expires 45 days after it is created, so a "not found" ID may be older than that. Its files in the S3 location stay until the user deletes them.

## Security Considerations

- **Read-only until confirmed.** Phase 0, 2, 3 and 4 read the workgroup, the assessments and the assessment's S3 results only. `create_assessment` starts only after the named reply.
- **Results stay in the user's account.** The summary report and per-query results are in the user's own S3 location; Phase 4 copies the per-query results into the local output folder.
- **Queries may contain sensitive values.** Example queries in `top_query_changes` and the per-query results come from the user's history. Show them only to the user; they are written only to the output folder.
- **No secrets in configuration.** The MCP configuration signs with SigV4 through the AWS credential chain; never put access keys in it.
