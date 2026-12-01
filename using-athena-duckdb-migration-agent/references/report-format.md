# Report Format

Every reply uses plain labels, not raw enum values, and ends with the closing line for its type. Raw values appear only in `details` or when the user asks for them. Tables printed by `scripts/readiness.py` already use these labels: copy them into your reply as printed (the user may not see command output), shortened only where a format below says so.

## Plain Labels

### Confidence

| Tool value | Label | Meaning |
|---|---|---|
| `NO_TRANSLATION_NEEDED` | No translation needed | The query text is valid for DuckDB without changes |
| `TRANSLATED_TO_TARGET_DIALECT` | Translated | Athena translated the query to the DuckDB dialect |
| `TRANSLATION_NEEDS_REVIEW` (older records: `TRANSLATION_NEEDS_HUMAN_REVIEW`) | Needs review | The query needs a person to review it; a candidate translation may be included |

### Translation status

| Tool value | Label |
|---|---|
| `COMPLETED` | Translation finished |
| `IN_PROGRESS` | Still running |
| `FAILED` | Failed |

An unknown value is shown as the raw value. A `FAILED` translation in `TRANSLATION` mode has no translated SQL. After a failed validation, `target_query` can still hold a translation that was not validated (see the validation reply).

## Closing Lines

Use these exactly as written, with nothing after them about what they are based on or whether they are a guarantee:

- **Translation:** "This is a static translation. It does not confirm that the translated query returns the same data. Review it and test it before you use it in production."
- **Needs review:** "This query needs a person to review it before it can run on DuckDB." For several files or queries: "The files labeled Needs review need a person to review them before they can run on DuckDB."
- **Validation:** "Validation compared the two engines' results for this run only. Review the translated query and test it before you use it in production."
- **Write-statement validation:** "This statement was checked with EXPLAIN only: syntax and query plan, not row count, column count, column names or column data types."
- **Assessment:** "These results come from a static translation of past queries. They do not confirm that a translated query returns the same data. Validate the queries you rely on before you move the workgroup to DuckDB."
- **Direct run:** "A query that ran without errors on DuckDB can still return different data than on Athena engine version 3. Compare or validate the queries you rely on before you move them to DuckDB."
- **Comparison:** "This comparison covers these runs only. Review the differences and validate the queries you rely on before you move them to DuckDB."

## Assessment Report

From `manage_assessments` `get` on a `COMPLETED` assessment, and the output of `readiness.py report --summary-report`:

```text
DuckDB readiness for my-v3-workgroup (assessment aa-1a2b3c4d-...): 9,812 queries assessed

| Result                | Queries | Share |
|-----------------------|---------|-------|
| No translation needed | 6,140   | 63%   |
| Translated            | 3,201   | 33%   |
| Needs review          | 471     | 5%    |

<the Mermaid pie block and the "Classification: ..." line printed by the script>

Charts: <path>/assessment-<id>.html (pie chart of classifications; open it in a browser), <path>/assessment-<id>.md
Full report: s3://amzn-s3-demo-bucket/<path>/

Next, I can:
1. Compare no-translation files on both engines (6,140 queries)
2. Verify translated files on DuckDB (3,201 queries)
3. Explain the Needs review files (471 queries)

These results come from a static translation of past queries. They do not confirm that a translated query returns the same data. Validate the queries you rely on before you move the workgroup to DuckDB.
```

- The heading gives the workgroup, the assessment ID and `queries_assessed`.
- The table has one row per classification, in this order: `no_translation_needed`, `translated_to_target_dialect`, `translation_needs_review` (or `translation_needs_human_review`), with the labels above. Share is the count divided by `queries_assessed`, rounded to a whole percent. Keep a row with 0 queries.
- The pie chart: the Mermaid block and the text line exactly as printed.
- Do not show query patterns (`top_query_changes`), in a list, a table or a chart.
- Full report: `summary_report_path`, verbatim.
- Next steps: the steps in the NEXT STEPS block the script prints, in that order, with their labels; a step with 0 queries is left out. See [assessment.md](assessment.md) Phase 3.
- No verdict, no recommendation to move the workgroup, no "ready" or "safe".

## Workspace Report

From `readiness.py report --out <output folder>` ([workspace-readiness.md](workspace-readiness.md)). Show, in this order:

