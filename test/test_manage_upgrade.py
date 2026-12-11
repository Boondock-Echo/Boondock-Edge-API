import json
import sqlite3

import pytest

import manage


@pytest.fixture
def installation(monkeypatch, tmp_path):
    data = tmp_path / "data"
    code = tmp_path / "api"
    data.mkdir()
    code.mkdir()
    info = {
        "component": "api",
        "version": "2.0.0-beta.10",
        "display_name": "Edge api 2.0.0-beta.10",
        "git_tag": "beta",
        "git_commit": "b" * 40,
        "built_at": "2026-10-26T12:00:00Z",
        "repository": "example/api",
    }
    (code / "build-info.json").write_text(json.dumps(info))
    monkeypatch.setattr(manage, "DATA_ROOT", data)
    monkeypatch.setattr(manage, "CODE_ROOT", code)
    settings = data / 'settings.db'
    monkeypatch.setattr(manage.Config, 'get_settings_db_path', lambda: settings)
    monkeypatch.setattr(manage.Config, 'get_recordings_db_path', lambda: data / 'recordings.db')
    monkeypatch.setattr('migrations.firmware.sync_latest_firmware', lambda database, data_root: None)
    from app.services import db_initializer
    db_initializer._create_database_schema()
    with sqlite3.connect(settings) as database:
        database.execute('ALTER TABLE channels DROP COLUMN synced')
        database.execute("INSERT INTO channels (mac, threshold) VALUES ('AABBCCDDEEFF', '35')")
    return data, code, info


@pytest.mark.parametrize("manifest", [None, {}, {"api": {}}, {"dashboard": {"version": "1.0.0"}}])
def test_missing_version_runs_all_migrations(monkeypatch, installation, manifest):
    data, code, info = installation
    if manifest is not None:
        (code.parent / "manifest.json").write_text(json.dumps(manifest))
    called = []
    monkeypatch.setattr("migrations.authorization.upgrade_authorization_schema",
                        lambda path: called.append("authorization"))
    monkeypatch.setattr("migrations.dashboard_cutover.upgrade_dashboard_schema",
                        lambda settings, recordings: called.append("dashboard"))
    monkeypatch.setattr("migrations.firmware.sync_latest_firmware",
                        lambda settings, root: called.append((settings, root)))
    assert manage.main(["upgrade"]) == 0
    assert called == ["authorization", "dashboard", (data / 'settings.db', data)]
    with sqlite3.connect(data / 'settings.db') as database:
        assert database.execute('SELECT threshold, synced FROM channels').fetchone() == ('35', 0)
    assert json.loads((code.parent / "manifest.json").read_text()) == {**(manifest or {}), "api": info}
    assert (code.parent / ".manifest.lock").is_file()
    assert not (data / "manifest.json").exists()


@pytest.mark.parametrize("current", [
    "2.0.0-beta.1", "2.0.0-beta.2", "2.0.0-beta.9", "2.0.0-beta.10",
])
def test_installed_version_skips_pre_manifest_migrations(monkeypatch, installation, current):
    data, _, info = installation
    original = {"api": {"version": current}, "dashboard": {"version": "3.0.0"}, "future": [1]}
    (data.parent / "manifest.json").write_text(json.dumps(original))
    def unexpected(*args):
        pytest.fail("Pre-manifest migrations must not run for a versioned installation")
    monkeypatch.setattr("migrations.authorization.upgrade_authorization_schema", unexpected)
    monkeypatch.setattr("migrations.dashboard_cutover.upgrade_dashboard_schema", unexpected)
    assert manage.main(["upgrade"]) == 0
    assert json.loads((data.parent / "manifest.json").read_text()) == {**original, "api": info}
    with sqlite3.connect(data / 'settings.db') as database:
        assert database.execute('SELECT threshold, synced FROM channels').fetchone() == ('35', 0)
        database.execute('UPDATE channels SET synced=1')
    assert manage.main(["upgrade"]) == 0
    with sqlite3.connect(data / 'settings.db') as database:
        assert database.execute('SELECT synced FROM channels').fetchone() == (1,)


