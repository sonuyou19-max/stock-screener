import os

# Bind address(es). Railway assigns $PORT and needs 0.0.0.0. On the VPS
# set GUNICORN_BIND=127.0.0.1:8080,127.0.0.1:8081 — 8080 for cron scripts
# on the box, 8081 for the tunnel (api.py's PUBLIC_PORT) — so nothing is
# ever on a public port and the API can tell the two apart.
# Reading the env var in Python avoids relying on shell ($PORT) expansion
# inside the nixpacks start command, which is unreliable and silently
# crashes gunicorn on boot.
bind = [b.strip() for b in os.environ.get("GUNICORN_BIND", "").split(",") if b.strip()] \
    or [f"0.0.0.0:{os.environ.get('PORT', '8000')}"]

# Two workers on Railway. On the 956 MB VPS set WEB_CONCURRENCY=1: the API
# already treats disk as the source of truth because two workers can't
# share memory, so one worker saves ~50 MB and threads carry concurrency.
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = 4
timeout = 120
graceful_timeout = 120
accesslog = "-"
errorlog = "-"
