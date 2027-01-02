"""One Russian incident projection and one keyboard for every delivery phase."""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.parse
from typing import Any, Mapping

from .health_workflow import sanitize_bounded_text
from .human_request_original import truncate_utf16
from .incident_story import HEADING, clip, headline, story
from .off_watch import NOTE, is_off_watch

CARD_SETTINGS = {
    'telegram_card_edit_interval_seconds': ('15', 'Обновление карточки: минимальная пауза (сек.)'),
    'telegram_group_window_seconds': ('300', 'Объединять похожие уведомления за интервал (сек.)'),
    'telegram_group_similar_enabled': ('1', 'Объединять похожие уведомления'),
    'telegram_native_progress_enabled': ('1', 'Показывать состояние ИИ и последний ответ'),
    'telegram_all_notifications_enabled': ('1', 'Показывать также обычные уведомления'),
    'telegram_critical_sound_enabled': ('1', 'Звук нового критичного уведомления'),
    'telegram_routine_sound_enabled': ('0', 'Звук обычного уведомления'),
}

EXECUTOR_LABELS = {'opencode': 'OpenCode', 'codex': 'Codex', 'hermes': 'Hermes', 'zcode': 'ZCode',
                   'claude': 'Claude Code', 'qoder': 'Qoder', 'fast-agent': 'FastAgent', 'chatgpt': 'ChatGPT'}


def display_session_url(identity: Any) -> str:
    if not isinstance(identity, Mapping) or identity.get('harness') not in EXECUTOR_LABELS:
        return ''
    native_id = identity.get('session_id')
    if not isinstance(native_id, str) or not native_id:
        return ''
    expected = 'https://agent.bezrabotnyi.com/#/session/' + urllib.parse.quote(f"{identity['harness']}:{native_id}", safe="!'()*")
    return expected if identity.get('session_url') == expected else ''


def setting(center: Any, key: str) -> float:
    default = CARD_SETTINGS[key][0]
    try:
        value = float(center.get_runtime_setting(key, default)) if center else float(default)
        if not 0 <= value < 86401:
            raise ValueError()
    except (TypeError, ValueError):
        value = float(default)
    return max(15, value) if key == 'telegram_card_edit_interval_seconds' else value


def session_url(session: Any) -> str:
    url = str(session.get('session_url') or '') if isinstance(session, Mapping) else ''
    parsed = urllib.parse.urlsplit(url)
    return url if parsed.scheme == 'https' and parsed.hostname == 'agent.bezrabotnyi.com' else ''


def controls(codec: Any, incident: Mapping[str, Any], session: Any = None, *, execution_identity: Any = None) -> list[list[dict[str, str]]]:
    if codec is None:
        return []
    incident_id = str(incident['id'])
    rows = []
    if incident.get('severity') in {'critical', 'emergency'} and incident.get('state') != 'resolved':
        rows.append([{'text': '✅ Прочитал' if incident.get('state') == 'acknowledged' else 'Прочитал',
                      'callback_data': codec.encode('ack', incident_id)}])
    url = session_url(session)
    if url:
        rows.append([{'text': '✅ ИИ запущен', 'url': url}])
    elif incident.get('kind', 'incident') == 'incident' and incident.get('state') != 'resolved':
        rows.append([{'text': 'Исправить через ИИ', 'callback_data': codec.encode('ai', incident_id)}])
    if incident.get('state') != 'resolved':  # nothing is left to choose once it is over
        muted = bool(incident.get('notifications_muted'))
        rows.append([{'text': 'Включить такие уведомления' if muted else 'Отключить такие уведомления',
                      'callback_data': codec.encode('unmute' if muted else 'mute', incident_id)}])
        rows.append([{'text': '⚖ Изменить важность', 'callback_data': codec.encode('sev', incident_id)}])
    from .mini_app import link
    if link(incident_id):
        rows.append([{'text': 'Открыть инцидент', 'web_app': {'url': link(incident_id)}}])
    # The URL contains only a random incident identifier. SSO resolves the scope
    # server-side; no bearer, callback secret, project token or recipient is exposed.
    if re.fullmatch(r'inc_[0-9a-f]{32}', incident_id):
        rows.append([{'text': 'Настроить это уведомление',
                      'url': 'https://notify.bezrabotnyi.com/admin/#/notification-rule/' + urllib.parse.quote(incident_id, safe='')}])
    display_url = display_session_url(execution_identity) if not session else ''
    if display_url:
        rows.append([{'text': 'Сессия · ' + EXECUTOR_LABELS[execution_identity['harness']], 'url': display_url}])
    return rows


