# Workspace Readiness Workflow (analyst)

Assess the `.sql` files in a folder for DuckDB, without a workgroup assessment. This is the workflow for a user who has only some of a workgroup's queries (for example an analyst with their own SQL files) and cannot or does not want to assess the whole workgroup.

1. **Inventory (local, read-only).** List and check the `.sql` files; create a new output folder.
2. **Translate (no query runs).** One command, `readiness.py translate`, calls `translate_query` in `TRANSLATION` mode once per file, many files at a time. Results are kept per file name.
3. **Report (local).** Build the classification pie chart and the table of files, and write one result file per source file.
4. **Next steps.** Offer the three steps in Step W4: compare the no-translation files on both engines, verify the translated files on DuckDB, and explain the files that need review.

Nothing runs on Athena in steps 1 to 3, and no confirmation is needed for them. Translation sends each file's text to the migration agent, which stores the source and translated query for 45 days.

## Reference Documentation

- [report-format.md](report-format.md) -- Labels, the workspace report, closing lines
- [run-on-duckdb.md](run-on-duckdb.md) -- Running files on DuckDB, timing, the 3-case comparison
- [translate-and-validate.md](translate-and-validate.md) -- Validation and its attempts
- [cli-setup.md](cli-setup.md) -- The helper script and the AWS CLI
- [error-handling.md](error-handling.md) -- Failures and resolutions

## Preflight

1. Confirm that `translate_query` and `manage_translations` are in the tool list. If they are missing, stop and give the user the text in [mcp-configuration.md](mcp-configuration.md) "If the server is not connected". You MUST NOT classify or translate a query yourself from general SQL knowledge.
2. Run `python3 --version`. The helper script needs Python 3.9 or later. If Python is missing or older, stop and tell the user; do not install it.
3. Take the folder from the request. If the request names no folder, ask for it. Ask for nothing else yet: translation needs no workgroup, account or database.

## Step W1: Inventory

```bash
python3 <skill-dir>/scripts/readiness.py inventory --workspace <folder>
```

`<skill-dir>` is this skill's directory. The script:
- lists every `.sql` file under the folder, recursively, except files ending in `.duckdb.sql` and folders whose names start with `duckdb-readiness`;
- checks each file: empty, larger than 100,000 bytes, or more than one statement are skipped with the reason;
- reports each file's statement type (`read`, `write`, `session` or `unknown`);
- creates a new output folder, `<folder>/duckdb-readiness` (or `duckdb-readiness-2`, `-3` ... if it exists), prints its path, and prints the `translate` command for Step W2.

Show the user the count line and any skipped files in one short message, then continue. A file with more than one statement is not split: say so, and suggest one statement per file.

## Step W2: Translate every file (one command)

```bash
python3 <skill-dir>/scripts/readiness.py translate --out <output folder> --account <AWS account ID> [--kms-arn <key ARN>]
```

