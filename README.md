# AI Agent Terminal

**Self-hosted AI agent in one Docker container — 37 built-in tools, MCP servers, headless browser, a visible CDP browser window on your computer, cron reports to Telegram and reusable skills. Bring your own key, keep your data.**

🌐 **Website:** [aiagentterminal.space](https://aiagentterminal.space/) — guides (EN / RU), screenshots and downloads · [Русская версия](https://aiagentterminal.space/ru/)

[![GitHub stars](https://img.shields.io/github/stars/Matros777/ai-agent-terminal?style=social)](https://github.com/Matros777/ai-agent-terminal/stargazers)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Latest release](https://img.shields.io/github/v/release/Matros777/ai-agent-terminal)](https://github.com/Matros777/ai-agent-terminal/releases)
[![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker Hub](https://img.shields.io/badge/docker%20hub-matros77%2Fai--agent--terminal-2496ED?logo=docker&logoColor=white)](https://hub.docker.com/r/matros77/ai-agent-terminal)
[![Docker pulls](https://img.shields.io/docker/pulls/matros77/ai-agent-terminal)](https://hub.docker.com/r/matros77/ai-agent-terminal)
[![Docker Compose](https://img.shields.io/badge/docker%20compose-ready-2496ED?logo=docker&logoColor=white)](docker-compose.yml)

> ⭐ **If this project is useful to you, star the repo** — it helps other people find it. [Star on GitHub](https://github.com/Matros777/ai-agent-terminal/stargazers)

A local-first alternative to cloud agent platforms and chat UIs: one Python process, a terminal-style
web interface (installable PWA for desktop and phone), and a ready toolset — web search, crypto
analytics, SEO research, browser automation, Telegram reports, memory, skills. No accounts, no
telemetry, no vendor lock-in: any OpenAI-compatible provider works, including local models via
Ollama, LM Studio or vLLM.

![AI Agent Terminal](assets/og-cover.jpg)

## Why

Most "AI agent" projects ship an empty chat and a configuration puzzle: MCP servers, tool schemas,
API keys, environment files. This one ships **working tools out of the box** and asks for one thing —
your model provider key.

- **37 built-in tools, already wired** — each with a description the model can use immediately
- **MCP without config pain** — Settings → MCP (stdio + streamable HTTP, presets, per-tool toggles),
  or just ask the agent in chat to connect a server; it proposes a confirmation card first
- **Playwright MCP preinstalled** — headless Chromium inside the container: open pages, read the DOM,
  click, fill forms, run JS, read console and network, take screenshots; screenshots are saved to
  `workspace/uploads` and shown in the chat as images
- **Scheduled tasks (cron) with Telegram reports** — daily briefings, monitors, recurring jobs;
  each run is saved to its own chat and sent to Telegram
- **Skills** — markdown recipes in `workspace/skills/` that the agent loads on demand and can write itself
- **Any provider** — ASI1, OpenAI, OpenRouter, Groq, DeepSeek, Ollama, LM Studio, vLLM, custom gateways;
  the model picker shows each model's context window
- **Local-first** — conversations, memory, keys and generated files stay on your machine
- **Terminal-style UI** — dark, keyboard-friendly, mobile-ready PWA, English/Russian switch (`EN | RU`)
- **Voice input** — mic button next to Send (browser Web Speech API, free, no keys; RU/EN switch in the panel, works on mobile over HTTPS)
- **Attachments & vision** — `+` next to the model picker: upload images and files, paste a screenshot (Ctrl+V) or drag-and-drop; images go to vision models; workspace file manager in Memory (double-click or a single tap to open); the right-hand Files panel (📁) opens any file in the built-in viewer (syntax highlighting, line numbers, media preview); message actions on every bubble — copy/delete, plus ✎ edit and ↩ return to input on your own messages
- **Real artifacts** — code, SVG files, images, reports — not just chat bubbles; every markdown code block has a one-tap copy button
- **Safe by default** — file tools limited to `workspace/`, shell runs as an unprivileged `sandbox` user, secrets stay in `data/`; three simple switches in Settings → General

## Screenshots

![Interface](assets/ui-v2.png)

The UI is English by default; the `EN | RU` switch in the top bar changes the interface language and is remembered per browser.

## Features

### Chat & UI
- Real SSE streaming: token stream, tool chips, stop button; the answer starts at the top of the chat for easy reading
- Message actions: bot messages can be copied or deleted; a user message can also be edited **✎** (the message and the reply after it are removed and the new text is resent as a fresh turn; send with the bottom send button, a second click on ✎ or Esc cancels) or returned to the input **↩** (deletes the message and everything after it and puts its text back into the composer)
- Top bar: **+** (new chat), ⚙ Settings, **EN | RU** language switch, 📁 Files; sidebar bottom: Games (Domino, Durak, Blackjack 21 — vs algorithm, model, or model vs model), Memory, Purge, Settings (Restart server lives in Settings → General → Server)
- Attachments: images for vision models, text files injected into the message, binary files referenced by path
- Workspace file manager in Memory and the right-hand Files panel: upload, delete, attach; a single click opens any file in the built-in viewer — syntax highlighting and line numbers for text/code (~60 extensions, horizontal and vertical scroll, window height follows the file size), image lightbox, built-in PDF frame, audio/video player, binary card with Download; large text files over 300 KB are truncated
- **Built-in mini terminal** at the bottom of the right-hand Files panel: a real shell inside the container as the `sandbox` user (working folder = workspace) with a green prompt like `sandbox@open-terminal:~/x402-site$`, `cd` / `cd ..` / `cd folder && command`, pipes, redirects and ↑/↓ history; output is streamed live (SSE) — e.g. `python3 -m http.server 8099 --bind 127.0.0.1` shows server start and request logs immediately; long commands show `… running…` with a red **■** Stop button that kills the process and its children (timeout 30 min); collapsible (▾); dangerous commands are blocked while Approvals is ON; no TTY/stdin (interactive editors/pagers and password prompts do not work, apt-get is unavailable, but `pip3 install --user`, a venv in workspace and local `npm install`/`npx` work)
- Voice input with RU/EN recognition; model picker in the composer with context window labels
- Optional login: owner email + Resend key enable email OTP + PIN, rate limits, IP blocking, HttpOnly session cookies
- Settings tabs: Providers, Models, General, Prompt, Tools, Guide, MCP, Tasks

### Live results in chat (HTML preview and GIF/MP4)
- **HTML/JS live preview** — the agent saves a self-contained `.html` into workspace and answers with a markdown link like `[live.html](workspace/demo/live.html)` — a **▶ Live** button appears next to the link; in the file viewer (double-click an `.html` / `.htm` / `.svg` in Files) the **▶** button in the header opens the same preview
- The page runs in a full-window sandboxed iframe (`allow-scripts`, `allow-forms`, `allow-modals`, `allow-popups`, no same-origin access): animations play in real time, autoplay audio is allowed, ↻ reloads, ✕ / Esc closes
- Files are served by `/api/preview/<token>/<path>` through a short-lived (2 h) HMAC token bound to the page folder — a sandboxed iframe has an opaque origin and does not send the `SameSite=Strict` session cookie, so the token replaces the cookie and the API / rest of the workspace stays closed (expired or foreign-folder token → 403)
- Inside the HTML use **relative paths only** (`style.css`, `app.js`) — root-relative `/...` paths do not resolve in preview
- **GIF / MP4 in the message** — `![alt](workspace/demo/anim.gif)` shows the GIF; `![alt](workspace/demo/anim.mp4)` (also `.webm`, `.mov`, `.m4v`, `.ogv`) plays video inline: autoplay, loop, muted, controls. `/api/files/raw` serves video/audio inline with the right `Content-Type` and HTTP Range support (206); relative paths and the `workspace/` prefix are normalised automatically
- The built-in system prompt has a «ЖИВЫЕ ВИЗУАЛИЗАЦИИ» section that tells the agent to deliver results this way — just ask «сделай анимированную визуализацию в HTML» or «сделай короткий mp4 и покажи в чате»
- **Phones and tablets** — ▶ Live opens the page in a separate browser tab (Chrome / the default browser) instead of the in-app frame; if the tab cannot be opened (popup blocked or error), the HTML file is downloaded automatically so you can open it yourself. The plain link in the message still points to the raw file (download)

### Dialog context
- Settings → General → Dialog context: how much history the model sees (0 = off, N messages, or full history without compression)
- Source: all chats (shared history) or current chat only; old messages stay searchable via the `chat_history` tool
- Settings → Prompt adds your own lines **on top of** the built-in system prompt (it never replaces it), so the JSON answer format and tool list keep working

### MCP servers
- Transports: **stdio** (command + args, e.g. `npx`) and **streamable HTTP** (URL + headers)
- Quick presets: `playwright`, `filesystem`, `memory`, `sequential-thinking`, `everything`, `btc-observer`
- Every MCP tool becomes a model tool named `mcp_<server>_<tool>` and is listed in the system prompt in its own block; switch off a single tool or the whole server
- Keys from Environment/Headers go only to that MCP process and are masked in the UI (`data/mcp.json`, chmod 600)
- With Shell isolation ON, stdio MCP servers run as the `sandbox` user (no access to `data`)
- **Model installs/removes MCP with confirmation**: ask in chat «connect an MCP server for files» or «install btc-observer» → the model calls `propose_mcp` and a confirmation card appears (Connect / Cancel). Nothing starts until you confirm. Setting `mcp_auto_install` (off by default) allows installing without confirmation; removal always asks first (`remove_mcp`)
- **Playwright MCP** is preinstalled and enabled by default (headless Chromium in the container). Image results from any MCP tool are saved to `workspace/uploads` and rendered in the chat as images

### Scheduled tasks (cron) + Telegram
- Settings → Tasks → Telegram bot: create a bot in @BotFather, paste the token, set your chat ID (@userinfobot) and timezone (empty = system time zone), press **Send test**
- Create a task: name, schedule (5-field cron: `minute hour day month weekday`), prompt for the agent, optional per-task chat ID, Telegram on/off, enabled
  - `0 9 * * *` — every day 09:00
  - `*/30 * * * *` — every 30 minutes
  - `0 10 * * 1-5` — weekdays 10:00
- Each run executes the prompt with the agent, saves the report in its own chat «⏰ name» and sends it to Telegram (Bot API `sendMessage`; the same bot also works in Telegram itself — see the Telegram bot section)
- Buttons on every task card: Edit, Run now, Pause/Resume, Delete. Task list shows next run, last status and result
- The agent can manage tasks itself via the `cronjob_manage` tool — just ask in chat: «every day at 9:00 send me a short BTC report to Telegram» (jobs are stored in `data/cron.json`, chmod 600)

### Telegram bot
- Full guide: [aiagentterminal.space/telegram](https://aiagentterminal.space/telegram/) — @BotFather setup in 2 minutes, text, photos and voice tasks, live pages and cron reports
- Settings → General → Telegram bot (the same token and chat ID are also in Settings → Tasks): paste the token from @BotFather and your owner chat ID from @userinfobot, press Save — the bot starts automatically (no restart), sets its own name, description, commands and avatar, and only that chat ID is allowed to use it
- Write any task to the bot: it runs the same agent with all tools; tools are shown as a compact **🛠 Tools** summary (no raw args/results), the answer comes with Markdown formatting, and images (image generation, Playwright screenshots, local files) are sent as photos
- It understands photos (attached for vision models) and voice messages (speech recognition via pydub + SpeechRecognition, up to 3 minutes); bot status messages are in English, the agent answers in the language of your message
- Media in answers: images are sent as photos, `.gif` as an inline animation, `.mp4`/`.webm`/`.mov` as an inline video (supports streaming), audio as audio; workspace paths (`workspace/...` or relative) and `/api/files/raw?path=...` links are resolved automatically. Markdown links to HTML/SVG files in workspace are rewritten into short-lived (2 h) live preview URLs — tap in Telegram to open the page in the phone browser without login (the mobile equivalent of ▶ Live); if a preview URL cannot be built, the HTML file is sent as a document so you can open it in a browser
- Every Telegram conversation is stored in the web History chat list with a **Telegram** badge (`source = telegram`)
- Commands: `/start` and `/help` — help, `/new` — start a new session, `/id` — show chat ID

### Skills
- Markdown files in `workspace/skills/*.md` with front matter `name` and `description`, followed by step-by-step instructions
- The agent sees the list (`skills_list`), loads the full text (`skill_view`) when a task matches, and the names are included in the system prompt automatically (picked up on the next message, no restart)
- Ask the agent in chat «save this as a skill …» and it writes the file itself, or create `workspace/skills/my-skill.md` in the Files panel

### Security & access
Three options in **Settings → General → Security & access**. Defaults: both protections ON, Full access OFF.

- **Workspace only (ON)** — file tools (`read_file`, `write_file`, `list_dir`, `search_text`, `edit_file`, `glob`) work only inside the agent `workspace` folder; `/etc/passwd`, `../` or any file outside workspace returns an error. Turn it OFF to let the agent read and change files at any path available to the process.
- **Shell isolation (ON)** — shell commands run as a separate unprivileged user `sandbox`: it can only see and write inside `workspace`, cannot read the `data` folder (chats, API keys, login DB, MCP/cron configs) or environment variables with keys. Works in the Docker image and on Linux with a configured sandbox user. **Without Docker (plain run on Windows / macOS / Linux) this isolation is unavailable** — if the option is ON, shell returns an error; turn it OFF when running without Docker.
- **Full access (OFF)** — removes both protections at once: the agent can read and change any files and shell runs as your normal user. In Docker that is the whole container (host files are not visible unless mounted as volumes). **Without Docker it is your whole machine within your user rights**: documents, photos, `.ssh`, browser profiles — everything. Enable it only if you trust the agent and need it to fix files outside the workspace.

Recommended: with **Docker** keep the defaults; when running **locally without Docker** set Workspace only ON, Shell isolation OFF (or turn Full access ON if the agent must work across the whole machine). Do not expose an instance with these tools to untrusted users.

- Login is **optional** and off by default: it turns on only when an owner email and a Resend API key are set (Settings → General). With them you get email OTP + PIN login. On a free Resend account messages can be sent only to the address the account was registered with.
- No telemetry. Outbound calls only to the model provider and the tools you enable (Exa, BTC observer, Telegram, MCP servers you add).

## Tools (37 built-in)

| Category | Tools |
| --- | --- |
| Shell & files | `shell`, `read_file`, `write_file`, `edit_file`, `list_dir`, `search_text`, `glob`, `file_info` |
| Web & search | `web_fetch`, `http_get`, `exa_search`, `news_search`, `crypto_news`, `semantic_core` |
| Crypto (BTC Observer) | `btc_price`, `btc_report`, `btc_klines`, `btc_etf`, `btc_forecast` |
| Media & art | `generate_image` (SVG is written as code in chat and saved automatically), `art_search` (Met Museum) |
| Memory & history | `remember`, `recall`, `forget`, `chat_history` |
| Git & tunnel | `git_status`, `git_diff`, `git_commit`, `ssh_tunnel` (public tunnel to a local port) |
| Utility | `datetime`, `calculate` |
| MCP, skills & cron | `propose_mcp`, `remove_mcp`, `skills_list`, `skill_view`, `cronjob_manage` |
| Browser (CDP) | `browser` — a real visible Chrome/Edge window on your computer (through the host bridge `AAT Bridge`): open pages, tabs, page text, JS, screenshots, clicks, typing, keys; on/off in Settings → General |

Tools that need credentials say so honestly instead of failing silently: `exa_search` needs an Exa key
(Settings → General), image generation uses your provider, BTC tools talk to a public observer worker.

MCP servers add more tools on top (Playwright MCP alone brings 25: `browser_navigate`, `browser_click`,
`browser_snapshot`, `browser_take_screenshot`, `browser_evaluate`, `browser_console_messages`,
`browser_network_requests`, `browser_tabs` and more).

### CDP browser (visible Chrome/Edge window on your computer)

Besides the headless Playwright MCP inside the container, the agent can drive a **real visible browser window on the computer where the app runs** — for sites that need a normal desktop browser and your logins.

**How it works.** The container cannot open a window by itself, so a small host program — **AAT Bridge** — runs on the host and listens on port `9222` on `127.0.0.1` and on the docker bridge gateways (`172.17.0.1`, `172.18.0.1`, etc. — detected automatically). It starts Chrome/Edge with the DevTools port `9223` on `127.0.0.1`, proxies the DevTools protocol and rewrites `webSocketDebuggerUrl` to the bridge address, so the container connects through the docker gateway. The app finds the bridge automatically (`host.docker.internal` → docker gateway → `127.0.0.1`); set `chrome_cdp_url` in Settings or `AAT_CDP_BROWSER_URL` to override the address.

**Installed for you:**
- **Windows** — `AI-Agent-Terminal-Setup.exe` puts `AAT-Bridge.exe` into `%LOCALAPPDATA%\ai-agent-terminal\bridge`, adds autostart at sign-in (HKCU `Run\AAT-Bridge`) and starts it.
- **Linux / WSL** — `install.sh` installs `~/.local/share/ai-agent-terminal/bridge/aat_bridge.py` and enables the user service `aat-bridge.service` (starts at sign-in).
- Installed before v0.1.50? Run the app installer again or install the bridge separately (below).

> **⚠️ If the bridge was not installed / Settings shows "CDP browser host bridge not found" — install it separately** (no need to reinstall the app). The command depends on **where Docker runs**:
>
> - **Docker Desktop on Windows** → run in PowerShell on Windows:
>   ```powershell
>   irm https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/bridge/install-bridge.ps1 | iex
>   ```
>   Docker Desktop containers reach the Windows host as `host.docker.internal:9222`.
> - **Docker inside WSL / Linux** → run in the same WSL/Linux:
>   ```bash
>   curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/bridge/install-bridge.sh | sh
>   ```
>   or from the repository folder (uses the local `bridge/aat_bridge.py`):
>   ```bash
>   sh bridge/install-bridge.sh
>   ```
>   Containers in WSL/Linux reach the docker bridge gateway (`172.17.0.1` or `172.18.0.1`) — the bridge v0.1.71+ detects the right gateway automatically.
>
> How to tell where Docker runs: in WSL run `docker info --format '{{.OperatingSystem}}'` — `Docker Desktop` → use the Windows command; `Ubuntu` / `Debian` / `Docker Engine` → use the WSL/Linux command. The other way around will not work: the Windows bridge listens on `127.0.0.1:9222` on Windows and is not reachable from a WSL docker container, and the WSL bridge is not reachable from Docker Desktop containers.
>
> **WSL: systemd must be enabled** (otherwise the bridge starts only in the background and does not survive a WSL restart). Enable it in WSL:
> ```bash
> printf '[boot]\nsystemd=true\n' | sudo tee /etc/wsl.conf
> ```
> then restart WSL from Windows PowerShell:
> ```powershell
> wsl --shutdown
> ```
> open WSL again and check: `systemctl is-system-running` (should print `running` or `degraded`). Start and enable the bridge service:
> ```bash
> systemctl --user enable --now aat-bridge
> ```
> and allow user services to run without login:
> ```bash
> sudo loginctl enable-linger $USER
> ```
> Check the service: `systemctl --user status aat-bridge --no-pager`.
>
> **Check after installing:**
> - Windows: `curl.exe http://127.0.0.1:9222/_aat/ping` → `{"ok": true, "bridge": true, ...}`
> - Linux / WSL: `curl http://127.0.0.1:9222/_aat/ping` and `ss -ltnp | grep 9222` — you should see `127.0.0.1:9222` and the docker gateway (`172.17.0.1:9222` or `172.18.0.1:9222`).
>
> Then open Settings → General → **CDP browser** → **Turn on**.

**Update the bridge** — run the same command again (downloads the fresh version and restarts it). **Stop / remove:** Windows — close `AAT-Bridge.exe` and remove it from autostart; Linux/WSL — `systemctl --user disable --now aat-bridge`.

**If the CDP browser window shows "A new version of Chrome is available"** — update Chrome itself: it cannot update from the window opened by the bridge (Chrome is launched by the bridge with a debugging port and a separate profile). Turn off the CDP browser in the app, update Chrome and turn it on again. Linux / WSL:

```bash
wget -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt install -y /tmp/chrome.deb
```

(or `sudo apt update && sudo apt install --only-upgrade -y google-chrome-stable`). Windows: open Chrome → ⋮ → Help → About Google Chrome (`chrome://settings/help`) or `winget upgrade Google.Chrome`.

**Using it:**
1. Settings → General → **CDP browser** → **Turn on** — a Chrome window opens on the desktop with a normal new tab; the status shows `On · http://172.17.0.1:9222` (or the gateway of your docker network).
2. Sign in to the sites you need in that window once: the profile is stored on disk (`~/.aat-chrome-profile` on Linux/WSL, `%LOCALAPPDATA%\ai-agent-terminal\chrome-cdp-profile` on Windows), so cookies and logins survive restarts.
3. Ask the agent in chat, or let it call the `browser` tool: `status`, `start`, `stop`, `open`, `tabs`, `text`, `eval`, `screenshot`, `click`, `type`, `key`. Any action except `status`/`stop` turns the window on by itself — a Telegram command or a cron task opens the browser on your PC.
4. **Turn off** closes the window. If the browser is on, the window is reopened automatically after a server restart or a bridge restart.

![AI Agent Terminal — local AI agent in one Docker container](assets/og.png)

## Quick start (Docker)

**Prebuilt image (Docker Hub):** <https://hub.docker.com/r/matros77/ai-agent-terminal> — works with plain Docker, **no Docker Compose and no build required**:

```bash
docker pull matros77/ai-agent-terminal
docker run -d --name ai-agent-terminal --restart unless-stopped -p 8020:8020 \
  -v aat-data:/app/data -v aat-workspace:/app/workspace -v aat-generated:/app/generated \
  matros77/ai-agent-terminal:latest
```

Open `http://localhost:8020` and add a model key in Settings → Providers. `--env-file .env` is optional (e.g. `TZ`).
Release tags (`vX.Y.Z`) are immutable; `latest` follows the newest release. Data lives in the named volumes (`aat-data`, `aat-workspace`, `aat-generated`) and survives container re-creation.

The easiest way — one command, everything included (Python 3.12, Node.js 22, Chromium, SVG renderer, ImageMagick):

```bash
git clone https://github.com/Matros777/ai-agent-terminal.git
cd ai-agent-terminal
docker compose up -d --build  # http://localhost:8020
```

No config files to create: open `http://localhost:8020` and add a model key in
**Settings → Providers** — the chat and all 37 tools work right away.

Or use the installer:

```bash
curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash
```

On Ubuntu/Debian the installer can also install Docker Engine + the Compose plugin itself
(asks for sudo):

```bash
curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash -s -- --install-docker
```

If Docker is present but the `docker compose` plugin is missing, the installer installs
`docker-compose-plugin` via apt-get automatically. Re-running the installer in an existing
folder runs `git pull` and keeps your data (chats, keys, settings).

Windows - one-click installer (download, double-click, follow the prompts):

**[Download AI-Agent-Terminal-Setup.exe](https://github.com/Matros777/ai-agent-terminal/releases/latest/download/AI-Agent-Terminal-Setup.exe)**

It installs Docker Desktop if missing (sign-in can be skipped), downloads the project to
`%USERPROFILE%\ai-agent-terminal`, builds and starts the container, opens
`http://localhost:8020` and creates a desktop shortcut. The EXE is not code-signed yet, so if SmartScreen appears, click **More info -> Run anyway**.
If Windows still blocks the downloaded file, right-click it -> **Properties** -> tick **Unblock** -> OK,
or run in PowerShell: `Unblock-File .\AI-Agent-Terminal-Setup.exe`.

Integrity check (optional): compare `(Get-FileHash .\AI-Agent-Terminal-Setup.exe -Algorithm SHA256).Hash.ToLower()`
with `SHA256SUMS.txt` on the [release page](https://github.com/Matros777/ai-agent-terminal/releases/latest).

Or via PowerShell (Docker Desktop required):

```powershell
irm https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.ps1 | iex
```

After it starts, open the UI, click the **⚙ gear** in the top bar, and add any
OpenAI-compatible provider: preset (ASI1, OpenRouter, Ollama, LM Studio, Groq, DeepSeek) or a
custom base URL + key. Then fetch the model list, add models, and press **Use**. The model picker
shows each model's context window.

Docker volumes: `aat-data` (settings, chats, keys, providers, MCP and cron configs), `aat-workspace`
(agent working folder, uploads, skills, screenshots), `aat-generated` (generated media).

## Update (existing installation)

To update an already installed Docker instance to the latest version from GitHub, run in the
project folder (chats, keys and settings in the Docker volumes stay intact):

```bash
cd ai-agent-terminal
git pull
docker compose up -d --build
```

Or use the helper script: `./update.sh` (Linux/macOS) or `.\update.ps1` (Windows PowerShell).
After the rebuild the container restarts automatically — refresh the browser page (Ctrl+F5).

## Quick start (from source)

Requirements: Python 3.10+ (3.12 tested), `librsvg2-bin` (for SVG → PNG preview), optionally ImageMagick.
Node.js 22 + Chromium are needed only for npx-based MCP servers such as Playwright.

```bash
git clone https://github.com/Matros777/ai-agent-terminal.git
cd ai-agent-terminal
python3 server.py             # http://localhost:8020
```

Then open `http://localhost:8020` and add a model key in **Settings → Providers** — no config files
to create. There is also a terminal CLI: `python3 cli.py "task"` or `python3 cli.py` for an interactive chat.

Without Docker, shell isolation is unavailable — set **Shell isolation OFF** in Settings → General
(see Security notes). Optional: `AUTH_EMAIL` + `RESEND_API_KEY` enable email OTP + PIN login.

## Providers

Any OpenAI-compatible endpoint works, and everything is configured in the UI — no files to edit.
Open **Settings → Providers**, pick a preset (ASI1, OpenRouter, Ollama, LM Studio, Groq, DeepSeek)
or enter a custom base URL and API key, press **Fetch models**, add the models you need and press
**Use**.

- Main provider example: base URL `https://api.asi1.ai/v1`, model `asi1`.
- Local models (no cloud, no cost): base URL `http://host.docker.internal:11434/v1` (Ollama from
  Docker) or `http://127.0.0.1:11434/v1` (native), API key `ollama`, model e.g. `qwen2.5:7b`.

Models without native tool calling still work — the agent falls back to prompt-based tool calls.

## Configuration

Everything is configured in the UI — Settings: providers and models, tool toggles, prompt
additions, dialog context, security toggles, MCP servers, Telegram bot token / chat ID / timezone,
and server restart. Runtime data lives in `data/` (settings, chats, providers, MCP, cron, login DB)
and `workspace/` (agent files, uploads, skills).

Advanced (optional) environment variables, only needed for special setups:

| Variable | Purpose |
| --- | --- |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | Main provider |
| `FARM_BASE_URL`, `FARM_API_KEY`, `FARM_MODELS` | Optional local Ollama/secondary provider: comma-separated model ids shown in the model picker |
| `EXA_API_KEY` | Semantic web search |
| `IMAGE_API_URL`, `IMAGE_MODEL`, `IMAGE_API_KEY` | Image generation endpoint |
| `BTC_API_BASE` | BTC observer API |
| `AUTH_EMAIL`, `RESEND_API_KEY`, `AUTH_FROM`, `SITE_URL` | Email OTP + PIN login |

## Troubleshooting

- **HTTP 429 / "Provider is overloaded"** — the provider rate-limited the request. Wait a minute,
  retry, or pick another model in the selector (free OpenRouter models are often rate-limited upstream).
- **Nothing in the model list** — add a provider in Settings → Providers (base URL + key), fetch models,
  add the models you want and press **Use**.
- **Playwright MCP** — first call can take a few seconds while `npx` fetches the package; Chromium is
  already installed in the Docker image. In the task prompt just name a site you want to open.
- **Voice input** — requires HTTPS (or localhost) and a browser with Web Speech API (Chrome/Edge/Android
  Chrome/Safari); Firefox does not support it.
- **Telegram bot and reports** — create a bot in @BotFather, send `/start` to the bot, get your chat ID
  from @userinfobot, then paste the token and chat ID in Settings → General (or Settings → Tasks) and
  press **Send test**. The same bot also answers in Telegram: text, photos, voice messages and commands
  `/start`, `/help`, `/new`, `/id`.

## Project structure

```
agent.py        agent loop, prompt, provider routing, retries and fallback
real_tools.py   tool registry and implementations (incl. skills helpers)
mcp_client.py   MCP client: stdio + streamable HTTP, presets, registry cache
cronjobs.py     cron scheduler + Telegram reporting
providers.py    user providers and models, context window cache
settings.py     user settings (data/settings.json)
server.py       HTTP server, API, SSE streaming, static UI, auth guard
auth.py         OTP + PIN login, sessions, rate limits
chats.py        SQLite chat history with FTS search
files.py        workspace file manager helpers
planner.py      offline planner fallback
domino.py       built-in domino game engine
cards.py        card games engine: Durak (36 cards) and Blackjack 21
games.html      games hub (Domino / Cards)
domino.html     Domino table (light tiles, dark theme)
cards.html      card table: Durak and Blackjack 21
cli.py          terminal CLI
index.html      UI (chat, settings, cron, MCP, files)
login.html      login screen
css/            styles
assets/         icons and preview images
Dockerfile      container image (Python 3.12 + Node 22 + Chromium)
docker-compose.yml
install.sh / install.ps1 / update.sh / update.ps1
windows/        Setup.cs, app.manifest, build.ps1 (Windows one-click setup EXE)
```

## Roadmap

- [x] Docker image and `docker compose up` install
- [x] Installer scripts (`install.sh`, `install.ps1`)
- [x] Multi-provider picker with model discovery and context window labels
- [x] English/Russian UI localization, PWA, voice input
- [x] Real SSE streaming (token stream, tool steps, stop button)
- [x] MCP servers: stdio + HTTP, presets, per-tool toggles, in-chat install/remove confirmation cards
- [x] Playwright MCP preinstalled (headless Chromium) with screenshot images in chat
- [x] Skills (`workspace/skills/`, `skills_list` / `skill_view`)
- [x] Scheduled tasks (cron) + Telegram reports (`cronjob_manage`, Tasks tab)
- [x] Dialog context settings and prompt additions on top of the built-in prompt
- [x] Security modes: workspace only, shell isolation, full access
- [x] Message editing and return-to-input in chat (✎ / ↩)
- [x] Built-in file viewer: syntax highlighting, line numbers, media preview
- [x] Two-way Telegram bot: text, photos, voice messages, commands (/start, /help, /new, /id)
- [ ] Subagent delegation (parallel agents)
- [ ] Skill and task template gallery
- [ ] Agent wallet / x402 payments (planned)

## Contributing

Issues and pull requests are welcome. Ideas that are easy to contribute: new MCP presets, RU/EN
translation fixes, skill recipes (`workspace/skills/*.md`), docs improvements, bug reports with logs.
Please do not open issues with real API keys or personal data.

## Русская версия

См. [README.ru.md](README.ru.md).

## Listed on

Directories and catalogues that track AI Agent Terminal:

- [AI Agents Directory](https://aiagentsdirectory.com/agent/ai-agent-terminal) — open-source AI agent listing
- [LibHunt](https://www.libhunt.com/r/ai-agent-terminal) — alternatives and similar projects
- [FlowToWorld Radar](https://flowtoworld.com/radar/site/aiagentterminal.space) — new DevTool radar
- [Product Hunt](https://www.producthunt.com/products/ai-agent-terminal)
- [ClawHub](https://clawhub.ai/matros777/ai-agent-terminal) — OpenClaw skill

## License

GNU AGPL-3.0 — see [LICENSE](LICENSE).