1. The heading line and the counts table as printed (Result / Files / Share; rows for No translation needed, Translated and Needs review, plus Translation failed, Not sent, Skipped or Not translated yet when they are not 0). **Not sent** means the run stopped before the file was sent (for example the credentials expired); it is not a failure, and running the same command again sends it.
2. "Classification (pie chart):" and the Mermaid pie block exactly as printed (one slice per class with a count above 0, each class in a fixed color), then the plain-text line as printed (`Classification: No translation needed 50 (50%), Translated 40 (40%), Needs review 10 (10%)`) so the counts and percents are readable where Mermaid does not render. Do not draw a bar chart for the classification.
3. "Statement types:" and the table as printed: `Statement type | Files | No translation needed | Translated | Needs review | When run on Athena`, one row per type found (SELECT, CREATE TABLE AS, INSERT, CREATE VIEW, UPDATE / DELETE / MERGE, CREATE TABLE, Other DDL, SHOW / DESCRIBE, EXPLAIN, Session, Other). The last column says what a run does with them: SELECT and SHOW / DESCRIBE run as they are; everything else (CREATE TABLE AS, INSERT, CREATE VIEW and the rest) is EXPLAIN only, as in validation.
4. The file table as printed: `File name | Classification | Source query | Target query | Query changes`. Each SQL cell is the query on one line, shortened; a file that needs no translation shows "(same as source)", and a file that needs review or has no translated SQL shows "—". Query changes are the tool's changes (for a file that needs review, the reason when there are none). With more than 30 files, show the first 30 rows and say where the full table is (`readiness.md`, `readiness.html`, `readiness.csv`, with the full SQL).
5. The paths: `readiness.html` (the classification pie chart, the full SQL and the next steps; open it in a browser), `readiness.md`, `readiness.csv`, and `files/`, where each source file has a `.result.json` and, when translated, a `.duckdb.sql` with the same name.
6. "Next, I can:" and the steps of the NEXT STEPS block as a numbered list, in the printed order, one line each: the label and its count (for example "1. Compare no-translation files on both engines (50 files)"). Do not show the commands. A step with 0 files is not printed, so do not add it. Offer the labels as choices ([workspace-readiness.md](workspace-readiness.md) Step W4).
7. The translation closing line. If any file needs review, the needs-review closing line before it.

Do not show query patterns, in a list, a table or a chart.

## Single-Translation Reply

```text
<query name or first line>: Translated (confidence TRANSLATED_TO_TARGET_DIALECT)
Translation ID: t-1a2b3c4d-...

Changes:
- <query_changes[0]>
- <query_changes[1]>

Translated query:
<target_query, in a sql code block>

This is a static translation. It does not confirm that the translated query returns the same data. Review it and test it before you use it in production.
```

- `NO_TRANSLATION_NEEDED`: say "No translation needed", show no changes list, and still show the query and the translation closing line.
- `TRANSLATION_NEEDS_REVIEW`: show the label, the reason (`summary`, verbatim), the changes and the candidate translated query if one is returned (labeled "Candidate translation (needs review)"), then the needs-review closing line, then the translation closing line.
- `FAILED`: "Translation failed: no translated SQL was produced." Show the tool's message verbatim if there is one. Offer nothing else.
- `query_changes` entries verbatim, in order.

## Batch Table

For several queries pasted or named one by one (a folder uses the workspace report), or several translations read with `manage_translations` `get` (`list` returns only IDs):

```text
Translated 12 queries: 7 no translation needed, 4 translated, 1 needs review.

| Query                | Result                | Translation ID |
|----------------------|-----------------------|----------------|
| daily_orders.sql     | No translation needed | t-...          |
| sessions_by_country  | Translated            | t-...          |
| refunds_q3.sql       | Needs review          | t-...          |
| big_join.sql         | Failed: <short error> | —              |

Say "details" (or a query name) for the changes and the translated SQL.
This is a static translation. It does not confirm that the translated query returns the same data. Review it and test it before you use it in production.
```

- The count line names each non-empty group and the failures. Leave out groups with no queries.
- A skipped query (empty, over 100,000 bytes, not Athena engine version 3) is a row with `Skipped: <reason>`.
- Rows follow the order the queries were given.

## Run Reply

From `readiness.py run` ([run-on-duckdb.md](run-on-duckdb.md)):

