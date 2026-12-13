"""Run on stdin inside the built API image with --network none."""
import io
import json
from pathlib import Path
import runpy
import tarfile
import threading
from http.server import ThreadingHTTPServer
from urllib.request import urlopen


api = runpy.run_path('bin/noticeplace-api')
center = api['NotificationCenter']('/tmp/isolated.db', {})
handler = api['api_handler'](center, 'fixture-health')
with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        origin = f'http://127.0.0.1:{server.server_port}'
        with urlopen(origin + '/v1/instructions', timeout=5) as response:
            assert '</source.tar.gz>' in response.headers['Link']
            info = json.load(response)
            assert info['schema'] == 'noticeplace.instructions.v1'
            assert info['source'] == '/source.tar.gz'
        with urlopen(origin + info['source'], timeout=5) as response:
            data = response.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            names = archive.getnames()
            assert len(names) == len(set(names))
            expected = {'VERSION', 'LICENSE', 'bin/noticeplace-api', 'server/COPYING.API',
                        'deploy/container/Dockerfile', 'deploy/container/healthcheck.py',
                        'deploy/container/README.md', 'deploy/container/compose.yaml'}
            for folder in ('notification_center', 'mcp'):
                expected.update(str(p) for p in Path(folder).glob('*.py'))
            assert set(names) == expected, set(names) ^ expected
            for entry in archive:
                assert entry.isfile() and 'private' not in entry.name
                assert archive.extractfile(entry).read() == Path(entry.name).read_bytes()
            assert 'MIT License' in Path('LICENSE').read_text()
            assert 'GNU AFFERO GENERAL PUBLIC LICENSE' in Path('server/COPYING.API').read_text()
            print('PASS: HTTP source matches', len(names), 'installed files')
    finally:
        server.shutdown()
        thread.join()
