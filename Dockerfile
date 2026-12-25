FROM node:22-bookworm-slim AS node

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Node.js + npm/npx из официального образа (нужен для npx MCP-серверов)
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

RUN apt-get update && apt-get install -y --no-install-recommends \
        librsvg2-bin imagemagick ca-certificates tzdata git openssh-client curl jq sudo \
        chromium fonts-dejavu-core ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pydub SpeechRecognition pypdf \
    && useradd -m -u 1000 app \
    && useradd -m -u 1001 -s /bin/sh sandbox \
    && usermod -aG sandbox app \
    && printf 'app ALL=(sandbox) NOPASSWD: ALL\n' > /etc/sudoers.d/agent-sandbox \
    && chmod 440 /etc/sudoers.d/agent-sandbox \
    && git config --system --add safe.directory '*' \
    && git config --system user.name 'AI Agent Terminal' \
    && git config --system user.email 'agent@localhost' \
    && git config --system init.defaultBranch main \
    && mkdir -p /home/sandbox/.ssh \
    && chown sandbox:sandbox /home/sandbox/.ssh \
    && chmod 700 /home/sandbox/.ssh

WORKDIR /app
COPY . .

# workspace — единственный каталог, доступный sandbox-пользователю (shell)
# data: вход без листинга (711) — sandbox может открыть только базу chats.db (644, бэкапы),
# а настройки, ключи, MCP-env, cron, auth.db — 600 (server.py выставляет их на старте); .env (env_file) не копируется
RUN mkdir -p /app/data /app/generated /app/workspace \
    && chown -R app:app /app \
    && chmod -R go-w /app \
    && chmod 711 /app/data \
    && chown -R app:sandbox /app/workspace \
    && chmod -R g+rwX /app/workspace \
    && find /app/workspace -type d -exec chmod g+s {} +

USER app
EXPOSE 8020

HEALTHCHECK --interval=30s --timeout=6s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8020/auth/state', timeout=4).status==200 else 1)"

CMD ["python3", "server.py"]