def test_channel_migration_failure_preserves_versioned_manifest(monkeypatch, installation):
    data, _, _ = installation
    path = data.parent / 'manifest.json'
    original = '{ "api": {"version": "2.0.0-beta.9"}, "dashboard": {"custom": 42} }\n'
    path.write_text(original)

    def fail(*_args):
        raise RuntimeError('Channel migration failed')

    monkeypatch.setattr('migrations.channel_settings_sync.upgrade_channel_settings_schema', fail)
    with pytest.raises(RuntimeError, match='Channel migration failed'):
        manage.upgrade()
    assert path.read_text() == original


def test_upgrade_replaces_legacy_device_event_tables_only_once(installation):
    data, _, _ = installation
    (data.parent / 'manifest.json').write_text(json.dumps({'api': {'version': '2.0.0-beta.9'}}))
    databases = [data / 'recordings.db', data / 'archived.db']
    for path in databases:
        with sqlite3.connect(path) as db:
            db.executescript('''
                CREATE TABLE recordings (id INTEGER PRIMARY KEY);
                INSERT INTO recordings VALUES (42);
                CREATE TABLE cloud_device_events (
                    id INTEGER PRIMARY KEY, mac TEXT NOT NULL, event_type_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL, payload TEXT, created_at TEXT NOT NULL
                );
                INSERT INTO cloud_device_events VALUES (1, 'AABBCCDDEEFF', 11, 'ping', NULL, 'old');
            ''')

    unopened_events_db = data / 'unopened-events.db'
    with sqlite3.connect(unopened_events_db) as db:
        db.executescript('CREATE TABLE recordings (id INTEGER PRIMARY KEY); INSERT INTO recordings VALUES (42);')

    assert manage.main(['upgrade']) == 0
    databases.append(unopened_events_db)
    for path in databases:
        with sqlite3.connect(path) as db:
            columns = {column[1] for column in db.execute('PRAGMA table_info(cloud_device_events)')}
            assert 'event_type' in columns and 'event_type_id' not in columns
            assert db.execute('SELECT id FROM cloud_device_events').fetchall() == []
            db.execute("INSERT INTO cloud_device_events (mac, event_type, created_at) VALUES ('AABBCCDDEEFF', 'ping', 'new')")

    assert manage.main(['upgrade']) == 0
    for path in databases:
        with sqlite3.connect(path) as db:
            assert db.execute('SELECT id FROM recordings').fetchall() == [(42,)]
            assert db.execute('SELECT event_type, created_at FROM cloud_device_events').fetchall() == [('ping', 'new')]


@pytest.mark.parametrize('remote_failure', [True, False])
def test_upgrade_only_defers_remote_firmware_failures(monkeypatch, installation, caplog, remote_failure):
    from app.services.cloud_device_events import _write_cloud_event_batch
    from migrations.firmware import FirmwareSourceError

    data, _, build_info = installation
    installed = {'api': {'version': '2.0.0-beta.9'}}
    manifest = data.parent / 'manifest.json'
    manifest.write_text(json.dumps(installed))
    database = data / 'recordings.db'
    with sqlite3.connect(database) as db:
        db.executescript('CREATE TABLE recordings (id INTEGER PRIMARY KEY); INSERT INTO recordings VALUES (42);')

    def unavailable(*_args):
        if remote_failure:
            raise FirmwareSourceError('Firmware download unavailable')
        raise PermissionError('Cannot write local firmware storage')

    monkeypatch.setattr('migrations.firmware.sync_latest_firmware', unavailable)
    assert manage.main(['upgrade']) == (0 if remote_failure else 1)
    expected = {'api': build_info} if remote_failure else installed
    assert json.loads(manifest.read_text()) == expected
    assert ('Firmware refresh deferred' in caplog.text) == remote_failure
    _write_cloud_event_batch([('AABBCCDDEEFF', 'ping', None, 'now')])
    with sqlite3.connect(database) as db:
        assert db.execute('SELECT id FROM recordings').fetchall() == [(42,)]
        assert db.execute('SELECT event_type FROM cloud_device_events').fetchall() == [('ping',)]


def test_failure_preserves_manifest_bytes(monkeypatch, installation):
    data, _, _ = installation
    path = data.parent / "manifest.json"
    original = '{ "dashboard": {"custom": 42} }\n'
    path.write_text(original)
    def fail(*args):
        raise RuntimeError("failed migration")
    monkeypatch.setattr("migrations.authorization.upgrade_authorization_schema", fail)
    with pytest.raises(RuntimeError):
        manage.upgrade()
    assert path.read_text() == original


