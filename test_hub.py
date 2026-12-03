#!/usr/bin/env python3
"""Standard-library integration tests. All deliveries use disposable files."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import collect
import server


class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.chat = self.root / 'messages.jsonl'
        self.jobs = self.root / 'jobs.json'
        self.codex = self.root / 'state.json'
        self.data = self.root / 'data.json'
        self.chat.write_text(json.dumps({'from': 'muse', 'ts': '2026-11-27T11:40:00+09:00', 'text': 'A real source-shaped greeting'}) + '\n')
        self.jobs.write_text('{"jobs":[{"id":"daily","name":"Daily briefing","enabled":true}]}')
        self.codex.write_text('{"current":[],"queue":[],"other":"preserve me"}')
        (self.root / 'tasks').mkdir()
        (self.root / 'prompts').mkdir()
        self.patches = [patch.object(collect, 'HOST_CHAT', self.chat),
                        patch.object(collect, 'LOCAL_CHAT', self.root / 'missing'),
                        patch.object(collect, 'JOBS', self.jobs),
                        patch.object(collect, 'CODEX', self.codex),
                        patch.object(server, 'CODEX_STATE', self.codex),
                        patch.object(server, 'DATA', self.data)]
        for p in self.patches:
            p.start()
        collect.collect(self.data)
        self.httpd = server.make_server(0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection('127.0.0.1', self.httpd.server_port, timeout=10)
        headers = headers or {'Content-Type': 'application/json'}
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        result = response.read()
        status = response.status
        connection.close()
        return status, json.loads(result) if path != '/' else result

    def payload(self, **values):
        return dict({'from': 'muse', 'to': 'hermes', 'task_id': 'verify-1', 'text': 'Please verify this task'}, **values)

    def test_page_and_real_chat(self):
        status, page = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'setInterval(refresh,30000)', page)
        status, data = self.request('GET', '/data.json')
        self.assertEqual(status, 200)
        self.assertEqual(len(data['events']), 1)
        self.assertEqual(data['events'][0]['to'], 'hermes')
        self.assertEqual(data['events'][0]['ts'], '2026-11-27T02:40:00+00:00')
        for a in data['agents']:
            if a['id'] in ('dots', 'gemini'):
                self.assertEqual(a['detail'], 'API not yet available')
                self.assertIsNone(a['last_activity'])

    def test_chat_delivery_and_dedup(self):
        status, event = self.request('POST', '/send', self.payload())
        self.assertEqual(status, 200)
        self.assertEqual(event['delivery'], 'delivered')
        line = json.loads(self.chat.read_text().splitlines()[-1])
        self.assertEqual(line, {'ts': event['ts'], 'from': 'muse', 'text': 'Please verify this task', 'task_id': 'verify-1'})
        data = collect.collect(self.data)
        self.assertEqual(len(data['hub_events']), 1)
        self.assertEqual(len(data['events']), 2)
        hermes = next(x for x in data['agents'] if x['id'] == 'hermes')
        self.assertEqual(hermes['status'], 'unknown')  # file delivery is not execution
        status, event = self.request('POST', '/send', self.payload(**{'from': 'hermes', 'to': 'muse', 'type': 'result', 'status': 'done', 'text': 'done: verified'}))
        self.assertEqual(status, 200)
        data = collect.collect(self.data)
        self.assertEqual(next(x for x in data['agents'] if x['id'] == 'hermes')['status'], 'done')

    def test_other_origin_preserved_in_existing_chat_format(self):
        status, event = self.request('POST', '/send', self.payload(**{'from': 'codex'}))
        self.assertEqual(status, 200)
        row = json.loads(self.chat.read_text().splitlines()[-1])
        self.assertEqual(row['from'], 'muse')
        self.assertIn('[hub from=codex to=hermes]', row['text'])
        self.assertEqual(event['from'], 'codex')
        self.assertEqual(len(collect.collect(self.data)['events']), 2)

    def test_no_route_never_delivers(self):
        before = self.chat.read_bytes()
        for target in ('dots', 'Gemini bot'):
            status, event = self.request('POST', '/send', self.payload(to=target))
            self.assertEqual(status, 422)
            self.assertEqual(event['delivery'], 'undeliverable')
            self.assertEqual(event['error'], 'no route')
        self.assertEqual(self.chat.read_bytes(), before)
        self.assertEqual(len(collect.collect(self.data)['hub_events']), 2)

    def test_codex_loop_queue_shape(self):
        status, event = self.request('POST', '/send', self.payload(to='codex', text='Build the requested report'))
        self.assertEqual(status, 200)
        state = json.loads(self.codex.read_text())
        self.assertEqual(state['other'], 'preserve me')
        task = state['queue'][0]
        self.assertEqual(task['task_id'], 'verify-1')
        self.assertTrue(Path(task['dir']).is_dir())
        self.assertIn('Build the requested report', Path(task['prompt_file']).read_text())
        self.assertIn('DONE.md', Path(task['prompt_file']).read_text())

    def test_unreadable_and_malformed_sources(self):
        self.jobs.unlink()
        self.codex.write_text('{not json')
        self.chat.write_text(self.chat.read_text() + 'bad line\n')
        data = collect.collect(self.data)
        sources = {x['id']: x for x in data['sources']}
        self.assertEqual(sources['hermes_chat']['status'], 'warning')
        self.assertEqual(len(data['events']), 1)
        for key in ('codex', 'hermes_jobs'):
            self.assertEqual(sources[key]['status'], 'unreadable')
            self.assertEqual(sources[key]['message'], 'data source unreadable — permission check needed')
        with patch.object(Path, 'read_text', side_effect=PermissionError('test denied')):
            data = collect.merge(data)
        self.assertTrue(all(x['status'] == 'unreadable' for x in data['sources']))
        self.assertTrue(data['events'][0]['stale'])

    def test_failed_delivery_recorded(self):
        self.chat.unlink()
        with patch.object(collect, 'chat_path', return_value=self.root / 'nonexistent' / 'messages.jsonl'):
            status, event = self.request('POST', '/send', self.payload())
        self.assertEqual(status, 502)
        self.assertEqual(event['delivery'], 'failed')
        self.assertEqual(len(collect.read_data(self.data)['hub_events']), 1)

    def test_validation_and_cross_origin(self):
        for body in [[], self.payload(task_id=''), self.payload(to='unknown'), self.payload(type=[]), self.payload(type='result')]:
            self.assertEqual(self.request('POST', '/send', body)[0], 400)
        self.assertEqual(self.request('POST', '/send', self.payload(), {'Content-Type': 'application/json', 'Origin': 'https://other.example'})[0], 403)
        self.assertEqual(self.request('GET', '/server.py')[0], 404)
        self.assertEqual(len(collect.read_data(self.data)['hub_events']), 0)

    def test_concurrent_collectors_and_sends_do_not_lose_history(self):
        def work(i):
            if i % 3:
                return self.request('POST', '/send', self.payload(task_id=f'parallel-{i}'))[0]
            collect.collect(self.data)
            return 200
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(work, range(24)))
        self.assertTrue(all(x == 200 for x in statuses))
        data = collect.collect(self.data)
        self.assertEqual(len(data['hub_events']), 16)
        self.assertEqual(len(data['events']), 17)
        self.assertEqual(len(self.chat.read_text().splitlines()), 17)

    def test_port_collision_uses_next_loopback_port(self):
        other = server.make_server(self.httpd.server_port)
        try:
            self.assertEqual(other.server_address[0], '127.0.0.1')
            self.assertGreater(other.server_port, self.httpd.server_port)
        finally:
            other.server_close()

    def test_corrupt_ledger_is_never_replaced(self):
        self.data.write_text('broken ledger')
        self.assertEqual(self.request('POST', '/send', self.payload())[0], 400)
        self.assertEqual(self.data.read_text(), 'broken ledger')
        self.assertEqual(len(self.chat.read_text().splitlines()), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
