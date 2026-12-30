"""Herder's bans as Notice Place keeps them: which accounts and models a project forbids.

The direct way of a repair (a session the worker starts itself) asks `ask()`
before every start. The rules mirror herder's allowed.rs, so a copy counts as
herder counts it. What the copy does not know fails closed: the worker starts
nothing on a doubtful account and asks the owner.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping

MAX_BYTES = 128_000  # the body limit of the pull API; a larger list reaches normalize only by hand
RULES = ('without', 'onlyAccounts', 'exceptAccounts')
ACCOUNT_RULES = ('onlyAccounts', 'exceptAccounts')
_INSTANCE = re.compile(r'[A-Za-z0-9._:-]{1,128}')
_MODEL = re.compile(r'[A-Za-z0-9._/:-]{1,200}')
_PROJECT = re.compile(r'[A-Za-z0-9._-]{1,128}')


class _Unreadable(Exception):
    """A part of the list is not what herder writes; the whole list is left alone."""


def _line(value: Any) -> str | None:
    """One trimmed printable line of at most 200 signs, or None."""
    if not isinstance(value, str):
        return None
    value = ' '.join(value.split())
    return value if value and len(value) <= 200 and value.isprintable() else None


def _names(values: Any) -> list[str]:
    """A list of the settings: herder writes a list; a blank bans nothing; anything else is unreadable."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise _Unreadable
    kept = []
    for value in values:
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        name = _line(value)
        if name is None:
            raise _Unreadable
        if name not in kept:
            kept.append(name)
    return kept


def _pairs(value: Any) -> Mapping[str, Any]:
    """An object of the settings, or nothing; anything else is unreadable."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _Unreadable
    return value


def _by_name(pairs, item) -> dict[str, Any]:
    """An object of the settings by its names; an entry whose name cannot be read is unreadable."""
    kept = {}
    for name, raw in pairs.items():
        name, found = _line(name), item(raw)
        if name is None:
            raise _Unreadable
        if found is not None:
            kept[name] = found
    return kept


def _project(raw: Any) -> dict[str, list[str]]:
    if not isinstance(raw, Mapping):
        raise _Unreadable
    return {key: _names(raw.get(key)) for key in RULES} | {'parts': _names(raw.get('parts'))}


def _field(raw: Mapping[str, Any], key: str) -> str | None:
    """A line a place may leave out; one it gives that cannot be read makes the list unreadable."""
    value = raw.get(key)
    if value is None:
        return None
    found = _line(value)
    if found is None:
        raise _Unreadable
    return found


def _place(raw: Any) -> dict[str, Any] | None:
    """A named place where a session starts: at an instance, or as a member of a mail. Herder keeps one of the two."""
    if not isinstance(raw, Mapping):
        raise _Unreadable
    instance, model = _field(raw, 'instance'), _field(raw, 'model')
    if instance:
        return {'instance': instance, **({'model': model} if model else {})}
    members = _names(raw.get('members'))
    return {'members': members} if members else None


def _providers(raw: Any) -> list[str]:
    """What an account is called at its providers: their names, never the names of their keys."""
    return sorted(set(_names(list(raw) if isinstance(raw, Mapping) else raw)))


def _account_providers(raw: Any) -> dict[str, str]:
    kept = {}
    for logical, target in _pairs(raw).items():
        logical, target = _line(logical), _line(target)
        if logical is None or target is None:
            raise _Unreadable
        kept[logical] = target
    return kept


def _view(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _Unreadable
    return {
        'projects': _by_name(_pairs(value.get('projects')), _project),
        'places': _by_name(_pairs(value.get('places')), _place),
        'accountPlaces': _by_name(_pairs(value.get('accountPlaces')), lambda places: _names(places) or None),
        'accounts': _by_name(_pairs(value.get('accounts')), _providers),  # kept empty: a provider may still name the account
        'accountProviders': _by_name(_pairs(value.get('accountProviders')), _account_providers),
        'off': _names(value.get('off')),
    }


def normalize(value: Any) -> dict[str, Any] | None:
    """The bans of herder's worker-models settings (whole, or already a copy), keeping the bans only.

    None when there is no list: empty, unreadable in any part, or too big for a call.
    """
    try:
        view = _view(value)
    except _Unreadable:
        return None
    if not view['projects'] and not view['accountPlaces'] and not view['places']:
        return None  # an empty list is no list: it never reads as «no bans»
    return view if len(json.dumps(view)) <= MAX_BYTES else None


def begins(whole: str, part: str) -> bool:
    """`whole` is `part` or begins it, cut at a `/`."""
    return whole.startswith(part) and (len(whole) == len(part) or whole[len(part)] == '/')


def _at(place: Mapping[str, Any]) -> str:
    return f"{place['instance']}/{place['model']}" if place.get('model') else place['instance']


def _there(place: Mapping[str, Any], where: str) -> bool:
    """Whether a session at `where` is this named place: under its instance, or exactly one member of its mail."""
    return where in place['members'] if 'members' in place else begins(where, _at(place))


def _service(account: str) -> str:
    return account.split('/', 1)[0]


def account(view: Mapping[str, Any], instance: str, model: str | None) -> str | None:
    """The account of a start as herder's allowed.rs finds it; None when the copy does not know it."""
    place = f'{instance}/{model}' if model else instance
    found = None
    for name in sorted(view['accountPlaces']):
        for known in view['accountPlaces'][name]:
            if begins(place, known) and (found is None or len(known) >= len(found[1])):
                found = (name, known)
    if found is None:
        return None
    alias = _named(view, model)
    return f'{_service(found[0])}/{alias}' if alias else found[0]


