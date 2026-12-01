# Run on DuckDB and Compare Engines

Run read queries on DuckDB from the user's Athena engine version 3 workgroup, time them, and compare the results with Athena engine version 3. The queries use Athena's query-level engine override (the `EngineVersion` parameter of `StartQueryExecution`): each query runs on DuckDB and the workgroup keeps its engine. No separate DuckDB workgroup is needed. When the override cannot be used (the workgroup enforces its configuration, or the AWS CLI has no `EngineVersion` parameter), each engine's pass runs in a workgroup of that engine instead, as described under Inputs:

1. **Run on DuckDB (runs the queries, no separate confirmation).** Usually the queries that need no translation. Reports for each query whether it ran without errors on DuckDB, and its time in milliseconds. A statement that is not a read never runs as written: it runs as plain `EXPLAIN` only (`CREATE TABLE ... AS`, `INSERT`, `CREATE VIEW` and other DML and DDL), as the migration agent's validation does, so nothing is created or written.
2. **Run on Athena engine version 3 for comparison (runs the queries).** The same queries on Athena engine version 3, to compare times and rows. When the user asked to compare engines, run it right after step 1.
3. **Compare engines (3 cases).** For a query: (1) the original on Athena engine version 3, (2) the original, not translated, on DuckDB, (3) the translated query on DuckDB, side by side with each result's first rows.

A query that runs without errors on DuckDB is not proof that it returns the same data: a query can run on both engines and return different values (for example integer division, or a function that both engines have with different behavior). Step 3 makes the same checks as the migration agent's validation makes on result metadata (both ran, column count, column names, row count) and shows the first rows side by side; it does not compare values. For the migration agent's own verdict, validate the query ([translate-and-validate.md](translate-and-validate.md)).

## Reference Documentation

- [report-format.md](report-format.md) -- Run, timing and comparison replies, closing lines
- [cli-setup.md](cli-setup.md) -- The helper script and the AWS CLI
- [translate-and-validate.md](translate-and-validate.md) -- Validation (cases 1 and 3 can come from it)
- [error-handling.md](error-handling.md) -- Failures and resolutions

## Inputs

| Input | Source |
|---|---|
| The queries | A workspace output folder ([workspace-readiness.md](workspace-readiness.md)), a selection from an assessment ([assessment.md](assessment.md) Phase 4), or `.sql` files the user names. If the user's folder already has a `duckdb-readiness*` output folder with a `readiness.md`, use the newest one and say which; translate again only if the user asks |
| Workgroup | Only from the user: their Athena engine version 3 workgroup. Check it with the `get-work-group` read in [assessment.md](assessment.md) Phase 0 step 4: `EffectiveEngine` must be `Athena engine version 3`, `State` `ENABLED` and `Enforced` `false`. The same workgroup is used for the DuckDB runs and the Athena engine version 3 runs. If the user names a DuckDB workgroup instead, it works too: its queries run on DuckDB without the override, and the Athena engine version 3 runs use the override. **Two workgroups:** if the user names one workgroup of each engine, or the override cannot be used (see below), run the DuckDB pass with `--workgroup <DuckDB workgroup>` and the Athena engine version 3 pass with `--workgroup <Athena engine version 3 workgroup>`. Each pass then runs on its workgroup's own engine, so neither needs the override, and enforcement and the `EngineVersion` parameter do not matter. `compare` reads the two run files, which can come from different workgroups |
| Database and catalog | A selection carries each query's database. For workspace files, ask the user once for the database (and the catalog if not `AwsDataCatalog`) |
| Account and Region | From the request; check the account with `aws sts get-caller-identity` |

Athena rejects the engine override on a workgroup that enforces its workgroup configuration (`Enforced` is `true`; new workgroups enforce it by default). Then say that Athena does not run a single query on DuckDB in `<workgroup>` because the workgroup enforces its configuration. First look for a DuckDB workgroup in the same account and Region (`aws athena list-work-groups`, then the `get-work-group` read for each one that shows a DuckDB engine): if one is enabled, say so and use two workgroups (above), which needs no override. Otherwise offer to use another Athena engine version 3 workgroup of theirs that does not enforce it (the Step R1 dry run with that `--workgroup`), or to validate the queries instead ([translate-and-validate.md](translate-and-validate.md) Steps V2 and V3, `readiness.py translate --mode TRANSLATION_AND_VALIDATION`). You MUST NOT create or change a workgroup.

The override needs an AWS CLI whose Athena service model has the `EngineVersion` parameter of `start-query-execution`; see [cli-setup.md](cli-setup.md). The script checks this locally before it plans a run that uses the override. If the CLI does not have it, do not look for a model file: use two workgroups (above) when the account has a DuckDB workgroup, and say the override needs the parameter only when it has none.

