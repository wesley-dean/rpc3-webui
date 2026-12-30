"""Exercise HTTP behavior with a deterministic, in-memory PDU adapter."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import create_app
from config import load_devices

ENV = {
    'WEB_USERNAME': 'operator', 'WEB_PASSWORD': 'test-password',
    'PDU_IDS': 'rack1,rack2', 'PDU_RACK1_HOST': 'rack1.example',
    'PDU_RACK2_HOST': 'rack2.example', 'PDU_RACK1_PROTECTED': '1',
    'PDU_RACK1_NAME': 'Rack 1', 'PDU_RACK2_NAME': 'Rack 2',
    'PDU_ENABLE_CONTROL': 'true',
}


class Fake:
    def __init__(self):
        self.calls = []
        self.state = {'rack1': True, 'rack2': False}
        self.fail = False
        self.unknown = False
        self.read_failure = False

    def read_status(self, device):
        if self.read_failure:
            raise OSError('private details')
        return [{'number': n, 'name': f'Outlet {n}',
                 'on': None if self.unknown else self.state[device.id],
                 'protected': n in device.protected} for n in range(1, 9)]

    def change_outlet(self, device, number, action):
        self.calls.append((device.id, number, action))
        if self.fail:
            raise OSError('private details')
        self.state[device.id] = action != 'off'


@pytest.fixture
def setup():
    fake = Fake()
    client = TestClient(create_app(ENV, fake), headers={'Authorization': 'Basic b3BlcmF0b3I6dGVzdC1wYXNzd29yZA=='})
    csrf = client.get('/api/devices').json()['csrf_token']
    return fake, client, {'X-CSRF-Token': csrf}


def send(client, headers, ident='rack1', number=2, action='off', expected=True, confirmed=True):
    return client.post(f'/api/devices/{ident}/outlets/{number}', headers=headers,
                       json={'action': action, 'expected_on': expected, 'confirmed': confirmed})


def test_inventory_and_independent_states(setup):
    fake, client, _ = setup
    assert client.get('/').status_code == 200
    assert client.get('/app.js').status_code == 200
    assert client.get('/style.css').status_code == 200
    data = client.get('/api/devices').json()
    assert data['devices'] == [{'id': 'rack1', 'name': 'Rack 1'}, {'id': 'rack2', 'name': 'Rack 2'}]
    assert client.get('/api/devices/rack1/status').json()['outlets'][0]['on'] is True
    assert client.get('/api/devices/rack2/status').json()['outlets'][0]['on'] is False
    assert client.get('/api/devices/invalid/status').status_code == 404
    assert not fake.calls


def test_auth_required():
    client = TestClient(create_app(ENV, Fake()))
    assert client.get('/').status_code == 401
    assert client.get('/api/devices', auth=('operator', 'wrong')).status_code == 401
    assert client.get('/api/devices', headers={'Authorization': 'Basic !!!'}).status_code == 401


def test_health_endpoint_does_not_contact_pdus():
    class UnavailableAdapter:
        def read_status(self, device):
            pytest.fail('health must not read PDU state')

        def change_outlet(self, device, number, action):
            pytest.fail('health must not issue a PDU command')

    client = TestClient(create_app(ENV, UnavailableAdapter()))
    response = client.get('/healthz')
    assert response.status_code == 200
    assert response.text == 'ok'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert client.get('/healthz', auth=('unknown', 'wrong')).status_code == 200


@pytest.mark.parametrize('method,path', [
    ('GET', '/'),
    ('GET', '/api/devices'),
    ('GET', '/api/devices/rack1/status'),
    ('GET', '/healthz/'),
    ('HEAD', '/healthz'),
    ('POST', '/healthz'),
    ('POST', '/api/devices/rack1/outlets/2'),
])
def test_health_authentication_exception_is_exact(method, path):
    client = TestClient(create_app(ENV, Fake()))
    assert client.request(method, path, follow_redirects=False).status_code == 401


def test_control_default_disabled():
    fake = Fake()
    env = dict(ENV)
    del env['PDU_ENABLE_CONTROL']
    client = TestClient(create_app(env, fake), headers={'Authorization': 'Basic b3BlcmF0b3I6dGVzdC1wYXNzd29yZA=='})
    assert client.get('/api/devices').json()['control_enabled'] is False
    token = client.get('/api/devices').json()['csrf_token']
    assert send(client, {'X-CSRF-Token': token}).status_code == 403
    assert not fake.calls


def test_csrf_and_protected_outlets(setup):
    fake, client, headers = setup
    assert send(client, {}).status_code == 403
    assert send(client, {'X-CSRF-Token': 'invalid'}).status_code == 403
    assert send(client, headers, number=1).status_code == 403
    assert send(client, headers, number=0).status_code == 400
    assert send(client, headers, number=9).status_code == 400
    assert send(client, headers, confirmed=False).status_code == 400
    assert send(client, headers, action='all').status_code == 422
    assert send(client, headers, expected='true').status_code == 422
    assert not fake.calls


def test_commands_are_targeted_and_preflighted(setup):
    fake, client, headers = setup
    assert send(client, headers, expected=False).status_code == 409
    assert send(client, headers, action='on').status_code == 409
    assert send(client, headers).status_code == 200
    assert send(client, headers, ident='rack2', action='on', expected=False).status_code == 200
    assert send(client, headers, ident='rack2', action='reboot').status_code == 200
    assert fake.calls == [('rack1', 2, 'off'), ('rack2', 2, 'on'), ('rack2', 2, 'reboot')]


def test_unknown_and_failed_reads_do_not_switch(setup):
    fake, client, headers = setup
    fake.unknown = True
    assert client.get('/api/devices/rack1/status').json()['outlets'][0]['on'] is None
    assert send(client, headers).status_code == 409
    fake.read_failure = True
    assert send(client, headers).status_code == 502
    assert client.get('/api/devices/rack1/status').status_code == 502
    assert not fake.calls


def test_command_failure_does_not_retry(setup):
    fake, client, headers = setup
    fake.fail = True
    result = send(client, headers)
    assert result.status_code == 502
    assert 'uncertain' in result.json()['detail']
    assert 'private details' not in result.text
    assert len(fake.calls) == 1


def test_per_device_serialization(setup):
    fake, client, _ = setup
    original = fake.read_status
    started, release = threading.Event(), threading.Event()
    def blocked(device):
        if device.id == 'rack1':
            started.set()
            assert release.wait(5)
        return original(device)
    fake.read_status = blocked
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.get, '/api/devices/rack1/status')
        try:
            assert started.wait(5)
            assert client.get('/api/devices/rack1/status').status_code == 409
            assert client.get('/api/devices/rack2/status').status_code == 200
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 200


@pytest.mark.parametrize('override', [
    {'PDU_IDS': ''}, {'PDU_IDS': 'rack1,rack1'}, {'PDU_IDS': 'bad-id'},
    {'PDU_RACK1_HOST': 'host -x'}, {'PDU_RACK2_HOST': 'rack1.example'},
    {'PDU_RACK1_PROTECTED': '0,2'}, {'PDU_RACK1_PASSWORD': 'pass\rword'},
])
def test_invalid_config(override):
    with pytest.raises(ValueError):
        load_devices(dict(ENV, **override))
