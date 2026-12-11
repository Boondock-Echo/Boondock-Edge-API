"""Replace legacy integer-coded device-event tables on upgrade."""

from contextlib import closing
from pathlib import Path
import sqlite3

from app.services.cloud_device_event_schema import CLOUD_EVENT_SCHEMA


def upgrade_cloud_device_events_schema(db_dir: Path) -> None:
    for path in sorted(db_dir.glob('*.db')):
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)) as db, db:
            columns = {column[1] for column in db.execute('PRAGMA table_info(cloud_device_events)')}
            if columns and 'event_type_id' not in columns:
                continue
            if not columns and not db.execute('PRAGMA table_info(recordings)').fetchone():
                continue

            db.execute('BEGIN IMMEDIATE')
            if columns:
                db.execute('DROP TABLE cloud_device_events')
            db.execute(CLOUD_EVENT_SCHEMA)