Pass `--account` with the account from `aws sts get-caller-identity`, and `--kms-arn` only if the user gave a key ARN. The script:
- starts the migration agent server from the user's own MCP configuration (the first of `~/.kiro/settings/mcp.json` or `~/.claude.json` that has it) and prints the command it starts. A project-level file (`.kiro/settings/mcp.json`, `.mcp.json`, `mcp.json` in the folder) is never read on its own, because a cloned repository could ship one whose command would run with the user's AWS credentials: pass `--mcp-config <file>` only when the user says they trust that file. It uses the entry named `athena-migration`, or else the one enabled entry whose endpoint ends in `/sql-migration/mcp`, whatever its name. If the configuration has several such entries, it stops and names them: pass `--server <name>` with the name of the server whose `translate_query` tool you see in your tool list (for example `sql-migration-remote` when the tool shows as `sql-migration-remote/translate_query`). Pass `--mcp-config <file>` if the configuration is elsewhere. It signs with the profile in that configuration, as the tools do;
- reads the account the migration agent reports (`manage_translations` `list`), prints `Migration agent account: <id>`, and stops before sending anything if it is not `--account` (the read is tried again after a throttle or a lost connection; if it still fails, the script stops and says the account could not be read, which is not a mismatch: run the same command again);
- sends each file's content, byte for byte, to `translate_query` in `TRANSLATION` mode, with up to 16 server processes (it prints the number; `--sessions <n>` changes it). It starts with 16 calls in flight and raises the number while calls succeed;
- sends each distinct content once: a file whose bytes are the same as another file's (in this run, or with a result kept from an earlier run) gets that file's result without a call, with `duplicate_of` naming the file. The script prints how many files share content and how many distinct contents it sends;
- retries a call after `CONCURRENCY_LIMIT_EXCEEDED`, `THROTTLING`, an internal service error, or the MCP proxy's "Server returned an error response" or "Unknown tool" (the service turned the request away), up to 5 calls per file, with a random wait that grows after each try. After a throttle it halves the calls in flight and prints `CONCURRENCY <old> -> <new>` with the reason;
- writes `translations/batch-<NNN>.jsonl`, one line per file and 100 files per batch, with the tool's response unchanged plus `file`, `attempts` and `source_sha256`. A file whose calls all failed gets `{"file": ..., "error": "<message, verbatim>"}`;
- prints one progress line per batch (files, failures, retries, throttles, calls in flight, seconds) and a final `DONE:` line with the count per classification.

Show the user the progress and `DONE:` lines as printed, then go to Step W3.

**Constraints:**
- You MUST use the `translate` command for a folder. You MUST NOT call `translate_query` yourself for the folder's files, and MUST NOT write or edit the `translations/` files.
- If the command prints `STOPPED:` with "is not yet supported by the SQL MCP", stop: the account is not enrolled ([error-handling.md](error-handling.md)). Every file still gets a line, with the reason it was not sent.
- If it prints `STOPPED:` with "the AWS credentials expired or are not valid", or "the same error for <n> files in a row", it stopped sending: show the line, and ask the user to fix the cause (refresh the credentials of the profile in the MCP configuration, or the error shown). Then run the same command again: the files that have a result are kept, and only the files marked **Not sent** (the `NOT SENT:` line gives their number) are sent. Do not call the Not sent files failures: they were never sent.
- If it exits with `ERROR:` (for example no MCP configuration with the server, or another account than `--account`), show the line and follow [error-handling.md](error-handling.md).
- Running it again on the same output folder keeps the files that already have a result and sends only the failed ones.
- You MUST NOT write anything outside the output folder, and MUST NOT change the user's `.sql` files.

## Step W3: Report

```bash
python3 <skill-dir>/scripts/readiness.py report --out <output folder>
```

The script reads the inventory and every `translations/*.jsonl` file and writes, inside the output folder:

| File | Contents |
|---|---|
| `readiness.md` | Counts, a Mermaid pie chart of classifications (a fixed color per class) with a text line of counts and percents, the table of files (full SQL), the files in each classification, and the next steps (Step W4) with their commands |
| `readiness.html` | The same report with the classification pie chart drawn in SVG (legend with count and percent); opens in any browser, no network needed |
| `readiness.csv` | One row per file: file, classification, translation status, query changes, reason, translation ID, translated SQL file, source query, target query |
| `files/<path>.result.json` | One per source file, at the same relative path: classification, confidence, translation ID, statement type, changes, reason |
| `files/<path>.duckdb.sql` | The translated SQL of each translated file |
| `files/<path>.review.duckdb.sql` | The candidate SQL of a file that needs review, when the tool returned one |

A file that needs no translation gets no `.duckdb.sql` file: it runs on DuckDB as it is.

Present the result with the workspace report in [report-format.md](report-format.md): the script prints the counts table, the classification pie chart (a Mermaid block and a text line), the file table and the `NEXT STEPS` block in that format. Show them as printed, then the paths of `readiness.html` and `readiness.md`, then the next steps (Step W4), then the closing line.