def question_rows(codec: Any, request: Mapping[str, Any]) -> list[list[dict[str, str]]]:
    if codec is None or request.get('mode') != 'choice' or request.get('state') not in {'pending', 'resolved'}:
        return []
    return [[{'text': (('✅ ' if request.get('state') == 'resolved' and choice['value'] == request.get('response_value') else '')
                       + str(choice['label']))[:80],
              'callback_data': codec.encode_human_choice(str(request['request_id']), str(index))}]
            for index, choice in enumerate(request.get('choices') or [])]


def render(payload: Mapping[str, Any], codec: Any = None) -> tuple[str, dict[str, Any]]:
    incident = payload['incident']
    from .weekly_digest import is_digest, summary_text
    if is_digest(incident.get('id'), incident.get('event_type'), payload.get('target')):
        return truncate_utf16(summary_text(payload['target']['weekly_summary']), 4000), {'inline_keyboard': []}
    outcome = payload.get('health_outcome') or {}
    session = payload.get('ai_session') or payload.get('health_session') or {}
    # A recorded native launch outranks producer display metadata. Display-only
    # identity never becomes ai_session or a launch/current-running assertion.
    identity = session or payload.get('execution_identity') or {}
    identity_url = display_session_url(identity)
    has_confirmed_identity = (isinstance(identity, Mapping)
                              and identity.get('harness') in EXECUTOR_LABELS
                              and isinstance(identity.get('session_id'), str)
                              and bool(identity.get('session_id')))
    confirmed_session = bool(session_url(session) or identity_url or has_confirmed_identity)
    executor = EXECUTOR_LABELS.get(identity.get('harness')) if confirmed_session and isinstance(identity, Mapping) else None
    state = incident.get('state')
    status = str(outcome.get('status') or '')
    members = payload.get('group_members') or []
    remaining = sum(member.get('state') != 'resolved' for member in members)
    informational = incident.get('kind') == 'notification' and not session_url(session)
    if informational:
        if incident.get('event_type') == 'agent.done':
            explanation = 'Сессия сообщила о завершении работы. Это информационное уведомление о её результате.'
        else:
            explanation = 'Информационное уведомление о работе сессии. Текущее состояние сессии не указано.'
        if identity_url:
            explanation += ' Подробности доступны по ссылке на сессию.'
    elif is_off_watch(incident):
        explanation = NOTE + '. Работа не проверялась.'
    elif state == 'resolved':
        explanation = ('Сигнал ещё активен. Прежний этап закрыт; восстановление не подтверждено.' if status == 'phase_changed'
                       else 'Мониторинг подтвердил восстановление. Инцидент закрыт; действий от вас не требуется.')
    elif outcome.get('observed_state') == 'degraded':
        explanation = 'ИИ завершил этап, но исходный сервис всё ещё в состоянии деградации. Инцидент остаётся открытым; требуется продолжить проверку и исправление.'
    elif status in {'failed', 'interrupted', 'source_blocked', 'human_stopped'} or (status == 'unknown' and not session_url(session)):
        if session_url(session):
            explanation = 'Восстановление не подтверждено. Проверьте исходную сессию ИИ; инцидент остаётся открытым.'
        else:
            explanation = 'Подтверждения создания сессии нет. Инцидент остаётся открытым; требуется проверить результат запуска, прежде чем повторять его.'
    elif session_url(session):
        explanation = ''
    else:
        explanation = ''
    if len(members) > 1 and 0 < remaining < len(members):
        explanation = (f'В группе остаётся открытых инцидентов: {remaining}. '
                       'Проверка и исправление продолжаются; восстановление всей группы ещё не подтверждено.')
    elif len(members) > 1 and remaining == 0:
        explanation = 'Состояние каждого сервиса и история проверки доступны по отдельным ссылкам ниже.'
    health = payload.get('health_context') or {}
    host = sanitize_bounded_text(health.get('host_id'), 256)
    signal = health.get('signal_type')
    title = sanitize_bounded_text(incident['title'], 500)
    original_title = title
    if not re.search('[А-Яа-яЁё]', title):
        title = 'Сообщение о работе сессии' if informational else {'load': 'Повышена нагрузка на сервер', 'cpu': 'Повышена нагрузка на процессор',
                 'ram': 'На сервере не хватает памяти', 'disk': 'На сервере заканчивается место',
                 'https': 'Не удалось проверить доступность сайта'}.get(signal,
                                                           'Мониторинг сообщил о проблеме сервиса')
    if host and host not in title:
        title += ': ' + host
    project = sanitize_bounded_text(incident.get('project'), 96)
    if project and re.fullmatch(r'[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*', project):
        project = ' '.join(part[:1].upper() + part[1:] for part in re.split(r'[-_]+', project))
    service = sanitize_bounded_text(health.get('service_name') or health.get('service'), 180) or project or host
    severity = incident.get('severity')
    if severity == 'emergency':
        title = 'Аварийная ситуация: ' + title
    elif severity == 'critical':
        title = 'Критично: ' + title
    now = time.time()
    asks = state != 'resolved' and (status == 'plans_ready' or any(
        isinstance(q, Mapping) and q.get('state') == 'pending'
        for q in [payload.get('human_question'), *(payload.get('human_questions') or [])]))
    progress = payload.get('native_progress')
    working = isinstance(progress, Mapping) and progress.get('status') in {'running', 'busy', 'working'}
    first = headline(incident, now, asks=asks, working=working, phase=status == 'phase_changed') if len(members) < 2 else ''
    text = (first + '\n' if first else '') + 'Сервис: ' + service + '\n\n' + title
    if outcome.get('options'):
        text += '\n\n' + clip(sanitize_bounded_text(outcome['reason'], 4000), 1000)
        if codec is None or payload.get('plain_after_refusal') or not payload.get('health_plans'):
            text += '\nВарианты: ' + ' · '.join(outcome['options'])
    elif incident.get('repair_note'):
        text += '\n' + incident['repair_note']
    # Keep report structure (tables, lists and paragraphs) for the Telegram
    # formatter while applying the same secret redaction and per-line bound.
    raw_body = str(incident.get('body') or '').replace('\x00', '')
    body = '\n'.join(sanitize_bounded_text(line, 800) for line in raw_body.splitlines())[:800].strip()
    if signal == 'https':
        # Describe the probe failure without claiming that the origin is down.
        reasons = []
        if re.search(r'SSL connection timeout|TLS.*timed out', body, re.I):
            reasons.append('истекло время ожидания защищённого соединения (TLS)')
        if re.search(r'Resolving timed|Could not resolve', body, re.I):
            reasons.append('не удалось получить адрес сайта через DNS')
        if reasons:
            text += '\n\nПричина отказа проверки: ' + '; '.join(reasons) + '.'
    if original_title != title and not re.search('[А-Яа-яЁё]', original_title):
        text += '\n\nИсходное сообщение: ' + original_title
    if body:
        text += '\n\n' + (body if re.search('[А-Яа-яЁё]', body) else 'Данные проверки: ' + body)
    if explanation:
        text += '\n\n' + explanation
    if executor:
        text += '\n\nИсполнитель: ' + executor
        model = sanitize_bounded_text(identity.get('model'), 256)
        cwd = sanitize_bounded_text(identity.get('cwd'), 220)
        if model:
            text += '\nМодель: ' + model
        if cwd:
            text += '\nРабочий каталог: ' + cwd
    if state == 'acknowledged':
        text += '\nВы прочитали уведомление.'
        if not informational:
            text += ' Проверка и исправление продолжаются.'
    if isinstance(progress, Mapping) and state != 'resolved' and not informational:
        if progress.get('needs_permission'):
            text += '\n\nСессия ожидает разрешения в Agent Herder.'
        elif progress.get('status') in {'running', 'busy', 'working'}:
            text += '\n\nСессия работает.'
        elif progress.get('status') in {'idle', 'completed'}:
            text += '\n\nСессия ожидает следующего шага.'
        answer = sanitize_bounded_text(progress.get('assistant_text'), 500)
        if answer:
            text += '\n\nПоследний доступный ответ'
            if progress.get('assistant_timestamp'):
                text += ' (' + sanitize_bounded_text(progress['assistant_timestamp'], 40) + ')'
            text += ':\n' + answer
    told = story(payload.get('story') or [], now) if len(members) < 2 else []
    if len(told) > 1:
        text += '\n\n' + HEADING + '\n' + '\n'.join(told)
    url = session_url(session) if session else display_session_url(identity)
    if url:
        text += '\n\nСсылка на сессию: ' + url
    rows = []
    question = payload.get('human_question')
    questions = {str(q['request_id']): q for q in payload.get('human_questions') or [] if isinstance(q, Mapping)}
    if isinstance(question, Mapping):
        questions[str(question['request_id'])] = question
    for question in list(questions.values())[:8]:
        question_state = next((m.get('state') for m in members if m.get('id') == question.get('incident_id')), state)
        text += '\n\nВопрос помощника: ' + sanitize_bounded_text(question.get('message'), 400)
        if question.get('state') == 'resolved':
            answer = next((c['label'] for c in question.get('choices') or [] if c['value'] == question.get('response_value')),
                          sanitize_bounded_text(question.get('response_value'), 160))
            text += '\n✅ Ответ: ' + answer
        elif question_state == 'resolved' or question.get('state') in {'cancelled','expired'}:
            text += '\nВопрос закрыт; новый ответ не требуется.'
        elif question.get('mode') == 'question':
            text += '\nОтветьте на эту карточку сообщением или по телефону.'
        if question_state != 'resolved':
            rows.extend(question_rows(codec, question))
    if not questions and isinstance(payload.get('choices'), list):
        selection = payload.get('choice_selection') or {}
        for index, choice in enumerate(payload['choices'][:4]):
            selected = str(selection.get('choice_id') or '') == str(choice.get('choice_id') or '')
            if state == 'resolved' and selected:
                text += '\n\n✅ Ответ: ' + str(choice.get('label') or '')
            elif codec and state != 'resolved':
                rows.append([{'text': (('✅ ' if selected else '') + str(choice.get('label') or ''))[:80],
                              'callback_data': codec.encode('choice', str(incident['id']), choice_id=str(index))}])
    if len(members) > 1:
        text += f'\n\nПохожих инцидентов: {len(members)}. Каждый проверяется отдельно.'
        for member in members[:8]:
            label = sanitize_bounded_text(member.get('host_id') or member.get('title'), 80)
            member_status = (' — снят с наблюдения' if str(member.get('operator_note') or '').startswith('Снято с наблюдения')
                             else ' — восстановлен' if member.get('state') == 'resolved'
                             else ' — ✅ прочитано; проверяется' if member.get('state') == 'acknowledged'
                             else ' — проверяется')
            text += '\n• ' + label + member_status
            member_url = session_url(member.get('session'))
            text += '\n' + (member_url or 'https://notify.bezrabotnyi.com/admin/?history=' + urllib.parse.quote(str(member['id'])))
    control_rows = controls(codec, incident, session, execution_identity=identity)
    if codec is not None and len(members) > 1:
        attention = next((m for m in members if m.get('state') in {'open','snoozed'} and m.get('severity') in {'critical','emergency'}), None)
        if attention:
            # One explicit member owns this ACK. It never acknowledges/resolves
            # siblings; the next render selects the next unread critical member.
            control_rows = [row for row in control_rows if not any(b.get('callback_data','').startswith('n:ack:') for b in row)]
            host = sanitize_bounded_text(attention.get('host_id'), 50)
            control_rows.insert(0,[{'text': 'Прочитал' + (' · ' + host if host else ''),
                                   'callback_data': codec.encode('ack',str(attention['id']))}])
    rows.extend(control_rows)
    return truncate_utf16(text, 4000), {'inline_keyboard': rows}


def projection_key(text: str, keyboard: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps([text, keyboard], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
