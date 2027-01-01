"""Install the direct runner's cleanup boundary before executing OpenCode.

Run in a fresh process; the runner has a heartbeat thread, so preexec_fn is
not safe. Incident fields never select writable paths or opt out.
"""
from __future__ import annotations

import ctypes as c
import errno
import json
import os
import platform
import socket
import stat
import sys
from pathlib import Path


GUARD_FAILED = 'NoticePlaceCleanupGuardFailed'
# Linux syscall numbers on the architectures supported by the direct worker.
_LANDLOCK_CREATE, _LANDLOCK_ADD, _LANDLOCK_RESTRICT = 444, 445, 446
_ABI_VERSION, _PATH_BENEATH, _NO_NEW_PRIVS = 1, 1, 38
_WRITE = 1 << 1
# Remove, rename/reparent, create, write and truncate; leave reads and exec alone.
_MUTATE = _WRITE | sum(1 << bit for bit in range(4, 15))
# The harness needs regular files, directories and symlinks, not devices or IPC.
_HARNESS = _MUTATE & ~sum(1 << bit for bit in (6, 9, 10, 11))


class _PathBeneath(c.Structure):
    _pack_ = 1
    _fields_ = [('access', c.c_uint64), ('fd', c.c_int32)]


class _ArgCmp(c.Structure):
    _fields_ = [('arg', c.c_uint), ('op', c.c_int), ('a', c.c_uint64), ('b', c.c_uint64)]


def _checked(result: int) -> int:
    if result < 0:
        error = c.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def _harness_dirs() -> list[Path]:
    dirs = []
    for kind, default in (('DATA', '.local/share'), ('CACHE', '.cache'), ('STATE', '.local/state')):
        base = Path(os.environ.get(f'XDG_{kind}_HOME', ''))
        if not base.is_absolute():
            base = Path.home() / default
        directory = base / 'opencode'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = directory.lstat()
        if (directory != directory.resolve() or not stat.S_ISDIR(st.st_mode)
                or st.st_uid != os.getuid() or st.st_mode & 0o022):
            raise OSError('OpenCode state must be in a real, worker-owned directory')
        dirs.append(directory)
    return dirs


def _restrict_socket_delegation() -> None:
    """Don't hand a local cleanup command to an unsandboxed Unix-socket daemon."""
    seccomp = c.CDLL('libseccomp.so.2')
    seccomp.seccomp_init.argtypes = [c.c_uint32]
    seccomp.seccomp_init.restype = c.c_void_p
    seccomp.seccomp_rule_add_array.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint, c.POINTER(_ArgCmp)]
    seccomp.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    seccomp.seccomp_load.argtypes = [c.c_void_p]
    seccomp.seccomp_release.argtypes = [c.c_void_p]
    ctx = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise OSError('Could not initialize the OpenCode syscall filter')
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        unix = _ArgCmp(0, 4, socket.AF_UNIX, 0)  # SCMP_CMP_EQ
        for name, arg in ((b'socket', c.pointer(unix)), (b'io_uring_setup', None)):
            # io_uring could create a socket without going through socket(2).
            nr = seccomp.seccomp_syscall_resolve_name(name)
            if nr < 0 or seccomp.seccomp_rule_add_array(ctx, deny, nr, int(arg is not None), arg) < 0:
                raise OSError('Could not install the OpenCode syscall filter')
        if seccomp.seccomp_load(ctx) < 0:
            raise OSError('Could not enforce the OpenCode syscall filter')
    finally:
        seccomp.seccomp_release(ctx)


def install() -> None:
    if sys.platform != 'linux' or platform.machine() not in ('x86_64', 'aarch64'):
        raise OSError('The OpenCode cleanup guard requires Linux x86_64 or aarch64')
    libc = c.CDLL(None, use_errno=True)
    # ABI 3 introduced TRUNCATE; the older rules would not prevent emptying a file.
    if _checked(libc.syscall(_LANDLOCK_CREATE, None, 0, _ABI_VERSION)) < 3:
        raise OSError('The OpenCode cleanup guard requires Landlock ABI 3 or newer')
    dirs = _harness_dirs()
    scratch = dirs[2] / 'noticeplace-repair-tmp'
    scratch.mkdir(mode=0o700, exist_ok=True)
    if scratch.is_symlink():
        raise OSError('OpenCode scratch must not be a symlink')
    os.environ.update(TMPDIR=str(scratch), OPENCODE_DISABLE_AUTOUPDATE='true')
    rules = _checked(libc.syscall(_LANDLOCK_CREATE, c.byref(c.c_uint64(_MUTATE)), 8, 0))
    try:
        for path, access in [(path, _HARNESS) for path in dirs] + [(Path('/dev/null'), _WRITE)]:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                rule = _PathBeneath(access, fd)
                _checked(libc.syscall(_LANDLOCK_ADD, rules, _PATH_BENEATH, c.byref(rule), 0))
            finally:
                os.close(fd)
        _checked(libc.prctl(_NO_NEW_PRIVS, 1, 0, 0, 0))
        _checked(libc.syscall(_LANDLOCK_RESTRICT, rules, 0))
    finally:
        os.close(rules)
    _restrict_socket_delegation()


def argv(args: list[str]) -> list[str]:
    return [sys.executable, '-I', str(Path(__file__).resolve()), 'opencode', *args]


def main(args: list[str]) -> int:
    try:
        install()
    except (OSError, RuntimeError):
        # A terminal local failure, not an ambiguous or retryable provider rejection.
        print(json.dumps({'type': 'error', 'error': {'name': GUARD_FAILED}}), flush=True)
        return 126
    try:
        os.execvp(args[0], args)
    except OSError:
        print(json.dumps({'type': 'error', 'error': {'name': 'OpenCodeLaunchFailed'}}), flush=True)
        return 126


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
