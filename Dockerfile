FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        librsvg2-bin imagemagick ca-certificates git openssh-client curl jq \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 app

WORKDIR /app
COPY . .

RUN mkdir -p /app/data /app/generated /app/workspace && chown -R app:app /app

USER app
EXPOSE 8020

HEALTHCHECK --interval=30s --timeout=6s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8020/auth/state', timeout=4).status==200 else 1)"

CMD ["python3", "server.py"]
