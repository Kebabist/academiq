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
ExecStart=%h/.local/bin/academiq serve --host 127.0.0.1 --port 8000 --no-open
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
`OnUnitActiveSec=6h`). Failed-source backoff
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

- The dashboard has **no authentication** and enforces both a **loopback-only client IP check**
  (`127.0.0.1` / `::1`) and a **strict loopback `Host` header allowlist** (`127.0.0.1`, `::1`, `localhost`).
  Non-loopback requests and untrusted `Host` headers are rejected with HTTP `403`.
- Do not bind to `0.0.0.0` or expose the dashboard directly to a LAN or the internet.
  If you need remote access, keep `--host 127.0.0.1` and use an authenticated tunnel
  (for example Tailscale SSH / port forwarding, SSH `-L`, or Cloudflare Access). Note that
  a plain reverse proxy running on loopback forwarding external traffic bypasses the client-IP check
  unless it enforces authentication and rewrites/preserves trusted loopback `Host` headers.
- State-changing requests (`POST`, `PUT`, `PATCH`, `DELETE`) require same-origin
  `Sec-Fetch-Site`, `Origin`, or `Referer` headers; missing or cross-origin headers return `403`.
- The Gmail token sits in `~/.config/academiq/`. File permissions are yours to keep tight
  (especially NTFS ACLs on Windows).
- All writes are local SQLite. `academiq backup` nightly is cheap insurance.

## Remote access

Keep `academiq serve --host 127.0.0.1 --port 8000 --no-open` bound to loopback and forward
it over SSH:

```bash
ssh -N -L 8000:127.0.0.1:8000 user@your-host
```

## Multiple machines

The state is one SQLite file plus the token file. To move machines:
run `academiq backup` (add `--encrypt` with `ACADEMIQ_BACKUP_PASSPHRASE` for encrypted `.gpg` backups),
copy the backup file, and restore with `academiq restore <backup-file>` on the new machine
so integrity checks and pre-restore safety copies run automatically.
