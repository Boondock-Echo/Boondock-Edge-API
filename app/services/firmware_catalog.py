"""SQLite storage for the firmware catalog. Binary files live under firmware/."""

from contextlib import closing

from config import Config
from app.utils.sqlite_utils import connect_sqlite


FIRMWARE_FILES = ('bootloader.bin', 'partitions.bin', 'firmware.bin')

CREATE_CATALOG = '''
    CREATE TABLE firmware_catalog (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        version TEXT NOT NULL,
        device_type TEXT NOT NULL,
        description TEXT NOT NULL,
        folder TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
'''


def insert_entries(connection, entries):
    cursor = connection.executemany('''
        INSERT INTO firmware_catalog (id, name, version, device_type, description, folder, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (
        (firmware_id, info.get('name') or firmware_id, str(info.get('version') or ''),
         str(info.get('device_type') or info.get('type') or ''), info.get('description') or '',
         info.get('folder') or firmware_id, info.get('created_at') or '')
        for firmware_id, info in entries.items()
    ))
    return cursor.rowcount


def read_entries(database=None):
    with closing(connect_sqlite(database or Config.get_settings_db_path(), row_factory=True)) as connection:
        return {row['id']: dict(row) for row in connection.execute('SELECT * FROM firmware_catalog ORDER BY rowid DESC')}


def add_entry(firmware_id, info):
    with closing(connect_sqlite(Config.get_settings_db_path())) as connection, connection:
        insert_entries(connection, {firmware_id: info})


def update_entry(firmware_id, name, description, version, device_type):
    with closing(connect_sqlite(Config.get_settings_db_path(), row_factory=True)) as connection, connection:
        row = connection.execute('''
            UPDATE firmware_catalog
            SET name = ?, description = ?, version = COALESCE(?, version),
                device_type = COALESCE(?, device_type)
            WHERE id = ? RETURNING *
        ''', (name, description, version, device_type, firmware_id)).fetchone()
        return dict(row) if row is not None else None


def delete_entry(firmware_id):
    with closing(connect_sqlite(Config.get_settings_db_path())) as connection, connection:
        row = connection.execute('DELETE FROM firmware_catalog WHERE id = ? RETURNING folder',
                                 (firmware_id,)).fetchone()
        if row is None:
            return False, None
        folder, = row
        shared = connection.execute('SELECT 1 FROM firmware_catalog WHERE folder = ?', (folder,)).fetchone()
        return True, None if shared else folder
