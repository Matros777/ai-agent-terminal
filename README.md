# AI Agent Terminal

**Self-hosted AI agent with 25 built-in tools. Bring your own key, keep your data.**

[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Latest release](https://img.shields.io/github/v/release/Matros777/ai-agent-terminal)](https://github.com/Matros777/ai-agent-terminal/releases)

A local-first alternative to cloud chat UIs: one Python process, a terminal-style web interface,
and a ready toolset — web search, crypto analytics, SEO research, SVG/image generation, memory.
No accounts, no telemetry, no vendor lock-in: any OpenAI-compatible provider works, including local
models via Ollama, LM Studio or vLLM.

![AI Agent Terminal](assets/og-cover.jpg)

## Why

Most "AI agent" projects ship an empty chat and a configuration puzzle: MCP servers, tool schemas,
API keys, environment files. This one ships **working tools out of the box** and asks for one thing —
your model provider key.

- **24 tools, already wired** — each with a description the model can use immediately
- **Any provider** — ASI1, OpenAI, OpenRouter, Groq, DeepSeek, Ollama, LM Studio, vLLM, custom gateways
- **Local-first** — conversations, memory, keys and generated files stay on your machine
- **Terminal-style UI** — dark, keyboard-friendly, mobile-ready PWA
- **Voice input** — mic button next to Send (browser Web Speech API, free, no keys; RU/EN switch in the panel, works on mobile over HTTPS)
- **Attachments & vision** — `+` next to the model picker: upload images and files, paste a screenshot (Ctrl+V) or drag-and-drop; images go to vision models; workspace file manager in Memory (double-click to open)
- **Real artifacts** — code, SVG files, images, reports — not just chat bubbles; every markdown code block has a one-tap copy button

## Screenshots

![Interface](assets/ui.png)

The UI is English by default; the `EN | RU` switch in the top bar changes the interface language and is remembered per browser.


By default the agent works in `/app/workspace` (Docker volume `aat-workspace`), file tools are limited to workspace and shell runs as an unprivileged `sandbox` user (see Security notes; all three restrictions can be changed in Settings → General).

## Tools

| Category | Tools |
| --- | --- |
| Web | `web_fetch`, `http_get`, `news_search`, `crypto_news`, `exa_search` |
| Crypto | `btc_price`, `btc_report`, `btc_klines`, `btc_etf`, `btc_forecast` |
| SEO | `semantic_core` (Google/Yandex suggest), `exa_search` |
| Media | `generate_image` (SVG is written as code in chat and saved automatically) |
| Local files | `read_file`, `write_file`, `list_dir`, `search_text`, `shell` |
| Agent state | `remember`, `recall`, `forget`, `chat_history` |
| Utility | `datetime`, `calculate`, `tunnel` (public SSH tunnel to a local port) |

Tools that need credentials say so honestly instead of failing silently: `exa_search` requires
`EXA_API_KEY`, image generation uses your provider, BTC tools talk to a public observer worker.

## Quick start (Docker)

The easiest way — one command, everything included (Python, SVG renderer, ImageMagick):

```bash
git clone https://github.com/Matros777/ai-agent-terminal.git
cd ai-agent-terminal
cp .env.example .env          # put your provider key into LLM_API_KEY
docker compose up -d --build  # http://localhost:8020
```

Or use the installer:

```bash
curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash
```

Windows (PowerShell, Docker Desktop required):

```powershell
irm https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.ps1 | iex
```

After it starts, open the UI, click the **⚙ gear** in the top bar, and add any
OpenAI-compatible provider: preset (ASI1, OpenRouter, Ollama, LM Studio, Groq, DeepSeek) or a
custom base URL + key. Then fetch the model list, add models, and press **Use**.

## Quick start (from source)

Requirements: Python 3.10+, `librsvg2-bin` (for SVG → PNG preview), optionally ImageMagick.

```bash
git clone https://github.com/Matros777/ai-agent-terminal.git
cd ai-agent-terminal
cp .env.example .env          # put your provider key into LLM_API_KEY
python3 server.py             # http://localhost:8020
```

Optional: `AUTH_EMAIL` + `RESEND_API_KEY` enable email OTP + PIN login. Without them the app is
open on the local machine — fine for a desktop install, not for the public internet.

## Providers

Any OpenAI-compatible endpoint works. Set in `.env`:

```bash
LLM_API_KEY=...                 # your key
LLM_BASE_URL=https://api.asi1.ai/v1
LLM_MODEL=asi1
```

Local models (no cloud, no cost):

```bash
LLM_API_KEY=ollama
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_MODEL=qwen2.5:7b
```

Models without native tool calling still work — the agent falls back to prompt-based tool calls.

## Configuration

See [`.env.example`](.env.example). Every key is optional except your provider key:

| Variable | Purpose |
| --- | --- |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | Main provider |
| `FARM_BASE_URL`, `FARM_API_KEY` | Secondary/local provider shown in the model picker |
| `EXA_API_KEY` | Semantic web search |
| `IMAGE_API_URL`, `IMAGE_MODEL` | Image generation endpoint |
| `BTC_API_BASE` | BTC observer API |
| `AUTH_EMAIL`, `RESEND_API_KEY`, `AUTH_FROM`, `SITE_URL` | Email OTP + PIN login |

## Security notes

Three options in **Settings → General → Security & access**. Defaults: both protections ON,
Full access OFF.

- **Workspace only (ON)** — file tools (`read_file`, `write_file`, `list_dir`, `search_text`,
  `edit_file`, `glob`) work only inside the agent `workspace` folder; `/etc/passwd`, `../` or any
  file outside workspace returns an error. Turn it OFF to let the agent read and change files at
  any path available to the process.
- **Shell isolation (ON)** — shell commands run as a separate unprivileged user `sandbox`: it can
  only see and write inside `workspace`, cannot read `.env`, the `data` folder (chats, API keys,
  login DB) or environment variables with keys. Works in the Docker image and on Linux with a
  configured sandbox user. **Without Docker (plain run on Windows / macOS / Linux) this isolation
  is unavailable** — if the option is ON, shell returns an error; turn it OFF when running
  without Docker.
- **Full access (OFF)** — removes both protections at once: the agent can read and change any
  files and shell runs as your normal user. In Docker that is the whole container (host files are
  not visible unless mounted as volumes). **Without Docker it is your whole machine within your
  user rights**: documents, photos, `.ssh`, browser profiles — everything. Enable it only if you
  trust the agent and need it to fix files outside the workspace.

Recommended: with **Docker** keep the defaults; when running **locally without Docker** set
Workspace only ON, Shell isolation OFF (or turn Full access ON if the agent must work across the
whole machine). Do not expose an instance with these tools to untrusted users.
- Login is **optional** and off by default: it turns on only when an owner email and a Resend
  API key are set (in `.env` or in Settings → General). Without them the app opens directly —
  fine on localhost or a trusted network, not on the public internet. With them you get email
  OTP + PIN, rate limits, IP blocking and HttpOnly session cookies. On a free Resend account
  messages can be sent only to the address the account was registered with.
- Settings → Prompt adds your own lines ON TOP of the built-in system prompt (it never replaces
  it); the JSON answer format and the tool list are added automatically, so the agent keeps working.
- The built-in prompt starts with the hierarchy: the user is БОСС 👑, the agent is Агент 🤖, and the
  agent always addresses the user as «Босс 👑».
- No telemetry. No outbound calls except the provider and the tools you enable.

## Project structure

```
agent.py        agent loop, prompt, provider routing, retries and fallback
real_tools.py   tool registry and implementations
providers.py    user providers and models (Settings → Providers)
server.py       HTTP server, API, static UI, auth guard
auth.py         OTP + PIN login, sessions, rate limits
chats.py        SQLite chat history with FTS search
planner.py      offline planner fallback
index.html      UI
login.html      login screen
css/            styles
assets/         icons and preview images
Dockerfile      container image
docker-compose.yml
install.sh / install.ps1
```

## Roadmap

- [x] Docker image and `docker compose up` install
- [x] Installer scripts (`install.sh`, `install.ps1`)
- [x] Multi-provider picker with model discovery (Settings)
- [x] English/Russian UI localization
- [x] Real SSE streaming (token stream, tool steps, stop button)
- [ ] Provider capability flags (`tools`, `vision`, `json`) and per-model profiles
- [ ] Tool catalog with live self-check status

## Русская версия

См. [README.ru.md](README.ru.md).

## License

GNU AGPL-3.0 — see [LICENSE](LICENSE).
