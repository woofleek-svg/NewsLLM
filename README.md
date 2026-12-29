# NewsLLM

[![CI](https://github.com/woofleek-svg/NewsLLM/actions/workflows/ci.yml/badge.svg)](https://github.com/woofleek-svg/NewsLLM/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Automated AI news aggregator and alerting system for homelab deployment. Pulls articles from RSS feeds via Miniflux, summarizes and scores them using a local LLM (Qwen 3.5 via llama.cpp), and serves structured results through an MCP server for AI-assisted briefings and email delivery.

```
┌─────────────────┐      ┌──────────────────┐      ┌──────────────────┐
│   Miniflux +    │      │  Python LLM      │      │  Output Postgres │
│   Postgres      │─────>│  Processor       │─────>│                  │
│   (Ingestion)   │ API  │                  │ SQL  │                  │
└─────────────────┘      └──────┬───────────┘      └────────┬─────────┘
                                │                           │
                                v                           v
                         ┌─────────────┐            ┌──────────────┐
                         │ Qwen 3.5    │            │  MCP Server  │
                         │ (llama.cpp) │            │  (HTTP)      │
                         └─────────────┘            └──────────────┘
```

## Features

- **RSS ingestion** via Miniflux with automatic polling, deduplication, and category support
- **LLM-powered analysis** — each article gets a 2-3 sentence summary, topic tags, named entity extraction, and a 3-tier urgency score (routine / notable / breaking)
- **MCP server** with progressive discovery tools — list sources, get briefings, search by keyword/tag, drill into articles
- **Themed email briefings** — styled HTML emails with article thumbnails, grouped by urgency, with customizable themes per category (edit `themes.json` — no code changes needed)
- **Configurable retention** — `PURGE_INTERVAL_HOURS` controls the rolling window (48 hours by default) and runs even when ingestion is idle.
- **Image extraction** — pulls article images from RSS enclosures or content HTML
- **Network isolation** — Miniflux DB is firewalled from everything except Miniflux itself

## Prerequisites

- Docker and Docker Compose
- A running LLM server with an OpenAI-compatible API (tested with Qwen 3.5 35B Q4 via llama.cpp; also supports Ollama, vLLM, or any compatible endpoint)
- (Optional) SMTP credentials for email briefings (Gmail with [app password](https://support.google.com/accounts/answer/185833), or any SMTP server)

## Quick Start

You need Docker Engine with Compose v2 and an OpenAI-compatible LLM endpoint. Python is only needed for local development and tests.

```bash
git clone https://github.com/woofleek-svg/NewsLLM.git
cd NewsLLM
cp .env.example .env
# Edit .env: choose passwords, set LLM_URL/LLM_MODEL, and add SMTP details if wanted.

docker compose up -d --build postgres-miniflux postgres-output miniflux
```

Open Miniflux at `http://localhost:8085`, add RSS feeds and categories, then create an API key under **Settings → API Keys**. Put that key in `.env` as `MINIFLUX_API_KEY` and restart the processor:

```bash
docker compose up -d --build news-processor mcp-server
docker compose ps
```

The services are:

- Miniflux UI: `http://localhost:8085`
- MCP streamable HTTP: `http://localhost:8100/mcp`
- Processor liveness: `http://localhost:9090/healthz`
- Processor readiness: `http://localhost:9090/readyz`
- MCP liveness: `http://localhost:9091/healthz`
- MCP readiness: `http://localhost:9091/readyz`

`/healthz` reports process liveness. `/readyz` returns **503** when the output Postgres database is unavailable; Compose healthchecks use the readiness endpoints.

To validate the example configuration without starting containers:

```bash
docker compose --env-file .env.example config --quiet
```

Database passwords are interpolated into the connection URLs, so use URL-safe values containing letters, numbers, `_`, or `-`.

## Services

| Service | Port | Purpose |
|---|---|---|
| `miniflux` | 8085 | RSS reader UI and API |
| `postgres-miniflux` | — | Miniflux internal database |
| `postgres-output` | — | Processed articles database |
| `news-processor` | — | LLM processing pipeline |
| `mcp-server` | 8100 | MCP tool server (streamable-http) |

## MCP Tools

The MCP server exposes these tools for AI clients:

| Tool | Description |
|---|---|
| `list_sources()` | List all available news categories and feeds with article counts |
| `get_briefing(category, hours, limit)` | Get a briefing of recent articles, prioritized by urgency |
| `search_news(query, category, urgency_min, limit)` | Keyword/tag search with relevance ranking |
| `get_article(article_id)` | Get full details for a specific article by its ID |
| `get_breaking(hours)` | Check for breaking news alerts (urgency score 3) |
| `get_stats()` | Get a quick overview of the news database |
| `list_themes()` | List available email themes with their names and color descriptions |
| `email_briefing(subject, category, hours, limit, intro, theme, recipients)` | Build and email a themed HTML news briefing directly from the database |
| `send_email(subject, body, recipients)` | Send a short custom email notification |


### Connecting an MCP Client

The server uses streamable-http transport at `http://<host>:8100/mcp` by default. Set `MCP_PORT` if you need a different host port.

**Security note:** the MCP endpoint does not implement authentication. Keep it on a trusted homelab network or place it behind your existing authenticated proxy before exposing it beyond your LAN.

**Claude Desktop / Claude Code:**
```json
{
  "mcpServers": {
    "newsllm": {
      "url": "http://localhost:8100/mcp"
    }
  }
}
```

### AI Agent Prompt Templates

If you're using an AI agent (Goose, Claude, etc.) to send briefings on a schedule, use these templates:

**System instructions** (hidden from user):
```
You are a news briefing assistant connected to NewsLLM, an AI-powered news
aggregator. Your job is to compile and email news briefings using the NewsLLM
MCP tools. Always use email_briefing() to send emails — never try to build
HTML yourself. Use list_themes() to see available themes and match them to
the category (e.g. theme="cleveland" for Cleveland, theme="chicago" for
Chicago). Keep intro text concise and professional. Default to 24 hours
unless told otherwise.
```

**Prompt — City briefing:**
```
Send a Cleveland news briefing email. Use category="Cleveland",
theme="cleveland", subject "Cleveland News Briefing — {today's date}",
and intro "Here's your daily Cleveland news roundup, sorted by importance."
```

**Prompt — All categories:**
```
Send a news briefing email for all categories from the last 24 hours.
Use theme="default", subject "Daily News Briefing — {today's date}",
and intro "Here's your daily news roundup, sorted by importance."
```

**Prompt — Breaking alerts only:**
```
Check for breaking news using get_breaking(). If any exist, use send_email()
to send a short alert with the headlines and links. If none, do nothing.
```

Swap the category, theme, and subject to create variants for different cities or topics.

## Configuration

All configuration is via environment variables in `.env`. See [.env.example](.env.example) for the full list.

The processor validates configuration at startup. `MINIFLUX_URL`, `MINIFLUX_API_KEY`, and `OUTPUT_DB_URL` must be non-empty. `POLL_INTERVAL`, `MAX_CONTENT_LENGTH`, `MAX_WORKERS`, `PURGE_INTERVAL_HOURS`, and health ports must be positive; `MAX_RETRIES=0` is allowed to disable retries. Replace the `changeme_...` example passwords and placeholder API keys — placeholder credentials are rejected with an actionable startup error.

Key settings:

| Variable | Default | Description |
|---|---|---|
| `LLM_BACKEND` | `llama.cpp` | Backend type: `llama.cpp`, `litellm`, `ollama`, `vllm`, or `generic` |
| `LLM_URL` | `http://host.docker.internal:8080/v1/chat/completions` | Chat completions endpoint |
| `LLM_URLS` | — | Optional comma-separated endpoints for round-robin load balancing; overrides `LLM_URL` |
| `LLM_MODEL` | `qwen3.5-35b` | Model name passed to the API |
| `LLM_API_KEY` | — | Bearer token (required for vLLM with auth) |
| `MINIFLUX_API_KEY` | — | Miniflux API key; required before processing starts |
| `POLL_INTERVAL` | `300` | Seconds between Miniflux polls |
| `MAX_CONTENT_LENGTH` | `64000` | Max article chars sent to the LLM |
| `MAX_RETRIES` | `1` | Retries on malformed LLM output before writing to `failed_articles` |
| `MAX_WORKERS` | `3` | Concurrent LLM requests per processing cycle |
| `PURGE_INTERVAL_HOURS` | `48` | Retention window for processed and failed articles |
| `MCP_PORT` | `8100` | Host and container port for the MCP endpoint |
| `PROCESSOR_HEALTH_PORT` | `9090` | Processor health server port |
| `MCP_HEALTH_PORT` | `9091` | MCP health server port |
| `SMTP_HOST` | `smtp.gmail.com` | SMTP server hostname |
| `SMTP_PORT` | `587` | SMTP server port |
| `SMTP_USER` / `SMTP_PASSWORD` | — | SMTP credentials for email briefings |
| `EMAIL_RECIPIENTS` | — | Comma-separated default email recipients |
| `EMAIL_RATE_LIMIT` | `10` | Emails per minute; `0` disables the limit |

### LLM Backend Examples

**LiteLLM** (proxied local models):
```env
LLM_BACKEND=litellm
LLM_URL=http://192.168.1.100:8080/v1/chat/completions
LLM_MODEL=qwen3.5-35b
```

**llama.cpp:**
```env
LLM_BACKEND=llama.cpp
LLM_URL=http://192.168.1.100:8080/v1/chat/completions
LLM_MODEL=qwen3.5-35b
```

**Ollama:**
```env
LLM_BACKEND=ollama
LLM_URL=http://192.168.1.100:11434/v1/chat/completions
LLM_MODEL=qwen3:32b
```

**vLLM:**
```env
LLM_BACKEND=vllm
LLM_URL=http://192.168.1.100:8000/v1/chat/completions
LLM_MODEL=Qwen/Qwen3.5-32B-AWQ
LLM_API_KEY=your-api-key
```

**Generic** (any OpenAI-compatible API):
```env
LLM_BACKEND=generic
LLM_URL=https://api.example.com/v1/chat/completions
LLM_MODEL=your-model
LLM_API_KEY=your-key
```

## Urgency Scoring

The LLM scores each article on a 3-tier scale:

- **1 (Routine)** — Scheduled announcements, opinion pieces, feature stories, earnings reports
- **2 (Notable)** — Unexpected policy changes, major product launches, legal actions, leadership changes
- **3 (Breaking)** — Armed conflicts, natural disasters, government collapses, critical infrastructure failures

The prompt instructs the model to prefer lower scores when uncertain to avoid alert fatigue.

## Email Themes

Email briefings support visual themes that can be customized per category. Themes are defined in [`mcp-server/themes.json`](mcp-server/themes.json) and hot-reloaded on each send — no rebuild required.

Built-in themes: `default`, `cleveland`, `chicago`, `tech`, `national`

To add a custom theme, edit `themes.json` and add a new entry:

```json
{
  "my-city": {
    "name": "My City Briefing",
    "tagline": "Local News Digest",
    "font": "Georgia, serif",
    "bg_outer": "#1a1a2e",
    "header_from": "#16213e",
    "header_to": "#0f3460",
    "header_text": "#ffffff",
    "header_sub": "#a8b2d1",
    "badge_bg": "#e94560",
    "accent": "#e94560",
    "tag_bg": "#fce4ec",
    "tag_text": "#880e4f",
    "footer_bg": "#f5f5f5"
  }
}
```

Then use it: `email_briefing(subject="...", category="My City", theme="my-city")`

## Output database migrations

The processor applies versioned SQL migrations from `processor/migrations/` at startup, before processing articles. Each migration runs in its own transaction and is recorded in `schema_migrations`. Fresh output volumes include the current schema directly; existing volumes are marked as legacy schema version 1 and upgraded automatically. Migration version 2 adds `prompt_version` and marks existing articles as prompt version `1`; new articles store the configured `PROMPT_VERSION`.

Query the applied schema and prompt versions with:

```bash
docker compose exec postgres-output psql -U newsagent -d news_output \
  -c 'SELECT version, name, applied_at FROM schema_migrations ORDER BY version;'
docker compose exec postgres-output psql -U newsagent -d news_output \
  -c 'SELECT prompt_version, COUNT(*) FROM processed_articles GROUP BY prompt_version;'
```

Before an upgrade, back up the output database:

```bash
docker compose exec postgres-output pg_dump -U newsagent -d news_output -Fc -f /tmp/news_output.dump
docker cp "$(docker compose ps -q postgres-output):/tmp/news_output.dump" ./news_output.dump
```

After upgrading the processor image, recreate `news-processor` with `docker compose up -d --build news-processor`. Startup fails rather than processing articles if a migration cannot be applied.

For rollback, restore the previous processor image and recreate `news-processor`. The additive `prompt_version` column and migration history are harmless to the previous schema. Do not drop either automatically; restore `news_output.dump` only if data loss must be reversed, using a new backup first.

## Project Structure

```
NewsLLM/
├── docker-compose.yml        # All services and network isolation
├── .env.example              # Configuration template
├── init-output-db.sql        # Output database schema
├── shared/                   # URL helpers copied into both images
├── processor/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── main.py               # LLM processing pipeline
│   ├── schema_migrations.py  # Transactional output schema upgrades
│   ├── migrations/           # Versioned output database SQL migrations
│   └── test_*.py             # Processor unit and integration tests
├── mcp-server/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── server.py             # MCP tool server + email
│   ├── themes.json           # Email theme definitions (hot-reloaded)
│   └── test_*.py             # MCP and email tests
├── .github/workflows/ci.yml  # Tests, lint, Compose, and image builds
└── ai-news-aggregator-implementation-plan.md  # Historical design notes
```

## Development and Contributing

Create an isolated Python environment and install both components' dependencies:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r processor/requirements.txt -r mcp-server/requirements.txt
pip install ruff
```

Run the same checks used by CI:

```bash
(cd processor && pytest)
(cd mcp-server && pytest)
ruff check processor/ mcp-server/ --select=E,F --ignore=E501,E402 --target-version=py312
docker compose --env-file .env.example config --quiet
docker build -t news-processor ./processor
docker build -t news-mcp-server ./mcp-server
```

Keep changes focused, add regression tests for behavioral fixes, and include the verification commands in your pull request. Do not commit `.env` or real credentials.

## Troubleshooting

- **Miniflux returns authentication errors:** confirm `MINIFLUX_API_KEY` is set in `.env`, then run `docker compose up -d --force-recreate news-processor`.
- **The processor cannot reach the LLM on Linux:** `docker-compose.yml` maps `host.docker.internal` to the host gateway. Set `LLM_URL` to an address reachable from the container if your LLM uses a different interface.
- **Port 8100 or a health port is already in use:** change `MCP_PORT`, `PROCESSOR_HEALTH_PORT`, or `MCP_HEALTH_PORT` in `.env` and update the corresponding client/health URL.
- **No articles are purged:** retention runs at the end of every processor cycle, including idle cycles. Check the processor logs and `PURGE_INTERVAL_HOURS`.
- **Email is not sent:** configure `SMTP_USER`, `SMTP_PASSWORD`, and at least one recipient. `EMAIL_RATE_LIMIT=0` disables rate limiting.

## Example Image
<img width="1318" height="2014" alt="image" src="https://github.com/user-attachments/assets/8690e869-176a-4075-a2c1-4b02e6dd3cd7" />

## License

MIT
