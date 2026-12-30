"""The Telegram mini app: one incident on a page, opened from its message without a password.

Telegram signs who opened the page with the bot's own token; only the owner's accounts are let in.
Herder is opened by its link and keeps its own sign-in.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

from .health_workflow import sanitize_bounded_text
from .incident_card import session_url
from .incident_story import clip, headline, story

MAX_AGE = 86400
INCIDENT = re.compile(r'inc_[0-9a-f]{32}')
CLOSED = ('resolved', 'discarded', 'closed_silent')
URL = 'https://notify.bezrabotnyi.com/mini/'
PAGE = Path(__file__).with_name('mini') / 'index.html'
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors https://web.telegram.org")


def signed_user(init_data: str, bot_token: str, now: float, max_age: float = MAX_AGE) -> str | None:
    """The Telegram user id whose signature this is, or None (core.telegram.org/bots/webapps#validating-data)."""
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        fields = dict(pairs)
        given = fields.pop('hash')
        if not bot_token or len(fields) + 1 != len(pairs):
            return None
        key = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
        text = '\n'.join(f'{name}={fields[name]}' for name in sorted(fields))
        if not hmac.compare_digest(hmac.new(key, text.encode(), hashlib.sha256).hexdigest().encode(), given.encode()):
            return None
        if not -300 <= now - int(fields['auth_date']) <= max_age:
            return None
        return str(int(json.loads(fields['user'])['id']))
    except (KeyError, TypeError, ValueError):
        return None


def view(payload: Mapping[str, Any], plans: list[Mapping[str, Any]], selection: Mapping[str, Any] | None,
         question: str, now: float) -> dict[str, Any]:
    """Pure: what the page shows of one incident."""
    incident = payload['incident']
    over = incident.get('state') in CLOSED
    chosen = str((selection or {}).get('plan_id') or '')
    options = [{'id': str(p['plan_id']), 'title': str(p.get('title') or ''), 'chosen': str(p['plan_id']) == chosen}
               for p in plans if p.get('plan_id')]
    asks = bool(options) and not over and not chosen
    session = payload.get('ai_session') or payload.get('health_session') or {}
    return {
        'id': incident['id'], 'over': over, 'title': sanitize_bounded_text(incident.get('title'), 500),
        'state': headline(incident, now, asks=asks, working=bool(session_url(session)) and not asks,
                          phase=(payload.get('health_outcome') or {}).get('status') == 'phase_changed'),
        'details': clip(sanitize_bounded_text(incident.get('body'), 4000), 1500),
        'question': clip(sanitize_bounded_text(question, 4000), 2000) if options else '',
        'options': options if asks else [o for o in options if o['chosen']], 'asks': asks,
        'story': story(payload.get('story') or [], now), 'session': session_url(session),
    }


def allowed_users(env: Mapping[str, str]) -> set[str]:
    listed = env.get('TELEGRAM_CALLBACK_ALLOWED_USER_IDS') or env.get('TELEGRAM_CHAT_ID') or ''
    return {part.strip() for part in listed.split(',') if part.strip().isdigit()}


def link(incident_id: str) -> str:
    """The page of this incident, opened inside Telegram by a message button."""
    return f'{URL}?id={incident_id}' if INCIDENT.fullmatch(incident_id) else ''


def private_only(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Pure: Telegram refuses a mini app button outside a private chat, so a group message goes without it."""
    chat = str(fields.get('chat_id') or '')
    markup = fields.get('reply_markup')
    if not markup or (chat.isdigit() and int(chat)) or 'web_app' not in str(markup):
        return dict(fields)
    keyboard = json.loads(markup)
    rows = [[b for b in row if 'web_app' not in b] for row in keyboard.get('inline_keyboard') or []]
    return {**fields, 'reply_markup': json.dumps({**keyboard, 'inline_keyboard': [r for r in rows if r]}, ensure_ascii=False)}


def _incident(center: Any, incident_id: str, now: float) -> dict[str, Any]:
    payload = center.incident_card_payload(incident_id)
    latest = center.latest_health_event(incident_id, 'health.plans_attached')
    return view(payload, center.latest_health_plans(incident_id), center.latest_health_selection(incident_id),
                str(((latest or {}).get('payload') or {}).get('summary') or ''), now)


def _open(center: Any, now: float) -> list[dict[str, Any]]:
    with center._lock:
        rows = center._connection.execute(
            "SELECT * FROM incidents WHERE state IN ('open','acknowledged','snoozed') "
            "AND severity IN ('critical','emergency') ORDER BY created_at DESC LIMIT 30").fetchall()
    return [{'id': row['id'], 'title': sanitize_bounded_text(row['title'], 200), 'state': headline(dict(row), now)}
            for row in rows]


def answer(center: Any, authorization: str, body: Mapping[str, Any], env: Mapping[str, str] = os.environ,
           now: float | None = None) -> tuple[int, dict[str, Any]]:
    """One request of the page: a list, an incident, or the owner's choice in it."""
    now = time.time() if now is None else now
    user = signed_user(authorization.removeprefix('tma '), env.get('TELEGRAM_BOT_TOKEN', ''), now)
    if user is None:
        return 401, {'error': 'unsigned'}
    if user not in allowed_users(env):
        return 403, {'error': 'not_owner'}
    incident_id = str(body.get('id') or '')
    if not incident_id:
        return 200, {'incidents': _open(center, now)}
    if not INCIDENT.fullmatch(incident_id) or center.get_incident(incident_id) is None:
        return 404, {'error': 'unknown_incident'}
    if body.get('choose'):
        from .core import ValidationError
        plan = str(body['choose'])
        try:
            center.record_health_plan_selection(incident_id, plan, f'telegram:{user}', f'{incident_id}:health.plan:{plan}',
                                                trusted=True)
        except ValidationError:
            return 409, {'error': 'too_late', 'incident': _incident(center, incident_id, now)}
        center.queue_incident_card_refresh(incident_id)
    return 200, {'incident': _incident(center, incident_id, now)}
