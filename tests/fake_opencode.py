"""A stand-in for `opencode run --format json`, for tests and the drill.

It logs every turn to $FAKE_OPENCODE_LOG, runs $FAKE_OPENCODE_RUN (a shell command: the "repair"),
fails like a model out of room when the model matches $FAKE_OPENCODE_FAIL, and otherwise
answers with the text of $FAKE_OPENCODE_ANSWER as the real `opencode run --format json` does.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_ANSWER = '{"outcome": "done", "summary": "Исправил, проверил.", "options": []}'


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:2] == ['session', 'export']:
        receipt = os.environ.get('FAKE_OPENCODE_EXPORT')
        if not receipt or not Path(receipt).is_file():
            return 1
        print(Path(receipt).read_text(), end='')
        return 0
    assert argv[:3] == ['run', '--format', 'json'], argv
    session, model, prompt = argv[argv.index('--session') + 1], argv[argv.index('-m') + 1], argv[-1]
    log = os.environ.get('FAKE_OPENCODE_LOG')
    if log:
        with open(log, 'a') as handle:
            handle.write(json.dumps({'session': session, 'model': model, 'prompt': prompt, 'at': time.time()}) + '\n')
    if os.environ.get('FAKE_OPENCODE_RUN'):
        subprocess.run(['bash', '-c', os.environ['FAKE_OPENCODE_RUN']], check=False)
    if os.environ.get('FAKE_OPENCODE_SLEEP'):
        time.sleep(float(os.environ['FAKE_OPENCODE_SLEEP']))
    print(json.dumps({'type': 'step_start', 'sessionID': session, 'part': {'type': 'step-start'}}), flush=True)
    if os.environ.get('FAKE_OPENCODE_FAIL') and re.search(os.environ['FAKE_OPENCODE_FAIL'], model):
        print(json.dumps({'type': 'error', 'sessionID': session, 'error': {
            'type': 'provider.no-route', 'message': os.environ.get('FAKE_OPENCODE_ERROR', 'Model unavailable')}}), flush=True)
        return 1
    print(json.dumps({'type': 'text', 'sessionID': session, 'part': {
        'type': 'text', 'text': os.environ.get('FAKE_OPENCODE_ANSWER', DEFAULT_ANSWER)}}), flush=True)
    print(json.dumps({'type': 'step_finish', 'sessionID': session, 'part': {'type': 'step-finish', 'reason': 'stop'}}), flush=True)
    return 0


def install(bin_dir: Path) -> Path:
    """Write the `opencode` shim into bin_dir (the caller puts bin_dir first on PATH)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / 'opencode'
    shim.write_text(f'#!/bin/sh\nexec python3 {Path(__file__).resolve()} "$@"\n')
    shim.chmod(0o755)
    return shim


if __name__ == '__main__':
    raise SystemExit(main())
