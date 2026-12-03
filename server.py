#!/usr/bin/env python3
"""Local file-delivery hub. No registry, framework, network delivery, or CDN."""
import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import uuid
from urllib.parse import urlsplit
import collect

BASE = Path(__file__).resolve().parent
DATA = BASE / 'data.json'
CODEX_STATE = Path.home() / 'workspace/codex-loop/state.json'
MAX_BODY = 65536
ALIASES = {'openai dots': 'dots', 'gemini bot': 'gemini', 'gemini spark': 'gemini', 'gemini task': 'gemini'}
KINDS = {'task', 'result', 'question', 'answer', 'notification', 'briefing'}
STATUSES = {'unknown', 'in_progress', 'working', 'done', 'failed'}


def agent(value):
    if not isinstance(value, str):
        raise ValueError('from and to must be agent names')
    value = value.strip().lower()
    value = ALIASES.get(value, value)
    if value not in {x[0] for x in collect.AGENTS}:
        raise ValueError('Unknown agent; use muse, hermes, codex, dots, or gemini')
    return value


def validate(body):
    if not isinstance(body, dict):
        raise ValueError('Expected a JSON object')
    result = {k: agent(body.get(k)) for k in ('from', 'to')}
    for k, limit in [('task_id', 200), ('text', 24000)]:
        if not isinstance(body.get(k), str) or not body[k].strip() or len(body[k]) > limit:
            raise ValueError(f'{k} must be a nonempty string of at most {limit} characters')
        result[k] = body[k]
    result['type'] = body.get('type', 'task')
    result['status'] = body.get('status', 'in_progress' if result['type'] == 'task' else 'unknown')
    if not isinstance(result['type'], str) or result['type'] not in KINDS:
        raise ValueError('type must be task, result, question, answer, notification, or briefing')
    if not isinstance(result['status'], str) or result['status'] not in STATUSES:
        raise ValueError('status must be unknown, in_progress, working, done, or failed')
    if result['type'] == 'result' and result['status'] not in ('done', 'failed'):
        raise ValueError('A result requires status=done or failed')
    return result


