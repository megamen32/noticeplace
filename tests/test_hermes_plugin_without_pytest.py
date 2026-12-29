"""The Hermes plugin tests load under plain unittest and run the local checks without Hermes."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = r'''
import json, sys, unittest
sys.modules['pytest'] = None  # as if pytest were not installed
sys.path.insert(0, 'tests')
suite = unittest.defaultTestLoader.loadTestsFromName('test_noticeplace_plugin_hermes')
passed = []
class Result(unittest.TestResult):
    def addSuccess(self, test):
        passed.append(test._testMethodName)
result = Result()
suite.run(result)
print(json.dumps(dict(errors=[str(e[1])[:300] for e in result.errors + result.failures], passed=sorted(passed))))
'''


def test_local_checks_run_without_pytest_and_without_hermes(tmp_path):
    env = dict(os.environ, NOTICEPLACE_HERMES_SOURCE=str(tmp_path / 'absent'))
    out = subprocess.run([sys.executable, '-c', PROBE], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=60)
    report = json.loads(out.stdout.strip().splitlines()[-1])
    assert report == dict(errors=[], passed=['test_native_projections_preserve_shared_http_auth_and_skill',
                                             'test_package_validator']), out.stderr
