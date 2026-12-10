"""Local, read-only HTTP interface for an existing BTGnodes SQLite store."""
import argparse
import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .store import Store

STATIC = Path(__file__).parent / 'static'
ASSETS = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css',
          '/world.geojson': 'world.geojson'}


def handler_for(store):
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self._get(True)

        def do_GET(self):
            self._get(False)

        def _send(self, status, body, content_type, head):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _get(self, head):
            try:
                request = urlsplit(self.path)
                if request.scheme or request.netloc or request.fragment:
                    raise ValueError('expected a local request path')
            except ValueError:
                return self._send(400, b'Invalid request path', 'text/plain; charset=utf-8', head)
            if request.path in ASSETS:
                path = STATIC / ASSETS[request.path]
                if path.is_file() and not request.query:
                    return self._send(200, path.read_bytes(), mimetypes.guess_type(path.name)[0] or 'application/octet-stream', head)
                return self._send(404, b'Not found', 'text/plain; charset=utf-8', head)
            allowed = {'/api/v1/latest': set(), '/api/v1/nodes': {'search', 'transport', 'country', 'asn', 'limit', 'offset'},
                       '/api/v1/history': {'limit', 'offset'}}
            if request.path not in allowed:
                return self._send(404, b'Not found', 'text/plain; charset=utf-8', head)
            try:
                query = parse_qs(request.query, keep_blank_values=True, strict_parsing=True,
                                 max_num_fields=12) if request.query else {}
                if set(query) - allowed[request.path] or any(len(v) != 1 for v in query.values()):
                    raise ValueError('unknown or repeated parameter')
                params = {k: v[0] for k, v in query.items()}
                if any(len(v) > 200 for v in params.values()):
                    raise ValueError('parameter too long')
                for key in ('limit', 'offset'):
                    if key in params:
                        if not params[key].isascii() or not params[key].isdigit():
                            raise ValueError('invalid pagination')
                        params[key] = int(params[key])
                if request.path.endswith('/latest'):
                    data = store.latest()
                elif request.path.endswith('/history'):
                    data = store.history(**params)
                else:
                    data = store.current_nodes(**params)
                    for row in data['items']:
                        if row['services'] is not None:
                            row['services'] = str(row['services'])
                body = json.dumps(data, ensure_ascii=True, allow_nan=False).encode('utf-8')
                self._send(200, body, 'application/json; charset=utf-8', head)
            except ValueError as exc:
                self._send(400, json.dumps({'error': str(exc)}).encode(), 'application/json; charset=utf-8', head)
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', help='existing SQLite read-model path')
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    if not Path(args.database).is_file():
        parser.error('database does not exist')
    server = ThreadingHTTPServer(('127.0.0.1', args.port), handler_for(Store(args.database, read_only=True)))
    print(f'Listening on http://127.0.0.1:{server.server_port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
