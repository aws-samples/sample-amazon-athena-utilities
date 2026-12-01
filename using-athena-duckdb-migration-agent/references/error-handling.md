# Error Handling

## MCP Server Connection Issues

| Error | Cause | Fix |
|-------|-------|-----|
| MCP server failed to load | Invalid JSON (missing commas, quotation marks or brackets), or invalid credentials | Check the configuration and credentials in [mcp-configuration.md](mcp-configuration.md) |
| Tools missing from the tool list | Stale session, or the endpoint, Region or service name does not match | Restart the chat session; check that the endpoint Region, `--region` and `--service sagemaker-unified-studio-mcp` match |
| Tools slow to appear | First start of the server | Wait a few seconds; restart the chat if they still don't appear |
| Connection refused or timeout | Proxy not runnable, or no network path | `uvx mcp-proxy-for-aws@latest --help`; check outbound HTTPS or the VPC endpoint |
| HTTP 405 | A GET request to the endpoint | The endpoint accepts POST only; use the proxy configuration |

## Account Enrollment

Translation, validation and assessment are each turned on per AWS account. When a feature is not enabled for the account, the tool returns one of:

- "Translation mode is not yet supported by the SQL MCP."
- "Validation mode is not yet supported by the SQL MCP."
- "Assessment is not yet supported by the SQL MCP."
- "Athena sql translation tool is not yet supported by the SQL MCP."

Show the message verbatim and tell the user to contact their AWS account team to enroll the account. Stop that workflow; do not retry. Other workflows the account is enrolled for still work.

## Tool Errors

A tool error comes back as a normal tool result with `"error": true`, a `message` and a `next_action`, not as an MCP protocol error. The error type is the prefix of `message`, for example `INVALID_INPUT_EXCEPTION: source_query cannot be empty` or `RESOURCE_NOT_FOUND_EXCEPTION: Translation t-... not found`. Some messages carry a second code after the prefix, for example `INVALID_INPUT_EXCEPTION: ASSESSMENT_ALREADY_EXISTS: ...`. Always check `error` before reading other fields. In the table below, `INVALID_INPUT` means a message that starts with `INVALID_INPUT_EXCEPTION:`.

