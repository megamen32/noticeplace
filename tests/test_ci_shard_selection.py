"""The CI shard step selects every test file, also those named *_test.py."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_shards_select_both_naming_styles():
    workflow = (ROOT / '.github/workflows/tests.yml').read_text()
    line = re.search(r'^\s*(mapfile -t files .*)$', workflow, re.M).group(1)
    listed = subprocess.run(['bash', '-c', line + '; printf "%s\\n" "${files[@]}"'], cwd=ROOT,
                            capture_output=True, text=True, check=True, timeout=30).stdout.split()
    assert 'tests/evaluate_incident_classification_test.py' in listed
    assert 'tests/test_ci_shard_selection.py' in listed
    assert listed == sorted(listed)