def _named(view: Mapping[str, Any], model: str | None) -> str | None:
    """The account a model id names in its second part (`pool/maha/gpt-6`); herder's pick::named."""
    parts = (model or '').split('/', 2)
    if len(parts) < 3 or parts[1] not in view['accounts']:
        return None
    if parts[0] in view['accounts'][parts[1]] or parts[0] in view['accountProviders'].get(parts[1], {}).values():
        return parts[1]
    return None


def _permits(rules: Mapping[str, Any], name: str) -> bool:
    """The accounts of one service limit only that service."""
    only = rules['onlyAccounts']
    if name in rules['exceptAccounts']:
        return False
    return name in only or not any(_service(other) == _service(name) for other in only)


def _without(view, rules, place: str) -> str | None:
    """The named place of the session that the project works without."""
    for name in sorted(view['places']):
        if _there(view['places'][name], place) and any(part.lower() in name.lower() for part in rules['without']):
            return name
    return None


def refusal(view: Mapping[str, Any], topic: str, instance: str, model: str | None) -> dict[str, Any] | None:
    """Why a project of the copy refuses this start, as herder says it; None when the project takes it."""
    rules, found = view['projects'][topic], account(view, instance, model)
    if found and not _permits(rules, found):
        shown = found.replace('/', ' ')
        allowed = [name for name in rules['onlyAccounts'] if _service(name) == _service(found)]
        takes = f'takes only {", ".join(name.replace("/", " ") for name in allowed)}' if allowed else f'does not take {shown}'
        return {'verdict': 'refused', 'account': found, 'allowed': allowed,
                'reason': f'account_not_allowed: project {topic} {takes}, this session runs on {shown}'}
    place = _without(view, rules, f'{instance}/{model}' if model else instance)
    if place:
        return {'verdict': 'refused', 'account': found, 'allowed': [],
                'reason': f'model_not_allowed: project {topic} works without {place}'}
    return None


def owners(view: Mapping[str, Any], project: str) -> list[str]:
    """The projects of the copy that a Notice Place project means: its own name, or one naming it as a part."""
    return sorted(topic for topic, rules in view['projects'].items() if topic == project or project in rules['parts'])


def _limited(view: Mapping[str, Any], rules: list[Mapping[str, Any]], instance: str) -> list[str]:
    """The named places this instance serves that the rules work without, or that are switched off."""
    without = {part.lower() for rule in rules for part in rule['without']}
    return sorted(name for name, place in view['places'].items()
                  if 'instance' in place and begins(_at(place), instance)
                  and (name in view['off'] or any(part in name.lower() for part in without)))