| Error | Cause | Fix |
|-------|-------|-----|
| `INVALID_INPUT`: empty or too-large query | `source_query` is empty or over 100,000 bytes | Say which; skip the query. Do not shorten it yourself |
| `INVALID_INPUT`: unsupported dialect or mode | A value other than `AthenaV3`, `DuckDB`, `TRANSLATION`, `TRANSLATION_AND_VALIDATION` | Omit the dialects; use a supported mode |
| `INVALID_INPUT`: alias KMS ARN | `kms_arn` is an alias ARN | Ask the user for the key ARN |
| `INVALID_INPUT`: validation mode with no workgroup | `config.athena_v3_workgroup` not passed | Ask for the Athena engine version 3 workgroup and pass it as `config.athena_v3_workgroup` ([translate-and-validate.md](translate-and-validate.md) Step V1) |
| `INVALID_INPUT`: "EngineVersion 'DuckDB' is not supported for workgroups that enforce workgroup configuration." | The Athena engine version 3 workgroup enforces its configuration and no `target_workgroup` was passed | Ask the user for a dedicated DuckDB workgroup and pass it as `target_workgroup` ([translate-and-validate.md](translate-and-validate.md) Step V1) |
| Validation `FAILED` with "The original query failed on the Athena V3 workgroup ..." | The original query itself failed on Athena engine version 3 (for example a missing table) | Show `error_message` verbatim; nothing was validated. The user fixes the original query first |
| `INVALID_INPUT` from `create_assessment` with an assessment ID | The workgroup's latest assessment is `STARTED`, `PROCESSING` or `COMPLETED` | Read it with `manage_assessments` `get` ([assessment.md](assessment.md) Phase 0 step 5). Do not start another |
| An error from `create_assessment` about the workgroup's engine version | The workgroup is not on Athena engine version 3 | Explain and stop |
| `INVALID_INPUT`: "Validation only checks write statements with EXPLAIN, and Athena V3 rejected the EXPLAIN for this statement ... Nothing was run." | Athena engine version 3 cannot EXPLAIN the statement (for example some Hive DDL) | Offer the two options in [translate-and-validate.md](translate-and-validate.md) Step V4 |
| An error from `manage_translations` `get` about its inputs | Both or neither of `compatibility_id` and `source_query_execution_id` passed | Pass exactly one |
| `LIMIT_EXCEEDED` from `create_assessment` | The daily assessment limit for the workgroup or the account was reached | Show the message verbatim. Do not retry; the limit resets daily (00:00 UTC) |
| `CONCURRENCY_LIMIT_EXCEEDED` | Too many requests in progress | Wait for the current requests to finish, then retry the call once |
| `THROTTLING` | A service limit was reached | Wait a few seconds, then retry the call once |
| "Server returned an error response. Please retry." or "Unknown tool" from the MCP proxy | The service turned the request away, usually because too many requests arrived at once | For a tool call you make yourself, wait a few seconds and retry once. `readiness.py translate` retries these itself and lowers the calls in flight. For a validation, do not retry: say it did not start, and check with `manage_translations` `list` before starting it again |
| Any other error with a `next_action` field | The tool's own guidance | Follow `next_action` (for example, show the message to the user) and do not retry beyond it |
| An internal service error | A service-side failure | Show the message verbatim, give the translation ID if there is one, and suggest retrying later. Do not retry in a loop |
| Assessment `FAILED` | See the assessment message | Show the message verbatim; offer a new assessment ([assessment.md](assessment.md) Phase 1) |
| ID not found | The record expires 45 days after creation, or the ID is wrong | Say so; offer a new translation, or a new assessment if the earlier one is `FAILED` or gone |
| S3 AccessDenied during an assessment | Caller lacks `s3:PutObject` on the result location | Name the permission and the location; the user grants it |
| KMS AccessDenied | Key policy lacks `kms:DescribeKey`, `kms:GenerateDataKey` or `kms:Decrypt` for the caller | Name the missing actions; the user updates the key policy |
| Athena AccessDenied during validation | The caller lacks Athena permissions on the workgroup | Name the workgroup and the error verbatim; the user grants access |
| Validation returns an earlier translation with "This source query execution was already translated without validation ..." | `config.original_query_id` named an execution that was already translated (for example by an assessment) | Call again without `config.original_query_id`, with the query text and `config.athena_v3_workgroup` ([translate-and-validate.md](translate-and-validate.md) Step V1) |
| Validation still `IN_PROGRESS` 30 minutes after it started, with attempt 1 `IN_PROGRESS` and no `target_query_execution_id` | The validation workflow has not started the translated query | Say so, with the `compatibility_id`s and the Athena engine version 3 baseline executions. Do not start the validations again; suggest contacting AWS Support with the IDs if it does not change |

## Script and Query Run Errors

`scripts/readiness.py` prints `ERROR: <reason>` and exits with code 2 when it stops before doing anything. Errors of single queries appear in its tables instead.