## Step R1: Pick the queries

Pick the queries:

| Request | Command options |
|---|---|
| Files in a workspace output folder that need no translation | `--from-report <output folder> --classification NO_TRANSLATION_NEEDED` |
| Translated files from a workspace output folder (case 3) | `--from-report <output folder> --classification TRANSLATED_TO_TARGET_DIALECT --translated` |
| Queries selected from an assessment | `--selection <selection folder>` (add `--translated` for their translated SQL) |
| Files the user names | `--files <path> ...` |
| A subset of any of these | add `--only <name> ...` (names as printed: file paths, or query execution IDs for a selection) |

**How many to run.** When more than 100 queries match and the user did not say how many to run, ask once: "<N> queries match. Run a sample of 100, a sample of 1,000, or all of them?" Then add `--sample <N>` or `--all`. Do not ask when 100 or fewer match, or when the user already said ("run all of them", "try 50"). Without either option, a run of more than 100 queries prints `CHOOSE:` with the number of tables, query shapes and statement types, and for an assessment selection the data those queries scanned when they ran before; it runs nothing and exits with code 3. Show those lines when you ask.

`--sample <N>` picks N queries so that every table, statement type and classification appears in the sample when N allows it, taking the query shapes that repeat most first (queries that differ only in their values, such as dates or IDs, have the same shape). It then adds one query of each other shape, then random others. It prints `SAMPLE: <N> of <M> queries. They cover ...`; show that line. The pick is the same every time for the same queries and the same `--sample` (and `--seed`, default 0), so give every run of one step the same `--sample <N>`; with `--translated`, the queries of the sample that have no translated SQL are left out and the script says how many.

Then go straight to Step R2. There is no preview step: the run prints its plan table first and then keeps running. `--dry-run` stops after the plan; use it only when the user asks to see the plan without running. The screen shows the first 200 rows of the plan and run tables; the run's `.md` file has all of them.

For an Athena engine version 3 run, pass `--engine "Athena engine version 3"`. The script reads the workgroup and stops if it is not enabled, if it is not an `Athena engine version 3` or `DuckDB` workgroup, or if the run needs the engine override and the workgroup enforces its configuration or the AWS CLI has no `EngineVersion` parameter. When `--engine` differs from the workgroup's engine, it passes `--engine-version "<engine>"` on each `start-query-execution`, and the plan's first line says so. Read queries (`SELECT`, a `WITH` that only reads, `VALUES`, `SHOW`, `DESCRIBE`) run as they are. Every other statement (`CREATE TABLE ... AS`, `INSERT`, `CREATE VIEW`, `ALTER`, other DDL, `USE` ...) is sent as plain `EXPLAIN <statement>`, which plans it and changes no data or catalog objects; its run row says "(EXPLAIN only)" and its rows are the query plan. A statement that starts with `EXPLAIN ANALYZE` and is not a read is skipped, because `EXPLAIN ANALYZE` runs the statement. A statement Athena cannot EXPLAIN (for example some Hive DDL) fails with Athena's error.

**Constraints:**
- Ask once for the workgroup and database if you do not have them, and once how many to run when more than 100 queries match. Do not ask for any other confirmation before a run.
- In the message where you start a run, say once that the queries run in the user's workgroup and normal Athena charges apply, and give the data the queries scanned before when the script printed it (the line that starts "When these queries ran before"). The script prints the same charges line in its plan. You MUST NOT give a price or call the run free; the data scanned before is history, not a price.

## Step R2: Run

Run the command with the query options from Step R1 and `--label <short label>` (for example `duckdb-ntn` or `v3-ntn`). The script starts up to 5 queries at a time, waits for each to finish (it stops a query still running after 300 seconds), and reads up to 1,000 rows of each result to compare later. It writes `runs/<label>-<time>.json` and `.md` in the output folder and prints the run table.

Present the run reply in [report-format.md](report-format.md): the table as printed (status, engine time, total time, data scanned, rows, error), one line on failures, then the direct-run closing line.

- A query that failed shows Athena's error verbatim. Do not fix or rewrite it; offer to translate it ([translate-and-validate.md](translate-and-validate.md)).
- You MUST NOT run any query outside the script, or call `start-query-execution` yourself.
- When Athena throttles a start (`TooManyRequestsException`, "Rate exceeded"), the script waits, runs fewer queries at a time and starts the query again (up to 8 tries); status and result reads are retried the same way. The summary then says how many starts were throttled. These are not failures.
- The script checks the engine each query really ran on (`EffectiveEngineVersion`), as the migration agent's validation does. A query that ran on the other engine is `WRONG_ENGINE`: the script stops it and starts no more ([error-handling.md](error-handling.md)). Never say such a query ran on the engine that was asked for.
- If the run prints `STOPPED:` (for example the credentials expired), the queries that did not start are marked `NOT_STARTED`, or `UNKNOWN` when their status was not read. After the user fixes the cause, run the same command with `--rerun <label>` added, as the `STOPPED:` line says. It runs only those queries and writes one new run file with every result, under the same label, so the compare step works as usual. Do not run the whole set again.