def deliver_chat(event):
    path = collect.chat_path()
    # The existing log accepts only muse/hermes authors. Other requesters are
    # carried in an explicit envelope, with the real origin retained in data.json.
    carrier = 'muse' if event['to'] == 'hermes' else 'hermes'
    text = event['text']
    if event['from'] != carrier:
        text = f"[hub from={event['from']} to={event['to']}]\n{text}"
    row = {'ts': event['ts'], 'from': carrier, 'text': text, 'task_id': event['task_id']}
    # Never create a missing handoff directory or silently invent a new channel.
    with path.open('a', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
        f.flush()
        os.fsync(f.fileno())
    event['chat_record'] = row
    return str(path)


def deliver_codex(event):
    path = CODEX_STATE
    # Lock the existing state inode; check it did not get replaced by the loop.
    # An independently writing loop must also cooperate with this lock (README).
    with path.open('r+', encoding='utf-8') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        before = os.fstat(f.fileno())
        state = json.load(f)
        if not isinstance(state, dict) or not isinstance(state.get('queue'), list):
            raise ValueError('Codex state has no queue array')
        name = 'hub-' + event['id']
        root = path.parent
        directory = root / 'tasks' / name
        prompt = root / 'prompts' / (name + '.txt')
        if not (root / 'tasks').is_dir() or not (root / 'prompts').is_dir():
            raise ValueError('Existing Codex tasks/prompts directories are required')
        directory.mkdir()
        try:
            with prompt.open('x', encoding='utf-8') as out:
                out.write(f"Request from {event['from']}; task_id: {event['task_id']}\n\n{event['text']}\n")
            state['queue'].append({'name': name, 'task_id': event['task_id'], 'from': event['from'],
                                   'text': event['text'], 'queued_at': event['ts'], 'hub_id': event['id'],
                                   'dir': str(directory), 'log': 'codex.log', 'prompt_file': str(prompt),
                                   'done_markers': ['DONE.md'], 'iterations': 0, 'max_iterations': 5,
                                   'last_tail_hash': None, 'rate_notified': False, 'session_id': None})
            # Tell the loop's execution agent how completion is signalled.
            with prompt.open('a', encoding='utf-8') as out:
                out.write('\nWhen finished, write DONE.md in the task directory with the result and validation.\n')
            current = path.stat()
            if (current.st_ino, current.st_mtime_ns, current.st_size) != (before.st_ino, before.st_mtime_ns, before.st_size):
                raise OSError('Codex state changed during delivery; retry after checking the loop')
            # Readers see either complete state, never a truncated queue. Hub
            # sends are serialized by the data lock; an external writer still
            # needs coordination with its existing loop (see README).
            collect.atomic_json(path, state)
        except Exception:
            # A write failure may be ambiguous; retain artifacts for inspection.
            raise
    return str(path)


# Hardcoded destinations. There is deliberately no registration/config mechanism.
ROUTES = {'hermes': deliver_chat, 'muse': deliver_chat, 'codex': deliver_codex,
          'dots': None, 'gemini': None}


def send(body):
    event = validate(body)
    event.update(id=uuid.uuid4().hex, ts=collect.now(), source='hub', delivery='pending', route=None)
    with collect.data_lock(DATA):
        data = collect.read_data(DATA)
        data['hub_events'].append(event)
        # Persist intent before touching an external file. Interrupted attempts
        # remain pending and are never automatically replayed (could duplicate).
        collect.atomic_json(DATA, collect.derive(data))
        route = ROUTES[event['to']]
        if route is None:
            event.update(delivery='undeliverable', error='no route')
        else:
            try:
                event['route'] = route(event)
                event['delivery'] = 'delivered'
            except (OSError, ValueError, TypeError) as e:
                event.update(delivery='failed', error=f'{type(e).__name__}: {e}')
        event['delivery_at'] = collect.now()
        collect.atomic_json(DATA, collect.merge(data))
    return event


class Handler(BaseHTTPRequestHandler):
    server_version = 'MultiagentHub/1.0'

    def reply(self, status, body, content_type='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path in ('/', '/index.html'):
                self.reply(200, (BASE / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            elif path == '/data.json':
                self.reply(200, DATA.read_bytes())
            elif path == '/favicon.ico':
                self.reply(204, b'')
            else:
                self.reply(404, {'error': 'not found'})
        except OSError as e:
            self.reply(503, {'error': f'data source unreadable — permission check needed: {e}'})

    def do_POST(self):
        if urlsplit(self.path).path != '/send':
            self.reply(404, {'error': 'not found'})
            return
        # A web page on another origin cannot use the localhost hub as a relay.
        origin = self.headers.get('Origin')
        port = self.server.server_port
        if origin and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
            self.reply(403, {'error': 'cross-origin requests are not allowed'})
            return
        try:
            if self.headers.get_content_type() != 'application/json':
                self.reply(415, {'error': 'Content-Type must be application/json'})
                return
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= MAX_BODY:
                self.reply(413, {'error': 'body must be 1–65536 bytes'})
                return
            self.connection.settimeout(10)
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError('incomplete request body')
            event = send(json.loads(raw))
            self.reply(200 if event['delivery'] == 'delivered' else 422 if event['delivery'] == 'undeliverable' else 502, event)
        except (ValueError, UnicodeError) as e:
            self.reply(400, {'error': str(e)})
        except (OSError, TypeError) as e:
            self.reply(503, {'error': str(e), 'note': 'Inspect data.json before retrying; delivery may have occurred'})


def make_server(port):
    # Binding itself is the race-free port availability check. Always loopback.
    for candidate in range(port, min(port + 20, 65536)):
        try:
            return ThreadingHTTPServer(('127.0.0.1', candidate), Handler)
        except OSError as e:
            import errno
            if e.errno != errno.EADDRINUSE:
                raise
            print(f'Port {candidate} busy; trying next localhost port.', file=sys.stderr)
    raise OSError('No free port in the requested range')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=8899)
    args = p.parse_args()
    if not 1 <= args.port <= 65535:
        p.error('port must be 1–65535')
    httpd = make_server(args.port)
    try:
        collect.collect(DATA)
        print(f'Hub listening at http://127.0.0.1:{httpd.server_port}', flush=True)
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == '__main__':
    main()
