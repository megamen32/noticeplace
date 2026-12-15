"""Passive rollout tick must never contact a store or launch a writer."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'bin/noticeplace-api-rollout'


def test_passive_tick_defers_without_database_or_peer_requirements(tmp_path):
    db = tmp_path / 'unused.sqlite'
    env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path),
           'NOTICEPLACE_ROLLOUT_ROLE': 'passive', 'NOTIFY_CENTER_DB': f'mesh:{tmp_path}/absent.sock'}
    result = subprocess.run([sys.executable, str(SCRIPT), 'tick'], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'state': 'deferred', 'reason': 'passive', 'updated': False}
    assert not db.exists()


def test_unknown_role_fails_closed(tmp_path):
    env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'NOTICEPLACE_ROLLOUT_ROLE': 'typo'}
    result = subprocess.run([sys.executable, str(SCRIPT), 'tick'], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode != 0
    assert 'NOTICEPLACE_ROLLOUT_ROLE' in result.stderr