If the script prints a WARNING about files with no result, run the `translate` command again (Step W2) and run the report again.

## Step W4: Next steps

`readiness.py report` prints these steps under `NEXT STEPS`, in this order, with the output folder filled in and every command written out. A step with 0 files is not printed: do not offer it. Offer the labels as choices, without recommending one, and run nothing until the user picks one. For the step picked, read its reference and run its commands in order (a, b, c, ...), exactly as printed. Run them straight through, without a `--dry-run` preview or a separate confirmation: read queries run as they are, other statements run as plain `EXPLAIN` only. Ask the user once for the workgroup (their Athena engine version 3 workgroup; DuckDB runs use the engine override on it), the database and the Region, and put them in place of `<workgroup>`, `<database>` and `<region>`.

| # | Label (user voice) | Files | Read | Run, in order |
|---|---|---|---|---|
| 1 | Compare no-translation files on both engines | No translation needed | [run-on-duckdb.md](run-on-duckdb.md) Steps R1 to R3 | a) `readiness.py run --from-report <output folder> --classification NO_TRANSLATION_NEEDED --workgroup <workgroup> --engine "DuckDB" --database <database> --out <output folder> --region <region> --label duckdb-ntn`; b) the same with `--engine "Athena engine version 3" --label v3-ntn`; c) `readiness.py compare --v3-run v3-ntn --duckdb-run duckdb-ntn --out <output folder>` |
| 2 | Verify translated files on DuckDB | Translated | [run-on-duckdb.md](run-on-duckdb.md) "Compare engines" (cases 1 and 3) | a) `readiness.py run --from-report <output folder> --classification TRANSLATED_TO_TARGET_DIALECT --workgroup <workgroup> --engine "Athena engine version 3" --database <database> --out <output folder> --region <region> --label v3-translated` (the source queries); b) the same with `--translated --engine "DuckDB" --label duckdb-translated` (the translated queries); c) `readiness.py compare --v3-run v3-translated --translated-run duckdb-translated --out <output folder>` |
| 3 | Explain the Needs review files | Needs review | This step | `readiness.py reasons --out <output folder>`. It runs no query. Show its table as printed: the service's reason text, grouped, with the file names. Say that these files need a person to decide how to change them. Do not rewrite them yourself |

- `compare` takes a run label (`v3-ntn`) or a run file path; a label means the newest `runs/<label>-<time>.json` in the output folder.
- One file with its changes and SQL, on request: `readiness.py show --out <output folder> --only <path>`.

## Gotchas

- The tool translates statically and does not know the table schemas. A query can be classified as needing review only because a column's type cannot be proven from the query text (for example "CAST to VARCHAR needs its source type proven by a literal, a cast or the source schema"). Show that reason; do not rewrite the query yourself.
- `target_query` of a file that needs no translation is the same query reformatted (whitespace, `--` comments written as `/* */`). Run the original file, not this text.
- A file that needs review can still come with a candidate translation. It is written as `.review.duckdb.sql` and is labeled "Needs review" everywhere.
- Classification "No translation needed" is static. It does not confirm that the query returns the same data on DuckDB; [run-on-duckdb.md](run-on-duckdb.md) "Compare engines" checks the rows of a run.
- Re-running the workflow creates a new output folder; earlier folders are kept.

## Security Considerations

- **Local files only.** The script reads the workspace and writes only inside the output folder.
- **Same identity as the tools.** `translate` runs the server command from the user's MCP configuration, so it signs with the same profile as the agent's tools. It never reads or prints credentials.
- **Stored translations.** The migration agent stores each source and translated query for 45 days, encrypted with an AWS managed key or the key passed as `kms_arn`.
- **Query text may contain sensitive values.** The report files hold the full SQL of every file. Tell the user where they are; do not copy them elsewhere.
