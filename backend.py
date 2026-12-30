"""RPC-3 Telnet adapter for direct outlet and administrator menu sessions."""
import logging
import re
import time
from contextlib import contextmanager

from pexpect import EOF, TIMEOUT, spawn


LOG = logging.getLogger('uvicorn.error.rpc3-webui.telnet')
DIAGNOSTIC_LIMIT = 2048


class rpc3ControlError(Exception):
    """A protocol failure with a credential-free diagnostic stage."""

    def __init__(self, stage):
        self.stage = stage
        super().__init__(stage)


USER = r'(?i)Enter username\s*[>:]'
# This pattern matches the login prompt; it is not a credential.
PASSWORD_PROMPT = r'(?i)Enter password\s*[>:]'  # nosec B105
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
        self.started = time.monotonic()

    def diagnostic_text(self, value):
        """Redact configured credentials before bounding and escaping output."""
        credentials = sorted({self.device.username, self.device.password} - {''},
                             key=len, reverse=True)
        if credentials:
            value = re.sub('|'.join(re.escape(item) for item in credentials),
                           '[REDACTED]', value)
        if len(value) > DIAGNOSTIC_LIMIT:
            value = value[:DIAGNOSTIC_LIMIT] + '...[truncated]'
        return value

    def power_send(self, message):
        self.child.send(message)
        if LOG.isEnabledFor(logging.DEBUG):
            LOG.debug('Telnet device=%s elapsed=%.3fs TX=%r',
                      self.device.id, time.monotonic() - self.started,
                      self.diagnostic_text(message))

    def expect(self, patterns, stage, timeout=10, diagnostic=None):
        # Only power-command callers opt in; login/status buffers are never logged.
        debug = diagnostic is not None and LOG.isEnabledFor(logging.DEBUG)
        if debug:
            started = time.monotonic()
            LOG.debug('Telnet device=%s stage=%s awaiting=%s timeout=%ss',
                      self.device.id, stage, ', '.join(diagnostic), timeout)
        index = self.child.expect([*patterns, EOF, TIMEOUT], timeout=timeout)
        if debug:
            outcome = (*diagnostic, 'EOF', 'TIMEOUT')[index]
            before = self.child.before
            after = self.child.after
            # On TIMEOUT or EOF, after is a sentinel, not received text.
            response = before + (after if isinstance(after, str) else '')
            LOG.debug('Telnet device=%s stage=%s outcome=%s elapsed=%.3fs RX=%r',
                      self.device.id, stage, outcome, time.monotonic() - started,
                      self.diagnostic_text(response))
        if index >= len(patterns):
            raise rpc3ControlError(stage + (' (connection closed)' if index == len(patterns) else ' (timeout)'))
        return index

    def connect(self):
        self.child = spawn('telnet', [self.device.host], encoding='utf-8', codec_errors='replace')
        patterns = [USER, PASSWORD_PROMPT, MENU, PROMPT, INVALID_USER, INVALID]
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

    def command(self, number, action, name):
        """Confirm only the requested named outlet and verify the response."""
        # Commands use selection numbers; the caller verified the mapping.
        self.ready = False
        LOG.debug('Telnet device=%s outlet session ready elapsed=%.3fs',
                  self.device.id, time.monotonic() - self.started)
        self.power_send(f'{action.upper()} {number}\r')
        confirm = (r'(?im)^[ \t]*(turn[ \t]+(?:on|off)|reboot)[ \t]+'
                   r'([^\r\n]+?)\?[ \t]*\([ \t]*Y[ \t]*/[ \t]*N[ \t]*\)[ \t]*>')
        error = r'(?i)invalid (?:command|outlet|selection)|input error|access denied|not authorized|permission denied'
        index = self.expect([confirm, PROMPT, error], 'power command response', timeout=30,
                            diagnostic=('confirmation', 'outlet prompt', 'command error'))
        if index == 0:
            actual = ' '.join(self.child.match.group(1).lower().split())
            expected = {'on': 'turn on', 'off': 'turn off', 'reboot': 'reboot'}[action]
            if actual != expected:
                raise rpc3ControlError('confirmation action mismatch')
            if self.child.match.group(2).strip().casefold() != name.casefold():
                raise rpc3ControlError('confirmation outlet mismatch')
            self.power_send('y\r')
            index = self.expect([PROMPT, error], 'power confirmation response', timeout=30,
                                diagnostic=('outlet prompt', 'command error'))
            if index != 0:
                raise rpc3ControlError('power command rejected')
        elif index != 1:
            raise rpc3ControlError('power command rejected')
        self.ready = True
        response = self.child.before
        target = parse_status(response).get(number)
        if target is None or target[0] != number or target[1].casefold() != name.casefold():
            raise rpc3ControlError('power result outlet unverified')
        if target[2] != (action != 'off'):
            raise rpc3ControlError('power result state mismatch')
        if action == 'reboot':
            # F4.20a uses bare CRs during the countdown and NUL padding
            # after the completion outlet name. Preserve the raw response
            # for diagnostics and the original table verification above.
            reboot_response = response.replace('\r\n', '\n').replace('\r', '\n')
            started = re.search(r'(?im)^[ \t]*Rebooting selected outlet\(s\)\.', reboot_response)
            applied = re.search(r'(?im)^[ \t]*Power applied to outlet:[ \t]*([^\r\n]+)', reboot_response)
            if (not started or not applied or started.end() > applied.start()
                    or applied.group(1).rstrip(' \t\x00').strip().casefold() != name.casefold()):
                raise rpc3ControlError('reboot completion unverified')

    def close(self):
        if self.child is not None:
            child, self.child = self.child, None
            try:
                if self.ready:
                    child.send('logoff\r')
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
        states = client.status(initial)
        target = states.get(number)
        if target is None or target[0] != number:
            raise rpc3ControlError('outlet mapping unverified')
        if target[2] != (action != 'on'):
            raise rpc3ControlError('outlet state changed before command')
        name = target[1]
        if sum(state[1].casefold() == name.casefold() for state in states.values()) != 1:
            raise rpc3ControlError('ambiguous outlet name')
        client.command(number, action, name)
