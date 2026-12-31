"""Point-in-time backup via the sqlite3 online backup API.

Unlike `cp`, this captures WAL contents correctly and produces a single
consistent snapshot file. Optional GPG symmetric encryption is supported
when ACADEMIQ_BACKUP_PASSPHRASE is set.
"""
from __future__ import annotations

import contextlib
import datetime
import gzip
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

_TMP_LOCK_NAME = ".academiq-backup.lock"


def _lock_dir(directory: Path):
    """Take an exclusive non-blocking lock on a backup temp dir.

    Returns the open lock file, or None when another live backup holds it.
    The OS releases the lock if the process is killed.
    """
    try:
        handle = open(directory / _TMP_LOCK_NAME, "a+b")
    except OSError:
        return None
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def _unlock_dir(handle) -> None:
    if handle is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            import msvcrt
            handle.seek(0)
            with contextlib.suppress(OSError):
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        handle.close()


def cleanup_stale_temp_dirs() -> None:
    """Remove academiq-backup-* temp dirs left behind by an abrupt kill.

    A dir that a live backup still uses holds an OS lock. Unlocked dirs can be
    removed at once, so plaintext from a killed backup does not survive the
    next backup start.
    """
    try:
        entries = list(Path(tempfile.gettempdir()).glob("academiq-backup-*"))
    except OSError:
        return
    for path in entries:
        lock = None
        try:
            if path.is_symlink() or not path.is_dir():
                continue
            lock = _lock_dir(path)
            if lock is None:
                continue
            _unlock_dir(lock)
            lock = None
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue
        finally:
            _unlock_dir(lock)


# Keep the private name used by existing callers and tests.
_cleanup_stale_temp_dirs = cleanup_stale_temp_dirs


def _unique_backup_stem(base: Path) -> Path:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    candidate = base / f"academiq-{stamp}.sqlite"
    n = 1
    while candidate.exists() or candidate.with_suffix(".sqlite.gz").exists() or \
            candidate.with_suffix(".sqlite.gz.gpg").exists():
        candidate = base / f"academiq-{stamp}-{n}.sqlite"
        n += 1
    return candidate


def _find_gpg() -> str:
    """Locate a gpg executable on PATH or standard Windows install folders."""
    found = shutil.which("gpg")
    if found:
        return found
    if os.name == "nt":
        roots = [
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("LocalAppData"),
        ]
        for root in roots:
            if not root:
                continue
            for rel in (
                Path("Git") / "usr" / "bin" / "gpg.exe",
                Path("GnuPG") / "bin" / "gpg.exe",
                Path("Programs") / "Git" / "usr" / "bin" / "gpg.exe",
                Path("Programs") / "GnuPG" / "bin" / "gpg.exe",
            ):
                candidate = Path(root) / rel
                if candidate.is_file():
                    return str(candidate)
    raise RuntimeError(
        "gpg executable not found on PATH or standard install locations. "
        "Install GnuPG (e.g. Gpg4win or Git for Windows on Windows, or gnupg via your OS package manager)."
    )


