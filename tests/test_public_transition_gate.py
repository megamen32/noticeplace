"""The maintenance gate never treats unknown evidence as authority."""
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "bin/noticeplace-transition-gate"


def test_unverified_worker_exclusion_blocks_transition():
    result = subprocess.run([sys.executable, str(GATE)], input="{}", text=True,
                            capture_output=True, timeout=5)
    assert result.returncode != 0
    body = json.loads(result.stdout)
    assert body["decision"] == "blocked"
    assert "writer_exclusion_unverified" in body["reasons"]
    assert "unknown_deliveries_preserved" in body["reasons"]
