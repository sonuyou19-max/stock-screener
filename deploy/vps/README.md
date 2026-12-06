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

One bug disappears once everything shares one disk: `us-llm-synth`
read `us_news_signals.json` from its own volume, while `us-news-scanner`
wrote it to a different one, so the weekly US synthesis has had no news
section. On the VPS both use `~/kite/data`.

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
- **TZ**: leave it out of `.env`. The existing VPS jobs run and
  write in UTC. Railway's API ran in Indian time (`TZ=Asia/Kolkata`), so
  `equity-api.service` sets it for the API alone, and `crontab.txt` sets
  it on the five moved jobs whose Railway service had it. In the trial
  run without it, `/portfolio/swap` stamped UTC times labelled "IST".
- **Variables Railway had that the VPS may lack**: `ANTHROPIC_API_KEY`,
  `BUDGET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `UPLOAD_TOKEN`.
  `UPLOAD_TOKEN` must equal the one the dashboard PIN unlocks.

Add to `~/kite/.env`, quoting as CLAUDE.md says:

```bash
DATA_DIR='/home/ubuntu/kite/data'
GUNICORN_BIND='127.0.0.1:8080,127.0.0.1:8081'
PUBLIC_PORT='8081'
WEB_CONCURRENCY='1'
HEAVY_JOB_LOCK='/home/ubuntu/kite/data/heavy_job.lock'
ORACLE_VPS_URL='http://127.0.0.1:5001'
```

The API now reaches the executor over loopback, so port 5001 never needs
to open. That also means the public API can place orders, so three
protections are in place:

- **Fail closed.** The API refuses to start if `UPLOAD_TOKEN` is empty
  while it can reach the executor, and the executor refuses to start
  without `EXECUTOR_SECRET`. Previously both silently let everyone in.
- **PIN guessing.** Funnel traffic arrives on 8081, and cron scripts use
  8080. Ten wrong tokens on 8081 within 15 min lock 8081 for 15 min and
  send a Telegram alert. 8080 is never locked, so an attacker can't stop
  your crons. The lockout still makes `UPLOAD_TOKEN` (your dashboard
  PIN) guessable at about 1,000 tries a day: **a 4-digit PIN falls within
  about 10 days**, while 6 digits would take years. Longer is better, so
  use 8+ mixed characters if typing it is bearable.
- **Executor on loopback.** `kite_executor.py` now listens on 127.0.0.1
  by default (`EXECUTOR_BIND` overrides it). Without this, installing
  Tailscale would expose it on the tailnet interface, which Oracle's
  firewall doesn't cover. Restart the executor after `git pull`, then
  check with `ss -ltn | grep 5001`: it must show `127.0.0.1:5001`. If it
  is started some other way than `python kite_executor.py` (gunicorn,
  for example), set the bind address there instead.

## 2. Copy the data

Pause the Railway cron services first, so nothing writes mid-copy.
Changing a service's start command (or any deploy setting) only takes
effect on a **new** deployment, from a push to `main` or the dashboard's
Deploy button. **Redeploy reuses the previous deployment's settings**:
on cutover day all ten crons were "paused" that way, and the first to
come due ran in full. Check the next run's log prints "paused" before relying on it. On the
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

## 4. Make it public: Tailscale Funnel

Funnel gives the VPS a stable public HTTPS address,
`https://<machine>.<tailnet>.ts.net`, with no domain and no inbound
port: Tailscale's relays carry the traffic over the VPS's own outbound
connection.

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                    # prints a login URL; open it on your phone or laptop
sudo tailscale funnel --bg 8081      # https://<machine>.<tailnet>.ts.net → 127.0.0.1:8081
tailscale funnel status              # shows the public URL
```

The first `funnel` run may print a link to turn on HTTPS certificates and
Funnel for your tailnet. Approve it in the admin console and run the
command again. `--bg` keeps the config across restarts. To turn it off,
run `sudo tailscale funnel --https=443 off`.

These commands are from memory of Tailscale's CLI and haven't been
checked against its current docs. If one is rejected, `tailscale funnel
--help` is authoritative. Whatever the syntax, the point that matters is
**8081, not 8080**. Funnel must target the public port, or the lockout
can't tell the internet from your crons.

Check it from a machine that isn't the VPS:

```bash
curl -s https://<machine>.<tailnet>.ts.net/health
```

Then rename the machine to something that won't change, e.g. `sudo tailscale set
--hostname=kite`: the dashboard hard-codes this address.

## 5. Cut over

1. VPS `.env`: `API_URL='http://127.0.0.1:8080'`. Local scripts never
   depend on the tunnel. **The older `run_*.sh` wrappers override it**
   with `export API_URL=https://web-production-…`, which `.env` can't
   win against. Remove those lines, or those jobs keep reading and
   writing Railway's copy:

   ```bash
   cd ~/kite && mkdir -p ~/wrappers.bak && cp run_*.sh ~/wrappers.bak/
   sed -i '/^export API_URL=https:\/\/web-production-50eee\.up\.railway\.app/d' run_*.sh
   grep -l railway run_*.sh          # must print nothing
   ```
2. `index.html`: change the one `const API=` line at the top of the first
   `<script>` to the Funnel URL, then redeploy Pages.
3. Open the dashboard, unlock with the PIN, and check positions, history
   and the swing tab. Trigger a scan from the dashboard and watch it
   finish.
4. When Kite Connect is reinstated: in the Zerodha developer console,
   set the redirect URL to `https://<funnel-url>/kite/callback` and the
   postback URL to `https://<funnel-url>/kite/postback`. They still name
   the Railway domain. Postbacks are now checksum-verified, because
   `KITE_API_SECRET` is in the VPS `.env`. Railway's `web` never had it.
5. `crontab -e` and append `deploy/vps/crontab.txt`. Re-enable the swing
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
| tailscaled | ~35 MB |
| swing scanner / monthly screener | the large one; one at a time via the lock |

`journalctl -k | grep -i oom` after the first week tells you if the
budget is wrong.
