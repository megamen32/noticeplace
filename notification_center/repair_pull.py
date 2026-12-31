"""Pure decisions for the pulled repair worker API.

Notice Place keeps the queue of agent jobs. One outside worker (Agent Herder)
claims a job, keeps its lease alive and reports the outcome. Nothing here
reads the database or the clock: callers pass rows and times in.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from .incident_story import clip
from .repair_loop import LOOP_SECONDS

DIAGNOSIS = 'gptadmin.agent:health-diagnosis'
REMEDIATION = 'gptadmin.agent:health-remediation'
CHANNELS = (DIAGNOSIS, REMEDIATION)
ROUTE_ID = 'noticeplace-repair-pull'
OUTCOMES = ('done', 'not_done', 'needs_owner', 'off_watch')
LEASE_DEFAULT, LEASE_MIN, LEASE_MAX = 600, 60, 3600
MAX_OPTIONS = 4

_KEY = re.compile(r'[A-Za-z0-9._:-]{1,128}')
_OPTION_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}')
_HARNESS = re.compile(r'[a-z][a-z0-9._:@-]{0,63}')
_SESSION = re.compile(r'[A-Za-z0-9._:-]{1,128}')


class Invalid(ValueError):
    """The request body breaks the contract; the HTTP edge answers 400."""


def _text(value: Any, limit: int) -> str:
    text = ' '.join(str(value or '').split())
    return clip(text, limit)


def request_key(body: Mapping[str, Any]) -> str:
    key = body.get('request_key')
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise Invalid('request_key must be 1-128 letters, digits or ._:-')
    return key


def lease_seconds(body: Mapping[str, Any]) -> int:
    value = body.get('lease_seconds', LEASE_DEFAULT)
    if isinstance(value, bool) or not isinstance(value, int) or not LEASE_MIN <= value <= LEASE_MAX:
        raise Invalid(f'lease_seconds must be an integer between {LEASE_MIN} and {LEASE_MAX}')
    return value


CRITICAL = ('critical', 'emergency')  # only these go to the reserve runner when nobody claimed them
# Leave headroom for the gap from the first delivery's creation to this job's due_at.
# claim_allowed still enforces the real per-incident/channel deadline.
WAIT_DEFAULT, WAIT_MIN, WAIT_MAX = 300, 60, LOOP_SECONDS // 2


def waited_seconds(body: Mapping[str, Any]) -> int:
    """How long a critical job sat unclaimed before another worker may take it."""
    value = body.get('waited_seconds', WAIT_DEFAULT)
    if isinstance(value, bool) or not isinstance(value, int) or not WAIT_MIN <= value <= WAIT_MAX:
        raise Invalid(f'waited_seconds must be an integer between {WAIT_MIN} and {WAIT_MAX}')
    return value


def session(value: Any) -> dict[str, str] | None:
    """A native session link: harness, id and the public HTTPS base of the UI."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise Invalid('session must be an object')
    harness, ident, base = (str(value.get(k) or '') for k in ('harness', 'id', 'base_url'))
    if not _HARNESS.fullmatch(harness) or not _SESSION.fullmatch(ident):
        raise Invalid('session needs a harness and an id')
    if not base.startswith('https://') or len(base) > 256:
        raise Invalid('session base_url must be HTTPS')
    return {'harness': harness, 'id': ident, 'base_url': base.rstrip('/')}


def report(body: Mapping[str, Any]) -> dict[str, Any]:
    outcome = body.get('outcome')
    if outcome not in OUTCOMES:
        raise Invalid('outcome must be done, not_done, needs_owner or off_watch')
    summary = _text(body.get('summary'), 900)
    if not summary:
        raise Invalid('summary is required')
    raw = body.get('options') or []
    if not isinstance(raw, list) or len(raw) > MAX_OPTIONS:
        raise Invalid(f'options must be a list of at most {MAX_OPTIONS}')
    options = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise Invalid('each option is an object with id and title')
        ident, title = str(item.get('id') or ''), _text(item.get('title'), 180)
        if not _OPTION_ID.fullmatch(ident) or not title:
            raise Invalid('option id must be a short lowercase slug and title is required')
        option = {'id': ident, 'title': title}
        if 'off_watch' in item:
            if type(item['off_watch']) is not bool:
                raise Invalid('option off_watch must be boolean')
            option['off_watch'] = item['off_watch']
        options.append(option)
    if len({o['id'] for o in options}) != len(options):
        raise Invalid('option ids must be unique')
    covers_all = body.get('covers_all', False)
    if type(covers_all) is not bool:
        raise Invalid('covers_all must be boolean')
    return {'outcome': outcome, 'summary': summary, 'options': options, 'covers_all': covers_all,
            'session': session(body.get('session'))}


