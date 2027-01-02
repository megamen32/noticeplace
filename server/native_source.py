# SPDX-License-Identifier: AGPL-3.0-only
"""Build the native source offer from reviewed inputs only (2026-12-13)."""
import gzip
import hashlib
import io
from pathlib import Path
import sys
import tarfile

MANIFEST = 'server/native.sha256'
MODULES = '''__init__ admin admin_http agentcall_phone android_phone
api_rollout audit_retention consumer_lifecycle consumer_onboarding core delivery_retry exmanager_notice_transport fenced_call_client
gptadmin_agent gptadmin_phone health_workflow herder_action_owner
herder_human_completion historical_discard history_compaction http_api human_request_original
human_request_progress incident_call_chain call_outcomes incident_card incident_story incident_classifier incident_lifecycle source_silence repair_loop
off_watch repair_batch repair_pull repair_pull_http repair_pull_store repair_native_start
herder_bans herder_bans_store
incident_model_policy incident_session_policy incident_skills open_incidents instructions weekly_digest
landing mini_app maintenance_clock maintenance_expiry mesh_core mesh_store notification_mute_policy phone_line reconciliation_policy
operator_consumer_policy operator_instructions prelaunch_receipt progress_receipts question_phone retention runtime_lease
selected_card source_context source_gate startup_watermark task_decision_service task_decision_view task_decisions
telegram_cleanup telegram_format telegram_interactions voice_recipient watchdog web_push push_console'''.split()
INPUTS = (
    'notification_center/mini/index.html',
    *(f'notification_center/push/{name}' for name in ('index.html', 'sw.js', 'manifest.webmanifest', '192.png', '512.png')),
    'VERSION', 'LICENSE', 'server/COPYING.API', 'server/native_source.py',
    'bin/noticeplace-runtime', 'deploy/container/Dockerfile.runtime', 'deploy/container/requirements-web-push.txt',
    'deploy/container/README.runtime.md', 'deploy/container/runtime_healthcheck.py',
    'bin/notify-center', 'bin/notify-center-admin', 'bin/notify-center-admin-apply', 'bin/noticeplace-queue-preflight', 'bin/noticeplace-legacy-queue-hold',
    'bin/noticeplace-api-rollout', 'scripts/sync-health-callback-tokens.py',
    'deploy/noticeplace', 'deploy/README.md', 'deploy/notification-center.service',
    'deploy/notification-center-admin.service', 'deploy/notification-center-admin-apply@.service',
    'deploy/notification-center.env.example', 'deploy/notification-center-admin.env.example',
    'deploy/notification-center-telegram-route.conf', 'deploy/notification-center-severity-policy.conf',
    'deploy/notification-center-telegram-routes.env', 'deploy/noticeplace-api-rollout.service',
    'deploy/noticeplace-api-rollout.timer', 'mcp/__init__.py', 'mcp/notify_mcp.py', 'mcp/ask_human_mcp.py',
    *(f'notification_center/{module}.py' for module in MODULES),
)


def manifest(files):
    return ''.join(f'{hashlib.sha256(data).hexdigest()}  {name}\n'
                   for name, data in sorted(files.items())).encode()


def archive(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as bundle:
        for name, data in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.mode = 0o755 if name.startswith('bin/') or name == 'deploy/noticeplace' else 0o644
            member.size = len(data)
            bundle.addfile(member, io.BytesIO(data))
    return gzip.compress(buffer.getvalue(), mtime=0)


def read_input(root, name):
    path = root / name
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f'not a regular release input: {name}')
    return path.read_bytes()


def checked_inputs(root):
    files = {name: read_input(root, name) for name in INPUTS}
    expected = read_input(root, MANIFEST)
    if manifest(files) != expected:
        raise ValueError('native release inputs do not match the reviewed manifest')
    return {**files, MANIFEST: expected}


def verified_source(root):
    files = checked_inputs(root)
    if not (root / '.noticeplace-release').exists():
        return archive(files)
    data = read_input(root, 'source.tar.gz')
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as bundle:
        if bundle.getnames() != sorted(files):
            raise ValueError('unexpected source archive members')
        for member in bundle:
            if not member.isfile() or bundle.extractfile(member).read() != files[member.name]:
                raise ValueError('source archive differs from installed application')
    return data


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    if sys.argv[1:] == ['--refresh']:
        (root / MANIFEST).write_bytes(manifest({name: read_input(root, name) for name in INPUTS}))
    elif not sys.argv[1:]:
        data = archive(checked_inputs(root))
        with (root / 'source.tar.gz').open('xb') as output:
            output.write(data)
    else:
        raise SystemExit('usage: native_source.py [--refresh]')
