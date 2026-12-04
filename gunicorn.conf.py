import os

# Bind address. Railway assigns $PORT and needs 0.0.0.0; on the VPS set
# GUNICORN_BIND=127.0.0.1:8080 so the API is reachable only through the
# tunnel and from local cron scripts, never on a public port.
# Reading the env var in Python avoids relying on shell ($PORT) expansion
# inside the nixpacks start command, which is unreliable and silently
# crashes gunicorn on boot.
bind = os.environ.get("GUNICORN_BIND") or f"0.0.0.0:{os.environ.get('PORT', '8000')}"

# Two workers on Railway. On the 956 MB VPS set WEB_CONCURRENCY=1: the API
# already treats disk as the source of truth because two workers can't
# share memory, so one worker saves ~50 MB and threads carry concurrency.
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = 4
timeout = 120
graceful_timeout = 120
accesslog = "-"
errorlog = "-"
