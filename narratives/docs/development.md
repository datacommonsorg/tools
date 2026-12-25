# Local Development Guide

This guide covers local setup, development workflows, workspace scripts,
testing, linting, and repository structure for Narratives.

For coding standards and UI conventions, see [`../AGENTS.md`](../AGENTS.md),
[`../FRONTEND.md`](../FRONTEND.md), and
[`../../CODING_GUIDELINES.md`](../../CODING_GUIDELINES.md). For system
architecture and protocols, see [`architecture.md`](architecture.md).

## Contents

- [Prerequisites & installation](#prerequisites--installation)
- [Running locally](#running-locally)
- [Token fields in the debug drawer](#token-fields-in-the-debug-drawer)
- [Workspace scripts](#workspace-scripts)
- [Testing & linting](#testing--linting)
- [Repository layout](#repository-layout)
- [Contributing](#contributing)

## Prerequisites & installation

Run all commands from the `narratives/` directory unless noted otherwise.

### Required tools

- **Node.js 24.22.1 or later 24.x** (pinned in `.nvmrc`) and **pnpm** (pinned
  via `packageManager` in `package.json`). `.npmrc` sets `engine-strict=true`,
  so `pnpm install` fails on a Node.js release outside the `engines` range in
  `package.json` rather than only warning.
- **Python 3.14** and **[`uv`](https://docs.astral.sh/uv/)**. Python
  dependencies are declared in `agent/pyproject.toml` and locked in
  `agent/uv.lock`.

### Install dependencies

```sh
nvm use        # or 'nvm install' if Node 24 is not yet installed
corepack enable
pnpm i
(cd agent && uv sync)
```

> [!NOTE]
> `uv sync` creates and manages `agent/.venv` automatically, and `uv run`
> executes commands inside that environment without manual activation. If you
> modify `agent/pyproject.toml`, run `uv lock` to update `agent/uv.lock` (never
> edit `uv.lock` by hand).

## Running locally

You can run both the frontend and backend locally, or run only the frontend
against an already-deployed Cloud Run backend.

### Option 1: Full stack (UI + local agent)

1. Copy `.env.local.example` to `.env.local` and set your
   [Gemini API key](https://aistudio.google.com):

   ```sh
   cp .env.local.example .env.local
   $EDITOR .env.local      # Set GEMINI_API_KEY="<your-key>"
   ```

   By default, `.env.local.example` points to the public Data Commons MCP
   endpoint:

   ```sh
   MCP_SERVER_URL="https://api.datacommons.org/mcp/v1"
   AGENT_URL="http://localhost:5001"
   ```

   The agent appends `/mcp/v1` to an `MCP_SERVER_URL` that does not include a
   path, such as `http://127.0.0.1:8082`. To use an MCP server that serves the
   endpoint at a different path, set the full URL.

2. Build the UI once:

   ```sh
   pnpm build
   ```

   The local agent serves `index.html` only after a build has staged it into
   `agent/static/`, and `pnpm dev:ui` reads chat availability from that page
   (see [Chat availability under `pnpm dev:ui`](#chat-availability-under-pnpm-devui)).
   Without a build, the page shows chat as enabled whatever the agent's
   setting. Rebuild only when you want to test the compiled SPA.

3. Start the backend agent and frontend dev server in two separate terminals:

   ```sh
   # Terminal 1: Start the Python agent on http://127.0.0.1:5001
   pnpm dev:agent

   # Terminal 2: Start the Vite UI server on http://localhost:3000
   pnpm dev:ui
   ```

   `pnpm dev:agent` loads `.env.local`, composes `agent/config.json` from
   `defaults/` + `config/`, and starts Uvicorn with auto-reload. Set
   `AGENT_PORT` to override port `5001`. The agent writes plain-text logs.
   Run `LOG_FORMAT=json pnpm dev:agent` to write the JSON log entries of a
   deployment instead.

   To preview the unavailable view, start the agent with chat disabled
   (`ENABLE_CHAT=false pnpm dev:agent`, optionally with `UNAVAILABLE_TITLE`
   and `UNAVAILABLE_MESSAGE`) and reload the page.

4. Open `http://localhost:3000` in your browser. Opening
   `http://localhost:3000/?debug` enables the per-turn debug drawer and JSON
   export on settled turns (see
   [Token fields in the debug drawer](#token-fields-in-the-debug-drawer)).

#### Optional: Verify the local agent API directly

You can query the local agent endpoints directly with `curl`:

```sh
# Check health and the resolved MCP endpoint
curl -s http://localhost:5001/agent/health | jq

# Stream a chat response over Server-Sent Events (SSE)
curl -sN -X POST http://localhost:5001/agent/chat/stream \
  -H 'Content-Type: application/json' \
  -d '{"message":"What is the population of France?","turns":[]}'
```

#### Optional: Serve the compiled SPA from the Python server

In production, the FastAPI server serves the compiled UI from `agent/static/`.
To test production static file routing locally on `http://localhost:5001`:

```sh
pnpm build
pnpm dev:agent
```

### Option 2: UI only (against a deployed backend)

If you are only making frontend changes and have a deployed Cloud Run instance,
you can run the Vite dev server without starting the local Python agent:

1. Copy `.env.local.example` to `.env.local` and set `AGENT_URL` to your Cloud
   Run service URL:

   ```sh
   cp .env.local.example .env.local
   $EDITOR .env.local      # Set AGENT_URL="https://<your-instance>.run.app"
   ```

2. Start the Vite dev server:

   ```sh
   pnpm dev:ui             # http://localhost:3000
   ```

Vite's development proxy (`ui/vite.config.ts`) forwards `/agent/*` to
`AGENT_URL`. Restart `pnpm dev:ui` after editing `.env.local`.

If the deployed instance sits behind IAP, the Vite dev server cannot read its
chat availability, so the page shows chat as enabled and Vite logs a
`[runtime-config]` warning naming the sign-in redirect.

### Chat availability under `pnpm dev:ui`

Under `pnpm dev:ui`, the page shows the chat availability of the agent at
`AGENT_URL`: on every page load, the Vite dev server fetches the agent's
`index.html` and copies its `#runtime-config` into the page it serves.
`ENABLE_CHAT`, `UNAVAILABLE_TITLE`, and `UNAVAILABLE_MESSAGE` are therefore
set on the agent, not on Vite. The page is fetched from the `AGENT_URL` path,
so an `AGENT_URL` with a subpath (for example `https://<host>/narratives`)
reads the agent mounted there. The fetch does not follow redirects.

When the agent cannot be read (it is stopped, has no build, or answers with a
redirect such as an IAP sign-in), Vite logs a `[runtime-config]` warning with
the reason and either stamps default settings with any local reCAPTCHA keys
(`RECAPTCHA_SESSION_SITE_KEY` / `RECAPTCHA_CHECKBOX_SITE_KEY` from
`narratives/.env.local` or the shell environment) or leaves the element empty
so the page shows chat as enabled. When the agent is reachable and chat is
enabled, agent-provided reCAPTCHA keys take precedence and local keys fill in
any missing ones. A production build leaves the element empty for the agent
server to stamp.

## Token fields in the debug drawer

The debug drawer is available on a settled turn when the page URL has `?debug`
or when the agent's debug report mode is `on` (see
[Turn debug reports](deployment.md#turn-debug-reports-debug_report-debug_report_tables-and-build_sha)).
Its Tokens tab shows the token counts that Gemini reported for the turn. The
Token totals section covers the whole turn:

| Field | Meaning | Report value |
| :--- | :--- | :--- |
| Prompt tokens | Tokens in the prompt, cached tokens included | `prompt_token_count` |
| Cached tokens | Prompt tokens that Gemini read from its cache | `cached_content_token_count` |
| Uncached prompt | Prompt tokens minus Cached tokens | Computed in the browser |
| Cache hit rate | Cached tokens as a share of Prompt tokens | Computed in the browser |
| Candidate tokens | Tokens in the model's response | `candidates_token_count` |
| Thought tokens | Tokens of the model's thinking | `thoughts_token_count` |
| Tool-use prompt | Tokens in tool-use prompts | `tool_use_prompt_token_count` |
| Total tokens | The total that Gemini reported | `total_token_count` |
| Interrupted streams | Streamed calls that were cut off | `interrupted_stream_calls` |

More detail on some fields:

- **Cache hit rate:** The rate is shown with at most one decimal place. It
  reads `N/A` when Prompt tokens is 0.
- **Tool-use prompt:** Gemini reports this count separately, so Prompt tokens
  does not include it.
- **Total tokens:** As Gemini reports it, the total is the sum of Prompt
  tokens, Candidate tokens, Thought tokens, and Tool-use prompt.
- **Interrupted streams:** This is the number of discovery and synthesis calls
  that stopped before they reported token counts. The other totals do not
  include the tokens of those calls. A count above 0 is shown in the error
  color.

Each card under Token calls covers one model call. Its header shows the phase,
the discovery round when the call has one, and the model. On Vertex AI, a badge
beside the model shows the traffic tier that served the call (`traffic_type`,
for example `ON_DEMAND`). The card then shows the same counts as the totals
under shorter labels (Prompt, Cached, Uncached, Cache hit rate, Candidates,
Thoughts, Tool-use prompt, and Total). A card does not have an Interrupted
streams field.

The Summary counts section of the Overview tab repeats Total tokens and Cache
hit rate. The report values are the same ones that the `chat_turn` log record
holds, and [The `chat_turn` record](deployment.md#the-chat_turn-record) defines
them in full.

## Workspace scripts

All scripts run from `narratives/`:

| Command | Description |
| :--- | :--- |
| `pnpm dev:ui` | Start the Vite frontend dev server on port 3000 (`ui/`) |
| `pnpm dev:agent` | Stage config and start the Python agent dev server on port 5001 (`agent/`) |
| `pnpm build` | Compile the React UI (`ui/dist/`) and stage assets into `agent/static/` and `agent/defaults/` |
| `pnpm build:ui` | Compile the React UI into `ui/dist/` without staging into `agent/` |
| `pnpm test` | Run all unit tests and lint checks (`test:ui`, `test:agent`, and `lint`) |
| `pnpm test:ui` | Run the frontend Vitest unit test suite |
| `pnpm test:agent` | Run the backend Pytest unit test suite |
| `pnpm lint` | Run all type-checking, linting, and formatting checks across UI, agent, and deploy |
| `pnpm lint:ui` | Run TypeScript (`tsc --noEmit`) and Biome checks (`biome check`) |
| `pnpm lint:agent` | Run Ruff (`ruff format --check`, `ruff check`) and `mypy --strict` |
| `pnpm lint:deploy` | Run Terraform (`fmt -check`, `validate`), ShellCheck, and Hadolint |
| `pnpm fix` | Auto-fix formatting and lint issues across UI (Biome), Python (Ruff), and Terraform |

## Testing & linting

Run the full verification suite before opening or updating a pull request:

```sh
pnpm test
```

If formatting or lint checks fail, auto-fix them with:

```sh
pnpm fix
```

### Test organization

- **Frontend (`ui/`):** Vitest unit tests are colocated with source files as
  `*.test.ts` and `*.test.tsx` under `ui/src/`.
- **Backend (`agent/`):** Pytest unit tests are colocated with source modules as
  `*_test.py` under `agent/src/narratives_agent/`. All backend modules and test
  files are type-checked under `mypy --strict`.
- **Analytics golden fixture (`agent/src/narratives_agent/analytics/golden/`):**
  `core_golden.json` holds the exact serialized output of the analytics
  functions over a fixed set of inputs, including the refusal cases, and
  `golden_test.py` fails when the code no longer reproduces it. Never edit
  `core_golden.json` by hand: after a deliberate change, run
  `uv run python -m narratives_agent.analytics.golden.regenerate_golden` from
  `agent/` and review the JSON diff (`--check` reports a stale fixture without
  writing it).

## Repository layout

```
narratives/
├── README.md                  Overview and local/cloud quickstarts
├── AGENTS.md                  Coding conventions and commands for contributors
├── FRONTEND.md                Tailwind v4, theme tokens, and React conventions
├── deploy.sh                  Deployment CLI for Google Cloud Run and Terraform
├── Dockerfile                 Multi-stage build (UI + Python deps + Alpine)
├── .env.local.example         Template for local development environment vars
├── docs/
│   ├── development.md         Local development, testing, and repo layout
│   ├── deployment.md          Cloud Run deployment, customization, and ops
│   └── architecture.md        System architecture, SSE protocol, and state
├── config/                    Instance-specific deployment overrides
│   ├── instance.env           Project, region, instance name, and access mode
│   ├── branding.json          Optional UI theme and branding overrides
│   ├── agent-config.json      Optional model and template variable overrides
│   ├── prompts/               Optional system prompt overrides (*.md)
│   └── assets/                Optional static assets (logos, icons)
├── defaults/                  Default branding, agent config, and prompts
├── schemas/                   JSON Schemas and example configuration files
├── scripts/
│   ├── smoke_container.sh     Pre-deploy in-container runtime smoke test
│   ├── smoke_probe.py         In-container Python probes run by smoke_container.sh
│   └── stage_static.mjs       Copies ui/dist/ and defaults/ into agent/
├── agent/                     Python 3.14 FastAPI backend (managed with uv)
│   ├── pyproject.toml         Dependencies and ruff, mypy, and pytest config
│   ├── uv.lock                Locked Python dependency graph
│   └── src/narratives_agent/
│       ├── dev.py             Local dev server entry point
│       ├── config.py          Config, prompt rendering, and Secret Manager
│       ├── config_model.py    Typed AgentConfig dataclasses and their parser
│       ├── gcp_auth.py        Host-based authentication helpers
│       ├── logging_setup.py   Log line format and Cloud Logging severity
│       ├── settings.py        Environment variable settings
│       ├── telemetry.py       OpenTelemetry and structured logging
│       ├── server/            FastAPI app and routes (spa, chat, system)
│       ├── mcp/               MCP client, capabilities, schemas, and parsers
│       ├── workflows/         Agent loop, discovery, processing, synthesis
│       ├── analytics/         Tables, alignment, summaries, digest, scripts
│       └── gemini/            Gemini SDK client and Pydantic schemas
├── ui/                        React 19 + Vite frontend (managed with pnpm)
│   └── src/
│       ├── components/        React UI components
│       ├── config/            Instance, runtime, nav, and chat copy config
│       ├── hooks/             Session state, SSE streaming, and routing hooks
│       ├── types/             Shared TypeScript interfaces
│       └── utils/             PDF export, formatting, and web component helpers
├── deploy/                    Terraform modules and validation scripts
└── cloudbuild/                Cloud Build CI and deployment pipeline configs
```

## Contributing

Before submitting a pull request:

1. Ensure your changes follow
   [`../../CODING_GUIDELINES.md`](../../CODING_GUIDELINES.md),
   [`../FRONTEND.md`](../FRONTEND.md), and [`../AGENTS.md`](../AGENTS.md).
2. Run the full test and lint suite:

   ```sh
   pnpm test
   ```

3. If your changes affect the UI or build pipeline, verify the production build
   succeeds:

   ```sh
   pnpm build
   ```

4. If you modified files in `schemas/` or `defaults/`, validate the example and
   default configuration files against their JSON Schemas (see
   [`../cloudbuild/pr-validate.yaml`](../cloudbuild/pr-validate.yaml)).
5. Never commit API keys or secrets. Keep local keys in `.env.local` (which is
   gitignored) and production keys in Google Cloud Secret Manager.
