"""Round-trip tests for backup and restore, including encrypted backups."""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from academiq import backup, migrations, schema


def make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    schema.create_all(conn)
    migrations.run_migrations(conn)
    conn.execute("INSERT INTO professors (id, professor) VALUES ('p1', 'Ada')")
    conn.commit()
    conn.close()


class BackupRestoreTests(unittest.TestCase):
    def test_plain_round_trip(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td = Path(td)
            src = td / "src.sqlite"
            make_db(src)
            dest = td / "backups"
            bp = backup.backup(src, dest_dir=dest)
            self.assertTrue(bp.exists())
            target = td / "restored.sqlite"
            backup.restore(bp, target)
            conn = sqlite3.connect(str(target))
            try:
                rows = conn.execute("SELECT professor FROM professors").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [("Ada",)])

    def test_encrypted_round_trip(self):
        os.environ["ACADEMIQ_BACKUP_PASSPHRASE"] = "secret"
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                td = Path(td)
                src = td / "src.sqlite"
                make_db(src)
                dest = td / "backups"
                bp = backup.backup(src, dest_dir=dest, encrypt=True)
                self.assertTrue(str(bp).endswith(".gpg"))
                target = td / "restored.sqlite"
                backup.restore(bp, target)
                conn = sqlite3.connect(str(target))
                try:
                    rows = conn.execute("SELECT professor FROM professors").fetchall()
                finally:
                    conn.close()
                self.assertEqual(rows, [("Ada",)])
        finally:
            os.environ.pop("ACADEMIQ_BACKUP_PASSPHRASE", None)


if __name__ == "__main__":
    unittest.main()


class BackupTempDirCleanupTests(unittest.TestCase):
    def test_cleanup_removes_stale_backup_temp_dirs(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            tmp_root = Path(td) / "tmp"
            tmp_root.mkdir()

            old_dir = tmp_root / "academiq-backup-stale"
            old_dir.mkdir()
            (old_dir / "academiq-old.sqlite.gz").write_bytes(b"plaintext")
            old_time = time.time() - 2 * 24 * 60 * 60
            os.utime(old_dir / "academiq-old.sqlite.gz", (old_time, old_time))
            os.utime(old_dir, (old_time, old_time))

            fresh_dir = tmp_root / "academiq-backup-fresh"
            fresh_dir.mkdir()
            (fresh_dir / "academiq-fresh.sqlite.gz").write_bytes(b"plaintext")

            active_dir = tmp_root / "academiq-backup-active"
            active_dir.mkdir()
            (active_dir / "academiq-active.sqlite.gz").write_bytes(b"plaintext")
            active_lock = backup._lock_dir(active_dir)
            self.assertIsNotNone(active_lock)

            unrelated = tmp_root / "other-app"
            unrelated.mkdir()
            os.utime(unrelated, (old_time, old_time))

            plain_file = tmp_root / "academiq-backup-file"
            plain_file.write_bytes(b"not a dir")
            os.utime(plain_file, (old_time, old_time))

            try:
                with mock.patch("academiq.backup.tempfile.gettempdir", return_value=str(tmp_root)):
                    backup.cleanup_stale_temp_dirs()
            finally:
                backup._unlock_dir(active_lock)

            self.assertFalse(old_dir.exists())
            self.assertFalse(fresh_dir.exists())
            self.assertTrue((active_dir / "academiq-active.sqlite.gz").exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(plain_file.exists())