def kind(channel: str, delivery_key: str) -> str:
    if channel == REMEDIATION:
        return 'repair'
    return 'continuation' if ':source-check:' in delivery_key else 'diagnosis'


def report_effect(job_kind: str, parsed: Mapping[str, Any]) -> str:
    """What one report does to the incident.

    plans   - attach the options for the owner to choose (diagnosis only);
    finish  - the work is done: ask the source for its own check;
    stop    - the repair did not finish: tell the owner with the options.
    'done' never resolves the incident; only the source check does.
    """
    outcome, options = parsed['outcome'], parsed['options']
    if outcome == 'off_watch':
        if job_kind != 'repair':
            raise Invalid('off_watch is only valid for a repair job')
        return 'off_watch'
    if job_kind == 'diagnosis' and options and outcome != 'not_done':
        return 'plans'
    if outcome == 'done':
        return 'finish'
    return 'stop'


def plan_allows_off_watch(options: list[Mapping[str, Any]], plan_id: str) -> bool:
    return any(option.get('id') == plan_id and option.get('off_watch') is True for option in options)


def expiry(lease: Mapping[str, Any], now: float) -> str | None:
    """An expired lease returns to the queue once, and only when no session started.

    A linked session means work may be running: the outcome is unknown and
    Notice Place never starts a second repair by itself.
    """
    if lease['lease_until'] > now:
        return None
    if lease['expiries'] == 0 and not lease['session_json']:
        return 'requeue'
    return 'did_not_finish'


def incident_facts(incident: Mapping[str, Any]) -> dict[str, Any]:
    keys = ('id', 'project', 'title', 'severity', 'state', 'event_type', 'source_id', 'host_id', 'created_at')
    facts = {k: incident.get(k) for k in keys if incident.get(k) is not None}
    facts['body'] = _text(incident.get('body'), 2000)
    return facts


def prompt(job_kind: str, facts: Mapping[str, Any], *, plan: Mapping[str, Any] | None = None,
           diagnosis: Mapping[str, Any] | None = None, continuation: Mapping[str, Any] | None = None) -> str:
    head = (f"Incident in project {facts.get('project')}: {facts.get('title')}\n"
            f"Severity: {facts.get('severity')}. Source: {facts.get('source_id', '-')} on {facts.get('host_id', '-')}.\n"
            f"Details: {facts.get('body') or '-'}\n")
    tail = ('\nWrite explanations for the owner in Russian. Heartbeat while you work and finish with one report: '
            'done, not_done or needs_owner, a short summary and up to four options. '
            '"done" does not close the incident; the source check does.')
    if job_kind == 'repair':
        known = f"\nPrevious diagnosis: {diagnosis.get('summary')}" if diagnosis else ''
        return (head + known + f"\nThe owner chose the plan: {plan.get('title')} ({plan.get('id')}). "
                "Carry out only this plan." + tail)
    if job_kind == 'continuation':
        evidence = '; '.join(str(e) for e in (continuation or {}).get('evidence_refs', []))
        return (head + f"\nYour previous repair finished, but the source check still fails: {evidence or 'unknown'}. "
                "Continue in the same session and fix the cause." + tail)
    return (head + "\nInvestigate the cause and repair it. Never ask the owner about a step that can be undone: do it "
            "and report done. Report options only for deletion, spending, a key change, a message to people, "
            "stopping a shared service or ending the monitoring." + tail)

DID_NOT_FINISH = 'Ремонт не завершился: исполнитель перестал отвечать. Повторный запуск не выполнялся.'
