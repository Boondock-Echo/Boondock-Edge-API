from datetime import datetime, timedelta, timezone
from threading import Lock

import pytest
from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from app.routes import recordings_routes as routes
from app.services.audio_handler import MultiChannelAudioHandler


@pytest.fixture
def handler(monkeypatch):
    queue = object.__new__(MultiChannelAudioHandler)
    queue.running = False
    queue.queue_error = {'type': 'authentication', 'message': 'sensitive details'}
    queue.upload_processor_lock = Lock()
    queue._read_current_queue_json = lambda: {'tasks': {}}
    queue._read_queue_history_json = lambda: []
    monkeypatch.setattr(routes, 'get_audio_handler', lambda: queue)
    return queue


@pytest.fixture
def client(handler, initialized_settings_manager):
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_host=1)
    app.register_blueprint(routes.recordings_bp, url_prefix='/api')
    initialized_settings_manager.set_setting('transcription_queue_enabled', False)
    return app.test_client()


def test_public_metrics(client):
    response = client.get('/api/queue/status', environ_overrides={'REMOTE_ADDR': '192.0.2.1'})
    assert response.status_code == 200
    assert response.cache_control.no_store
    data = response.get_json()
    assert data['queue_enabled'] is False
    assert data['oldest_pending_age_seconds'] is None
    assert data['queue_error'] == {
        'type': 'authentication', 'message': 'Transcription service authentication failed.',
    }
    assert 'source' not in data and b'sensitive' not in response.data


def test_unknown_and_healthy(client, handler):
    handler.queue_error = {'type': 'sensitive', 'message': 'sensitive'}
    response = client.get('/api/queue/status')
    assert response.get_json()['queue_error']['type'] == 'unknown'
    assert b'sensitive' not in response.data
    handler.queue_error = None
    assert client.get('/api/queue/status').get_json()['queue_error'] is None


def test_admin_details(client, admin_auth):
    assert client.get('/api/queue/logs').status_code == 401
    response = client.get('/api/queue/logs', headers=admin_auth)
    assert response.status_code == 200
    assert response.get_json()['queue_error']['message'] == 'sensitive details'
    assert b'sensitive' not in client.get('/api/queue/status', headers=admin_auth).data


def test_controls_protected(client):
    for path in ('start', 'stop', 'purge', 'kill/a.wav', 'requeue/a.wav'):
        assert client.post('/api/queue/' + path).status_code == 401


def test_public_failure_is_generic(client, handler):
    def fail():
        raise RuntimeError('sensitive details')

    handler.get_queue_status = fail
    response = client.get('/api/queue/status')
    assert response.status_code == 500
    assert b'sensitive' not in response.data


def test_oldest_pending(handler):
    now = datetime.now(timezone.utc)
    handler._read_current_queue_json = lambda: {'tasks': {
        'a': {'status': 'processing', 'created_at': (now - timedelta(days=1)).isoformat()},
        'b': {'status': 'pending', 'created_at': 'invalid'},
        'c': {'status': 'pending', 'created_at': (now - timedelta(seconds=90)).isoformat()},
        'd': {'status': 'pending', 'created_at': now.isoformat()},
    }}
    status = handler.get_queue_status()
    assert status['pending'] == 3
    assert status['oldest_pending_age_seconds'] in (90, 91)
