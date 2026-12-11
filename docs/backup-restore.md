# Backup and restore

The backup tool takes a consistent SQLite snapshot, bundles it with the application encryption key, and encrypts the archive with a separate Fernet backup key. The backup key must be stored separately from the archive. Losing either the backup key or the application key makes encrypted data inaccessible. This backup does not include external PBX recordings, provider settings stored outside the database, environment files, or other application files.

Create the backup key once in a private location using the same Python environment as the application:

```sh
umask 077
python -c 'import os; from cryptography.fernet import Fernet; fd=os.open("/secure/location/backup.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.write(fd, Fernet.generate_key()); os.close(fd)'
```

Use the paths for your installation and place the archive in protected storage. The destination must not already exist.

```sh
python scripts/secure_backup.py create --database /data/oim.db --application-key /data/.secret --backup /secure/location/app-backup.enc --backup-key-file /secure/location/backup.key
python scripts/secure_backup.py verify --backup /secure/location/app-backup.enc --backup-key-file /secure/location/backup.key
python scripts/secure_backup.py restore --backup /secure/location/app-backup.enc --backup-key-file /secure/location/backup.key --restore-dir /secure/location/restore-test
```

Restore creates a new directory and never overwrites an existing one. Inspect the restored files in an isolated environment and confirm that the application can decrypt its settings using the restored key. The integrity check verifies the SQLite structure; it cannot determine whether an operator selected the correct matching application key. Do not point a restore test at a production data directory. Copy and protect recordings and configuration files separately.
