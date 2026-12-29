"""Same-origin SSO console bridge. The owner credential stays on the server."""
import http.client
from pathlib import Path
from .admin import parse_environment

ASSETS = {'index.html': 'text/html; charset=utf-8', 'sw.js': 'text/javascript',
          'manifest.webmanifest': 'application/manifest+json', '192.png': 'image/png', '512.png': 'image/png'}


def serve(handler, store, csrf):
    path = handler.path.removeprefix('/admin/push/') or 'index.html'
    status = 200
    if path in ASSETS and handler.command == 'GET':
        mime = ASSETS[path]
        data = (Path(__file__).parent / 'push' / path).read_bytes()
        if path == 'index.html':
            data = data.replace(b'__CSRF__', csrf.encode())
    elif path in ('config', 'subscriptions', 'test'):
        mime = 'application/json'
        env = parse_environment(store.primary_env)
        token = env.get('NOTIFY_PUSH_TOKEN')
        if not token:
            status, data = (200, b'{"enabled":false}') if path == 'config' else (503, b'{}')
        else:
            conn = http.client.HTTPConnection('127.0.0.1', int(env.get('NOTIFY_CENTER_PORT', '8091')), timeout=5)
            try:
                length = int(handler.headers.get('Content-Length', '0'))
                if not 0 <= length <= 8192:
                    return handler.send_error(400)
                conn.request(handler.command, '/v1/push/' + path, handler.rfile.read(length),
                             {'Authorization': 'Bearer ' + token, 'Content-Type': mime})
                response = conn.getresponse()
                status, data = response.status, response.read()
            except (OSError, ValueError, http.client.HTTPException):
                status, data = 503, b'{}'
            finally:
                conn.close()
    else:
        return handler.send_error(404)
    handler.send_response(status)
    handler.send_header('Content-Type', mime)
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Content-Length', str(len(data)))
    handler.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
    handler.end_headers()
    handler.wfile.write(data)
