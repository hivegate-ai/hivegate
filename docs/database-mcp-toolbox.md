# PostgreSQL & MySQL Integration via Google MCP Toolbox for Databases

HiveGate integrates with PostgreSQL and MySQL through Google's **MCP Toolbox for Databases** (`googleapis/mcp-toolbox`) using HiveGate's existing first-class MCP server registry (`/v2/mcp-servers`) and Streamable HTTP transport (`/mcp`).

## Why MCP Toolbox for Databases

Instead of embedding database drivers and SQL-tool wrappers directly in HiveGate, MCP Toolbox runs as an isolated MCP server that:
- Manages database connection pools and prepared-statement tools.
- Validates OIDC/JWT Bearer tokens against HiveGate's JWKS endpoint (`/.well-known/jwks.json`).
- Binds trusted JWT claims (`sub`) to `authenticatedParams` so the LLM cannot spoof `owner_id`.

## Architecture

1. Caller authenticates to HiveGate (`X-API-Key`) with `user_id` (e.g., `alice` or `bob`).
2. For MCP servers configured with `{"X-HiveGate-Auth": "delegated-jwt"}` (or `auth_mode="delegated_jwt"`), `build_mcp_toolkits()` mints a short-lived RS256 JWT (`sub = user_id`) per request and injects `Authorization: Bearer <jwt>`.
3. MCP Toolbox validates the JWT signature, `iss`, `aud`, `exp`, and `nbf` against HiveGate's `/.well-known/openid-configuration` and `/.well-known/jwks.json`.
4. Toolbox executes the named prepared-statement tool using `owner_id` from `sub`.
5. `connect_mcp_toolkits()` calls `enforce_mcp_read_only_approval()`, requiring human-in-the-loop approval for any MCP tool without `readOnlyHint: true`.

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `TOOLBOX_JWT_PRIVATE_KEY` | Ephemeral RSA-2048 | PEM-encoded RS256 private key for signing delegated JWTs |
| `TOOLBOX_JWT_KEY_ID` | SHA-256 thumbprint | Key ID (`kid`) published in `/.well-known/jwks.json` |
| `TOOLBOX_JWT_ISSUER` | `https://hivegate.local` | `iss` claim in delegated JWTs |
| `TOOLBOX_JWT_AUDIENCE` | `mcp-toolbox` | `aud` claim expected by Toolbox |
| `TOOLBOX_JWT_TTL_SECONDS` | `60` | Token lifetime in seconds (clamped to 10–3600) |

## Runnable Examples

See [`examples/database-mcp/`](../examples/database-mcp/README.md) for Docker Compose setups, least-privilege `init.sql` scripts (including PostgreSQL RLS), `toolbox.yaml` configs for both PostgreSQL and MySQL, and `scripts/verify.sh`.

## Security & Arbitrary SQL

- Arbitrary SQL tools (such as `postgres-execute-sql`) are **not** enabled by default.
- Use named, parameterized prepared-statement tools with `authenticatedParams`.
- Always use a least-privilege read-only database role (`hivegate_ro`) for read-only agents.
- Any tool without `readOnlyHint: true` (including missing or malformed annotations) requires human approval.
