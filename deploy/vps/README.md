# Moving off Railway onto the VPS

Railway runs `api.py` (service **web**) and 10 cron services. All of it
moves to the Oracle VPS. The only state that matters is **web**'s `/data`
volume: live positions, trade history, queues, the candidates archive.
The cron services each have their own volume and send their results to
the API over HTTP.

Files here:

| File | What it is |
|---|---|
| `equity-api.service` | systemd unit for the API, bound to 127.0.0.1:8080 |
| `run_job.sh` | cron wrapper: `.env`, venv, heavy-job lock, Telegram on failure |
| `crontab.txt` | the 10 Railway schedules, as VPS cron lines |
| `verify_migration.py` | diffs every data endpoint between old and new API |

Two bugs disappear once everything shares one disk:
- `us-llm-synth` read `us_news_signals.json` from its own volume, while
  `us-news-scanner` wrote it to a different one. The weekly US synthesis
  has had no news section.
- `swing-news-sentiment` has no volume, so `swing_sentiment_history.json`
  was thrown away after every run.

Pick a quiet window. On a **Saturday between 02:00 and 16:00 UTC** no
scheduled job writes to the API (only `token_refresh.py` runs, at 03:15).
Avoid a Saturday that falls on the 1st or 3rd.

## 0. Before anything

Rotate `EXECUTOR_SECRET` and `KITE_API_SECRET`: both were exposed. Update
the VPS `.env` and the executor, and Railway's `web` if you rotate before
cutover.

## 1. Prepare the VPS (nothing changes for users yet)

```bash
cd ~/kite && git pull
venv/bin/pip install flask gunicorn
chmod +x deploy/vps/run_job.sh
free -m                      # note the baseline
```

Check these first:

```bash
grep -E '^(DATA_DIR|TZ|API_URL)=' ~/kite/.env
```

- **DATA_DIR**: if it is unset, the existing VPS scripts currently write
  wherever their default points. Setting it moves them. Check what is in
  `~/kite` and any `DATA_DIR` default they use before adding it.
- **TZ**: six Railway services have a `TZ` variable. Read its value in
  Railway → service → Variables. Do not add it to `.env` if it isn't
  already there, because that would change every VPS job. Instead, put it
  in front of only those crontab lines that had it, e.g.
  `TZ=Asia/Kolkata`, before the wrapper path.
- **Variables Railway had that the VPS may lack**: `ANTHROPIC_API_KEY`,
  `BUDGET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `UPLOAD_TOKEN`.
  `UPLOAD_TOKEN` must equal the one the dashboard PIN unlocks.

Add to `~/kite/.env`, quoting as CLAUDE.md says:

```bash
DATA_DIR='/home/ubuntu/kite/data'
GUNICORN_BIND='127.0.0.1:8080'
WEB_CONCURRENCY='1'
HEAVY_JOB_LOCK='/home/ubuntu/kite/data/heavy_job.lock'
ORACLE_VPS_URL='http://127.0.0.1:5001'
```

The API now reaches the executor over loopback. Port 5001 never needs to
open.

## 2. Copy the data

Pause the Railway cron services first, so nothing writes mid-copy. On the
VPS, also comment out the swing scanner lines in the crontab.

On any machine with the Railway CLI linked to the project:

```bash
railway ssh --service web -- 'cd /data && find . -type f -exec sha256sum {} + | sort -k2' > railway_manifest.txt
railway ssh --service web -- 'cd /data && tar czf - . | base64 -w0' > railway_data.tgz.b64
```

On the VPS:

```bash
mkdir -p ~/kite/data && cd ~/kite/data
base64 -d ~/railway_data.tgz.b64 | tar xzf -
find . -type f -exec sha256sum {} + | sort -k2 > /tmp/vps_manifest.txt
diff ~/railway_manifest.txt /tmp/vps_manifest.txt && echo "copy is exact"
```

Keep `railway_data.tgz.b64` somewhere off the VPS. It is the backup.

The other 6 volumes hold only per-service scratch (dedup files, local
copies). Snapshot them the same way if you want, but nothing reads them
after the move.

## 3. Start the API and verify

```bash
sudo cp ~/kite/deploy/vps/equity-api.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now equity-api
curl -s 127.0.0.1:8080/health
free -m                      # expect ~60 MB more than the baseline
set -a; source ~/kite/.env; set +a
python3 ~/kite/deploy/vps/verify_migration.py https://web-production-50eee.up.railway.app http://127.0.0.1:8080
```

Every line must be ✅ (⚠️ on the two time-dependent endpoints is fine if
it is only a timestamp). If anything is ❌, stop: Railway is still live and
untouched.

## 4. Make it public

The dashboard runs in the browser, so the API needs a stable public HTTPS
address. Without a domain, there are two options:

- **Buy a cheap domain** and add it to Cloudflare, then use a named Cloudflare
  Tunnel (`cloudflared tunnel create`, route `api.<domain>` →
  `http://127.0.0.1:8080`). This is what CLAUDE.md planned.
- **Tailscale Funnel.** It gives a stable `https://<machine>.<tailnet>.ts.net`
  address with no domain needed: `tailscale funnel --bg 8080`.

Either way, no port opens on the VPS. Do **not** use a `trycloudflare.com`
quick tunnel: its address changes on every restart.

## 5. Cut over

1. VPS `.env`: `API_URL='http://127.0.0.1:8080'`. Local scripts never
   depend on the tunnel.
2. `index.html`: change the one `const API=` line at the top of the first
   `<script>`, then redeploy Pages.
3. Open the dashboard, unlock with the PIN, and check positions, history
   and the swing tab. Trigger a scan from the dashboard and watch it
   finish.
4. `crontab -e` and append `deploy/vps/crontab.txt`. Re-enable the swing
   scanner lines. Once you've checked the old wrappers, switch them to the
   `--heavy` versions.

## 6. Decommission

Watch for a week, including a monthly run: the 1st and 3rd. Either wait
for 1 and 3 Jan or run each monthly job once by hand through
`run_job.sh`. Then delete the Railway services, volumes last.

**Rollback**, at any point before deletion: point `index.html` and
`API_URL` back at Railway, resume its crons. Anything written to the
VPS API in between must be copied back. That's why step 3's verify
comes before step 5, and the window should stay short.

## Memory

| Process | Approx RSS |
|---|---|
| executor (existing) | unchanged |
| API, 1 worker × 4 threads | ~60 MB |
| cloudflared / tailscaled | ~35 MB |
| swing scanner / monthly screener | the large one; one at a time via the lock |

`journalctl -k | grep -i oom` after the first week tells you if the
budget is wrong.
