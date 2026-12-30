"""Exercise protocol handling against a scripted F4.20A dialogue."""
import logging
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
        if isinstance(event, tuple):
            event, self.before = event
        else:
            self.before = ''
        if event is EOF or event is TIMEOUT:
            self.after = event
            return patterns.index(event)
        matches = [(m.start(), i, m) for i, p in enumerate(patterns)
                   if isinstance(p, str) and (m := re.search(p, event))]
        assert matches, (patterns, event)
        _, index, self.match = min(matches, key=lambda item: item[:2])
        self.before = event[:self.match.start()]
        self.after = self.match.group()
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
    assert child.sent == ['operator\r', 'secret\r', 'logoff\r']
    assert child.closed


def test_admin_menu(monkeypatch):
    child = fake(monkeypatch, 'Enter Selection>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['1\r', 'logoff\r']


def test_status_fallback(monkeypatch):
    child = fake(monkeypatch, 'RPC-3>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['STATUS\r', 'logoff\r']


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
    assert child.sent == ['logoff\r']


def test_duplicate_table():
    with pytest.raises(backend.rpc3ControlError, match='ambiguous'):
        backend.parse_status('1 foo 1 On\n1 bar 2 Off')


OFF_TABLE = TABLE.replace('3       On', '3       Off')
REBOOT_TABLE = ('\r\n  Rebooting selected outlet(s).  CR to abort.\r\n'
                '  Power applied to outlet: camera05   \r\n' + TABLE)


# F4.20a's captured reboot response contains CR-only countdown lines and
# a NUL padding byte after the outlet name, unlike the interactive transcript.
REBOOT_F420A_RESPONSE = (
    'y\r\r\n\n  Rebooting selected outlet(s).  CR to abort.\r\n\r'
    '  REBOOT time remaining (secs): 010\r'
    '  REBOOT time remaining (secs): 009\r'
    '  REBOOT time remaining (secs): 008\r'
    '  REBOOT time remaining (secs): 007\r'
    '  REBOOT time remaining (secs): 006\r'
    '  REBOOT time remaining (secs): 005\r'
    '  REBOOT time remaining (secs): 004\r'
    '  REBOOT time remaining (secs): 003\r'
    '  REBOOT time remaining (secs): 002\r'
    '  REBOOT time remaining (secs): 001\r'
    '  Power applied to outlet: camera05  \x00 \r\n\r\n'
    '  True RMS current:  0.6 Amps\r\n'
    '  Maximum Detected:  2.9 Amps\r\n\r\n'
    '  Internal Temperature: 30.5 C\r\n\r\n'
    '  Circuit Breaker: On \r\n\r\n'
    '  Selection   Outlet    Outlet   Power\r\n'
    '    Number     Name     Number   Status\r\n'
    '      1       modem       1       On \r\n'
    '      2       router      2       On \r\n'
    '      3       camera05    3       On \r\n'
    '      4       switch      4       On \r\n'
    '      5       ai          5       On \r\n'
    '      6       user wap    6       On \r\n'
    '      7       poe         7       On \r\n'
    '      8       infra wap   8       On \r\n\r\n'
    '  Type "Help" for a list of commands\r\n\r\n'
    '  RPC-3>'
)


@pytest.mark.parametrize('response', [
    REBOOT_F420A_RESPONSE,
    REBOOT_F420A_RESPONSE.replace('\x00', ''),
    REBOOT_F420A_RESPONSE.replace('\r\n', '\n').replace('\r', '\n'),
], ids=['captured', 'carriage-returns-only', 'nul-padding-only'])
def test_f420a_reboot_completion(monkeypatch, response):
    child = fake(monkeypatch, TABLE, 'REBOOT 3\r\r\n\n  REBOOT camera05? (Y/N)>',
                 response, EOF)
    backend.change_outlet(DEVICE, 3, 'reboot')
    assert child.sent == ['REBOOT 3\r', 'y\r', 'logoff\r']
    assert child.closed


@pytest.mark.parametrize('response,stage', [
    (REBOOT_F420A_RESPONSE.replace('Power applied to outlet: camera05',
                                   'Power applied to outlet: switch'),
     'reboot completion unverified'),
    (REBOOT_F420A_RESPONSE.replace('Power applied to outlet: camera05',
                                   'Power applied to outlet: camera\x0005'),
     'reboot completion unverified'),
    (REBOOT_F420A_RESPONSE.replace('Rebooting selected outlet(s).', ''),
     'reboot completion unverified'),
    (REBOOT_F420A_RESPONSE.replace('Power applied to outlet: camera05', ''),
     'reboot completion unverified'),
    ('\r  Power applied to outlet: camera05  \x00 \r\n' +
     REBOOT_F420A_RESPONSE.replace('Power applied to outlet: camera05', ''),
     'reboot completion unverified'),
    (REBOOT_F420A_RESPONSE.replace('3       On', '3       Off'),
     'power result state mismatch'),
    (REBOOT_F420A_RESPONSE.replace('3       camera05', '3       different'),
     'power result outlet unverified'),
], ids=['wrong-outlet', 'embedded-nul', 'missing-start', 'missing-completion',
        'out-of-order', 'outlet-off', 'mapping-changed'])
def test_f420a_invalid_reboot_completion(monkeypatch, response, stage):
    child = fake(monkeypatch, TABLE, 'REBOOT camera05? (Y/N)>', response, EOF)
    with pytest.raises(backend.rpc3ControlError, match=stage):
        backend.change_outlet(DEVICE, 3, 'reboot')
    assert child.sent == ['REBOOT 3\r', 'y\r', 'logoff\r']
    assert child.closed


@pytest.mark.parametrize('action,initial,confirmation,result', [
    ('off', TABLE, 'Turn OFF camera05? (Y/N)>', OFF_TABLE),
    ('on', OFF_TABLE, 'Turn ON camera05? (Y/N)>', TABLE),
    ('reboot', TABLE, 'REBOOT camera05? (Y/N)>', REBOOT_TABLE),
])
def test_f420a_named_confirmation(monkeypatch, action, initial, confirmation, result):
    child = fake(monkeypatch, initial, '\r\n  ' + confirmation, result, EOF)
    backend.change_outlet(DEVICE, 3, action)
    assert child.sent == [action.upper() + ' 3\r', 'y\r', 'logoff\r']
    assert child.closed


def test_name_with_spaces(monkeypatch):
    result = TABLE.replace('6       On', '6       Off')
    child = fake(monkeypatch, TABLE, 'Turn OFF user wap? (Y/N)>', result, EOF)
    backend.change_outlet(DEVICE, 6, 'off')
    assert child.sent == ['OFF 6\r', 'y\r', 'logoff\r']


@pytest.mark.parametrize('response', ['Turn OFF switch? (Y/N)>',
                                    'Turn ON camera05? (Y/N)>', TIMEOUT])
def test_wrong_confirmation_or_timeout_never_retries(monkeypatch, response):
    child = fake(monkeypatch, TABLE, response)
    with pytest.raises(backend.rpc3ControlError):
        backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['OFF 3\r'] and child.closed


@pytest.mark.parametrize('action,response,stage', [
    ('off', 'RPC-3>', 'outlet unverified'),
    ('off', TABLE, 'state mismatch'),
    ('reboot', TABLE, 'reboot completion unverified'),
    ('reboot', REBOOT_TABLE.replace('outlet: camera05', 'outlet: switch'), 'reboot completion unverified'),
])
def test_prompt_alone_or_wrong_result_is_not_success(monkeypatch, action, response, stage):
    child = fake(monkeypatch, TABLE, response, EOF)
    with pytest.raises(backend.rpc3ControlError, match=stage):
        backend.change_outlet(DEVICE, 3, action)
    assert child.sent == [action.upper() + ' 3\r', 'logoff\r']


def test_verified_result_without_confirmation(monkeypatch):
    child = fake(monkeypatch, TABLE, OFF_TABLE, EOF)
    backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['OFF 3\r', 'logoff\r']


def test_duplicate_name_prevents_command(monkeypatch):
    child = fake(monkeypatch, TABLE.replace('switch', 'CAMERA05'), EOF)
    with pytest.raises(backend.rpc3ControlError, match='ambiguous outlet name'):
        backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['logoff\r']


def test_confirmation_followed_by_unchanged_state(monkeypatch):
    child = fake(monkeypatch, TABLE, 'Turn OFF camera05? (Y/N)>', TABLE, EOF)
    with pytest.raises(backend.rpc3ControlError, match='state mismatch'):
        backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['OFF 3\r', 'y\r', 'logoff\r']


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
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'logoff\r']


def test_wakeup_empty_username(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Invalid username.', 'Enter username>', 'Enter password>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'logoff\r']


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
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'logoff\r']


