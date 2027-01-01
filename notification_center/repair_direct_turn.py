"""One OpenCode turn of the repair runner (`repair_direct`): start it, and read back what became of it."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import repair_direct_guard as guard

_LIMIT = re.compile(r'limit|quota|exhaust|429|rate.?limit|usage cap', re.I)



def run_result(lines: list[str], returncode: int | None) -> tuple[str, str | None]:
    """What `opencode run --format json` said: its text, or why it did not answer."""
    said = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get('type') == 'error':
            error = event.get('error') or {}
            if error.get('name') == guard.GUARD_FAILED:
                return '', _GUARD_FAILED
            data = error.get('data') or {}
            kind = error.get('type') or error.get('name')
            message = error.get('message') or data.get('message')
            status = f"{data['statusCode']} " if isinstance(data.get('statusCode'), int) else ''
            return '\n'.join(said), f"{kind}: {status}{message}"[:500]
        part = event.get('part') or {}
        if event.get('type') == 'text' and part.get('text'):
            said.append(str(part['text']))
    if returncode:
        return '\n'.join(said), f'opencode exited with {returncode}'
    return '\n'.join(said), None if said else 'no answer'


def sync_directory(path: Path) -> None:
    """Make a created, renamed or removed file name survive a power loss."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


_GUARD_FAILED = 'The local OpenCode cleanup guard could not be installed.'
_NOT_LAUNCHED = 'The turn was stopped before OpenCode was started.'
_UNCONFIRMED_TURN = 'OpenCode did not confirm the end of the turn; check the linked session before another repair.'


def transcript_result(path: Path, returncode: int | None = None) -> tuple[str, str | None]:
    try:
        lines = path.read_text(errors='replace').splitlines()
    except FileNotFoundError:
        lines = []
    # The complete JSON `step_finish` event is durable local readback after a runner crash.
    # A partial transcript is not evidence that the repair failed or safe to send again.
    terminal = None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if kind == 'step_start':
            terminal = None
        elif kind == 'error':
            terminal = 'error'
        elif kind == 'step_finish' and (event.get('part') or {}).get('reason') == 'stop':
            terminal = 'stop'
    if terminal is None:
        return '', _UNCONFIRMED_TURN
    return run_result(lines, returncode if terminal == 'error' else None)


def _readback(config, session: str, marker: str) -> tuple[str, str | None]:
    """Read the exact turn from the harness, not merely the last answer in this session."""
    try:
        proc = subprocess.run(guard.argv(['session', 'export', session]), cwd=config['workdir'], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True)
        export = json.loads(proc.stdout)
        if export['info']['id'] != session:
            return '', _UNCONFIRMED_TURN
        parents = set()
        result = ('', _UNCONFIRMED_TURN)
        for msg in export['messages']:
            info, parts = msg['info'], msg['parts']
            if info['role'] == 'user':
                if any(p.get('type') == 'text' and str(p.get('text', '')).rstrip().endswith('\n' + marker)
                       for p in parts):
                    parents.add(info['id'])
                continue
            if info['role'] != 'assistant' or info.get('parentID') not in parents:
                continue
            if info.get('error'):
                result = ('', 'OpenCode reported a failed or cancelled turn')
            elif info.get('finish') == 'stop' and (info.get('time') or {}).get('completed'):
                text = '\n'.join(str(p['text']) for p in parts if p.get('type') == 'text' and p.get('text'))
                result = (text, None) if text else ('', 'OpenCode finished without an answer')
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return '', _UNCONFIRMED_TURN


def _rejected_before_work(path: Path, error: str) -> bool:
    """Only explicit provider rejection before any assistant output or tool work."""
    if not (_LIMIT.search(error) or re.search(r'no.route|model (?:unavailable|not found)|ModelNotFound|refus|unauthorized|forbidden|ProviderAuthError',
                                              error, re.I)):
        return False
    rejected = False
    try:
        with path.open(errors='replace') as handle:
            for line in handle:
                event = json.loads(line)
                if (event.get('type') in ('text', 'tool_use', 'tool-use')
                        or (event.get('type') == 'step_finish'
                            and (event.get('part') or {}).get('reason') == 'tool-calls')):
                    return False
                rejected |= event.get('type') == 'error'
    except (OSError, ValueError, AttributeError):
        return False
    return rejected


def run_opencode(config, session: str, model: str, prompt: str, kill: list[threading.Event]) -> tuple[str, str | None]:
    """One turn; write JSON directly to disk so a restarted runner can read back its result."""
    if any(event.is_set() for event in kill):
        return '', _NOT_LAUNCHED
    argv = guard.argv(['run', '--format', 'json', '--session', session, '-m', model, prompt])
    path = config['_transcript']
    try:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as output:
            sync_directory(path.parent)  # from here on recovery must assume the turn may have been submitted
            if any(event.is_set() for event in kill):
                # The lease expired during disk preparation; Popen has not been called.
                path.unlink()
                sync_directory(path.parent)
                return '', _NOT_LAUNCHED
            proc = subprocess.Popen(argv, cwd=config['workdir'], stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.DEVNULL,
                                    start_new_session=True, pass_fds=(config['_lock_fd'],))
    except OSError as error:
        return '', f'opencode could not start: {error}'
    interrupted = False
    try:
        deadline = time.monotonic() + config['max_seconds']
        while proc.poll() is None and not any(event.is_set() for event in kill) and time.monotonic() < deadline:
            time.sleep(0.25)
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        if interrupted or proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        # The file belongs to this turn. Sync it before committing/deleting its state.
        with path.open('rb') as output:
            os.fsync(output.fileno())
    return transcript_result(path, proc.returncode)
