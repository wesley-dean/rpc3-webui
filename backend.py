"""RPC-3 Telnet adapter for direct outlet and administrator menu sessions."""
import re
from contextlib import contextmanager

from pexpect import EOF, TIMEOUT, spawn


class rpc3ControlError(Exception):
    """A protocol failure with a credential-free diagnostic stage."""

    def __init__(self, stage):
        self.stage = stage
        super().__init__(stage)


USER = r'(?i)Enter username\s*[>:]'
PASSWORD = r'(?i)Enter password\s*[>:]'
MENU = r'(?i)Enter Selection\s*[>:]'
PROMPT = r'(?im)^\s*RPC-3\s*>'
INVALID_USER = r'(?i)Invalid username'
INVALID = r'(?i)Invalid password|access denied|authentication failed'
ROW = re.compile(r'^\s*([1-8])\s+(.+?)\s+([1-8])\s+(On|Off)\s*$', re.I)


def parse_status(text):
    """Return physical outlet -> (selection, name, state); reject ambiguity."""
    result = {}
    selections = set()
    for line in text.splitlines():
        match = ROW.fullmatch(line)
        if not match:
            continue
        selection, name, number, state = match.groups()
        selection, number = int(selection), int(number)
        if number in result or selection in selections:
            raise rpc3ControlError('ambiguous outlet table')
        selections.add(selection)
        result[number] = (selection, name.strip(), state.lower() == 'on')
    return result


class Session:
    """One bounded Telnet exchange, without shared caches or credential logs."""

    def __init__(self, device):
        self.device = device
        self.child = None
        self.ready = False

    def expect(self, patterns, stage, timeout=10):
        index = self.child.expect([*patterns, EOF, TIMEOUT], timeout=timeout)
        if index >= len(patterns):
            raise rpc3ControlError(stage + (' (connection closed)' if index == len(patterns) else ' (timeout)'))
        return index

    def connect(self):
        self.child = spawn('telnet', [self.device.host], encoding='utf-8', codec_errors='replace')
        patterns = [USER, PASSWORD, MENU, PROMPT, INVALID_USER, INVALID]
        sent_user = sent_password = False
        stage = 'initial login or command prompt'
        # Some RPC-3 Telnet sessions need a carriage return before the banner
        # or username prompt becomes visible. Give an unsolicited prompt time
        # to arrive, then send exactly one wake-up before any credentials.
        index = self.child.expect([*patterns, EOF, TIMEOUT], timeout=5)
        woke = index == len(patterns) + 1
        ignore_empty_user = woke
        if index == len(patterns):
            raise rpc3ControlError(stage + ' (connection closed)')
        if woke:
            self.child.send('\r')
            stage = 'initial login or command prompt after wake-up'
            index = self.expect(patterns, stage, timeout=15)
        for _ in range(5):
            if index == 0 and not sent_user:
                if ignore_empty_user:
                    # The wake-up CR can already be queued as an empty login.
                    # Synchronize before sending the real username: the first
                    # prompt may be followed by a rejection and a fresh prompt.
                    ignore_empty_user = False
                    follow = self.child.expect([INVALID_USER, USER, EOF, TIMEOUT], timeout=1)
                    if follow == 0:
                        self.expect([USER], 'username prompt after empty login', timeout=10)
                    elif follow == 2:
                        raise rpc3ControlError('wake-up synchronization (connection closed)')
                    # A repeated username prompt is safe, as is a quiet prompt.
                self.child.send(self.device.username + '\r')
                sent_user = True
                stage = 'password or command prompt after username'
            elif index == 1 and not sent_password:
                self.child.send(self.device.password + '\r')
                sent_password = True
                stage = 'command prompt after password'
            elif index == 2:
                self.child.send('1\r')
                self.expect([PROMPT], 'outlet menu prompt')
                self.ready = True
                return self.child.before
            elif index == 3:
                self.ready = True
                return self.child.before
            elif index == 4 and ignore_empty_user and not sent_user and not sent_password:
                # The wake-up may be interpreted as an empty username. Only
                # tolerate this once, before any configured credentials.
                ignore_empty_user = False
            else:
                raise rpc3ControlError('authentication rejected')
            index = self.expect(patterns, stage, timeout=15)
        raise rpc3ControlError('login did not reach outlet prompt')

    def status(self, initial):
        result = parse_status(initial)
        if not result:
            self.child.send('STATUS\r')
            self.expect([PROMPT], 'status prompt')
            result = parse_status(self.child.before)
        if not result:
            raise rpc3ControlError('no outlet rows parsed')
        return result

    def command(self, number, action):
        # Commands are addressed to selection numbers, not physical outlets.
        # The caller has confirmed that the mapping is identical.
        self.ready = False
        self.child.send(f'{action.upper()} {number}\r')
        confirm = r'(?i)\b(?:turn\s+(?:on|off)|reboot)\s+outlet\s+([0-9]+)\s*\??\s*\(\s*Y\s*/\s*N\s*\)\s*\??'
        error = r'(?i)invalid (?:command|outlet|selection)|input error|access denied|not authorized|permission denied'
        index = self.expect([confirm, PROMPT, error], 'power command response', timeout=30)
        if index == 0:
            if int(self.child.match.group(1)) != number:
                raise rpc3ControlError('confirmation outlet mismatch')
            # Confirm only a recognized prompt for the requested operation.
            expected = {'on': 'turn on', 'off': 'turn off', 'reboot': 'reboot'}[action]
            actual = ' '.join(self.child.match.group(0).lower().split())
            if not actual.startswith(expected + ' outlet'):
                raise rpc3ControlError('confirmation action mismatch')
            self.child.send('Y\r')
            index = self.expect([PROMPT, error], 'power confirmation response', timeout=30)
            if index != 0:
                raise rpc3ControlError('power command rejected')
        elif index != 1:
            raise rpc3ControlError('power command rejected')
        self.ready = True
        # A prompt is only protocol-level completion, not proof of relay state.

    def close(self):
        if self.child is not None:
            child, self.child = self.child, None
            try:
                if self.ready:
                    child.send('LOGOUT\r')
                    child.expect([EOF, TIMEOUT], timeout=2)
            except (EOF, TIMEOUT, OSError):
                pass
            finally:
                child.close(force=True)


@contextmanager
def session(device):
    client = Session(device)
    try:
        initial = client.connect()
        yield client, initial
    finally:
        client.close()


def read_status(device):
    """Fetch all visible outlets; omitted outlets are unknown, never off."""
    with session(device) as (client, initial):
        states = client.status(initial)
        return [
            {'number': n, 'name': states[n][1] if n in states else f'Outlet {n}',
             'on': states[n][2] if n in states else None,
             'protected': n in device.protected or (n in states and states[n][0] != n)}
            for n in range(1, 9)
        ]


def change_outlet(device, number, action):
    """Submit one command after verifying the physical mapping in this session."""
    if type(number) is not int or not 1 <= number <= 8 or action not in ('on', 'off', 'reboot'):
        raise ValueError('Invalid outlet command')
    if number in device.protected:
        raise ValueError('Outlet is protected')
    with session(device) as (client, initial):
        target = client.status(initial).get(number)
        if target is None or target[0] != number:
            raise rpc3ControlError('outlet mapping unverified')
        if target[2] != (action != 'on'):
            raise rpc3ControlError('outlet state changed before command')
        client.command(number, action)