```text
Ran 40 queries on my-duckdb-wg (DuckDB): 38 succeeded, 2 failed, 1 skipped. Wall time 41 s.

| # | Query | Status | Engine time (ms) | Total time (ms) | Data scanned | Rows | Error or reason |
|---|-------|--------|------------------|-----------------|--------------|------|-----------------|
...

Results: <output folder>/runs/<label>-<time>.json and .md
A query that ran without errors on DuckDB can still return different data than on Athena engine version 3. Compare or validate the queries you rely on before you move them to DuckDB.
```

- Show the table as printed, every row; when more than 200 queries ran, the screen shows the first 200, so show those and point to the run's `.md` file for the rest. `Rows` ends with `+` when the result has more rows than were read.
- For a sample, start with the `SAMPLE:` line as printed ("<N> of <M> queries. They cover ..."), so the user knows the results are for a sample, not every query.
- Errors verbatim. A statement that is not a read shows "(EXPLAIN only)" in its status: it was planned, not run, nothing was created or written, and its rows are the query plan. This includes `CREATE TABLE ... AS`, `INSERT INTO ... SELECT` and `CREATE VIEW ... AS`.
- After a DuckDB run, follow Step R3 in [run-on-duckdb.md](run-on-duckdb.md) before the closing line.

## Comparison Reply

From `readiness.py compare`:

```text
<the summary table as printed: Query | 1. Athena engine version 3 baseline | 2. DuckDB, not translated | 3. DuckDB, translated>

Details and the first rows of each result: <output folder>/comparisons/compare-<time>.md
This comparison covers these runs only. Review the differences and validate the queries you rely on before you move them to DuckDB.
```

- Each cell shows the status, the rows returned, the engine time, and for cases 2 and 3 whether the result has the same shape as the Athena engine version 3 baseline (both ran, column count, column names, row count, the checks validation makes). Values are not compared: do not call two results the same data; show the first rows.
- For one or two queries, also show each case's first rows from the comparison file.
- Name every "No" in one plain sentence each, for example "`reports/half_quantity.sql` returns 9 rows on DuckDB without translation and 8 on Athena engine version 3." No verdict beyond what was compared.
- When comparing times, say they come from one run of each query.

## Validation Reply

From `manage_translations` `get` after validation (for several queries, from `readiness.py validations`):

```text
Validation of <query name or first line> on my-v3-workgroup: <validation status, verbatim>
Confidence: <label> (final, after validation)
Translation ID: t-...  Athena engine version 3 baseline execution: <source_query_execution_id>

Attempts:
| Attempt | Status | Target query execution | Error |
|---------|--------|------------------------|-------|
| 1       | FAILED | <id>                   | <error_message, verbatim> |
| 2       | SUCCEEDED | <id>                | —     |

Data-quality status: <data_quality_status>
Checks passed: <data_quality_checks_success>
Checks passed with a tolerated difference: <data_quality_checks_warning>
Checks failed: <data_quality_checks_failed>
Checks skipped: <data_quality_checks_skipped> (<data_quality_skip_reason>)
Warnings:
- <each data_quality_warning_list entry, verbatim>
Errors:
- <each data_quality_error_list entry, verbatim, and error_message if set>

Changes:
- <query_changes entries>

Translated query:
<target_query, in a sql code block>

Validation compared the two engines' results for this run only. Review the translated query and test it before you use it in production.
```

- One attempts table per query, one row per `validation_attempts` entry, in order. With no entries, write "No attempts recorded" (for example a reused validation).
- Show every check, warning and error the tool returned, verbatim; write "none" for an empty list.
- `validation_status` is one of `NOT_PERFORMED`, `IN_PROGRESS`, `SUCCEEDED`, `FAILED`, `SKIPPED`. `data_quality_status` is one of `PASSED`, `WARNING` (passed with a tolerated difference), `FAILED`, `SKIPPED`, `N/A`. The check name `syntax` means both queries ran.
- While `validation_status` is `IN_PROGRESS`, the confidence is `N/A`: say validation is still running instead of showing a confidence, and show the attempts so far.
- `validation_status` `SKIPPED` with data-quality results means the tool reused an earlier validation of a query with the same structure instead of running it again (`query_changes` then names the earlier execution). Say the result was reused from an earlier run and show its checks.
- For several queries, show the summary table from `readiness.py validations` first, then one block per query only on "details" or for a named query; the attempts tables are in `validations-<time>.md`.
- For a statement that was checked with EXPLAIN only, add the write-statement validation closing line before the validation closing line.
- Never write "passed, safe to use" or similar. Report what was compared.