def test_wakeup_rejection_without_fresh_prompt_never_sends_credentials(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', 'Invalid username.', TIMEOUT)
    with pytest.raises(backend.rpc3ControlError, match='username prompt after empty login'):
        backend.read_status(DEVICE)
    assert child.sent == ['\r'] and child.closed


def test_wakeup_repeated_prompt(monkeypatch):
    child = fake(monkeypatch, TIMEOUT, 'Enter username>', 'Enter username>',
                 'Enter password>', TABLE, EOF)
    assert backend.read_status(DEVICE)[0]['on'] is True
    assert child.sent == ['\r', 'operator\r', 'secret\r', 'logoff\r']


def test_debug_power_exchange(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=backend.LOG.name)
    child = fake(monkeypatch, 'Enter username>', 'operator\r\nEnter password>',
                 'secret\r\n' + TABLE, '\r\nTurn OFF camera05? (Y/N)>', OFF_TABLE, EOF)
    backend.change_outlet(DEVICE, 3, 'off')
    assert child.sent == ['operator\r', 'secret\r', 'OFF 3\r', 'y\r', 'logoff\r']
    log = caplog.text
    assert "TX='OFF 3\\r'" in log
    assert 'awaiting=confirmation, outlet prompt, command error timeout=30s' in log
    assert "outcome=confirmation" in log
    assert "RX='\\r\\nTurn OFF camera05? (Y/N)>'" in log
    assert "TX='y\\r'" in log
    assert 'stage=power confirmation response outcome=outlet prompt' in log
    assert 'elapsed=' in log
    assert 'operator' not in log and 'secret' not in log
    assert 'Enter username' not in log and 'Enter password' not in log


@pytest.mark.parametrize('event,outcome', [(TIMEOUT, 'TIMEOUT'), (EOF, 'EOF')])
def test_debug_unmatched_power_response(monkeypatch, caplog, event, outcome):
    caplog.set_level(logging.DEBUG, logger=backend.LOG.name)
    child = fake(monkeypatch, TABLE,
                 (event, 'OFF 3\r\noperator secret\r\nUnexpected prompt>\x1b'))
    with pytest.raises(backend.rpc3ControlError, match='power command response'):
        backend.change_outlet(DEVICE, 3, 'off')
    log = caplog.text
    assert 'outcome=' + outcome in log
    assert "RX='OFF 3\\r\\n[REDACTED] [REDACTED]\\r\\nUnexpected prompt>\\x1b'" in log
    assert 'operator' not in log and 'secret' not in log
    assert "TX='y" not in log
    assert child.sent == ['OFF 3\r'] and child.closed


def test_debug_failed_login_never_logs_credentials(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=backend.LOG.name)
    fake(monkeypatch, 'Enter username>', 'operator\r\nEnter password>',
         'secret\r\nInvalid password')
    with pytest.raises(backend.rpc3ControlError, match='authentication rejected'):
        backend.change_outlet(DEVICE, 3, 'off')
    assert not caplog.records


def test_debug_status_only_has_no_protocol_transcript(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=backend.LOG.name)
    fake(monkeypatch, 'RPC-3>', TABLE, EOF)
    backend.read_status(DEVICE)
    assert not caplog.records


def test_info_has_no_protocol_transcript(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=backend.LOG.name)
    fake(monkeypatch, TABLE, 'Turn OFF camera05? (Y/N)>', OFF_TABLE, EOF)
    backend.change_outlet(DEVICE, 3, 'off')
    assert not caplog.records


def test_diagnostic_redacts_before_truncation():
    device = Device('test', 'Test', '192.0.2.10', 'user', 'user.$password')
    session = backend.Session(device)
    response = 'x' * (backend.DIAGNOSTIC_LIMIT - 9) + device.password
    assert session.diagnostic_text(response) == (
        'x' * (backend.DIAGNOSTIC_LIMIT - 9) + '[REDACTED' + '...[truncated]')
    assert session.diagnostic_text('user.$password user') == '[REDACTED] [REDACTED]'
