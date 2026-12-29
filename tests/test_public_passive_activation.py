"""A staged passive release must be activated without touching the old store."""
import os
from pathlib import Path
import subprocess
import fcntl

ROOT = Path(__file__).resolve().parents[1]


def test_staged_passive_activation_preserves_existing_store(tmp_path):
    root = tmp_path / 'root'
    env = {**os.environ, 'NOTICEPLACE_DESTDIR': str(root), 'NOTICEPLACE_SOURCE_MODE': 'tree'}
    cmd = [str(ROOT / 'deploy/noticeplace')]
    subprocess.run(cmd + ['install', '--no-start'], cwd=ROOT, env=env, check=True, capture_output=True)
    original = os.readlink(root / 'opt/noticeplace')
    store = root / 'var/lib/noticeplace-mesh/legacy-data'
    store.parent.mkdir(parents=True)
    store.write_bytes(b'synthetic-dqlite-bytes')
    updater_link = root / 'opt/noticeplace-api-rollout'
    updater_link.symlink_to('/prior/updater')
    dropin = root / 'etc/systemd/system/noticeplace-api-rollout.service.d/99-passive.conf'
    dropin.parent.mkdir(parents=True)
    dropin.write_bytes(b'prior updater configuration\n')
    unit_path = root / 'etc/systemd/system/noticeplace-passive-api.service'
    unit_path.write_bytes(b'prior passive unit\n')
    stage = subprocess.run(cmd + ['stage'], cwd=ROOT, env=env, check=True, capture_output=True, text=True)
    staged = stage.stdout.split('Staged candidate: ', 1)[1].split(' (', 1)[0]
    result = subprocess.run(cmd + ['passive-activate', '--no-start'], cwd=ROOT,
                            env={**env, 'NOTICEPLACE_EXPECTED_RELEASE': original,
                                 'NOTICEPLACE_STAGED_RELEASE': staged}, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert os.readlink(root / 'opt/noticeplace') == staged
    assert store.read_bytes() == b'synthetic-dqlite-bytes'
    unit = (root / 'etc/systemd/system/noticeplace-passive-api.service').read_text()
    assert 'Environment=NOTIFY_CENTER_ROLE=passive' in unit
    assert 'Environment=NOTIFY_CENTER_HOST=127.0.0.1' in unit
    updater = (root / 'etc/systemd/system/noticeplace-api-rollout.service.d/99-passive.conf').read_text()
    assert 'Environment=NOTICEPLACE_ROLLOUT_ROLE=passive' in updater
    subprocess.run(cmd + ['passive-rollback', '--no-start'], cwd=ROOT, env=env, check=True, capture_output=True)
    assert os.readlink(root / 'opt/noticeplace') == original
    assert store.read_bytes() == b'synthetic-dqlite-bytes'
    assert os.readlink(updater_link) == '/prior/updater'
    assert dropin.read_bytes() == b'prior updater configuration\n'
    assert unit_path.read_bytes() == b'prior passive unit\n'


def test_activation_respects_tick_lock_and_cas(tmp_path):
    root = tmp_path / 'root'
    env = {**os.environ, 'NOTICEPLACE_DESTDIR': str(root), 'NOTICEPLACE_SOURCE_MODE': 'tree'}
    cmd = [str(ROOT / 'deploy/noticeplace')]
    subprocess.run(cmd + ['install', '--no-start'], cwd=ROOT, env=env, check=True, capture_output=True)
    original = os.readlink(root / 'opt/noticeplace')
    stage = subprocess.run(cmd + ['stage'], cwd=ROOT, env=env, check=True, capture_output=True, text=True)
    staged = stage.stdout.split('Staged candidate: ', 1)[1].split(' (', 1)[0]
    env.update(NOTICEPLACE_EXPECTED_RELEASE=original, NOTICEPLACE_STAGED_RELEASE=staged)
    lock = root / 'var/lib/noticeplace-api-rollout/tick.lock'
    lock.parent.mkdir(parents=True)
    with lock.open('w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        result = subprocess.run(cmd + ['passive-activate', '--no-start'], cwd=ROOT, env=env, capture_output=True)
        assert result.returncode != 0
        assert os.readlink(root / 'opt/noticeplace') == original
    env['NOTICEPLACE_EXPECTED_RELEASE'] = '/unexpected'
    result = subprocess.run(cmd + ['passive-activate', '--no-start'], cwd=ROOT, env=env, capture_output=True)
    assert result.returncode != 0
    assert os.readlink(root / 'opt/noticeplace') == original


def test_rollback_recovers_partially_restored_release(tmp_path):
    root = tmp_path / 'root'
    env = {**os.environ, 'NOTICEPLACE_DESTDIR': str(root), 'NOTICEPLACE_SOURCE_MODE': 'tree'}
    cmd = [str(ROOT / 'deploy/noticeplace')]
    subprocess.run(cmd + ['install', '--no-start'], cwd=ROOT, env=env, check=True, capture_output=True)
    link = root / 'opt/noticeplace'
    original = os.readlink(link)
    stage = subprocess.run(cmd + ['stage'], cwd=ROOT, env=env, check=True, capture_output=True, text=True)
    staged = stage.stdout.split('Staged candidate: ', 1)[1].split(' (', 1)[0]
    env.update(NOTICEPLACE_EXPECTED_RELEASE=original, NOTICEPLACE_STAGED_RELEASE=staged)
    subprocess.run(cmd + ['passive-activate', '--no-start'], cwd=ROOT, env=env, check=True, capture_output=True)
    link.unlink()
    result = subprocess.run(cmd + ['passive-rollback', '--no-start'], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert os.readlink(link) == original
    assert not (root / 'var/lib/noticeplace-deploy/passive-backup').exists()