## Step R3: Run on Athena engine version 3 and compare

After a run on DuckDB, run the same queries on Athena engine version 3 (the same command with `--engine "Athena engine version 3"` and label `v3-<...>`, the same `--sample <N>` if the first run had one, and with two workgroups the Athena engine version 3 `--workgroup`) when the user asked to compare engines; otherwise offer it. No preview is needed. Then compare:

```bash
python3 <skill-dir>/scripts/readiness.py compare --v3-run <runs/v3-....json> --duckdb-run <runs/duckdb-....json> --out <output folder>
```

Show the comparison reply in [report-format.md](report-format.md).

## Compare engines (3 cases)

For one query or a few, at the user's request ("show me the Athena engine version 3 result, the DuckDB result and the translated result"):

| Case | What runs | Where it comes from |
|---|---|---|
| 1. Athena engine version 3 baseline | The original query on Athena engine version 3 | The validation's `source_query_execution_id` if the query was validated; otherwise an Athena engine version 3 run (Step R1, `--engine "Athena engine version 3"`) |
| 2. DuckDB, not translated | The original query on DuckDB | A DuckDB run (Step R1) of the original |
| 3. DuckDB, translated | The translated query on DuckDB | The validation's last `SUCCEEDED` attempt (`target_query_execution_id`) if validated; otherwise a DuckDB run with `--translated` |

1. Use the executions that already exist; run only the missing cases, without a preview.
2. For validated queries, `readiness.py validations` writes `cases-<time>.json` with the Athena engine version 3 and translated execution IDs ([translate-and-validate.md](translate-and-validate.md) Step V3). Add the case 2 execution ID from the DuckDB run JSON (`id` of that query) as `"duckdb"` to each entry, writing a new file.
3. Compare:

   ```bash
   python3 <skill-dir>/scripts/readiness.py compare --out <output folder> --region <region> [--profile <profile>] \
     [--cases <cases.json>] [--v3-run <run.json>] [--duckdb-run <run.json>] [--translated-run <run.json>]
   ```

   `--cases` takes a JSON list of `{"name": ..., "v3": "<execution id>", "duckdb": "<execution id>", "translated": "<execution id>"}`; the script reads each execution's status, time and first rows with the AWS CLI. Entries in `--cases` win over run files for the same name and case.
4. Show the comparison reply in [report-format.md](report-format.md). For a query that needs no translation, case 3 is the same query as case 2: it shows "—". The script reads the engine each execution ran on (`EffectiveEngineVersion`); a case 1 run that did not run on Athena engine version 3, or a case 2 or 3 run that did not run on DuckDB, starts with "ran on `<engine>`, not `<expected>`". Say so, and do not read its result as that case.

## Gotchas

- Times are Athena's `EngineExecutionTimeInMillis` (engine time) and `TotalExecutionTimeInMillis` (including queue and planning). One run each; they vary between runs. Say so when you compare times, and do not call one engine faster from a single run unless the user asks for that reading.
- "Same shape as Athena engine version 3" makes the checks the migration agent's validation makes on result metadata, in its order: both queries ran, the same column count, the same column names (exact, by position), and the same row count from Athena's runtime statistics. Like validation, it does not compare row values, and it does not compare the row count of a query that uses `rand()`, `random()`, `uuid()`, `shuffle()` or `TABLESAMPLE`. It does not judge column types either (each engine names them its own way); it lists them. Do not say two results have the same data from this check: show the first rows side by side and point to validation.
- Athena query result reuse is never turned on by the script; a reused result would be marked in the run table.

## Security Considerations

- **Runs with the user's credentials.** The script calls `aws athena start-query-execution` as the caller, on the named workgroup only, with `--engine-version` when the query runs on the workgroup's other engine. It never runs a statement that can change data or catalog objects.
- **Results contain data.** The run files and comparisons hold the first rows of each result. They are written only inside the output folder; show them only to the user.
- **No workgroup changes.** The script reads the workgroup and never changes it. The engine override applies to one query; the workgroup keeps its engine and settings.
- **Service-linked role.** The first query on DuckDB in an account can need the Athena service-linked role. If Athena reports it missing, show the message: it names the `aws iam create-service-linked-role` command an administrator can run. You MUST NOT create the role yourself.
