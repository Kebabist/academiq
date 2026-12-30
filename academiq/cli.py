"""`academiq` — the academiq command line interface.

Typical first run:
    mkdir my-outreach && cd my-outreach
    academiq init --demo          # or: academiq import csrankings
    academiq serve                # open http://localhost:8000
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import webbrowser
from pathlib import Path

from . import paths
from .profile import load_profile
import contextlib


def _db_arg(args) -> Path:
    return paths.find_db(getattr(args, "db", None))


# --- subcommands ---------------------------------------------------------------


def cmd_init(args):
    explicit_db = getattr(args, "db", None)
    if explicit_db:
        db_path = Path(explicit_db).expanduser().resolve()
        db_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        db_path = paths.suggest_db(create_parent=True)
    if db_path.exists() and not args.force:
        print(f"Database already exists at {db_path} (use --force to re-init schema).")
    else:
        from .schema import create_all
        import sqlite3
        conn = sqlite3.connect(str(db_path))
        try:
            create_all(conn)
        finally:
            conn.close()
        print(f"Created database: {db_path}")

    profile_path = Path.cwd() / "profile.toml"
    if not profile_path.exists():
        example = Path(__file__).resolve().parent / "profiles" / "example.toml"
        try:
            profile_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"Copied starter profile: {profile_path}")
        except OSError:
            print("Could not copy example profile (installed as wheel?). "
                  "See docs/setup.md.")
    else:
        print(f"Profile already exists: {profile_path}")

    if args.demo:
        from .demo import seed_demo
        counts = seed_demo(db_path)
        print(f"Seeded demo data: {counts['professors']} professors, "
              f"{counts['universities']} universities.")
        print("(Wipe later with `academiq demo --reset`.)")
    else:
        print("\nNext steps:")
        print("  academiq import csrankings      # pull real CS faculty data")
        print("  academiq serve                  # start the dashboard")


def cmd_demo(args):
    db_path = _db_arg(args)
    if args.reset:
        from .demo import reset_db
        try:
            reset_db(db_path, force=bool(getattr(args, "yes", False)))
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            sys.exit(2)
        print("Demo database wiped.")
        return
    from .demo import seed_demo
    counts = seed_demo(db_path)
    print(f"Seeded demo data: {counts}")


def cmd_import(args):
    db_path = _db_arg(args)
    from .ingest import csrankings
    stats = csrankings.run_import(
        db_path,
        countries_filter=args.country or None,
        regions_filter=args.region or None,
        limit=args.limit,
        refresh=args.refresh,
        log=print,
    )
    print(f"\nImported: {stats['total_rows']} rows "
          f"({stats['inserted']} new, {stats['updated']} refreshed)")
    print(f"Dataset cache: {stats['cache']}")


def cmd_serve(args):
    import os
    import uvicorn
    # validate DB up-front with a friendly error
    db_path = paths.find_db(args.db)
    os.environ["ACADEMIQ_DB_PATH"] = str(db_path)
    # Apply pending additive migrations (with automatic backup) BEFORE opening browser or serving.
    try:
        applied = _ensure_migrated(db_path, quiet=True)
        if applied:
            print(f"Migrations applied: {', '.join(applied)}")
    except Exception as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        print(
            f"warning: --host {args.host!r} is non-loopback. The dashboard has no "
            "built-in auth and rejects non-loopback clients and Host headers with HTTP 403. "
            "Bind 127.0.0.1 and use an authenticated tunnel or reverse proxy if remote access is required.",
            file=sys.stderr,
        )
    url = f"http://{args.host}:{args.port}"
    print(f"academiq serving at {url}  (Ctrl+C to stop)")
    if not args.no_open:
        with contextlib.suppress(Exception):
            webbrowser.open(url)
    uvicorn.run("academiq.dashboard.app:app",
                host=args.host, port=args.port, log_level="warning")


def cmd_worker_tasks(args):
    from .workers import tasks
    db_path = _db_arg(args)
    if args.status:
        for status, n in tasks.queue_status(db_path):
            print(f"  {status}: {n}")
        return
    processed = tasks.process_batch(db_path, batch_size=args.batch_size)
    tasks.log(f"Done. Processed {processed} task(s).")


def cmd_worker_gmail(args):
    from .gmail.client import GmailUnavailable
    from .workers import gmail_scan
    db_path = _db_arg(args)
    if getattr(args, "status", False):
        gmail_scan.show_status(db_path)
        return
    try:
        ok = gmail_scan.scan(
            dry_run=bool(getattr(args, "dry_run", False)),
            profile=load_profile(),
            db_path=db_path,
        )
    except GmailUnavailable as exc:
        print(f"Gmail unavailable: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
    if not ok:
        sys.exit(1)


def cmd_setup_gmail(args):
    try:
        from .gmail import client
    except Exception as e:  # pragma: no cover
        print(f"Google libraries missing: {e}\n"
              f"Run: pip install academiq[gmail]")
        sys.exit(1)
    if not args.client_secret:
        print("First-time Gmail setup:\n"
              "  1. Go to https://console.cloud.google.com/apis/credentials\n"
              "  2. Create an OAuth client ID of type 'Desktop app'\n"
              "  3. Download the client secret JSON\n"
              "  4. Run: academiq setup-gmail --client-secret /path/to/secret.json\n"
              "\nScopes granted: readonly + compose (drafts only; "
              "nothing is ever sent automatically).")
        return
    token_path = client.run_oauth_flow(args.client_secret)
    print(f"Gmail token saved: {token_path}")
    print("Try it: academiq worker gmail-scan --dry-run")


def cmd_digest(args):
    from .scoring import digest as digest_mod
    db_path = _db_arg(args)
    profile = load_profile()
    strong = set(profile.venues.strong) or None
    moderate = set(profile.venues.moderate) or None
    out_dir = Path(args.out) if args.out else None
    results = digest_mod.fetch_digests(args.ids, db_path,
                                       strong=strong, moderate=moderate)
    for pid, text in results.items():
        if out_dir:
            import re
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", pid).strip("._") or "unknown"
            (out_dir / f"{safe_pid}.digest").write_text(text, encoding="utf-8")
            print(f"wrote {out_dir}/{safe_pid}.digest")
        else:
            print(text)
            print("=" * 72)


def cmd_apply(args):
    from .scoring.apply import JudgmentError, apply_file
    db_path = _db_arg(args)
    try:
        pid = apply_file(db_path, args.judgment)
    except JudgmentError as e:
        print(f"invalid judgment: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Applied judgment to {pid} (stage -> deep_reviewed)")


def cmd_audit(args):
    from .audit import audit as audit_fn
    for line in audit_fn(_db_arg(args)):
        print(line)


def cmd_backup(args):
    from .backup import backup
    backup(_db_arg(args), dest_dir=args.dest, keep=args.keep, encrypt=args.encrypt)


def cmd_restore(args):
    from .backup import restore
    from . import paths
    db_path = paths.find_db(args.db, must_exist=False)
    restore(args.backup, db_path, force=args.force)


def cmd_build_css(args):
    import shutil
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    npx = shutil.which("npx") or "npx"
    cmd = [npx, "--yes", "tailwindcss@3.4.17",
           "-i", str(root / "academiq" / "dashboard" / "static" / "tailwind-input.css"),
           "-o", str(root / "academiq" / "dashboard" / "static" / "tailwind.css"),
           "--minify",
           "--config", str(root / "tailwind.config.js")]
    print("Building Tailwind CSS...")
    subprocess.run(cmd, check=True, cwd=str(root))
    print("Done: academiq/dashboard/static/tailwind.css")


def _pending_migration_steps(db_path) -> list[str]:
    """Read-only check returning step names pending for `db_path`."""
    import sqlite3
    from urllib.parse import quote
    from .migrations import STEPS

    p = Path(db_path).resolve()
    if not p.is_file() or p.stat().st_size == 0:
        return [name for name, _, _ in STEPS]
    posix = p.as_posix()
    encoded = quote(posix, safe="/:")
    if posix.startswith("//"):
        uri = f"file://{encoded}?mode=ro"
    else:
        if not encoded.startswith("/"):
            encoded = "/" + encoded
        uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if not has_tbl:
            return [name for name, _, _ in STEPS]
        cols = {r[1] for r in conn.execute("PRAGMA table_info(schema_migrations)").fetchall()}
        if "version" not in cols:
            return [name for name, _, _ in STEPS]
        recorded: dict[str, int] = {}
        for r in conn.execute("SELECT name, version FROM schema_migrations").fetchall():
            try:
                recorded[r[0]] = int(r[1]) if r[1] is not None else 0
            except (TypeError, ValueError):
                recorded[r[0]] = 0
        return [name for name, _, version in STEPS if recorded.get(name, 0) < version]
    finally:
        conn.close()


def _backup_before_migrate(db_path, quiet=False):
    try:
        if Path(db_path).exists() and Path(db_path).stat().st_size > 0:
            from .backup import backup
            encrypt = bool(os.environ.get("ACADEMIQ_BACKUP_PASSPHRASE"))
            gz = backup(
                db_path,
                keep=20,
                encrypt=encrypt,
                log=(lambda *_a, **_k: None) if quiet else print,
            )
            if not quiet:
                print(f"Pre-migration backup: {gz}")
            return gz
    except Exception as exc:
        print(f"Pre-migration backup failed: {exc}", file=sys.stderr)
        raise
    return None


def _ensure_migrated(db_path, *, no_backup: bool = False, quiet: bool = True) -> list[str]:
    """Centralized safe migration entry point: check pending -> backup -> migrate."""
    import sqlite3
    from .migrations import run_migrations

    pending = _pending_migration_steps(db_path)
    if not pending:
        return []
    if not no_backup:
        _backup_before_migrate(db_path, quiet=quiet)
    conn = sqlite3.connect(str(db_path))
    try:
        return run_migrations(conn)
    finally:
        conn.close()


def cmd_migrate(args):
    db_path = _db_arg(args)
    applied = _ensure_migrated(db_path, no_backup=bool(getattr(args, "no_backup", False)), quiet=True)
    print(f"Migrations applied: {', '.join(applied) if applied else '(none needed)'}")


def cmd_scholarships_import(args):
    from .scholarships_import import run_import
    db_path = _db_arg(args)
    applied = _ensure_migrated(db_path, quiet=True)
    if applied:
        print(f"Migrations applied: {', '.join(applied)}")
    report = run_import(db_path, source_dir=args.source, report_dir=args.report_dir)
    s = report["scholarships"]
    i = report["internships"]
    print(f"Source files processed: {report['source_files_processed']}")
    print(f"Scholarships: {s['inserted']} new, {s['updated']} updated, "
          f"{s['unchanged']} unchanged, {s['manual_edits_kept']} manual edits kept")
    print(f"Internships: {i['inserted']} new, {i['updated']} updated, "
          f"{i['unchanged']} unchanged, {i['manual_edits_kept']} manual edits kept")
    print(f"Funding components: {report['funding_components']['inserted']} new, {report['funding_components']['existing']} existing")
    print(f"Deadlines: {report['deadlines']['inserted']} new, {report['deadlines']['updated']} updated, {report['deadlines']['existing']} existing")
    print(f"Documents: {report['documents']['inserted']} new, {report['documents']['existing']} existing")
    print(f"Professor links: {report['professor_links']['inserted']} new, "
          f"{report['professor_links']['updated']} updated, {report['professor_links']['existing']} existing")
    print(f"Duplicates prevented: {report['duplicates_prevented']}")
    print(f"Conflicts: {len(report['conflicts'])} | Review: {len(report['review'])} | Rejected: {len(report['rejected'])}")
    for path in report.get("report_files", []):
        print(f"Report: {path}")


def cmd_scholarships_export(args):
    from .scholarships_export import export_all, default_export_dir
    db_path = _db_arg(args)
    out = Path(args.out).expanduser().resolve() if args.out else default_export_dir(db_path)
    manifest = export_all(db_path, out)
    print(f"Export generated: {manifest['out_dir']}")
    print(f"Snapshot time: {manifest['generated_at']}")
    for key, path in manifest["files"].items():
        print(f"  {key}: {path}")
    print("Counts: " + ", ".join(f"{k}={v}" for k, v in manifest["counts"].items()))


def _discovery_db(args, *, read_only: bool = False):
    from .discovery import store as dstore
    db_path = _db_arg(args)
    if read_only:
        pending = _pending_migration_steps(db_path)
        if not pending:
            return db_path
    _ensure_migrated(db_path, quiet=True)
    conn = dstore.connect(db_path)
    try:
        dstore.seed_sources(conn)
    finally:
        conn.close()
    return db_path


_DISCOVERY_TASK_NAME = "Academiq-Discovery"
_LEGACY_DISCOVERY_TASK_NAMES = ("ProfDash-Discovery",)


def _delete_windows_task(task_name: str, subprocess_mod) -> tuple[str, str]:
    """Delete a Windows scheduled task if present.

    Returns (status, detail) where status is 'removed', 'missing', or 'error'.
    """
    try:
        probe = subprocess_mod.run(
            ["schtasks", "/Query", "/TN", task_name],
            capture_output=True, text=True,
        )
    except Exception as exc:
        return "error", str(exc)
    if probe.returncode != 0:
        stderr = (probe.stderr or "").strip()
        if "access is denied" in stderr.lower():
            return "error", stderr
        return "missing", stderr
    try:
        subprocess_mod.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            check=True, capture_output=True, text=True,
        )
    except Exception as exc:
        return "error", str(exc)
    return "removed", ""


def cmd_discovery(args):
    from .discovery import service as dservice, store as dstore
    sub = getattr(args, "discovery_cmd", None) or "status"
    is_read_only = sub in ("status", "sources") or (
        sub == "review" and not (getattr(args, "candidate", None) and getattr(args, "action", None))
    )
    db_path = _discovery_db(args, read_only=is_read_only)
    if sub == "run":
        track_arg = getattr(args, "track", None)
        result = dservice.run_sources(db_path, source_ids=args.source or None, due=args.due,
                                      query=args.query, limit=args.limit,
                                      institution=args.institution, topic=args.topic,
                                      tracks=track_arg, trigger="manual")
        for r in result["runs"]:
            st = r.get("stats") or {}
            if r["status"] == "completed":
                print(f"[ok] {r['source_id']} (track={st.get('track_filter', 'both')}): {st.get('candidates', 0)} candidates "
                      f"(new {st.get('inserted', 0)}, updated {st.get('updated', 0)}, unchanged {st.get('unchanged', 0)}, flagged {st.get('flagged', 0)}); docs {st.get('documents', 0)}")
            else:
                print(f"[{r['status']}] {r['source_id']}: {r.get('error', '')}")
        print(f"Completed: {result['completed']} | With errors: {result.get('completed_with_errors', 0)} | Failed: {result['failed']} | Skipped: {result['skipped']}")
        if result["failed"] > 0:
            sys.exit(1)
        return
    if sub == "sources":
        conn = dstore.connect(db_path)
        try:
            srcs = dstore.list_sources(conn)
            if getattr(args, "json", False):
                print(json.dumps(srcs, ensure_ascii=False, indent=2))
                return
            for s in srcs:
                ents = ",".join(s.get("supported_entities_list") or [])
                custom = " custom" if s.get("is_custom") else ""
                print(
                    f"{s['id']:26} enabled={s['enabled']} schedule={s['schedule_days']}d "
                    f"connector={s['connector']}{custom} entities={ents} "
                    f"next_due={s.get('due_label') or '-'} "
                    f"last_ok={s.get('last_success_at') or '-'} "
                    f"last_err={s.get('last_failure_at') or '-'}"
                )
        finally:
            conn.close()
        return
    if sub == "add-source":
        conn = dstore.connect(db_path)
        try:
            ok, msg = dstore.add_custom_source(
                conn,
                source_id=args.id,
                organization=args.name,
                urls=args.url,
                connector=args.connector,
                entity_types=args.entities,
                allowed_hosts=args.allowed_hosts or "",
                schedule_days=args.schedule_days,
                country_hint=args.country or "",
                keywords=args.keywords or "",
                official=1 if args.official else 0,
                enabled=1 if args.enable else 0,
            )
            print(msg, file=sys.stdout if ok else sys.stderr)
            if not ok:
                sys.exit(2)
        finally:
            conn.close()
        return
    if sub == "remove-source":
        conn = dstore.connect(db_path)
        try:
            ok, msg = dstore.delete_custom_source(conn, args.id)
            print(msg, file=sys.stdout if ok else sys.stderr)
            if not ok:
                sys.exit(2)
        finally:
            conn.close()
        return
    if sub == "review":
        conn = dstore.connect(db_path)
        try:
            if args.candidate and args.action:
                res = dstore.review_action(db_path, int(args.candidate), args.action, note=args.note or "",
                                           reviewer="cli", merge_target=args.merge)
                print(json.dumps({k: v for k, v in res.items() if k != "candidate"}, ensure_ascii=False))
                if not res.get("ok"):
                    sys.exit(1)
                return
            rows = dstore.list_candidates(conn, {
                "review_status": args.status or "",
                "entity_type": args.entity or "",
                "degree_track": getattr(args, "track", "") or "",
            })
            for c in rows:
                print(f"#{c['id']} [{c['review_status']}] {c['entity_type']} (track={c.get('degree_track') or 'unknown'}) | {c['name']} | source={c['source_id']} | match={c['match_confidence']} {c.get('matched_entity_id') or ''}")
            print(f"{len(rows)} candidate(s)")
        finally:
            conn.close()
        return
    if sub == "schedule":
        if args.interval is not None and args.interval < 1:
            print("error: --interval must be >= 1 second.", file=sys.stderr)
            sys.exit(2)
        if getattr(args, "run_once", False):
            result = dservice.run_sources(db_path, due=True, limit=args.limit,
                                          tracks=getattr(args, "track", None), trigger="scheduled")
            print(f"Completed: {result['completed']} | With errors: {result.get('completed_with_errors', 0)} | Failed: {result['failed']} | Skipped: {result['skipped']}")
            if result["failed"] > 0:
                sys.exit(1)
            return
        if args.interval:
            import time
            iterations = args.iterations or 1
            any_failed = False
            for i in range(max(1, iterations)):
                print(f"scheduled collection pass {i + 1}/{iterations}")
                result = dservice.run_sources(db_path, due=True, limit=args.limit,
                                              tracks=getattr(args, "track", None), trigger="scheduled")
                print(f"Completed: {result['completed']} | With errors: {result.get('completed_with_errors', 0)} | Failed: {result['failed']} | Skipped: {result['skipped']}")
                if result["failed"] > 0:
                    any_failed = True
                if i + 1 < iterations:
                    time.sleep(max(1, args.interval))
            if any_failed:
                sys.exit(1)
        else:
            print("Scheduled collection: run `academiq discovery run --due` or `academiq discovery schedule --run-once`,")
            print("or run `academiq discovery schedule --interval 3600 --iterations 24` for a local loop.")
        return
    if sub == "scheduler":
        raw_interval = getattr(args, "interval", None)
        interval = 60 if raw_interval is None else int(raw_interval)
        if interval < 1 or interval > 1440 or (interval >= 60 and interval % 60 != 0):
            print("error: --interval must be 1-59 minutes, a multiple of 60 up to 1440 minutes, or 1440 (daily).",
                  file=sys.stderr)
            sys.exit(2)
        limit_val = int(getattr(args, "limit", 10) or 10)
        prof_exe = Path(sys.executable).parent / "academiq.exe"
        use_exe = prof_exe.exists()
        program = str(prof_exe) if use_exe else sys.executable
        base_args = [] if use_exe else ["-m", "academiq.cli"]
        db_str = str(db_path)
        win_program = f'"{program}"' if any(ch.isspace() for ch in program) else program
        win_args = " ".join(base_args + ["discovery", "run", "--due", "--limit", str(limit_val), "--db", f'"{db_str}"'])
        cmd = f"{win_program} {win_args}"
        task_name = _DISCOVERY_TASK_NAME
        if interval < 60:
            cron_expr = f"*/{interval} * * * *"
        elif interval == 1440:
            cron_expr = "0 0 * * *"
        elif interval // 60 == 1:
            cron_expr = "0 * * * *"
        else:
            cron_expr = f"0 */{interval // 60} * * *"
        print("Automatic scheduled discovery setup")
        print("====================================")
        print(f"Database: {db_path}")
        print(f"Interval: every {interval} minute(s)")
        print(f"Command:  {cmd}")
        print()
        print("Windows Task Scheduler (manual setup):")
        print("  1. Open Task Scheduler -> Create Task.")
        print(f"  2. Trigger: Daily, repeat every {interval} minute(s) for 1 day.")
        print(f"  3. Action: Start a program -> Program: {win_program}")
        print(f"     Arguments: {win_args}")
        print("  4. Set 'Run whether user is logged on or not' if you want background runs.")
        print()
        print("Linux/macOS cron (add with `crontab -e`):")
        import shlex
        cron_cmd = " ".join(shlex.quote(x) for x in [program] + base_args + ["discovery", "run", "--due", "--limit", str(limit_val), "--db", db_str])
        cd_path = shlex.quote(str(Path(db_path).parent.parent))
        print(f"  {cron_expr} cd {cd_path} && {cron_cmd} >> /tmp/academiq-discovery.log 2>&1")
        print()
        print("Linux systemd user timer (~/.config/systemd/user/academiq-discovery.{service,timer}):")
        print(f"  [Service] Type=oneshot | WorkingDirectory={Path(db_path).parent.parent} | ExecStart={cron_cmd}")
        print(f"  [Timer] OnUnitActiveSec={interval}min | Persistent=true")
        print()
        if getattr(args, "apply", False) and getattr(args, "remove", False):
            print("error: --apply and --remove are mutually exclusive.", file=sys.stderr)
            sys.exit(2)
        if getattr(args, "apply", False):
            import subprocess
            import tempfile
            from xml.sax.saxutils import escape as xml_escape
            if sys.platform.startswith("win"):
                work_dir = str(Path(db_path).resolve().parent.parent)
                raw_args = " ".join(
                    base_args + ["discovery", "run", "--due", "--limit", str(limit_val), "--db", f'"{db_str}"']
                )
                if interval == 1440:
                    trigger_xml = (
                        "<CalendarTrigger>"
                        "<StartBoundary>2026-01-01T00:00:00</StartBoundary>"
                        "<Enabled>true</Enabled>"
                        "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"
                        "</CalendarTrigger>"
                    )
                else:
                    trigger_xml = (
                        "<TimeTrigger>"
                        "<Repetition>"
                        f"<Interval>PT{interval}M</Interval>"
                        "<StopAtDurationEnd>false</StopAtDurationEnd>"
                        "</Repetition>"
                        "<StartBoundary>2026-01-01T00:00:00</StartBoundary>"
                        "<Enabled>true</Enabled>"
                        "</TimeTrigger>"
                    )
                task_xml = (
                    '<?xml version="1.0" encoding="UTF-16"?>'
                    '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                    f"<Triggers>{trigger_xml}</Triggers>"
                    "<Settings>"
                    "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"
                    "<StartWhenAvailable>true</StartWhenAvailable>"
                    "<ExecutionTimeLimit>PT1H</ExecutionTimeLimit>"
                    "</Settings>"
                    '<Actions Context="Author"><Exec>'
                    f"<Command>{xml_escape(program)}</Command>"
                    f"<Arguments>{xml_escape(raw_args)}</Arguments>"
                    f"<WorkingDirectory>{xml_escape(work_dir)}</WorkingDirectory>"
                    "</Exec></Actions></Task>"
                )
                xml_path = None
                try:
                    fd, tmp_name = tempfile.mkstemp(prefix="academiq-task-", suffix=".xml")
                    xml_path = Path(tmp_name)
                    with os.fdopen(fd, "w", encoding="utf-16") as xf:
                        xf.write(task_xml)
                    subprocess.run(
                        ["schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"],
                        check=True, capture_output=True, text=True,
                    )
                    print(f"Created/updated Windows scheduled task '{task_name}'.")
                except Exception as exc:
                    print(f"Failed to create task: {exc}", file=sys.stderr)
                    sys.exit(1)
                else:
                    for legacy_name in _LEGACY_DISCOVERY_TASK_NAMES:
                        status, detail = _delete_windows_task(legacy_name, subprocess)
                        if status == "removed":
                            print(f"Removed legacy Windows scheduled task '{legacy_name}'.")
                        elif status == "error":
                            print(f"Warning: created '{task_name}', but failed to remove legacy task '{legacy_name}': {detail}")
                finally:
                    if xml_path is not None:
                        try:
                            xml_path.unlink(missing_ok=True)
                        except OSError:
                            pass
            else:
                print("--apply is only supported on Windows. Use the cron line above on Linux/macOS.", file=sys.stderr)
                sys.exit(2)
        if getattr(args, "remove", False):
            import subprocess
            if sys.platform.startswith("win"):
                removed_any = False
                had_error = False
                for candidate in (task_name, *_LEGACY_DISCOVERY_TASK_NAMES):
                    status, detail = _delete_windows_task(candidate, subprocess)
                    if status == "removed":
                        removed_any = True
                        label = "legacy " if candidate != task_name else ""
                        print(f"Removed {label}Windows scheduled task '{candidate}'.")
                    elif status == "error":
                        had_error = True
                        print(f"Failed to remove task '{candidate}': {detail}")
                if not removed_any and not had_error:
                    names = ", ".join(f"'{n}'" for n in (task_name, *_LEGACY_DISCOVERY_TASK_NAMES))
                    print(f"No Windows scheduled task found ({names}).")
                if had_error:
                    sys.exit(1)
            else:
                print("--remove is only supported on Windows.")
        return
    conn = dstore.connect(db_path)
    try:
        stats = dstore.candidate_stats(conn)
        print(f"Sources: {stats['sources_enabled']}/{stats['sources_total']} enabled | Candidates: {stats['total']} "
              f"(pending {stats['pending']}, needs_review {stats['needs_review']}, approved {stats['approved']}, "
              f"rejected {stats['rejected']}, deferred {stats['deferred']}, needs_evidence {stats['needs_evidence']})")
        print(f"Relevant candidates: {stats['relevant']} | Unverified claims: {stats['needs_verification']} | Failed runs: {stats['failed_runs']}")
        for r in dstore.recent_runs(conn, 8):
            print(f"run {r['id']}: {r['source_id']} {r['status']} at {r['started_at']} {r.get('error') or ''}")
    finally:
        conn.close()


# --- parser ------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="academiq",
        description="academiq — self-hosted professor outreach tracker")
    ap.add_argument("--version", action="store_true", help="print version and exit")

    sub = ap.add_subparsers(dest="command")

    p_init = sub.add_parser("init", help="create DB + profile in this directory")
    p_init.add_argument("--demo", action="store_true", help="also seed demo data")
    p_init.add_argument("--force", action="store_true", help="(re)create schema even if DB exists")
    p_init.add_argument("--db", help="path to academiq.sqlite")
    p_init.set_defaults(fn=cmd_init)

    p_demo = sub.add_parser("demo", help="seed/reset demo data")
    p_demo.add_argument("--reset", action="store_true", help="wipe the database instead")
    p_demo.add_argument("--yes", action="store_true", help="confirm reset on a database not marked as demo (saves .pre-reset copy)")
    p_demo.add_argument("--db", help="path to academiq.sqlite")
    p_demo.set_defaults(fn=cmd_demo)

    p_imp = sub.add_parser("import", help="import professors from a dataset")
    imp_sub = p_imp.add_subparsers(dest="dataset")
    p_cs = imp_sub.add_parser("csrankings", help="CSRankings faculty dataset (~10k CS faculty)")
    p_cs.add_argument("--country", action="append",
                      help='filter by country name, e.g. --country "South Korea" (repeatable)')
    p_cs.add_argument("--region", action="append",
                      help="filter by region: europe|asia|northamerica|... (repeatable)")
    p_cs.add_argument("--limit", type=int, help="cap imported rows (testing)")
    p_cs.add_argument("--refresh", action="store_true", help="re-download dataset files")
    p_cs.add_argument("--db", help="path to academiq.sqlite")
    p_cs.set_defaults(fn=cmd_import)

    p_serve = sub.add_parser("serve", help="run the dashboard")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--no-open", action="store_true", help="don't open a browser tab")
    p_serve.add_argument("--db", help="path to academiq.sqlite")
    p_serve.set_defaults(fn=cmd_serve)

    p_wt = sub.add_parser("worker", help="background workers")
    w_sub = p_wt.add_subparsers(dest="worker")
    p_tasks = w_sub.add_parser("tasks", help="process agent task queue (papers/drafts)")
    p_tasks.add_argument("--batch-size", type=int, default=5)
    p_tasks.add_argument("--status", action="store_true", help="show queue status")
    p_tasks.add_argument("--db", help="path to academiq.sqlite")
    p_tasks.set_defaults(fn=cmd_worker_tasks)
    p_mail = w_sub.add_parser("gmail-scan", help="scan Gmail replies -> confirmations queue")
    p_mail.add_argument("--dry-run", action="store_true")
    p_mail.add_argument("--status", action="store_true", help="show scan status")
    p_mail.add_argument("--db", help="path to academiq.sqlite")
    p_mail.set_defaults(fn=cmd_worker_gmail)

    p_sg = sub.add_parser("setup-gmail", help="one-time Gmail OAuth setup")
    p_sg.add_argument("--client-secret", help="OAuth client secret JSON from Google Cloud Console")
    p_sg.set_defaults(fn=cmd_setup_gmail)

    p_dg = sub.add_parser("digest", help="DBLP publication digests for scoring")
    p_dg.add_argument("ids", nargs="+", help="professor ids")
    p_dg.add_argument("--out", help="write each digest to <dir>/<id>.digest instead of stdout")
    p_dg.add_argument("--db", help="path to academiq.sqlite")
    p_dg.set_defaults(fn=cmd_digest)

    p_ap = sub.add_parser("apply", help="apply one scoring judgment JSON file")
    p_ap.add_argument("judgment", help="path to judgment JSON")
    p_ap.add_argument("--db", help="path to academiq.sqlite")
    p_ap.set_defaults(fn=cmd_apply)

    p_au = sub.add_parser("audit", help="database quality report (read-only)")
    p_au.add_argument("--db", help="path to academiq.sqlite")
    p_au.set_defaults(fn=cmd_audit)

    p_bk = sub.add_parser("backup", help="snapshot the database")
    p_bk.add_argument("--dest", help="backup directory (default ~/backups/academiq)")
    p_bk.add_argument("--keep", type=int, default=14, help="how many backups to keep")
    p_bk.add_argument("--db", help="path to academiq.sqlite")
    p_bk.add_argument("--encrypt", action="store_true", help="GPG-encrypt the backup (needs ACADEMIQ_BACKUP_PASSPHRASE)")
    p_bk.set_defaults(fn=cmd_backup)

    p_rs = sub.add_parser("restore", help="restore a gzipped (or GPG-encrypted) database backup")
    p_rs.add_argument("backup", help="path to .sqlite.gz or .sqlite.gz.gpg backup file")
    p_rs.add_argument("--force", action="store_true", help="overwrite without safety copy")
    p_rs.add_argument("--db", help="path to academiq.sqlite")
    p_rs.set_defaults(fn=cmd_restore)

    p_bc = sub.add_parser("build-css", help="rebuild the committed Tailwind CSS")
    p_bc.set_defaults(fn=cmd_build_css)

    p_mi = sub.add_parser("migrate", help="run pending additive migrations")
    p_mi.add_argument("--no-backup", action="store_true", help="skip automatic pre-migration backup")
    p_mi.add_argument("--db", help="path to academiq.sqlite")
    p_mi.set_defaults(fn=cmd_migrate)

    p_sc = sub.add_parser("scholarships", help="import or export the scholarship/funding database")
    sc_sub = p_sc.add_subparsers(dest="scholarships_cmd")
    p_sci = sc_sub.add_parser("import", help="import research files into SQLite (idempotent)")
    p_sci.add_argument("--source", help="research/scholarships-2027 directory")
    p_sci.add_argument("--report-dir", help="directory for import reports")
    p_sci.add_argument("--db", help="path to academiq.sqlite")
    p_sci.set_defaults(fn=cmd_scholarships_import)
    p_sce = sc_sub.add_parser("export", help="export generated CSV/XLSX/JSON/Markdown snapshots")
    p_sce.add_argument("--out", help="output directory (default: <workspace>/exports/scholarships/export_<time>)")
    p_sce.add_argument("--db", help="path to academiq.sqlite")
    p_sce.set_defaults(fn=cmd_scholarships_export)

    p_disc = sub.add_parser("discovery", help="Academic Intelligence / Discovery Center")
    p_disc.add_argument("--db", help="path to academiq.sqlite")
    p_disc.set_defaults(fn=cmd_discovery)
    d_sub = p_disc.add_subparsers(dest="discovery_cmd")
    p_dr = d_sub.add_parser("run", help="run collection connectors into the staging queue")
    p_dr.add_argument("--source", action="append", help="source id (repeatable; default all enabled)")
    p_dr.add_argument("--query", help="override search query for this run")
    p_dr.add_argument("--limit", type=int, default=10, help="max results per source")
    p_dr.add_argument("--institution", help="institution name/id for professor sources")
    p_dr.add_argument("--topic", help="optional topic hint")
    p_dr.add_argument("--track", choices=["masters", "phd", "both"], help="degree track filter (default: profile [discovery].tracks or both)")
    p_dr.add_argument("--due", action="store_true", help="only sources due by their schedule")
    p_dr.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_dr.set_defaults(fn=cmd_discovery)
    p_ds = d_sub.add_parser("status", help="discovery stats and recent runs")
    p_ds.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_ds.set_defaults(fn=cmd_discovery)
    p_dsrc = d_sub.add_parser("sources", help="list registered discovery sources")
    p_dsrc.add_argument("--json", action="store_true", help="emit JSON output")
    p_dsrc.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_dsrc.set_defaults(fn=cmd_discovery)
    p_dadd = d_sub.add_parser("add-source", help="register a custom official_page or rss_feed source")
    p_dadd.add_argument("--id", required=True, help="stable source id (lowercase a-z, 0-9, -, _)")
    p_dadd.add_argument("--name", required=True, help="display name / organization")
    p_dadd.add_argument("--url", required=True, action="append", help="http/https URL (repeatable)")
    p_dadd.add_argument("--connector", choices=["official_page", "rss_feed"], required=True)
    p_dadd.add_argument("--entities", default="scholarship,internship", help="comma-separated categories")
    p_dadd.add_argument("--allowed-hosts", default="", help="comma-separated allowed hostnames")
    p_dadd.add_argument("--schedule-days", type=float, default=7.0, help="collection interval in days")
    p_dadd.add_argument("--country", default="", help="optional country hint")
    p_dadd.add_argument("--keywords", default="", help="optional comma-separated keyword filter")
    p_dadd.add_argument("--official", action="store_true", help="mark as official institutional source")
    p_dadd.add_argument("--enable", action="store_true", help="enable immediately (defaults to disabled)")
    p_dadd.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_dadd.set_defaults(fn=cmd_discovery)
    p_drm = d_sub.add_parser("remove-source", help="remove a custom discovery source")
    p_drm.add_argument("id", help="custom source id")
    p_drm.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_drm.set_defaults(fn=cmd_discovery)
    p_drev = d_sub.add_parser("review", help="list candidates or apply a review action")
    p_drev.add_argument("--status", help="filter status")
    p_drev.add_argument("--entity", help="filter entity type")
    p_drev.add_argument("--track", choices=["masters", "phd", "both", "postdoc", "undergrad", "unknown"], help="filter degree track")
    p_drev.add_argument("--candidate", help="candidate id")
    p_drev.add_argument("--action", help="approve|reject|request_evidence|mark_duplicate|merge|defer|recheck|edit")
    p_drev.add_argument("--note")
    p_drev.add_argument("--merge", help="existing entity id for merge action")
    p_drev.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_drev.set_defaults(fn=cmd_discovery)
    p_dsch = d_sub.add_parser("schedule", help="run due sources (scheduler-friendly)")
    p_dsch.add_argument("--run-once", action="store_true", help="run due enabled sources once and exit")
    p_dsch.add_argument("--interval", type=int, help="seconds between scheduled passes")
    p_dsch.add_argument("--iterations", type=int, default=1)
    p_dsch.add_argument("--limit", type=int, default=10)
    p_dsch.add_argument("--track", choices=["masters", "phd", "both"], help="degree track filter")
    p_dsch.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_dsch.set_defaults(fn=cmd_discovery)
    p_dset = d_sub.add_parser("scheduler", help="print or install OS scheduler setup for due collection")
    p_dset.add_argument("--interval", type=int, default=60, help="minutes between runs")
    p_dset.add_argument("--limit", type=int, default=10, help="max results per source")
    p_dset.add_argument("--apply", action="store_true", help="create the Windows scheduled task now")
    p_dset.add_argument("--remove", action="store_true", help="remove the Windows scheduled task")
    p_dset.add_argument("--db", default=argparse.SUPPRESS, help="path to academiq.sqlite")
    p_dset.set_defaults(fn=cmd_discovery)

    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.version:
        from . import __version__
        print(__version__)
        return 0
    if not getattr(args, "command", None):
        ap.print_help()
        return 1
    if getattr(args, "fn", None) is None:
        print("Choose a subcommand (e.g. `academiq import csrankings`).")
        return 1
    try:
        args.fn(args)
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
