import importlib.util
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from cryptography.fernet import Fernet

spec = importlib.util.spec_from_file_location('secure_backup', Path(__file__).resolve().parents[2] / 'scripts' / 'secure_backup.py')
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class SecureBackupTests(unittest.TestCase):
    def test_snapshot_encrypts_and_verifies_database_and_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / 'live.db'
            secret = path / 'secret'
            target = path / 'backup.enc'
            secret.write_bytes(b'synthetic-application-secret')
            with closing(sqlite3.connect(database)) as conn, conn:
                conn.execute('CREATE TABLE sample (value TEXT)')
                conn.execute('INSERT INTO sample VALUES (?)', ('private-demo',))
            key = Fernet.generate_key()
            backup.create(database, secret, target, key)
            self.assertNotIn(b'private-demo', target.read_bytes())
            self.assertNotIn(b'synthetic-application-secret', target.read_bytes())
            data, restored_secret = backup.open_archive(target, key)
            with closing(sqlite3.connect(':memory:')) as conn:
                conn.deserialize(data)
                self.assertEqual(conn.execute('SELECT value FROM sample').fetchone()[0], 'private-demo')
            self.assertEqual(restored_secret, secret.read_bytes())
            backup.restore(target, key, path / 'restore')
            self.assertEqual((path / 'restore' / 'application.key').read_bytes(), secret.read_bytes())
            with closing(sqlite3.connect(path / 'restore' / 'database.sqlite3')) as conn:
                self.assertEqual(conn.execute('SELECT value FROM sample').fetchone()[0], 'private-demo')
            with self.assertRaises(FileExistsError):
                backup.restore(target, key, path / 'restore')
            with self.assertRaises(ValueError):
                backup.open_archive(target, Fernet.generate_key())
            with self.assertRaises(FileExistsError):
                backup.create(database, secret, target, key)


if __name__ == '__main__':
    unittest.main()
