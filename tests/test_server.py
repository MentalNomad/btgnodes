import json
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path

from btgnodes.server import handler_for
from btgnodes.store import Store


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        store = Store(Path(cls.temp.name) / 'db.sqlite')
        store.initialize()
        store.publish({'id': 'run', 'started_at': '2026-01-01T00:00:00Z', 'finished_at': '2026-01-01T01:00:00Z', 'status': 'complete', 'coverage': {}},
                      [{'address': '1.1.1.1', 'port': 8338, 'transport': 'ipv4', 'services': 2**64 - 1}])
        cls.read_only = Store(Path(cls.temp.name) / 'db.sqlite', read_only=True)
        cls.handler = handler_for(cls.read_only)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def request(self, path, method='GET'):
        handler = object.__new__(self.handler)
        handler.path = path
        handler.request_version = 'HTTP/1.1'
        handler.command = method
        handler.wfile = io.BytesIO()
        handler.log_request = lambda *args: None
        handler._headers_buffer = []
        if method in ('GET', 'HEAD'):
            handler._get(method == 'HEAD')
        else:
            return 501, b''
        raw = handler.wfile.getvalue()
        headers, body = raw.split(b'\r\n\r\n', 1)
        return int(headers.split(b' ', 2)[1]), body

    def test_api_and_snapshot_consistency(self):
        status, body = self.request('/api/v1/nodes?limit=1')
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data['snapshot_id'], json.loads(self.request('/api/v1/latest')[1])['snapshot']['id'])
        self.assertEqual(data['items'][0]['services'], str(2**64 - 1))
        self.assertEqual(len(json.loads(self.request('/api/v1/history')[1])), 1)

    def test_routes_and_parameters(self):
        for path in ['/api/v1/nodes?limit=0', '/api/v1/nodes?limit=1001', '/api/v1/nodes?unknown=1',
                     '/api/v1/nodes?limit=1&limit=2', '/api/v1/nodes?offset=18446744073709551616',
                     '/api/v1/history?offset=18446744073709551616']:
            self.assertEqual(self.request(path)[0], 400)
        for path in ['/store.py', '/../../db.sqlite', '/api/v1/probe']:
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request('/')[0], 200)
        self.assertEqual(self.request('/app.js', 'HEAD'), (200, b''))
        self.assertEqual(self.request('/api/v1/nodes', 'POST')[0], 501)

    def test_server_store_cannot_write(self):
        with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
            self.read_only.record_attempt({'id': 'failed', 'started_at': '2026-01-02T00:00:00Z',
                                           'finished_at': '2026-01-02T00:00:01Z', 'status': 'failed',
                                           'coverage': {}})
        self.assertEqual(self.request('//[')[0], 400)


if __name__ == '__main__':
    unittest.main()