def test_failure_does_not_create_missing_manifest(monkeypatch, installation):
    data, _, _ = installation
    def fail(*args):
        raise RuntimeError("failed migration")
    monkeypatch.setattr("migrations.authorization.upgrade_authorization_schema", fail)
    with pytest.raises(RuntimeError):
        manage.upgrade()
    assert not (data.parent / "manifest.json").exists()


def test_invalid_build_is_rejected_without_recording_metadata(installation):
    data, code, _ = installation
    (code / "build-info.json").write_text('{"version":"2.0.0"}')
    assert manage.main(["upgrade"]) == 1
    assert not (data.parent / "manifest.json").exists()


def test_legacy_migrations_are_safe_to_retry_on_current_schema(monkeypatch, installation):
    from app.services import db_initializer
    data, _, info = installation
    settings = data / "settings.db"
    monkeypatch.setattr(manage.Config, "get_settings_db_path", lambda: settings)
    monkeypatch.setattr(manage.Config, "get_recordings_db_path", lambda: data / "absent.db")
    db_initializer._create_database_schema()
    from migrations.authorization import upgrade_authorization_schema
    from migrations.dashboard_cutover import upgrade_dashboard_schema
    upgrade_authorization_schema(settings)
    upgrade_dashboard_schema(settings, data / "absent.db")
    # Simulate failure before writing the manifest: both migrations run again.
    assert manage.main(["upgrade"]) == 0
    with sqlite3.connect(settings) as database:
        tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "schema_migrations" not in tables
        assert database.execute("SELECT COUNT(*) FROM groups WHERE name='Default'").fetchone()[0] == 1
    assert json.loads((data.parent / "manifest.json").read_text())["api"] == info


def test_upgrade_requires_no_version_arguments():
    assert manage.build_parser().parse_args(["upgrade"]).command == "upgrade"


def test_authorization_legacy_upgrade_preserves_data_on_retry(tmp_path):
    from migrations.authorization import upgrade_authorization_schema
    settings = tmp_path / "legacy.db"
    with sqlite3.connect(settings) as database:
        database.executescript("""
            CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT, profile TEXT);
            INSERT INTO users VALUES ('member@example.com', 'member', 'Dispatch');
            CREATE TABLE profiles (name TEXT, description TEXT, is_default INTEGER, features TEXT);
            INSERT INTO profiles VALUES ('Dispatch', 'Dispatch team', 0, '["inbox"]');
            CREATE TABLE channels (id INTEGER PRIMARY KEY);
            INSERT INTO channels VALUES (1);
        """)
    assert upgrade_authorization_schema(settings)
    with sqlite3.connect(settings) as database:
        expected = database.execute("SELECT groups FROM users").fetchone()[0]
        group_id = database.execute("SELECT id FROM groups WHERE name='Dispatch'").fetchone()[0]
        database.execute("DELETE FROM channel_owners")
        database.execute("INSERT INTO channel_owners VALUES (1,'group',?)", (str(group_id),))
    assert upgrade_authorization_schema(settings)
    with sqlite3.connect(settings) as database:
        assert database.execute("SELECT groups FROM users").fetchone()[0] == expected
        assert database.execute("SELECT COUNT(*) FROM groups WHERE name='Dispatch'").fetchone()[0] == 1
        assert database.execute("SELECT owner_id FROM channel_owners").fetchall() == [(str(group_id),)]
        assert not database.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()


def test_cli_upgrade_failure_does_not_record_metadata(monkeypatch, installation):
    data, _, _ = installation
    path = data.parent / "manifest.json"
    original = '{ "dashboard": {"version": "3.0.0"} }\n'
    path.write_text(original)

    def fail(*args):
        raise RuntimeError("failed migration")

    monkeypatch.setattr("migrations.authorization.upgrade_authorization_schema", fail)
    assert manage.main(["upgrade"]) == 1
    assert path.read_text() == original


def test_cli_setup_records_metadata_after_success(monkeypatch, installation):
    data, code, info = installation
    called = []
    monkeypatch.setattr(manage, "load_setup", lambda path: {})

    def initialize(setup):
        assert not (data.parent / "manifest.json").exists()
        called.append("setup")

    monkeypatch.setattr(manage, "initialize", initialize)
    assert manage.main(["setup", "--config", str(code / "setup.json")]) == 0
    assert called == ["setup"]
    assert json.loads((data.parent / "manifest.json").read_text()) == {"api": info}
