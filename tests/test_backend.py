"""Exercise protocol handling against a scripted F4.20A dialogue."""
import re

import pytest
from pexpect import EOF, TIMEOUT

import backend
from config import Device

DEVICE = Device('test', 'Test', '192.0.2.10', 'operator', 'secret', frozenset({2}))
TABLE = '''\r\n  True RMS current: 0.6 Amps\r\n  Circuit Breaker: On\r\n  Selection   Outlet    Outlet   Power\r\n    Number     Name     Number   Status\r\n      1       modem       1       On\r\n      2       router      2       On\r\n      3       camera05    3       On\r\n      4       switch      4       On\r\n      5       ai          5       On\r\n      6       user wap    6       On\r\n      7       poe         7       Off\r\n      8       infra wap   8       On\r\n  Type "Help" for a list of commands\r\n  RPC-3>'''


class FakeChild:
    def __init__(self, events):
        self.events = iter(events)
        self.sent = []
        self.closed = False

    def expect(self, patterns, timeout):
        event = next(self.events)
        if event is EOF or event is TIMEOUT:
            return patterns.index(event)
        matches = [(m.start(), i, m) for i, p in enumerate(patterns)
                   if isinstance(p, str) and (m := re.search(p, event))]
        assert matches, (patterns, event)
        _, index, self.match = min(matches, key=lambda item: item[:2])
        self.before = event[:self.match.start()]
        return index

    def send(self, message):
        self.sent.append(message)

    def close(self, force):
        self.closed = force


def fake(monkeypatch, *events):
    child = FakeChild(events)
    monkeypatch.setattr(backend, 'spawn', lambda *a, **kw: child)
    return child


def test_direct_login(monkeypatch):
    child = fake(monkeypatch, 'Connected to host\r\nEnter username>', 'Enter password>', TABLE, EOF)
    outlets = backend.read_status(DEVICE)
    assert len(outlets) == 8
    assert outlets[5]['name'] == 'user wap'
    assert outlets[7]['name'] == 'infra wap'
    assert outlets[6]['on'] is False
    assert outlets[1]['protected'] is True
    assert child.sent == ['operator\r', 'secret\r', 'LOGOUT\r']
    assert child.closed


def test_admin_menu(monkeypatch):
    child = fake(monkeypatch, 'Enter Selection>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['1\r', 'LOGOUT\r']


def test_status_fallback(monkeypatch):
    child = fake(monkeypatch, 'RPC-3>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['STATUS\r', 'LOGOUT\r']


def test_failed_login_closes_without_retries(monkeypatch):
    child = fake(monkeypatch, 'Enter username>', 'Enter password>', 'Invalid password')
    with pytest.raises(backend.rpc3ControlError, match='authentication rejected'):
        backend.read_status(DEVICE)
    assert child.sent == ['operator\r', 'secret\r']
    assert child.closed


def test_login_timeout(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, TIMEOUT)
    with pytest.raises(backend.rpc3ControlError, match='login or command prompt after wake-up.*timeout'):
        backend.read_status(DEVICE)
    assert child.sent == ['\r'] and child.closed


def test_restricted_selection(monkeypatch):
    partial = '  1  device four  4  On\r\nRPC-3>'
    child = fake(monkeypatch, partial, EOF)
    states = backend.read_status(DEVICE)
    assert states[0]['on'] is None
    assert states[3]['name'] == 'device four'
    assert states[3]['protected'] is True
    child = fake(monkeypatch, partial, EOF)
    with pytest.raises(backend.rpc3ControlError, match='mapping'):
        backend.change_outlet(DEVICE, 4, 'off')
    assert child.sent == ['LOGOUT\r']


def test_duplicate_table():
    with pytest.raises(backend.rpc3ControlError, match='ambiguous'):
        backend.parse_status('1 foo 1 On\n1 bar 2 Off')


@pytest.mark.parametrize('response,after', [('Turn Off Outlet 3 (Y/N)?', ('RPC-3>',)), ('RPC-3>', ())])
def test_power_confirmation_optional(monkeypatch, response, after):
    child = fake(monkeypatch, TABLE, response, *after, EOF)
    backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['OFF 3\r'] + (['Y\r'] if after else []) + ['LOGOUT\r']


@pytest.mark.parametrize('response', ['Turn Off Outlet 4 (Y/N)?', 'Turn On Outlet 3 (Y/N)?', TIMEOUT])
def test_wrong_confirmation_or_timeout_never_retries(monkeypatch, response):
    child = fake(monkeypatch, TABLE, response)
    with pytest.raises(backend.rpc3ControlError):
        backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['OFF 3\r'] and child.closed


@pytest.mark.parametrize('events,stage', [
    (('Enter username>', TIMEOUT), 'password or command prompt after username'),
    (('Enter username>', 'Enter password>', TIMEOUT), 'command prompt after password'),
])
def test_login_timeout_phase(monkeypatch, events, stage):
    child = fake(monkeypatch, *events)
    with pytest.raises(backend.rpc3ControlError, match=stage):
        backend.read_status(DEVICE)
    assert child.closed


def test_wakeup_login(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', TIMEOUT, 'Enter password>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'LOGOUT\r']


def test_wakeup_empty_username(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Invalid username.', 'Enter username>', 'Enter password>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'LOGOUT\r']


def test_wakeup_actual_username_rejected(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', TIMEOUT, 'Invalid username.')
    with pytest.raises(backend.rpc3ControlError, match='authentication rejected'):
        backend.read_status(DEVICE)
    assert child.sent == ['\r', 'operator\r'] and child.closed


def test_initial_eof_never_wakes(monkeypatch):
    child = fake(monkeypatch, EOF)
    with pytest.raises(backend.rpc3ControlError, match='connection closed'):
        backend.read_status(DEVICE)
    assert not child.sent and child.closed


def test_wakeup_prompt_then_empty_login_rejection(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', 'Invalid username.',
                 'Enter username>', 'Enter password>', TABLE, EOF)
    assert backend.read_status(DEVICE)[5]['name'] == 'user wap'
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'LOGOUT\r']


def test_wakeup_rejection_without_fresh_prompt_never_sends_credentials(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', 'Invalid username.', TIMEOUT)
    with pytest.raises(backend.rpc3ControlError, match='username prompt after empty login'):
        backend.read_status(DEVICE)
    assert child.sent == ['\r'] and child.closed


def test_wakeup_repeated_prompt(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', 'Enter username>',
                 'Enter password>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'LOGOUT\r']