| Error | Cause | Fix |
|---|---|---|
| `workgroup <name> uses '<engine>'; queries can run on '<requested engine>' only from an 'Athena engine version 3' or 'DuckDB' workgroup. Nothing was run.` | The named workgroup is an Apache Spark or older engine workgroup | Ask for their Athena engine version 3 workgroup. Do not change the workgroup |
| `workgroup <name> enforces its workgroup configuration, so Athena does not accept a query-level engine override ... Nothing was run.` | The workgroup has `EnforceWorkGroupConfiguration` on, and Athena rejects the engine override there | Follow [run-on-duckdb.md](run-on-duckdb.md) Inputs: use two workgroups if the account has an enabled workgroup on the other engine; otherwise offer another Athena engine version 3 workgroup that does not enforce it, or validation. Do not change the workgroup |
| `the AWS CLI's Athena model has no EngineVersion parameter for start-query-execution ... Nothing was run.` | The AWS CLI does not know the engine override parameter | Use two workgroups if the account has an enabled workgroup on the other engine ([run-on-duckdb.md](run-on-duckdb.md) Inputs); otherwise STOP with the message in [cli-setup.md](cli-setup.md#engine-override-parameter) |
| `NOT_STARTED` with `EngineVersion is not supported for StartQueryExecution.` | The engine override is not turned on for the account | Show the error verbatim. Say that running on DuckDB from an Athena engine version 3 workgroup is not available for this account yet; offer two workgroups ([run-on-duckdb.md](run-on-duckdb.md) Inputs) or validation instead |
| `WRONG_ENGINE` with "ran on `<engine>`, not `<engine>`", and `STOPPED: a query ran on ...` | Athena accepted the engine choice but ran the workgroup's own engine (it does not always reject it where the override is not turned on). The script stopped that query and started no more | Do not report it as a run on the engine asked for. Say that this workgroup did not run the queries on `<engine>`; offer two workgroups ([run-on-duckdb.md](run-on-duckdb.md) Inputs) or validation |
| `NOT_STARTED` with `EngineVersion 'DuckDB' is not supported for workgroups with <setting>.` or `... with <setting> in the <workgroup or query> EngineConfiguration.` | The workgroup uses a setting the engine override does not support, for example IAM Identity Center, S3 Access Grants, customer content encryption, a capacity reservation or engine classifications other than `athena-execution-properties` | Show the error verbatim and name the setting; offer another workgroup or validation. Do not change the workgroup |
| `NOT_STARTED` with `Running this query on DuckDB requires the Athena service-linked role ...` | The account has no Athena service-linked role and the caller cannot create it | Show the message verbatim: it names the command an administrator can run. Do not create the role yourself |
| `workgroup <name> is DISABLED. Nothing was run.` | The workgroup is disabled | Say so; the user enables it or names another |
| `could not read workgroup ...` with `InvalidRequestException` | Wrong name or Region | Show the error verbatim; check the name and Region |
| A query's status `FAILED` with an Athena error, for example `"approx_percentile" is not recognized.` | The query does not run on DuckDB as written | Show the error verbatim; offer to translate the query. Do not edit it |
| `NOT_STARTED` with `AccessDeniedException` | The caller cannot run queries on the workgroup | Name the missing permission from the error ([mcp-configuration.md](mcp-configuration.md#iam-permissions)) |
| `NOT_STARTED` with `TooManyRequestsException` | Athena's query concurrency for the account was reached | Run again later with `--only` for those queries |
| `STOPPED_TIMEOUT` | The query ran longer than the timeout (300 s by default) and was stopped | Say so; offer to run it again alone with a longer `--timeout` |
| `STOPPED: the AWS credentials expired or are not valid` (from `run` or `translate`) | The credentials of the profile ran out during the run | Ask the user to refresh them, then run the same command again. `translate` keeps the files that have a result and sends only the files marked **Not sent**; for `run`, add `--rerun <label>` as the `STOPPED:` line says, which runs only the queries marked `NOT_STARTED` or `UNKNOWN` and writes one run file with every result |
| `STOPPED: the same error for <n> ... in a row` | Every recent call failed the same way (for example a missing permission) | Show the error; fix its cause before running again (for `run`, with `--rerun <label>`) |
| `Athena throttled <n> query starts` in a `run` summary | Athena answered some starts with `TooManyRequestsException` or a throttling error | Nothing to do: the script waited, ran fewer queries at a time and started them again. Say it in one line; the times of those queries include no wait |
| `UNKNOWN` with `status not read` | The script could not read the query's status before it stopped; the query may still have run | Give the query execution ID; the user can check it in the Athena console |
| Status shows `(EXPLAIN only)` | The statement is not a read (`CREATE TABLE ... AS`, `INSERT`, `CREATE VIEW`, other DML or DDL), so it was sent as plain `EXPLAIN`: planned, not run, nothing created or written | Say so; offer validation for its result checks |
| Skipped: `EXPLAIN ANALYZE runs the statement; not run` | `EXPLAIN ANALYZE` on a statement that is not a read would run it | Say so; the statement can be checked with validation instead |
| Skipped: `no database given` | A workspace file run without `--database` | Ask the user for the database |
| `could not download the per-query results ...` | No `s3:GetObject` or `s3:ListBucket` on the assessment location, or the files were deleted from the bucket | Name the permission and the location from the error |
| `python3: command not found`, or a Python older than 3.9 | Python missing | Tell the user; do not install it |

## AWS CLI Errors

| Error | Cause | Fix |
|-------|-------|-----|
| Setup check fails | AWS CLI missing or too old | STOP with the message in [cli-setup.md](cli-setup.md) |
| `get-work-group` `InvalidRequestException` | Workgroup not found in that Region, or a typo | Show the error verbatim; check the Region and name |
| Credentials expired | Session token expired | Tell the user to refresh their credentials, then retry |

## Batch Rules

- One query's failure never stops a translation, validation or run batch: record the error in its row and continue.
- At most one retry per failed tool call you make yourself, and only after `CONCURRENCY_LIMIT_EXCEEDED` or `THROTTLING`. `readiness.py translate` retries a file up to 5 times with backoff and lowers the calls in flight after a throttle.
- Every failed or skipped query appears in the final table with its reason; never drop a row.
