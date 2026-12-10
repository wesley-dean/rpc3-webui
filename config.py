"""Load and validate the environment-only PDU inventory."""
import os
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Device:
    id: str
    label: str
    host: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    protected: frozenset[int] = frozenset()


def load_devices(env=os.environ):
    """Return configured devices keyed by identifier; reject ambiguous input."""
    ids = [x.strip() for x in env.get('PDU_IDS', '').split(',') if x.strip()]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('PDU_IDS must contain unique identifiers')
    devices = {}
    hosts = set()
    for ident in ids:
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', ident):
            raise ValueError('Invalid PDU identifier: use lowercase letters, digits, underscores')
        prefix = f'PDU_{ident.upper()}_'
        host = env.get(prefix + 'HOST', '')
        # rpc3control constructs a telnet command string; disallow arguments/options.
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', host):
            raise ValueError(f'{prefix}HOST must be an IPv4 address or DNS hostname')
        if host.lower() in hosts:
            raise ValueError('Duplicate PDU hostname')
        hosts.add(host.lower())
        user = env.get(prefix + 'USERNAME', '')
        password = env.get(prefix + 'PASSWORD', '')
        if any(ord(c) < 32 or ord(c) == 127 for c in user + password):
            raise ValueError(f'{prefix} credentials contain control characters')
        raw = env.get(prefix + 'PROTECTED', '').strip()
        if raw and not re.fullmatch(r'[1-8](?:\s*,\s*[1-8])*', raw):
            raise ValueError(f'{prefix}PROTECTED must be comma-separated outlet numbers 1-8')
        protected = frozenset(int(n) for n in raw.split(',')) if raw else frozenset()
        devices[ident] = Device(ident, env.get(prefix + 'NAME', ident), host, user, password, protected)
    return devices
