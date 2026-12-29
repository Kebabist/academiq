# Self-hosting

## Running persistently

### systemd (user service, Linux)

`~/.config/systemd/user/academiq.service`:

```ini
[Unit]
Description=academiq dashboard
After=network-online.target

[Service]
WorkingDirectory=/home/YOU/my-outreach
ExecStart=%h/.local/bin/academiq serve --host 0.0.0.0 --port 8000 --no-open
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now academiq.service
loginctl enable-linger          # keep it running after logout
journalctl --user -u academiq -f
```

> systemd gotcha: `WorkingDirectory=` must NOT be quoted even when the
> path contains spaces; `Environment=VAR="..."` lines ARE quoted.

### Workers as timers

`~/.config/systemd/user/academiq-tasks.{service,timer}`:

```ini
# .service
[Unit]
Description=academiq agent task worker

[Service]
Type=oneshot
WorkingDirectory=/home/YOU/my-outreach
ExecStart=%h/.local/bin/academiq worker tasks --batch-size 5

# .timer
[Unit]
Description=Run academiq task worker

[Timer]
OnUnitActiveSec=10min
Persistent=true

[Install]
WantedBy=timers.target
```

Same pattern for Gmail scanning (`academiq worker gmail-scan`,
`OnUnitActiveSec=30min`) — enable that timer only after `academiq setup-gmail`,
and for due opportunity discovery (`academiq discovery run --due`,
`OnUnitActiveSec=6h`; on the discovery feature branch). Failed-source backoff
is evaluated only during subsequent scheduled or manual runs, not autonomously.
See [discovery.md](discovery.md) for source setup and safety checks.

### cron alternative

```cron
*/10 * * * * cd /home/YOU/my-outreach && academiq worker tasks --batch-size 5 >> worker.log 2>&1
*/30 * * * * cd /home/YOU/my-outreach && academiq worker gmail-scan >> gmail.log 2>&1
0 */6 * * *  cd /home/YOU/my-outreach && academiq discovery run --due --limit 10 >> discovery.log 2>&1
0 4 * * *    cd /home/YOU/my-outreach && academiq backup >> backup.log 2>&1
```

## Security model (read this)

- The dashboard has **no authentication**. It is meant to run on
  `127.0.0.1` or your personal LAN. Do not port-forward it to the
  internet. If you must expose it, put it behind a tunnel with auth
  (e.g. Cloudflare Access, Tailscale, a reverse proxy with basic auth).
- The Gmail token sits in `~/.config/academiq/` — file permissions are
  yours to keep tight.
- All writes are local SQLite. `academiq backup` nightly is cheap insurance.

## LAN access

`academiq serve --host 0.0.0.0` binds all interfaces; open the port if you
run a firewall:

```bash
sudo ufw allow 8000/tcp    # example
```

## Multiple machines

The state is one SQLite file plus the token file. To move machines:
`academiq backup`, copy the `.sqlite.gz`, restore by unzipping into
`data/academiq.sqlite` on the new machine.