def backup(db_path, dest_dir=None, keep: int = 14, log=print, encrypt: bool = False) -> Path:
    if keep < 0:
        raise ValueError("keep must be >= 0")
    src = Path(db_path)
    if not src.exists():
        raise FileNotFoundError(f"Database not found at {src}")
    passphrase = os.environ.get("ACADEMIQ_BACKUP_PASSPHRASE", "")
    if encrypt and not passphrase:
        # Fail before writing anything, so an encryption error never leaves plaintext behind.
        raise RuntimeError("Set ACADEMIQ_BACKUP_PASSPHRASE to encrypt backups.")
    base = Path(dest_dir).expanduser() if dest_dir else \
        Path.home() / "backups" / "academiq"
    base.mkdir(parents=True, exist_ok=True)
    cleanup_stale_temp_dirs()

    stem = _unique_backup_stem(base)
    # Build plaintext snapshot and gzip archive in a private temp dir so crashes or gpg
    # failures never leave partial/plaintext files in the backup destination.
    plain_dir = Path(tempfile.mkdtemp(prefix="academiq-backup-"))
    plain_lock = _lock_dir(plain_dir)
    raw = plain_dir / stem.name
    tmp_gz = raw.with_suffix(".sqlite.gz")
    final_gz = base / tmp_gz.name
    enc = base / tmp_gz.with_suffix(tmp_gz.suffix + ".gpg").name if encrypt else None
    out = enc if encrypt else final_gz
    try:
        conn = sqlite3.connect(str(src))
        try:
            dst = sqlite3.connect(str(raw))
            try:
                with dst:
                    conn.backup(dst)
            finally:
                dst.close()
        finally:
            conn.close()

        with open(raw, "rb") as f_in, gzip.open(tmp_gz, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        raw.unlink()

        if encrypt:
            gpg = _find_gpg()
            try:
                subprocess.run(
                    [gpg, "--batch", "--yes", "--pinentry-mode", "loopback",
                     "--passphrase-fd", "0",
                     "--symmetric", "--output", str(enc), str(tmp_gz)],
                    input=passphrase.encode(),
                    check=True,
                )
                if not enc.exists() or enc.stat().st_size == 0:
                    raise RuntimeError("gpg reported success but produced no ciphertext backup")
            except Exception:
                # Never leave a partial ciphertext behind on failure.
                with contextlib.suppress(OSError):
                    enc.unlink()
                raise
            out = enc
        else:
            staged_gz = base / f".{final_gz.name}.tmp"
            try:
                shutil.copy2(tmp_gz, staged_gz)
                os.replace(staged_gz, final_gz)
            except Exception:
                with contextlib.suppress(OSError):
                    staged_gz.unlink()
                raise
            out = final_gz
    except Exception:
        with contextlib.suppress(OSError):
            if raw.exists():
                raw.unlink()
        if not encrypt:
            with contextlib.suppress(OSError):
                if tmp_gz.exists():
                    tmp_gz.unlink()
        raise
    finally:
        _unlock_dir(plain_lock)
        shutil.rmtree(plain_dir, ignore_errors=True)

    pattern = "academiq-*.sqlite.gz" if not encrypt else "academiq-*.sqlite.gz.gpg"
    backups = sorted(base.glob(pattern))
    for old in backups[:-keep] if keep else []:
        old.unlink()

    log(f"Backup written: {out}")
    return out


_MAX_RESTORE_BYTES = 512 * 1024 * 1024
_REQUIRED_RESTORE_TABLES = {"professors", "university_programs", "program_deadlines", "config"}


def _copy_safety_backup(db: Path, safety: Path, log) -> None:
    safe_tmp = db.with_name(f".{db.name}.pre-restore.tmp")
    # Preserve sidecar bytes before opening SQLite, because SQLite recovery can unlink stale WAL files on open/failure.
    staged_sides: list[tuple[str, Path]] = []
    try:
        for suffix in ("-wal", "-shm"):
            side = db.with_name(db.name + suffix)
            if side.exists():
                tmp_side = db.with_name(f".{db.name}.pre-restore{suffix}.tmp")
                shutil.copy2(side, tmp_side)
                staged_sides.append((suffix, tmp_side))
        src_conn = sqlite3.connect(str(db), timeout=15.0)
        try:
            safe_conn = sqlite3.connect(str(safe_tmp))
            try:
                with safe_conn:
                    src_conn.backup(safe_conn)
            finally:
                safe_conn.close()
        finally:
            src_conn.close()
        os.replace(safe_tmp, safety)
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                db.with_name(safety.name + suffix).unlink()
        for _, tmp_side in staged_sides:
            with contextlib.suppress(OSError):
                tmp_side.unlink()
        log(f"Safety copy: {safety}")
    except sqlite3.DatabaseError as exc:
        # Only fall back to raw bytes for unreadable/corrupt DB files; propagate locks/IO/operational errors.
        msg = str(exc).lower()
        if isinstance(exc, sqlite3.OperationalError) or not any(
            tok in msg for tok in ("not a database", "malformed", "corrupt")
        ):
            with contextlib.suppress(OSError):
                safe_tmp.unlink()
            for _, tmp_side in staged_sides:
                with contextlib.suppress(OSError):
                    tmp_side.unlink()
            raise
        with contextlib.suppress(OSError):
            safe_tmp.unlink()
        shutil.copy2(db, safe_tmp)
        os.replace(safe_tmp, safety)
        for suffix, tmp_side in staged_sides:
            dst_side = db.with_name(safety.name + suffix)
            if tmp_side.exists():
                os.replace(tmp_side, dst_side)
            else:
                with contextlib.suppress(OSError):
                    dst_side.unlink()
        log(f"Safety copy (raw, source unreadable by SQLite: {exc}): {safety}")
    except Exception:
        with contextlib.suppress(OSError):
            safe_tmp.unlink()
        for _, tmp_side in staged_sides:
            with contextlib.suppress(OSError):
                tmp_side.unlink()
        raise


def restore(backup_path, db_path, *, force: bool = False, log=print) -> Path:
    """Restore a gzipped (optionally GPG-encrypted) backup into db_path."""
    backup = Path(backup_path).expanduser()
    if not backup.exists():
        raise FileNotFoundError(f"Backup not found at {backup}")
    if not backup.is_file():
        raise ValueError(f"Backup path is not a file: {backup}")
    db = Path(db_path)
    if db.exists() and db.is_dir():
        raise ValueError(f"Destination database path is a directory: {db}")
    if db.exists() and backup.resolve() == db.resolve():
        raise ValueError("Backup path and destination database path must differ")
    db.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="academiq-backup-"))
    tmp_lock = _lock_dir(tmp_dir)
    staged: Path | None = None
    try:
        raw = tmp_dir / "restored.sqlite"

        if backup.suffix.lower() == ".gpg":
            if not os.environ.get("ACADEMIQ_BACKUP_PASSPHRASE"):
                raise RuntimeError("Set ACADEMIQ_BACKUP_PASSPHRASE to decrypt backups.")
            gpg = _find_gpg()
            gz = tmp_dir / "restored.sqlite.gz"
            passphrase = os.environ.get("ACADEMIQ_BACKUP_PASSPHRASE", "")
            subprocess.run(
                [gpg, "--batch", "--yes", "--pinentry-mode", "loopback",
                 "--passphrase-fd", "0",
                 "--decrypt", "--output", str(gz), str(backup)],
                input=passphrase.encode(),
                check=True,
            )
            if not gz.exists() or gz.stat().st_size == 0:
                raise RuntimeError("gpg did not produce decrypted backup output")
            backup = gz

        written = 0
        with gzip.open(backup, "rb") as f_in, open(raw, "wb") as f_out:
            while True:
                chunk = f_in.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_RESTORE_BYTES:
                    raise ValueError(f"Decompressed backup exceeds {_MAX_RESTORE_BYTES} byte safety limit")
                f_out.write(chunk)

        conn = sqlite3.connect(str(raw))
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            if rows != [("ok",)]:
                raise ValueError("Backup failed integrity check")
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            missing = sorted(_REQUIRED_RESTORE_TABLES - tables)
            if missing:
                raise ValueError(f"Backup is missing required Academiq tables: {', '.join(missing)}")
            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise ValueError(f"Backup failed foreign key check ({len(fk_violations)} violation(s))")
        finally:
            conn.close()

        if db.exists() and not force:
            safety = db.with_name(db.name + ".pre-restore")
            _copy_safety_backup(db, safety, log)

        fd, staged_name = tempfile.mkstemp(prefix=f".{db.name}.restore-", dir=str(db.parent))
        staged = Path(staged_name)
        with os.fdopen(fd, "wb") as dst_f, open(raw, "rb") as src_f:
            shutil.copyfileobj(src_f, dst_f)
            dst_f.flush()
            os.fsync(dst_f.fileno())
        moved_sidecars: list[tuple[Path, Path]] = []
        try:
            for suffix in ("-wal", "-shm"):
                side = db.with_name(db.name + suffix)
                if side.exists():
                    parked = db.with_name(f".{db.name}.old{suffix}")
                    os.replace(side, parked)
                    moved_sidecars.append((side, parked))
            os.replace(staged, db)
            staged = None
        except Exception:
            for side, parked in moved_sidecars:
                with contextlib.suppress(OSError):
                    if parked.exists() and not side.exists():
                        os.replace(parked, side)
            raise
        else:
            for _, parked in moved_sidecars:
                with contextlib.suppress(OSError):
                    parked.unlink()
        log(f"Restored database: {db}")
        return db
    finally:
        if staged is not None:
            with contextlib.suppress(OSError):
                staged.unlink()
        _unlock_dir(tmp_lock)
        shutil.rmtree(tmp_dir, ignore_errors=True)
