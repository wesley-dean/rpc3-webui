"""Authenticated, single-process web UI for one or more BayTech RPC-3 PDUs."""
import base64
import binascii
import hmac
import logging
import os
import secrets
import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from typing import Literal

from config import load_devices

LOG = logging.getLogger('uvicorn.error.rpc3-webui')
ROOT = Path(__file__).resolve().parent


class Command(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['on', 'off', 'reboot']
    expected_on: StrictBool
    confirmed: StrictBool


def create_app(env=None, adapter=None):
    """Construct the app; inject an adapter for tests without physical hardware."""
    env = os.environ if env is None else env
    devices = load_devices(env)
    if adapter is None:
        import backend as adapter
    username = env.get('WEB_USERNAME', '')
    password = env.get('WEB_PASSWORD', '')
    if not username or ':' in username or not password:
        raise ValueError('Set WEB_USERNAME and WEB_PASSWORD; username cannot contain a colon')
    if any(ord(c) < 32 or ord(c) == 127 for c in username + password):
        raise ValueError('Web credentials contain control characters')
    flag = env.get('PDU_ENABLE_CONTROL', 'false').lower()
    if flag not in ('true', 'false'):
        raise ValueError('PDU_ENABLE_CONTROL must be true or false')
    enabled = flag == 'true'
    csrf = secrets.token_urlsafe(32)
    locks = {key: threading.Lock() for key in devices}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def auth(request, call_next):
        value = request.headers.get('authorization', '')
        # Only the exact, read-only liveness endpoint is public.
        valid = request.method == 'GET' and request.url.path == '/healthz'
        if not valid and value.lower().startswith('basic '):
            try:
                decoded = base64.b64decode(value[6:], validate=True).decode('utf-8')
                user, sep, pw = decoded.partition(':')
                valid = bool(sep) & hmac.compare_digest(user.encode(), username.encode()) & hmac.compare_digest(pw.encode(), password.encode())
            except (ValueError, UnicodeError, binascii.Error):
                pass
        if not valid:
            response = PlainTextResponse('Authentication required', status_code=401,
                                         headers={'WWW-Authenticate': 'Basic realm="RPC-3", charset="UTF-8"'})
        elif request.method not in ('GET', 'HEAD') and not hmac.compare_digest(
                request.headers.get('x-csrf-token', '').encode(), csrf.encode()):
            response = JSONResponse({'detail': 'Missing or invalid CSRF token'}, status_code=403)
        else:
            response = await call_next(request)
        response.headers.update({
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        })
        return response

    @app.get('/healthz')
    async def health():
        # Do not acquire device locks or contact any PDU.
        return PlainTextResponse('ok')

    @app.get('/')
    def index():
        return FileResponse(ROOT / 'static' / 'index.html')

    @app.get('/app.js')
    def javascript():
        return FileResponse(ROOT / 'static' / 'app.js', media_type='text/javascript')

    @app.get('/style.css')
    def stylesheet():
        return FileResponse(ROOT / 'static' / 'style.css', media_type='text/css')

    @app.get('/api/devices')
    def inventory():
        return {'control_enabled': enabled, 'csrf_token': csrf,
                'devices': [{'id': d.id, 'name': d.label} for d in devices.values()]}

    def get_device(ident):
        if ident not in devices:
            raise HTTPException(404, 'Unknown device')
        return devices[ident]

    def acquire(ident):
        if not locks[ident].acquire(blocking=False):
            raise HTTPException(409, 'Device busy; refresh later')
        return locks[ident]

    @app.get('/api/devices/{ident}/status')
    def status(ident: str):
        device = get_device(ident)
        lock = acquire(ident)
        try:
            return {'outlets': adapter.read_status(device)}
        except Exception as exc:
            LOG.warning('Status failed: device=%s error=%s stage=%s', ident, type(exc).__name__, getattr(exc, 'stage', 'unknown'))
            raise HTTPException(502, 'Unable to read PDU status') from None
        finally:
            lock.release()

    @app.post('/api/devices/{ident}/outlets/{number}')
    def command(ident: str, number: int, data: Command):
        device = get_device(ident)
        if not enabled:
            raise HTTPException(403, 'Power control is disabled')
        if not 1 <= number <= 8:
            raise HTTPException(400, 'Invalid outlet')
        if number in device.protected:
            raise HTTPException(403, 'Outlet is protected')
        if not data.confirmed:
            raise HTTPException(400, 'Confirmation required')
        lock = acquire(ident)
        try:
            try:
                states = adapter.read_status(device)
                current = next((x['on'] for x in states if x['number'] == number), None)
            except Exception as exc:
                LOG.warning('Preflight failed: device=%s error=%s stage=%s', ident, type(exc).__name__, getattr(exc, 'stage', 'unknown'))
                raise HTTPException(502, 'Unable to verify state; no command sent') from None
            if type(current) is not bool or current != data.expected_on:
                raise HTTPException(409, 'Outlet state unknown or changed; no command sent')
            if (data.action == 'on' and current) or (data.action in ('off', 'reboot') and not current):
                raise HTTPException(409, 'Action not applicable to current state; no command sent')
            LOG.info('Power requested: device=%s outlet=%d action=%s', ident, number, data.action)
            try:
                adapter.change_outlet(device, number, data.action)
            except Exception as exc:
                LOG.warning('Power outcome uncertain: device=%s outlet=%d error=%s stage=%s', ident, number, type(exc).__name__, getattr(exc, 'stage', 'unknown'))
                raise HTTPException(502, 'Command outcome uncertain; inspect status before trying again') from None
            LOG.info('Power acknowledged: device=%s outlet=%d action=%s', ident, number, data.action)
            return {'message': 'Command acknowledged; refresh to observe state. A reboot cycle is not independently verified.'}
        finally:
            lock.release()

    return app
