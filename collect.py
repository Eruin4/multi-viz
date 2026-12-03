#!/usr/bin/env python3
"""Merge observed file data and the hub ledger. Python standard library only."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

BASE = Path(__file__).resolve().parent
DATA = BASE / 'data.json'
HOST_CHAT = Path('/home/muse/terminal-home/workspace/FORMASTER/hermes-chat/messages.jsonl')
LOCAL_CHAT = Path.home() / 'workspace/FORMASTER/hermes-chat/messages.jsonl'
JOBS = Path.home() / '.hermes/cron/jobs.json'
CODEX = Path.home() / 'workspace/codex-loop/state.json'
AGENTS = [('muse', 'Muse'), ('hermes', 'Hermes'), ('dots', 'OpenAI dots'),
          ('gemini', 'Gemini bot'), ('codex', 'Codex')]


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        # A timezone-free source timestamp cannot be placed honestly on a UTC axis.
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def chat_path():
    # Only a missing host mount permits the known container-path fallback.
    # Permission errors must remain visible, rather than silently selecting a path.
    try:
        HOST_CHAT.stat()
    except FileNotFoundError:
        try:
            LOCAL_CHAT.stat()
            return LOCAL_CHAT
        except FileNotFoundError:
            pass
        except PermissionError:
            return LOCAL_CHAT
    except PermissionError:
        pass
    return HOST_CHAT


@contextmanager
def data_lock(path=DATA):
    path = Path(path)
    with path.with_name('.' + path.name + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def atomic_json(path, value):
    path = Path(path)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_data(path=DATA):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'schema_version': 1, 'hub_events': [], 'external_events': [], 'sources': []}
    if not isinstance(data, dict) or not isinstance(data.get('hub_events'), list):
        raise ValueError('Invalid hub ledger; refusing to overwrite it')
    return data


def state(value):
    return {'running': 'working', 'in_progress': 'working', 'working': 'working',
            'completed': 'done', 'complete': 'done', 'success': 'done', 'done': 'done',
            'failed': 'failed', 'error': 'failed', 'idle': 'idle',
            'queued': 'idle', 'pending': 'idle'}.get(str(value).lower(), 'unknown')


def chat_events(path):
    events, warnings = [], []
    for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or row.get('from') not in ('muse', 'hermes') or not isinstance(row.get('text'), str):
                raise ValueError('expected from=muse/hermes and text')
            sender, text = row['from'], row['text']
            task = row.get('task_id')
            if not task:
                match = re.search(r'\btask:\s*([\w.-]+)', text, re.I)
                task = match.group(1) if match else None
            result = re.match(r'^\s*(done|failed)\b', text, re.I)
            kind = 'result' if result else ('task' if task else 'notification')
            ts = timestamp(row.get('ts'))
            if not ts:
                warnings.append(f'line {n}: missing or invalid timezone-aware timestamp; shown without a time')
            events.append({'id': 'chat-' + hashlib.sha256(f'{n}:{line}'.encode()).hexdigest()[:20],
                           'ts': ts, 'from': sender, 'to': 'hermes' if sender == 'muse' else 'muse',
                           'task_id': str(task) if task is not None else None, 'text': text,
                           'type': kind, 'status': result.group(1).lower() if result else 'unknown',
                           'delivery': 'observed', 'source': 'hermes_chat', 'source_line': n,
                           'chat_record': row})
        except (ValueError, TypeError) as e:
            warnings.append(f'line {n}: {e}')
    return events, warnings


def job_rows(raw):
    value = raw.get('jobs', raw) if isinstance(raw, dict) else raw
    if isinstance(value, dict):
        rows = []
        for key, row in value.items():
            if not isinstance(row, dict):
                raise ValueError('job entries must be objects')
            rows.append(dict(row, id=row.get('id', key)))
        return rows
    if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
        raise ValueError('expected a jobs array or object')
    return value


def task_rows(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('queue'), list):
        raise ValueError('expected Codex object with queue array')
    rows = []
    for bucket in ('current', 'queue', 'done', 'completed', 'failed'):
        items = raw.get(bucket, [])
        if items is None:
            continue
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
            raise ValueError(f'invalid Codex {bucket} entries')
        for item in items:
            rows.append(dict(item, bucket=bucket))
    return rows


def signature(row):
    return tuple(json.dumps(row.get(k), sort_keys=True, ensure_ascii=False) for k in ('ts', 'from', 'text', 'task_id'))


def derive(data):
    # Suppress only a source row identical to the actual line the hub appended.
    sent = {signature(e['chat_record']) for e in data['hub_events'] if e.get('chat_record')}
    events = data.get('external_events', [])
    events = [e for e in events if not (e.get('source') == 'hermes_chat' and signature(e['chat_record']) in sent)]
    data['events'] = sorted(data['hub_events'] + events, key=lambda e: (e.get('ts') or '', e['id']))
    source_states = {x['id']: x['status'] for x in data.get('sources', [])}
    agents = []
    for key, label in AGENTS:
        activity = [e for e in data['events'] if key in (e.get('from'), e.get('to'))]
        agent = {'id': key, 'name': label, 'status': 'unknown', 'current_task': None,
                 'last_activity': max((e['ts'] for e in activity if e.get('ts')), default=None),
                 'detail': 'No execution status reported'}
        if key in ('dots', 'gemini'):
            agent.update(status='unavailable', detail='API not yet available', last_activity=None)
        else:
            # Only explicit result/status reports imply execution state. Delivery alone never does.
            results = [e for e in activity if e.get('from') == key and e.get('status') in ('done', 'failed', 'working')]
            if results:
                result = results[-1]
                agent.update(status=result['status'], current_task=result.get('task_id'), detail=result['text'].splitlines()[0][:180])
            requests = [e for e in activity if e.get('to') == key and e.get('type') == 'task' and e.get('delivery') == 'delivered']
            if requests and (not results or (requests[-1].get('ts') or '') > (results[-1].get('ts') or '')):
                agent.update(status='unknown', current_task=requests[-1]['task_id'], detail='Request delivered; execution unconfirmed')
        if key == 'codex' and source_states.get('codex') == 'ok':
            tasks = data.get('codex_tasks', [])
            current = [x for x in tasks if x['bucket'] == 'current']
            queue = [x for x in tasks if x['bucket'] == 'queue']
            active = current[0] if current else None
            if active:
                agent.update(status=state(active.get('status', 'working')),
                             current_task=active.get('task_id', active.get('name')),
                             detail=str(active.get('text', active.get('name', 'Current task'))))
            elif queue:
                agent.update(status='idle', current_task=None, detail=f'{len(queue)} queued; no current task reported')
            elif not results:
                agent.update(status='idle', detail='No current or queued task in state file')
            times = [timestamp(x.get(k)) for x in tasks for k in ('updated_at', 'finished_at', 'started_at', 'queued_at')]
            agent['last_activity'] = max([t for t in times + [agent['last_activity']] if t], default=None)
        if key == 'hermes':
            jobs = data.get('hermes_jobs', [])
            running = [j for j in jobs if state(j.get('status')) == 'working'] if source_states.get('hermes_jobs') == 'ok' else []
            if running:
                agent.update(status='working', current_task=str(running[0].get('id', running[0].get('name', 'Cron job'))), detail='Cron source explicitly reports running')
        agents.append(agent)
    data['agents'] = agents
    data['updated_at'] = now()
    return data


def merge(data, chat=None, jobs=None, codex=None):
    sources, external = [], []
    old_sources = {x['id']: x for x in data.get('sources', [])}
    for key, path in [('hermes_chat', Path(chat) if chat else chat_path()),
                      ('hermes_jobs', Path(jobs) if jobs else JOBS),
                      ('codex', Path(codex) if codex else CODEX)]:
        info = {'id': key, 'path': str(path), 'checked_at': now(), 'status': 'ok'}
        try:
            warnings = []
            if key == 'hermes_chat':
                rows, warnings = chat_events(path)
                external.extend(rows)
                info['count'] = len(rows)
            elif key == 'hermes_jobs':
                data['hermes_jobs'] = job_rows(json.loads(path.read_text(encoding='utf-8')))
                info['count'] = len(data['hermes_jobs'])
            else:
                data['codex_tasks'] = task_rows(json.loads(path.read_text(encoding='utf-8')))
                info['count'] = len(data['codex_tasks'])
            info['last_success'] = info['checked_at']
            if warnings:
                info.update(status='warning', message='Some source records could not be read', errors=warnings)
        except (OSError, ValueError, TypeError) as e:
            info.update(status='unreadable', message='data source unreadable — permission check needed',
                        error=f'{type(e).__name__}: {e}', last_success=old_sources.get(key, {}).get('last_success'))
            # Keep the last observed chat history, explicitly marked stale.
            if key == 'hermes_chat':
                external.extend(dict(x, stale=True) for x in data.get('external_events', []) if x.get('source') == key)
        sources.append(info)
    data.update(external_events=external, sources=sources, collected_at=now())
    return derive(data)


def collect(path=DATA, **paths):
    with data_lock(path):
        data = merge(read_data(path), **paths)
        atomic_json(path, data)
    return data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--data', type=Path, default=DATA)
    p.add_argument('--chat', type=Path, help='Read-only source override; does not change hub routing')
    p.add_argument('--jobs', type=Path, help='Run on the host with permission to read this cron source')
    p.add_argument('--codex', type=Path, help='Read-only source override; does not change hub routing')
    args = p.parse_args()
    data = collect(args.data, chat=args.chat, jobs=args.jobs, codex=args.codex)
    for source in data['sources']:
        print(f"{source['id']}: {source['status']} ({source['path']})")
    print(f"Wrote {args.data}: {len(data['events'])} observed interactions")


if __name__ == '__main__':
    main()
