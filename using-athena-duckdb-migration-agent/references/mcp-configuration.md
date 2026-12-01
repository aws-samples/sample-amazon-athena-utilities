# Athena Migration Agent (MCP Server) Configuration

The migration agent is a managed MCP server hosted in SageMaker Unified Studio. The client reaches it through the MCP Proxy for AWS (`mcp-proxy-for-aws`), which signs each request with Signature Version 4.

## If the server is not connected

If `translate_query`, `manage_translations`, `create_assessment` or `manage_assessments` is missing from the tool list, give the user this text and stop:

> The Athena migration agent (MCP server) is not connected, so I can't assess, translate or validate queries. To connect it:
> 1. Add the configuration below to your MCP client, with your Region and AWS profile.
> 2. Restart the agent session, then ask again.

Then give the configuration for their client (below). MCP clients load servers only at session start.

## Endpoint

```
https://sagemaker-unified-studio-mcp.<region>.api.aws/sql-migration/mcp
```

- The host is the same in every supported Region; the path is always `/sql-migration/mcp`. There is no custom domain.
- Requests use HTTP POST (a GET returns HTTP 405), Signature Version 4 with service name `sagemaker-unified-studio-mcp`, and the streamable HTTP transport. The proxy handles all three.
- Supported Regions: `us-east-1`, `us-east-2`, `us-west-2`, `ap-northeast-1`, `eu-west-1`.

## Configuration

### AWS CLI profile

The proxy signs with a named AWS CLI profile. If the calling principal is an IAM role:

```bash
aws configure set profile.athena-migration-profile.role_arn arn:aws:iam::111122223333:role/your-role
aws configure set profile.athena-migration-profile.source_profile default
aws configure set profile.athena-migration-profile.region <region>
```

Give these commands to the user; do not run them yourself.

### Claude Code, Cline, GitHub Copilot and other clients that use `mcpServers` JSON

See [mcp.json.example](../mcp.json.example).

### Kiro (`~/.kiro/settings/mcp.json`)

See [kiro-mcp.json.example](../kiro-mcp.json.example).

`readiness.py translate` reads only the user-level files `~/.kiro/settings/mcp.json` and `~/.claude.json` by default. A project-level file (`.kiro/settings/mcp.json`, `.mcp.json`) is used only with `--mcp-config <file>`, because the script starts its command with the user's AWS credentials; pass it only for a file the user trusts.

Replace `<region>` in both the endpoint URL and `--region`, and `<profile>` with the profile above. The server name (`athena-migration`) is your choice: `readiness.py` also finds a server with another name by its `/sql-migration/mcp` endpoint. Never put access keys in the configuration.

### SageMaker Unified Studio VS Code editor Spaces

Configure an AWS CLI profile in the Space and add the same `mcpServers` entry. Integration is client-side configuration only.

## IAM permissions

The calling principal (the identity whose credentials the proxy signs with) needs:

| For | Permissions |
|---|---|
| Assessment | `s3:PutObject` on the S3 result location (the assessment writes a check object there before it starts) |
| Assessment charts and picking queries by table | `s3:GetObject` and `s3:ListBucket` on the assessment's S3 location; `athena:BatchGetQueryExecution` on the workgroup |
| Validation | The caller's own Athena permissions on the Athena engine version 3 workgroup (and the DuckDB workgroup, if one is used); the migration agent runs the queries with the caller's credentials |
| Running queries on a workgroup (`readiness.py run`) | `athena:GetWorkGroup`, `athena:StartQueryExecution`, `athena:BatchGetQueryExecution`, `athena:GetQueryResults`, `athena:GetQueryRuntimeStatistics`, `athena:StopQueryExecution` on the workgroup; the permissions any Athena query needs: AWS Glue Data Catalog read access to the tables, `s3:GetObject` and `s3:ListBucket` on the table data, and `s3:PutObject`, `s3:GetObject` on the workgroup's query result location |
| Comparing engines (`readiness.py compare`) | `athena:GetQueryExecution`, `athena:GetQueryResults`, `athena:GetQueryRuntimeStatistics` on the workgroups, and `s3:GetObject` on their query result locations |
| Workgroup reads (AWS CLI) | `athena:GetWorkGroup`; `athena:ListWorkGroups` to find a DuckDB workgroup when the engine override can't be used |
| Account check (AWS CLI) | `sts:GetCallerIdentity` |
| Query text from saved queries or past executions (AWS CLI) | `athena:GetNamedQuery`, `athena:ListNamedQueries`, `athena:GetQueryExecution` |

## VPC endpoint (optional)

To reach the migration agent from a VPC without an internet gateway, the user can create an interface VPC endpoint for `com.amazonaws.<region>.sagemaker-unified-studio-mcp`. With private DNS enabled, the client configuration stays the same. Point the user to the Athena documentation for the endpoint policy and the connection test; this skill does not create endpoints.

## Verification

1. `uvx mcp-proxy-for-aws@latest --help` runs. If `uvx` is missing, tell the user to install `uv`; do not install it.
2. `aws sts get-caller-identity --profile <profile>` returns the expected account.
3. After a restart, the tool list has `translate_query`, `manage_translations`, `create_assessment` and `manage_assessments`. Tools can take a few seconds to appear the first time; if they don't, restart the chat and check that the server started without an error.

## Requirements

- AWS CLI, Python 3.9 or later (3.10 or later for `uv` and the proxy), and `uv`.
- Outbound HTTPS to `sagemaker-unified-studio-mcp.<region>.api.aws`, or a VPC endpoint.
