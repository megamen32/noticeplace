"""Exercise the installed service without provider credentials or delivery workers."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
from urllib.request import urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('release_gate', ROOT / 'scripts/check-release-contract.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


@pytest.mark.parametrize('mode', ['git', 'tree'])
def test_native_offer(tmp_path, mode):
    dest = tmp_path / 'dest'
    env = {**gate.local_environment(tmp_path), 'NOTICEPLACE_DESTDIR': str(dest),
           'NOTICEPLACE_SOURCE_MODE': mode}
    source = ROOT
    if mode == 'tree':
        source = tmp_path / 'unpacked'
        source.mkdir()
        subprocess.run(['tar', '-xf', '-', '-C', source], check=True,
                       input=subprocess.check_output(['git', 'archive', 'HEAD'], cwd=ROOT))
        (source / 'notification_center/private.py').write_text('private-sentinel')
        (source / '.env').write_text('private-sentinel')
    command = [source / 'deploy/noticeplace', 'install', '--no-start']
    subprocess.run(command, cwd=source, env=env, check=True)
    active = dest / 'opt/noticeplace'
    (active / 'live.db').write_text('private-sentinel')
    version = (active / 'VERSION').read_text().strip()
    with gate.service(active, tmp_path / 'fixture.db', env, {'fixture': {'project': 'qa'}},
                      'health', 'mcp', version, tmp_path, mode) as (base, _, _):
        with urlopen(base + '/v1/instructions', timeout=3) as response:
            info = json.load(response)
            assert info['source'] == '/source.tar.gz'
            assert info['license'] == 'AGPL-3.0-only'
        with urlopen(base + info['source'], timeout=3) as response:
            data = response.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            manifest = 'server/native.sha256'
            expected = {line.split('  ')[1] for line in (ROOT / manifest).read_text().splitlines()}
            assert {'bin/notify-center', 'deploy/noticeplace', 'VERSION', 'LICENSE',
                    'server/COPYING.API', 'notification_center/http_api.py'} <= expected
            assert set(archive.getnames()) == expected | {manifest}
            for entry in archive:
                assert entry.isfile()
                body = archive.extractfile(entry).read()
                assert body == (active / entry.name).read_bytes() == (ROOT / entry.name).read_bytes()
                assert b'private-sentinel' not in body
        print(mode, version, len(expected) + 1, gate.hashlib.sha256(data).hexdigest())
    if mode == 'tree':
        before = active.resolve()
        module = source / 'notification_center/http_api.py'
        module.unlink()
        assert subprocess.run(command, cwd=source, env=env).returncode != 0
        assert active.resolve() == before
        module.write_bytes((ROOT / 'notification_center/http_api.py').read_bytes())
        (source / 'notification_center/core.py').write_text('private-sentinel')
        assert subprocess.run(command, cwd=source, env=env).returncode != 0
        assert active.resolve() == before
