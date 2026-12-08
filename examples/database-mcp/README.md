# HiveGate + Google MCP Toolbox for Databases (PostgreSQL & MySQL)

This example demonstrates connecting HiveGate agents to PostgreSQL and MySQL using Google's **MCP Toolbox for Databases** with:

- **Per-user identity isolation** via HiveGate's delegated RS256 JWTs (`/.well-known/jwks.json`) and Toolbox `authenticatedParams` (`sub` -> `owner_id`).
- **Least-privilege database roles** (`hivegate_ro` with `SELECT` only, plus PostgreSQL Row-Level Security).
- **Prepared-statement tools** (`get_my_customers`, `get_customer_by_id`, `search_my_orders`, `get_order_summary`, `get_my_order_count`).
- **Human-in-the-loop approval** enforced by HiveGate for any MCP tool without `readOnlyHint: true`.

## Quick Start

1. Copy `.env.example` to `.env` and set your `HIVEGATE_API_KEY`.
2. Start PostgreSQL + Toolbox:
   ```bash
   docker compose --profile postgres up -d
   ```
   Or start MySQL + Toolbox:
   ```bash
   docker compose --profile mysql up -d
   ```
3. Run the verification script:
   ```bash
   HIVEGATE_API_KEY=your-key bash scripts/verify.sh
   ```
