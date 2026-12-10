"""Relay owner-approved Mini App requests to the local Vector process."""
import threading
import time
from uuid import uuid4

import diary_web_server as web

_condition = threading.Condition()
_pending = {}


def handle_post(handler, parsed, sync_secret):
    path = parsed.path
    if path not in ('/api/workspace', '/api/workspace/worker'):
        return False

    worker = path.endswith('/worker')
    if worker:
        if not web._require_sync_secret(handler, {}, sync_secret):
            return True
    elif not web._require_owner(handler):
        return True

    payload = web._read_json_body(handler)
    if payload is None:
        return True

    if worker:
        reply = exchange(payload.get('completed'))
        web.send_json(handler, {'job': reply})
    else:
        status, body = submit(payload)
        web.send_json(handler, body, status)
    return True


def submit(operation):
    key = uuid4().hex
    job = {'id': key, 'operation': operation, 'claimed': False, 'result': None}
    with _condition:
        if len(_pending) >= 8:
            return 503, {'ok': False, 'error': 'busy'}
        _pending[key] = job
        _condition.notify_all()
        try:
            if not _condition.wait_for(lambda: job['result'] is not None, timeout=18):
                return 503, {'ok': False, 'error': 'local_unavailable'}
            result = job['result']
            return result['status'], result['body']
        finally:
            _pending.pop(key, None)


def exchange(completed):
    with _condition:
        if isinstance(completed, dict):
            key = completed.get('id')
            result = completed.get('result')
            job = _pending.get(key) if isinstance(key, str) else None
            if (job and job['claimed'] and isinstance(result, dict)
                    and result.get('status') in (200, 400, 404, 409, 500)
                    and isinstance(result.get('body'), dict)):
                job['result'] = result
                _condition.notify_all()
        expires = time.monotonic() + 15
        while True:
            job = next((j for j in _pending.values() if not j['claimed']), None)
            if job:
                job['claimed'] = True
                return {'id': job['id'], 'operation': job['operation']}
            remaining = expires - time.monotonic()
            if remaining <= 0:
                return None
            _condition.wait(remaining)
