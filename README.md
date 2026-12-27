# HiveGate: AI agent runtime

**Let your AI agents act inside your users' accounts, safely.**

[![HiveGate](https://hivegate.dev/assets/og-image.png)](https://hivegate.dev/?utm_source=github-readme)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/hivegate-ai/hivegate/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hivegate-ai/hivegate/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/hivegate-ai/hivegate)](https://github.com/hivegate-ai/hivegate/releases/latest)

HiveGate is an open-source FastAPI service built on [Agno 3](https://github.com/agno-agi/agno). Each user connects Google or Microsoft once. Your agents then work in that user's mail, calendar, contacts, files and tasks as that user, and the run pauses for a yes before an action like sending an email.

> Not a request-routing API gateway like Kong. HiveGate runs AI agents and exposes them over a REST API. It was called Agents Gateway before.

**[Website](https://hivegate.dev/?utm_source=github-readme)** · **[Docs](https://hivegate.dev/docs/?utm_source=github-readme)** · **[Deploy guide](https://hivegate.dev/deploy/?utm_source=github-readme)** · **[Discussions](https://github.com/hivegate-ai/hivegate/discussions)** · **[Roadmap](https://github.com/hivegate-ai/hivegate/issues/72)** · **[Contributors](#contributors)**

## What you get

- **Per-user OAuth** for Google and Microsoft, stored once and refreshed for you
- **Human approval** in the built-in toolkits: actions like sending an email wait until someone approves or declines
- **MCP servers** registered once and attached to any agent, with their headers encrypted
- **Agents, prompts and skills as data**, managed through the API with no redeploy
- **Supervisor teams** with Docker or Kubernetes workers, including Claude Code
- **Tokens and USD cost** recorded for model calls, plus tracing

## A running agent in five commands

```sh
uv tool install hivegate-ai   # or: pipx install hivegate-ai
mkdir my-agents && cd my-agents
hivegate init              # writes compose.yaml and a local .env; then set GOOGLE_API_KEY in .env
docker compose up -d       # Postgres + Qdrant, seeds demo agents
hivegate serve             # http://127.0.0.1:8000/docs
```

See [install notes](#install-notes) for upgrades and container workers. Or deploy the prebuilt image in one click:

[![Deploy on Railway](https://railway.app/button.svg)](https://railway.app/template?template=https://github.com/hivegate-ai/deploy)
[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/hivegate-ai/deploy)
[![Deploy to Koyeb](https://img.shields.io/badge/Deploy%20to-Koyeb-121212?style=for-the-badge&logo=koyeb&logoColor=white)](https://app.koyeb.com/deploy?type=git&repository=github.com/hivegate-ai/deploy)

## See approval work

An agent with the email toolkit, for a user who has connected Gmail. Fields are shortened here; `/docs` has the full schema.

```text
POST /v2/agents/my-assistant/chat
{ "message": "Email Dana that the review moved to Friday", "stream": false,
  "user_id": "u_42", "session_id": "s_1", "timezone": "Europe/London", "locale": "en-GB" }

-> "status": "PAUSED", "run_id": "...",
   "tools": [{ "tool_call_id": "...", "tool_name": "send_email",
               "requires_confirmation": true, "tool_args": { ... } }]

POST /v2/agents/my-assistant/chat/commit
{ "run_id": "...", "stream": false, "user_id": "u_42", "session_id": "s_1",
  "updated_tools": [{ "tool_call_id": "...", "confirmed": true }] }

-> the email goes out from the user's own Gmail, and the run carries on
```

Send `"confirmed": false` and nothing is sent. The agent is told, and replies.

## Why HiveGate, and when you don't need it

[Agno](https://github.com/agno-agi/agno) gives you the agent itself: model calls, tools, memory and teams. Its own [AgentOS](https://docs.agno.com/agent-os/introduction) can also serve agents over HTTP, with sessions, human approval, RBAC and tracing. **If your agents are defined in code and AgentOS covers what you need, use AgentOS.**

HiveGate is for when your agents act *for your users*, in their own accounts, and are managed as data rather than code:

- **Per-user OAuth tokens.** Store each user's Google or Microsoft tokens once. HiveGate refreshes them, and the Gmail, Calendar, Contacts and Drive toolkits act as that user.
- **Approval before risky actions.** A tool call such as sending an email pauses the run until someone approves or denies it through the API.
- **Agents, prompts and skills as data.** Create and version them through the REST API, with no redeploy.
- **Per-tenant knowledge.** Documents are kept per tenant and per collection in Qdrant.
- **Supervisor teams with container workers.** Jobs run in Docker or Kubernetes, including Claude Code and managed-agent workers.
- **A ready-to-deploy service.** A prebuilt image with one-click deploys to Render, Railway and Koyeb, plus Kubernetes and cloud manifests.

## Features

**Users and access**
- **Token Management** - Secure OAuth token storage with auto-refresh
- **Toolkits** - Pre-built integrations for Calendar, Email, Contacts, Drive (Google & Microsoft), plus Claude Code and managed-agent providers

**Agents and teams**
- **Agent Management** - Create, configure, and manage AI agents via REST API
- **Team Orchestration** - Compose agents into teams for multi-agent workflows
- **Supervisor Platform** - Supervisor/worker execution with job queues, approval flows, and containerized runners (Docker & Kubernetes)
- **Skills & Evaluations** - Reusable skill definitions and a built-in evaluation framework for agent quality
- **Knowledge Base** - Store and index documents for agent retrieval (Qdrant)
- **Prompts Service** - Versioned prompt templates with pluggable storage (PostgreSQL, LangSmith)

**Running it in production**
- **Usage & Cost Metering** - Every model call recorded with its tokens and USD cost, queryable through the `/usage` API
- **Prompt Caching** - Claude models cache tools, the system prompt and the conversation, so repeat input bills at a fraction of the price
- **Observability** - Pluggable tracing and logging (OpenTelemetry, Sentry, OTLP)

### MCP servers

Register an HTTP MCP server once at `/v2/mcp-servers`, then attach it to any agent by id with `PUT /v2/agents/{id}/mcp-servers`. Its headers are encrypted at rest and never returned. Want a server's OAuth setup looked into? [Open an issue](https://github.com/hivegate-ai/hivegate/issues/new/choose).

## Quickstart

### Install notes

Install it as a tool rather than into a project's environment: the package's top-level modules have generic names (`api`, `agents`, `db`) that can clash with other libraries.

To upgrade, run `uv tool upgrade hivegate-ai`, then `hivegate migrate`. To work on HiveGate itself, see [Run from a clone](#run-from-a-clone).

For container workers, install the extra you need: `uv tool install "hivegate-ai[docker]"` or `"hivegate-ai[kubernetes]"`.

### Run from a clone

> Prerequisites: [Docker Desktop](https://www.docker.com/products/docker-desktop) installed and running, Python 3.11+.

#### 1. Clone and configure

```sh
git clone https://github.com/hivegate-ai/hivegate
cd hivegate
cp .env.example .env
```

Edit `.env` **before starting the server**. The server reads it once at startup, so a key exported in another terminal won't reach it.

- Set at least one model provider key. The demo agents use Gemini by default, so set `GOOGLE_API_KEY`. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY`, `ZAI_API_KEY` and `DEEPSEEK_API_KEY` also work.
- For local use, uncomment `AUTH_DISABLED=true` so you can call the API without creating an API key first. Never enable it on a deployment other people can reach.

The database settings in `.env.example` already match the Postgres that Docker Compose starts.

#### 2. Start

```sh
# Start PostgreSQL + Qdrant (seeds demo agents automatically)
docker compose up -d

# Set up the Python environment
./scripts/dev_setup.sh && source .venv/bin/activate

# Start the API server
./scripts/start_server.sh
```

#### 3. Explore

```sh
# API docs (interactive)
open http://localhost:8000/docs

# List demo agents (works without an API key because of AUTH_DISABLED=true)
curl http://localhost:8000/v2/agents

# Get a specific agent
curl http://localhost:8000/v2/agents/demo-assistant
```

#### 4. Chat with an agent

```sh
curl -X POST http://localhost:8000/v2/agents/demo-assistant/chat \
  -H "Content-Type: application/json" \
  -d '{
    "message": "What can you help me with?",
    "user_id": "user1",
    "session_id": "session1",
    "timezone": "UTC",
    "locale": "en",
    "stream": false
  }'
```

If the reply mentions an invalid API key, check the model key in `.env` and restart the server. To pick a different model, see [Choosing a model](#choosing-a-model).

#### 5. Stop services

```sh
docker compose down        # Keep data
docker compose down -v     # Reset everything
```

## Project Structure

```
hivegate/
├── agents/                 # Model factory, model aliases, pricing
├── api/                    # FastAPI application
│   ├── routes/v2/          # V2 API endpoints (agents, teams, knowledge, tokens,
│   │                       #   prompts, skills, approvals, engines, targets)
│   ├── services/           # Shared services (auth, logging, knowledge)
│   └── observability/      # Tracing and logging providers
├── supervisor/             # Supervisor/worker orchestration
│   ├── queue/              # Job queue (producer, consumer, CRUD)
│   ├── pack/               # Agent pack loader/exporter
│   └── plugins/            # Plugin generator
├── remote_agent/           # Containerized worker runner (Docker & K8s runtimes)
├── prompts/                # Prompts service (parser, service, storage backends)
├── toolkits/               # Agno agent toolkits (Calendar, Email, Contacts,
│                           #   Drive, Claude Code, managed agents)
├── workspace_suite/        # Vendor-agnostic workspace integrations (Google, Microsoft)
├── evals/                  # Agent evaluation framework
├── db/                     # Database models and migrations
├── deploy/                 # Deployment manifests (aws, azure, gcp, generic)
└── scripts/                # Development and deployment scripts
```

## API Overview

All endpoints are documented at `/docs`. Key endpoints:

| Resource | Endpoint | Description |
|----------|----------|-------------|
| Agents | `GET/POST /v2/agents` | List and create agents |
| Agent Chat | `POST /v2/agents/{id}/chat` | Chat with an agent |
| Teams | `GET/POST /v2/teams` | List and create teams |
| Team Run | `POST /v2/teams/{id}/runs` | Execute a team |
| Knowledge | `GET/POST /v2/knowledge/{tenant_id}` | Manage knowledge entries |
| Tokens | `GET/POST /v2/users/{user_id}/tokens` | Manage OAuth tokens |
| Prompts | `GET/POST /v2/prompts` | Manage prompt templates |
| Skills | `GET/POST /v2/skills` | Manage reusable skill definitions |
| MCP Servers | `GET/POST /v2/mcp-servers`, `PUT /v2/agents/{id}/mcp-servers` | Register MCP servers once and attach them to agents by id; header values are stored encrypted and never returned |
| Engines | `GET/POST /v2/engines` | Manage supervisor execution engines |
| Targets | `GET/POST /v2/targets` | Manage supervisor run targets |
| Approvals | `GET/POST /v2/approvals` | Review and decide on pending job approvals |
| Usage | `GET /usage/{live,summary,timeseries,calls,prices}` | Token usage and cost per agent, model and time bucket |

### Authentication

**V2 API** (`/v2/*`): API key via `X-API-Key` header
```bash
curl -H "X-API-Key: agw_xxxxx" http://localhost:8000/v2/agents
```

**Admin API** (`/admin/*`): Admin secret via `X-Admin-Secret` header
```bash
curl -H "X-Admin-Secret: your-secret" http://localhost:8000/admin/api-keys
```

**Usage API** (`/usage/*`): an API key with the `usage:read` scope, or the admin secret.
A key whose only scope is `usage:read` is refused on `/v2`, so a usage dashboard's key can't call agents.

**Development**: Set `AUTH_DISABLED=true` to bypass authentication.

## Choosing a model

A chat request may name a `model`; otherwise the gateway uses `DEFAULT_CHAT_MODEL`
(env), else `gemini-3-flash-preview`. Besides pinned ids (`claude-sonnet-4-6`,
`gpt-5.4`, ...), `model` accepts a **latest-of-a-tier alias** that follows the vendor's
newest model in that tier without a code change, and never moves to a pricier tier:

| Vendor | Aliases |
|---|---|
| Anthropic | `anthropic:haiku-latest`, `anthropic:sonnet-latest`, `anthropic:opus-latest` |
| OpenAI | `openai:luna-latest`, `openai:terra-latest`, `openai:sol-latest`, `openai:astra-latest` |
| Google | `google:flash-lite-latest`, `google:flash-latest`, `google:pro-latest` |
| xAI | `xai:grok-latest` |

Z.ai GLM models (`glm-5.3`, `glm-5.3-flashx`, `glm-5.3-flash`, `glm-5.2`) are pinned ids only - Z.ai
documents no model-listing endpoint to resolve an alias against. DeepSeek has two:
`deepseek-flash` (itself a moving name, now V4.1-Flash) and `deepseek-v4-pro`. OpenAI models run
on the Responses API: GPT-6 calls tools on Chat Completions only with reasoning off.

The gateway resolves an alias by listing the vendor's models through its SDK and
taking the newest one in the tier (`agents/model_resolver.py`), caches the answer
for a day, and falls back to a known model for the tier if the vendor can't be
asked. The resolution is logged (`Model alias anthropic:sonnet-latest -> ...`).
For example, `DEFAULT_CHAT_MODEL=anthropic:sonnet-latest`.

Claude models run with prompt caching on: the tools and system prompt are cached once per
agent, and the growing conversation is cached between round trips. Cached input bills at 0.1x
the input price (cache writes at 1.25x, 5-minute TTL).

## Usage and cost

Every chat, commit, MCP and team run - streamed or not, including failed, refused and
abandoned ones - writes a row to `token_usage` with its tokens (input, output, cache,
reasoning), round trips, tool calls, duration and `cost_usd`. Recording runs off the event
loop and never fails a call.

Costs come from the price table in `agents/pricing.py` (Anthropic, Gemini, OpenAI). A model
with no known price is reported as unpriced, never guessed; `/usage/summary` counts those in
`unpriced_calls` and `partially_priced_calls`. Add or correct a price without a redeploy:

```sh
PRICING_OVERRIDES='{"my-model": {"input": 5, "output": 25}}'   # USD per million tokens
```

```sh
curl -H "X-API-Key: agw_xxxxx" "http://localhost:8000/usage/summary?group_by=agent"
```

`scripts/usage_from_runs.py` builds a read-only per-agent cost report from Agno's stored runs.

## Toolkits

The `toolkits/` package provides Agno agent toolkits for external service integrations:

| Toolkit | Providers | Tools |
|---------|-----------|-------|
| CalendarToolkit | Google Calendar, Microsoft Calendar | schedule_meeting, list_events, cancel_meeting |
| EmailToolkit | Gmail, Outlook | send_email, search_emails, create_draft |
| ContactsToolkit | Google Contacts, Microsoft Contacts | create_contact, search_contacts, list_contacts |
| DriveToolkit | Google Drive, OneDrive | list_files, get_file_info, read_file |
| TasksToolkit | Google Tasks, Microsoft To Do | list_tasks, create_task, complete_task |

All toolkits support:
- Confirmation-based workflow (user reviews before execution)
- OAuth token management with auto-refresh
- Graceful authentication fallback

See [`toolkits/README.md`](toolkits/README.md) for detailed documentation.

## Development

### Setup

```sh
# Install uv (package manager)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Create virtual environment and install dependencies
./scripts/dev_setup.sh
source .venv/bin/activate
```

### Code Quality

```sh
# Run validation (format, lint, type check)
./scripts/run_validate.sh

# Run tests
pytest tests/v2/
```

### Dependencies

```sh
# Edit pyproject.toml, then regenerate requirements.txt
./scripts/generate_requirements.sh

# Upgrade all dependencies
./scripts/generate_requirements.sh upgrade
```

## Deployment

### One-Click Deploy

| Platform | Configuration | Script |
|----------|---------------|--------|
| [Railway](https://railway.app/template?template=https://github.com/hivegate-ai/deploy) | `railway.toml` | `scripts/deploy_to_railway.sh` |
| [Render](https://render.com/deploy?repo=https://github.com/hivegate-ai/deploy) | `render.yaml` | `scripts/deploy_to_render.sh` |
| [Koyeb](https://app.koyeb.com/deploy?type=git&repository=github.com/hivegate-ai/deploy) | `koyeb.yaml` | `scripts/deploy_to_koyeb.sh` |

### Cloud Platforms

Platform-specific deployment manifests and guides live under `deploy/`:

| Target | Path |
|--------|------|
| AWS (ECS + CloudFormation) | [`deploy/aws/`](deploy/aws/) |
| Azure (Container Apps + Bicep) | [`deploy/azure/`](deploy/azure/) |
| Google Cloud Run | [`deploy/gcp/`](deploy/gcp/) |
| Generic (docker-compose, Kubernetes) | [`deploy/generic/`](deploy/generic/) |

### Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASS`, `DB_DATABASE` | Yes | PostgreSQL connection |
| `ADMIN_SECRET` | Yes (prod) | Admin endpoint authentication |
| `GOOGLE_API_KEY` | * | Google/Gemini API key |
| `OPENAI_API_KEY` | * | OpenAI API key |
| `ANTHROPIC_API_KEY` | * | Anthropic API key |
| `XAI_API_KEY` | * | xAI API key (Grok models) |
| `ZAI_API_KEY` | * | Z.ai API key (GLM models) |
| `DEEPSEEK_API_KEY` | * | DeepSeek API key |
| `DOCS_ENABLED` | No | Default: `true`. Controls the OpenAPI documentation endpoints at `/docs` and `/redoc`; set to `false` to disable them. |
| `CORS_ORIGIN_LIST` | No | Default: `[]`. Additional allowed CORS origins. `http://localhost` and `http://localhost:3000` are always added to the configured origins, with duplicates removed. |
| `BRIGHT_DATA_API_KEY` | No | Bright Data API key; required to use the Bright Data toolkit |
| `BRIGHT_DATA_WEB_UNLOCKER_ZONE` | No | Bright Data Web Unlocker zone (default: `web_unlocker1`) |
| `BRIGHT_DATA_SERP_ZONE` | No | Bright Data SERP zone (default: `serp_api1`) |
| `QDRANT_URL` | No | Qdrant vector database URL |
| `KNOWLEDGE_EMBEDDER` | No | Default: `google:gemini-embedding-001`. The embedder for knowledge ingestion and `search_knowledge_base`, as `<provider>[:<model>]`, e.g. `openai:text-embedding-3-small`, `voyageai:voyage-3`, `ollama:nomic-embed-text`, `fastembed:BAAI/bge-small-en-v1.5`. It needs that provider's credentials (`GOOGLE_API_KEY`, `OPENAI_API_KEY`, `VOYAGE_API_KEY`, `OLLAMA_HOST`, ...), not the chat model's. `fastembed`, `voyageai` and the other optional providers need their package installed |
| `KNOWLEDGE_EMBEDDER_DIMENSIONS` | No | The embedding size, when the provider's default is wrong for the model: Ollama assumes 4096, and OpenAI leaves Qdrant at 1536, which is wrong for `text-embedding-3-large` (3072) |
| `KNOWLEDGE_COLLECTION` | No | Default: `unified_knowledge`. The Qdrant collection. A collection keeps the vector size it was created with, so switching embedders means a new collection and re-ingesting; a mismatch is logged at startup and indexing and search are refused |
| `SECRET_TOKEN_ENC_KEY` | For OAuth tokens | Fernet key that encrypts stored OAuth tokens. Storing a token fails without it. Generate one with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` |
| `PRICING_OVERRIDES` | No | JSON of per-model prices for [usage metering](#usage-and-cost) |

\* At least one LLM API key is required.

See the [Observability](#observability) section for tracing/logging configuration.

## Database Schema

| Schema | Tables | Purpose |
|--------|--------|---------|
| `public` | agent_info, team_info, team_agent, knowledge_entries, user_tokens, api_keys, token_usage | Core data |
| `prompts` | prompts | Prompt templates |
| `ai` | (auto-created) | Agno agent sessions & memories |

### Setup

```bash
# Run migrations (auto-runs on first docker compose up)
psql -h $DB_HOST -U $DB_USER -d $DB_DATABASE -f db/migrations/setup.sql
```

## Observability

Pluggable tracing and logging using OpenTelemetry:

| Variable | Default | Options |
|----------|---------|---------|
| `OTEL_TRACING_BACKEND` | `console` | `console`, `otlp`, `sentry` |
| `OTEL_LOGGING_BACKEND` | `console` | `console`, `otlp`, `logtail` |

**Example: Production with Sentry**
```sh
OTEL_TRACING_BACKEND=sentry
SENTRY_DSN=https://xxx@sentry.io/xxx
```

**Example: Cloud-native with OTLP**
```sh
OTEL_TRACING_BACKEND=otlp
OTEL_LOGGING_BACKEND=otlp
OTEL_OTLP_ENDPOINT=http://collector:4317
```

## Contributors

HiveGate is built in the open, and these people have contributed to it:

<!-- contributor avatars -->
<p>
<a href="https://github.com/cestercian"><img src="https://github.com/cestercian.png?size=96" width="48" height="48" alt="@cestercian" title="@cestercian"></a>
<a href="https://github.com/rathi-mohit"><img src="https://github.com/rathi-mohit.png?size=96" width="48" height="48" alt="@rathi-mohit" title="@rathi-mohit"></a>
<a href="https://github.com/shashank1027"><img src="https://github.com/shashank1027.png?size=96" width="48" height="48" alt="@shashank1027" title="@shashank1027"></a>
<a href="https://github.com/ompatil1906"><img src="https://github.com/ompatil1906.png?size=96" width="48" height="48" alt="@ompatil1906" title="@ompatil1906"></a>
<a href="https://github.com/coughlmao"><img src="https://github.com/coughlmao.png?size=96" width="48" height="48" alt="@coughlmao" title="@coughlmao"></a>
<a href="https://github.com/yusufthecoder474"><img src="https://github.com/yusufthecoder474.png?size=96" width="48" height="48" alt="@yusufthecoder474" title="@yusufthecoder474"></a>
<a href="https://github.com/Arun100203"><img src="https://github.com/Arun100203.png?size=96" width="48" height="48" alt="@Arun100203" title="@Arun100203"></a>
<a href="https://github.com/rajshadow"><img src="https://github.com/rajshadow.png?size=96" width="48" height="48" alt="@rajshadow" title="@rajshadow"></a>
<a href="https://github.com/arpitkjaiswal"><img src="https://github.com/arpitkjaiswal.png?size=96" width="48" height="48" alt="@arpitkjaiswal" title="@arpitkjaiswal"></a>
<a href="https://github.com/rayulumukku"><img src="https://github.com/rayulumukku.png?size=96" width="48" height="48" alt="@rayulumukku" title="@rayulumukku"></a>
<a href="https://github.com/visveshkhanna"><img src="https://github.com/visveshkhanna.png?size=96" width="48" height="48" alt="@visveshkhanna" title="@visveshkhanna"></a>
<a href="https://github.com/InesZenkri"><img src="https://github.com/InesZenkri.png?size=96" width="48" height="48" alt="@InesZenkri" title="@InesZenkri"></a>
<a href="https://github.com/Vancir"><img src="https://github.com/Vancir.png?size=96" width="48" height="48" alt="@Vancir" title="@Vancir"></a>
</p>

- [@cestercian](https://github.com/cestercian) — documented `DEFAULT_CHAT_MODEL` (#76), the
  project's first outside contribution
- [@rathi-mohit](https://github.com/rathi-mohit) — corrected the `cors_origin_list`
  documentation (#101)
- [@shashank1027](https://github.com/shashank1027) — added a test that keeps `.env.example`
  in sync with `ApiSettings` (#103)
- [@ompatil1906](https://github.com/ompatil1906) — made the agent debug setting honour
  `AGENT_DEBUG_MODE` (#114)
- [@coughlmao](https://github.com/coughlmao) — made `build_mcp_toolkits` warn when it drops
  an MCP server, naming the server and its transport (#146), and mapped the OAuth discovery
  metadata of Atlassian's hosted MCP server (#141)
- [@yusufthecoder474](https://github.com/yusufthecoder474) — documented `DOCS_ENABLED` and
  `CORS_ORIGIN_LIST` in the README environment table (#145)
- [@Arun100203](https://github.com/Arun100203) — fixed `docker compose up --wait` by removing
  the Qdrant healthcheck that always failed (#154), and mapped the OAuth discovery metadata
  of GitHub's hosted MCP server (#139)
- [@rajshadow](https://github.com/rajshadow) — made `POST /v2/agents/{id}/session/clear` actually
  delete the session and its runs, instead of reporting success and keeping them (#161), and
  made a failed model call return an error (502, or an SSE `error` event when streaming)
  instead of a 200 with the provider's error as the reply (#205), and started the Tasks toolkit:
  the shared task models and provider protocol (#219), the Google Tasks provider (#221), the
  Microsoft To Do provider (#224), the Tasks service and toolkit (#231), Tasks in native chat
  (#241) and Tasks approvals in the console CLI (#251), and made reconnecting an integration
  evict the stale cached token and keep raw OAuth errors out of refresh failures (#230), and
  made declining every call in a paused run resume it so the model can reply (#254), and added
  a Decline choice to the CLI's confirmation dialog (#257), and made the CLI print the gateway's
  JSON reply to a streaming commit (#259), and made a commit accepted only from the chat that
  started the run: same API key, user, session and agent or team (#266), and made an approved
  call run only against the provider it was planned for, or answer 409 if that provider is gone (#269),
  and made a commit whose model call fails answer like a failed chat, a 502 or an SSE `error` event (#271),
  and made that failure say what became of each call the user decided: ran, failed or declined (#273),
  and made a team commit apply the user's decisions to its member agents' calls, instead of
  ignoring them and answering `completed` (#280), and made a team commit check only the entries
  it decides on, so the team CLI can send back the whole paused list (#284), and made a failed
  team commit say what became of each decided call, its member agents' included (#299), and made
  a team commit fail with a 502 when an approved member call never ran, instead of answering
  `completed` (#306), and made a team commit fail with a 502 when a member's model fails after
  an approved call ran, reporting that call as `ran` (#309)
- [@arpitkjaiswal](https://github.com/arpitkjaiswal) — documented the Bright Data toolkit's three
  settings in the README's Environment Variables table (#147), and made the console CLIs prompt
  for every pending call when a commit pauses again (#283)
- [@rayulumukku](https://github.com/rayulumukku) — made a chat agent with an MCP server it can't
  use (stdio, sse) fail with a 400 naming the server, instead of answering with no tools (#206)
- [@visveshkhanna](https://github.com/visveshkhanna) — inventoried all 141 tools of Neon's MCP
  server, which ones are safe in read-only mode and which should always need approval (#204),
  mapped the OAuth setup of Gamma's and Zite's hosted MCP servers (#202, #203), and made the
  knowledge embedder configurable with `KNOWLEDGE_EMBEDDER`, so knowledge works without a Google
  key (#238), and made chat honour a request's `system_prompt` and `tools` while agno builds the
  full system prompt around the stored one (#237)
- [@InesZenkri](https://github.com/InesZenkri) — made the console CLI print a streaming request's
  error reply (`[error] 410: ...`) instead of crashing with `ResponseNotRead` (#262), and made the
  CLI's `/commit` say there is nothing to commit instead of resending a batch the gateway already
  accepted (#267)
- [@Vancir](https://github.com/Vancir) — found and reported that a worker's
  `run_claude_code_streaming` tool ran without waiting for approval, unlike `run_claude_code` (#298)

There are [good first issues](https://github.com/hivegate-ai/hivegate/labels/good%20first%20issue)
open now, each small and self-contained. Comment on one and it's yours.
[How credit works](CONTRIBUTING.md#how-you-get-credited): your name and what you did are added here.

**I use an AI assistant to keep up with issues and PRs.** It checks the repo every hour and
drafts replies to claims, questions and reviews, which post under my account. Some of those
replies end with a "Generated by Claude Code" line. Decisions about merging, priorities and the
roadmap stay with me, and if a reply looks wrong, say so in the thread and I'll correct it.

## Support

[![GitHub stars](https://img.shields.io/github/stars/hivegate-ai/hivegate?style=social)](https://github.com/hivegate-ai/hivegate/stargazers)
[![Last commit](https://img.shields.io/github/last-commit/hivegate-ai/hivegate)](https://github.com/hivegate-ai/hivegate/commits/main)
[![Discussions](https://img.shields.io/github/discussions/hivegate-ai/hivegate)](https://github.com/hivegate-ai/hivegate/discussions)
[![Open Source Helpers](https://www.codetriage.com/hivegate-ai/hivegate/badges/users.svg)](https://www.codetriage.com/hivegate-ai/hivegate)
[![Verified on FreeAPI](https://findfreeapi.com/api/badge/hivegate)](https://findfreeapi.com/en/service/hivegate)

- [Agno Documentation](https://docs.agno.com)
- [Report an Issue](https://github.com/hivegate-ai/hivegate/issues)

## License

MIT License - see [LICENSE](LICENSE) for details.