def check(copy: Mapping[str, Any] | None, project: str, instance: str, model: str | None) -> dict[str, Any]:
    """May the direct way start this session? A copy counts as herder counts it; what it cannot name starts nothing."""
    place = f'{instance}/{model}' if model else instance
    if not copy or not copy.get('view'):
        return {'verdict': 'unknown', 'account': None, 'allowed': [],
                'reason': f"no_copy: Notice Place has no copy of herder's bans; ask the owner before a start on {place}"}
    view = copy['view']
    found = account(view, instance, model)
    off = next((name for name in sorted(view['places']) if name in view['off'] and _there(view['places'][name], place)), None)
    if off:
        return {'verdict': 'refused', 'account': found, 'allowed': [], 'reason': f'model_off: {off} is switched off in herder'}
    known = owners(view, project)
    if known:
        for topic in known:
            refused = refusal(view, topic, instance, model)
            if refused:
                return refused
    else:
        # A project the copy does not know: doubtful when any project refuses this session.
        by = sorted(topic for topic in view['projects'] if refusal(view, topic, instance, model))
        if by:
            return {'verdict': 'unknown', 'account': found, 'allowed': [], 'refused_by': by,
                    'reason': f"project_unknown: {project} is not in the copy of herder's bans; {refusal(view, by[0], instance, model)['reason']}"}
    rules = [view['projects'][topic] for topic in known or sorted(view['projects'])]
    limited = _limited(view, rules, instance) if not model else []
    if limited:  # the start may be a place the rules name
        return {'verdict': 'unknown', 'account': found, 'allowed': [],
                'reason': f'model_unknown: {instance} without a model may be {", ".join(limited)}; name the model'}
    if found is None and (not known or any(rule[key] for rule in rules for key in ACCOUNT_RULES)):
        # The session may run on an account a rule refuses: the copy cannot tell.
        return {'verdict': 'unknown', 'account': None, 'allowed': [], 'refused_by': [],
                'reason': (f"account_unknown: the copy of herder's bans does not name the account of {place}; ask the owner"
                           if known else
                           f"account_unknown: {project} is not in the copy of herder's bans and the copy does not know the account of {place}")}
    return {'verdict': 'allowed', 'account': found, 'reason': None, 'allowed': []}


def dated(copy: Mapping[str, Any] | None, now: float | None = None) -> dict[str, Any]:
    """The copy's date: where it came from, when, and how old that is now."""
    if not copy:
        return {'source': None, 'fetched_at': None, 'fetched': None, 'age_seconds': None}
    now = time.time() if now is None else now
    return {'source': copy['source'], 'fetched_at': copy['fetched_at'],
            'fetched': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(copy['fetched_at'])),
            'age_seconds': max(0, int(now - copy['fetched_at']))}


def brief(copy: Mapping[str, Any] | None, project: str, now: float | None = None) -> dict[str, Any]:
    """What a job carries back: the dated copy as far as its project goes.

    A project the copy does not know gets what any project refuses: its doubtful accounts and places.
    """
    answer = {'known': False, 'project': project, **dated(copy, now),
              **{key: [] for key in RULES}, 'doubtful': {'accounts': [], 'places': []}}
    if not copy or not copy.get('view'):
        return answer
    view = copy['view']
    known = owners(view, project)
    own = [view['projects'][topic] for topic in known]
    rules = own or [view['projects'][topic] for topic in sorted(view['projects'])]  # a stranger: what any project refuses
    return {**answer, 'known': bool(known),
            **{key: sorted({name for rule in own for name in rule[key]}) for key in RULES},
            'doubtful': {
                'accounts': sorted(name for name in view['accountPlaces'] if any(not _permits(rule, name) for rule in rules)),
                'places': sorted(name for name in view['places']
                                 if name in view['off'] or any(part.lower() in name.lower() for rule in rules for part in rule['without']))}}


def _start(value: Any) -> tuple[str, str | None, str | None]:
    if not isinstance(value, Mapping):
        raise ValueError('start must be an object with an instance')
    instance, model, project = value.get('instance'), value.get('model'), value.get('project')
    if not isinstance(instance, str) or not _INSTANCE.fullmatch(instance):
        raise ValueError('start needs the instance of the session, 1-128 letters, digits or ._:-')
    if model is not None and (not isinstance(model, str) or not _MODEL.fullmatch(model)):
        raise ValueError('start model must be 1-200 letters, digits or ._/:-')
    if project is not None and (not isinstance(project, str) or not _PROJECT.fullmatch(project)):
        raise ValueError('start project must be 1-128 letters, digits or ._-')
    return instance, model or None, project


def ask(copy: Mapping[str, Any] | None, start: Any, project: str) -> dict[str, Any]:
    """The answer to a worker's `start` (its instance, model and, if not the job's, the project).

    A start that makes no sense is `unknown` too: it never costs the worker its lease.
    """
    try:
        instance, model, named = _start(start)
    except ValueError as error:
        return {'verdict': 'unknown', 'account': None, 'allowed': [], 'project': project, 'reason': f'start_invalid: {error}'}
    return {**check(copy, named or project, instance, model), 'project': named or project}
