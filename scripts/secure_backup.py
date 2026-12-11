"""Create, verify and restore encrypted SQLite backups without overwriting files."""
import argparse
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import zipfile

from cryptography.fernet import Fernet, InvalidToken


def private_write(path, content):
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(content)


def open_archive(path, key):
    try:
        data = Fernet(key).decrypt(Path(path).read_bytes())
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if set(archive.namelist()) != {'database.sqlite3', 'application.key', 'manifest.json'}:
                raise ValueError('Invalid backup contents')
            database = archive.read('database.sqlite3')
            secret = archive.read('application.key')
            manifest = json.loads(archive.read('manifest.json'))
    except (InvalidToken, zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise ValueError('Backup could not be decrypted or is invalid') from exc
    if manifest != {'version': 1} or not secret:
        raise ValueError('Invalid backup metadata or application key')
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.deserialize(database)
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Database integrity check failed')
    return database, secret


def create(database, application_key, destination, key):
    database = Path(database)
    if not database.is_file():
        raise ValueError('Database does not exist')
    secret = Path(application_key).read_bytes()
    if not secret:
        raise ValueError('Application key is empty')
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(':memory:')) as snapshot:
            source.backup(snapshot)
            contents = snapshot.serialize()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('database.sqlite3', contents)
        archive.writestr('application.key', secret)
        archive.writestr('manifest.json', json.dumps({'version': 1}))
    private_write(destination, Fernet(key).encrypt(buffer.getvalue()))
    open_archive(destination, key)


def restore(archive, key, restore_dir):
    database, secret = open_archive(archive, key)
    target = Path(restore_dir)
    target.mkdir(mode=0o700, parents=False, exist_ok=False)
    private_write(target / 'database.sqlite3', database)
    private_write(target / 'application.key', secret)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('create', 'verify', 'restore'))
    parser.add_argument('--backup', required=True)
    parser.add_argument('--backup-key-file', required=True)
    parser.add_argument('--database')
    parser.add_argument('--application-key')
    parser.add_argument('--restore-dir')
    args = parser.parse_args()
    key = Path(args.backup_key_file).read_bytes().strip()
    if args.operation == 'create':
        if not args.database or not args.application_key:
            parser.error('create requires --database and --application-key')
        create(args.database, args.application_key, args.backup, key)
    elif args.operation == 'verify':
        open_archive(args.backup, key)
    else:
        if not args.restore_dir:
            parser.error('restore requires --restore-dir')
        restore(args.backup, key, args.restore_dir)
    print('Backup operation completed successfully.')


if __name__ == '__main__':
    main()
