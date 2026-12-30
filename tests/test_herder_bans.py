"""Notice Place keeps a dated copy of herder's bans; the direct way asks it before every start."""
import json
import sqlite3
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from notification_center import herder_bans as bans
from notification_center import herder_bans_store as store
from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler
from test_repair_pull_http import api, incident  # noqa: F401  (fixture)

MAHA = 'account_not_allowed: project {} does not take gpt maha, this session runs on gpt maha'
EMPTY_BRIEF = {'without': [], 'exceptAccounts': [], 'onlyAccounts': [], 'doubtful': {'accounts': [], 'places': []}}


def settings(**projects):
    """Herder's worker-models settings as its file keeps them; every name is made up."""
    return {
        'accounts': {'maha': {'pool': 'key-name'}, 'pro100': {'pool': 'key-name'}},
        'accountProviders': {},
        'accountPlaces': {'gpt/maha': ['codex', 'oc/pool/main', 'maha-dot'], 'gpt/pro100': ['oc/pool', 'sol-box'],
                          'claude/own': ['claude-code']},
        'off': [], 'sizes': {'S': ['Claude Haiku', 'GPT Sol']}, 'notes': {'maha': "the owner's note"},
        'places': {'Claude Haiku': {'instance': 'claude-code', 'model': 'haiku'},
                   'Claude Opus': {'instance': 'claude-code', 'model': 'opus'},
                   'ChatGPT Dot': {'members': ['maha-dot', 'sol-box']},
                   'GPT Sol': {'instance': 'sol-box', 'model': 'opencodex/gpt-6.2-sol-high'}},
        'projects': {'video_watching': {'without': ['Claude'], 'exceptAccounts': ['gpt/maha'], 'folder': '/srv/films',
                                        'parts': ['film_tools']},
                     'free': {'folder': '/srv/free'},
                     'no-maha': {'exceptAccounts': ['gpt/maha']}, **projects},
    }


def copy_of(value, age=0, source='agent-herder', now=None):
    return {'view': bans.normalize(value), 'source': source, 'fetched_at': (time.time() if now is None else now) - age}


# The rules mirror herder's allowed.rs: the account of a start, and what a project takes.

def test_the_account_of_a_start_is_herder_s():
    view = bans.normalize(settings())
    for instance, model, account in [('codex', None, 'gpt/maha'), ('codex', 'gpt-6', 'gpt/maha'), ('codex-2', None, None),
                                     ('oc', 'pool/gpt-6', 'gpt/pro100'), ('oc', 'pool/main/gpt-6', 'gpt/maha'),
                                     ('oc', 'pool/maha/gpt-6', 'gpt/maha'), ('oc', 'zai/glm', None), ('oc', None, None),
                                     ('claude-code', 'opus', 'claude/own')]:
        assert bans.account(view, instance, model) == account, (instance, model)


def test_an_account_named_inside_a_model_id_through_its_provider():
    value = settings()
    value.update(accounts={'glm-max': {}, 'glm-pro': {'zai': 'key-name'}},
                 accountProviders={'glm-max': {'zai': 'zai-team'}, 'glm-pro': {'zai': 'zai-coding-plan'}},
                 accountPlaces={'glm/other': ['glm-box'], **value['accountPlaces']}, projects={'glm-only': {'exceptAccounts': ['glm/glm-max', 'glm/glm-pro']}})
    copy = copy_of(value)
    assert copy['view']['accounts'] == {'glm-max': [], 'glm-pro': ['zai']}  # an account stays when a provider names it
    assert (bans.check(copy, 'glm-only', 'glm-box', 'zai-team/glm-max/glm-5')['account'],
            bans.check(copy, 'glm-only', 'glm-box', 'zai/glm-pro/glm-5')['account']) == ('glm/glm-max', 'glm/glm-pro')
    for model in ('zai/glm-max/glm-5', 'glm-max/glm-5', 'zai-team/glm-max'):  # another provider, or too short to name one
        assert bans.check(copy, 'glm-only', 'glm-box', model) == {'verdict': 'allowed', 'account': 'glm/other', 'reason': None, 'allowed': []}, model


def test_an_account_the_copy_cannot_name_is_doubtful_where_account_rules_are():
    copy = copy_of(settings())
    for project in ('video_watching', 'no-maha'):
        for instance, model in (('new-box', 'some/model'), ('oc', None), ('oc', 'zai/glm')):
            verdict = bans.check(copy, project, instance, model)
            assert (verdict['verdict'], verdict['account'], verdict['allowed']) == ('unknown', None, []), (project, instance, model)
            assert verdict['reason'] == (f"account_unknown: the copy of herder's bans does not name the account of {instance}"
                                         + ('' if model is None else f'/{model}') + '; ask the owner')
    for instance, model in (('new-box', 'some/model'), ('oc', 'zai/glm')):  # a project without account rules takes it
        assert bans.check(copy, 'free', instance, model)['verdict'] == 'allowed', (instance, model)


def test_only_accounts_limit_their_own_service():
    copy = copy_of(settings(strict={'onlyAccounts': ['gpt/pro100']}, glm_only={'onlyAccounts': ['glm/pro']}))
    assert bans.check(copy, 'strict', 'codex', None) == {
        'verdict': 'refused', 'account': 'gpt/maha',
        'reason': 'account_not_allowed: project strict takes only gpt pro100, this session runs on gpt maha',
        'allowed': ['gpt/pro100']}
    assert bans.check(copy, 'strict', 'oc', 'pool/gpt-6')['verdict'] == 'allowed'
    assert bans.check(copy, 'glm_only', 'codex', None)['verdict'] == 'allowed'


def test_a_part_of_a_project_gets_its_rules():
    copy = copy_of(settings())
    assert bans.check(copy, 'film_tools', 'codex', None)['verdict'] == 'refused'
    assert bans.check(copy, 'film_tools', 'oc', 'pool/gpt-6')['verdict'] == 'allowed'
    assert bans.brief(copy, 'film_tools')['exceptAccounts'] == ['gpt/maha']


# The five cases of the item; a project without the maha account is the example.

def test_live_list_and_stale_copy_both_refuse_the_maha_account():
    for age in (0, 90 * 86400):
        copy = copy_of(settings(), age=age)
        for project in ('video_watching', 'no-maha'):
            for instance, model in (('codex', None), ('maha-dot', None), ('oc', 'pool/main/gpt-6'), ('oc', 'pool/maha/gpt-6')):
                verdict = bans.check(copy, project, instance, model)
                assert (verdict['verdict'], verdict['account']) == ('refused', 'gpt/maha'), (age, project, instance, model)
        assert bans.check(copy, 'no-maha', 'codex', None)['reason'] == MAHA.format('no-maha')
        assert bans.check(copy, 'video_watching', 'oc', 'pool/gpt-6') == {'verdict': 'allowed', 'account': 'gpt/pro100', 'reason': None, 'allowed': []}
        brief = bans.brief(copy, 'no-maha')
        assert (brief['age_seconds'], brief['source'], brief['known']) == (age, 'agent-herder', True)


def test_no_copy_at_all_starts_nothing():
    for project, instance, model in (('video_watching', 'sol-box', 'opencodex/gpt-6.2-sol-high'), ('free', 'codex', None),
                                     ('shiny', 'claude-code', 'opus')):
        verdict = bans.check(None, project, instance, model)
        assert (verdict['verdict'], verdict['account']) == ('unknown', None)
        assert verdict['reason'].startswith("no_copy: Notice Place has no copy of herder's bans; ask the owner"), (project, instance)
    brief = bans.brief(None, 'shiny')
    assert (brief['known'], brief['source'], brief['fetched_at'], brief['age_seconds']) == (False, None, None, None)
    assert {k: brief[k] for k in EMPTY_BRIEF} == EMPTY_BRIEF


def test_a_project_the_copy_does_not_know_asks_the_owner_on_a_doubtful_account():
    copy = copy_of(settings())
    maha = bans.check(copy, 'shiny', 'maha-dot', None)
    assert (maha['verdict'], maha['account'], maha['refused_by']) == ('unknown', 'gpt/maha', ['no-maha', 'video_watching'])
    assert maha['reason'] == "project_unknown: shiny is not in the copy of herder's bans; " + MAHA.format('no-maha')
    claude = bans.check(copy, 'shiny', 'claude-code', 'opus')
    assert (claude['verdict'], claude['refused_by']) == ('unknown', ['video_watching'])
    stranger_account = settings()
    del stranger_account['accountPlaces']['claude/own']
    claude = bans.check(copy_of(stranger_account), 'shiny', 'claude-code', 'opus')  # no account known: the place still is
    assert (claude['verdict'], claude['account'], claude['refused_by']) == ('unknown', None, ['video_watching'])
    strange = bans.check(copy, 'shiny', 'brand-new-box', 'foo/bar')
    assert strange['verdict'] == 'unknown' and strange['reason'].startswith("account_unknown: shiny is not in the copy of herder's bans")
    for instance, model in (('oc', 'pool/gpt-6'), ('sol-box', 'opencodex/gpt-6.2-sol-high'), ('claude-code', 'sonnet')):
        assert bans.check(copy, 'shiny', instance, model)['verdict'] == 'allowed', (instance, model)


def test_an_empty_or_malformed_list_is_no_copy():
    real = {'free': {'folder': '/srv/free'}}
    broken = [{'projects': real, 'places': {'Claude Opus': place}} for place in (  # a field that is not a line
        {'instance': False, 'model': 'opus'}, {'instance': 'claude-code', 'model': 0}, {'instance': []})]
    for value in (None, {}, {'projects': {}}, {'projects': []}, {'projects': 'x'}, 'bans', [], {'projects': {'a': 'x'}},
                  {'accountPlaces': 'gpt/maha'}, {'projects': {**real, 'a': {'exceptAccounts': 'gpt/maha'}}},
                  {'projects': real, 'places': {'P': 'x'}}, {'projects': real, 'accountPlaces': {'gpt/maha': 'codex'}},
                  {'projects': real, 'off': 'Dot'}, {'projects': real, 'accounts': {'maha': ['pool', 7]}},
                  {'projects': {f'p{i}': {} for i in range(6000)}}, *broken):
        assert bans.normalize(value) is None, value
    assert bans.check({'view': None, 'source': 'x', 'fetched_at': 1}, 'p', 'codex', None)['verdict'] == 'unknown'


def test_a_project_that_works_without_a_model_refuses_its_place():
    copy = copy_of(settings())
    for model in ('opus', 'haiku'):
        verdict = bans.check(copy, 'video_watching', 'claude-code', model)
        assert (verdict['verdict'], verdict['reason']) == ('refused', f'model_not_allowed: project video_watching works without Claude {model.capitalize()}')
    unnamed = bans.check(copy, 'video_watching', 'claude-code', None)
    assert (unnamed['verdict'], unnamed['reason']) == ('unknown', 'model_unknown: claude-code without a model may be Claude Haiku, Claude Opus; name the model')
    for instance, model in (('claude-code', 'opus'), ('codex', None), ('sol-box', 'opencodex/gpt-6.2-sol-high')):
        assert bans.check(copy, 'free', instance, model)['verdict'] == 'allowed', (instance, model)  # a known project without bans
    value = settings()
    value['off'] = ['GPT Sol']
    for project in ('free', 'shiny'):
        off = bans.check(copy_of(value), project, 'sol-box', 'opencodex/gpt-6.2-sol-high')
        assert (off['verdict'], off['reason']) == ('refused', 'model_off: GPT Sol is switched off in herder'), project


def test_a_start_without_a_model_is_doubtful_where_a_limited_place_may_be():
    value = settings()
    value['off'] = ['Claude Opus']
    copy = copy_of(value)
    for project in ('free', 'shiny', 'video_watching'):  # a switched-off place, whoever the project is
        verdict = bans.check(copy, project, 'claude-code', None)
        assert verdict['verdict'] == 'unknown' and verdict['reason'].startswith('model_unknown: claude-code without a model may be'), project
    assert bans.check(copy, 'free', 'claude-code', None)['reason'] == 'model_unknown: claude-code without a model may be Claude Opus; name the model'
    assert bans.check(copy, 'free', 'claude-code', 'sonnet')['verdict'] == 'allowed'
    assert bans.check(copy, 'free', 'codex', None)['verdict'] == 'allowed'  # a whole place needs no model
    stranger = bans.check(copy_of(settings()), 'shiny', 'claude-code', None)  # a place some project works without
    assert (stranger['verdict'], stranger['reason']) == ('unknown', 'model_unknown: claude-code without a model may be Claude Haiku, Claude Opus; name the model')
    assert bans.check(copy_of(settings()), 'shiny', 'claude-code', 'sonnet')['verdict'] == 'allowed'


def test_a_mail_of_members_is_a_place_at_each_member():
    value = settings()
    value['projects'].update(dots={'without': ['Dot']})
    copy = copy_of(value)
    assert copy['view']['places']['ChatGPT Dot'] == {'members': ['maha-dot', 'sol-box']}
    for instance in ('maha-dot', 'sol-box'):
        verdict = bans.check(copy, 'dots', instance, None)
        assert (verdict['verdict'], verdict['reason']) == ('refused', 'model_not_allowed: project dots works without ChatGPT Dot'), instance
    assert bans.check(copy, 'shiny', 'maha-dot', None)['reason'] == "project_unknown: shiny is not in the copy of herder's bans; model_not_allowed: project dots works without ChatGPT Dot"
    assert bans.check(copy, 'dots', 'sol-box', 'opencodex/gpt-6.2-sol-high')['verdict'] == 'allowed'  # a model of its own is not the mail
    assert bans.brief(copy, 'dots')['doubtful']['places'] == ['ChatGPT Dot']
    value['off'] = ['ChatGPT Dot']
    for project in ('dots', 'free', 'shiny'):
        verdict = bans.check(copy_of(value), project, 'maha-dot', None)
        assert (verdict['verdict'], verdict['reason']) == ('refused', 'model_off: ChatGPT Dot is switched off in herder'), project


def test_the_copy_keeps_the_bans_and_nothing_else():
    view = bans.normalize(settings())
    assert sorted(view) == ['accountPlaces', 'accountProviders', 'accounts', 'off', 'places', 'projects']
    assert view['accounts'] == {'maha': ['pool'], 'pro100': ['pool']}  # providers only, never the names of keys
    assert view['places'] == {'ChatGPT Dot': {'members': ['maha-dot', 'sol-box']},
                              'Claude Haiku': {'instance': 'claude-code', 'model': 'haiku'},
                              'Claude Opus': {'instance': 'claude-code', 'model': 'opus'},
                              'GPT Sol': {'instance': 'sol-box', 'model': 'opencodex/gpt-6.2-sol-high'}}
    assert view['projects']['video_watching'] == {'without': ['Claude'], 'onlyAccounts': [], 'exceptAccounts': ['gpt/maha'], 'parts': ['film_tools']}
    assert bans.normalize(view) == view  # a copy normalizes to itself
    assert 'key-name' not in json.dumps(view) and 'the owner' not in json.dumps(view)


def test_the_job_carries_the_dated_copy_of_its_project():
    now = 1_800_000_000
    copy = copy_of(settings(), now=now)
    brief = bans.brief(copy, 'video_watching', now + 60)
    assert brief == {'source': 'agent-herder', 'fetched_at': now, 'fetched': '2027-01-15T08:00:00Z', 'age_seconds': 60,
                     'known': True, 'project': 'video_watching', 'without': ['Claude'], 'exceptAccounts': ['gpt/maha'],
                     'onlyAccounts': [], 'doubtful': {'accounts': ['gpt/maha'], 'places': ['Claude Haiku', 'Claude Opus']}}
    stranger = bans.brief(copy, 'shiny', now)
    assert (stranger['known'], stranger['without'], stranger['doubtful']) == (
        False, [], {'accounts': ['gpt/maha'], 'places': ['Claude Haiku', 'Claude Opus']})


# The worker's calls keep the copy and carry it back; herder stays optional.

def heartbeat_path(claimed):
    return f"/v1/repair-jobs/{claimed['job']['job_id']}/heartbeat"


def test_claim_and_heartbeat_keep_the_live_list_and_carry_it_back(api):  # noqa: F811
    center, call, _ = api
    incident(center)
    status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1', 'bans': settings(test={'without': ['Claude'], 'exceptAccounts': ['gpt/maha']})})
    assert status == 200, claimed
    carried = claimed['job']['bans']
    assert (carried['known'], carried['source'], carried['exceptAccounts'], carried['without']) == (True, 'fake-herder', ['gpt/maha'], ['Claude'])
    assert 0 <= carried['age_seconds'] < 5 and carried['fetched']
    status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'start': {'instance': 'codex'}})
    assert status == 200 and beaten['start']['verdict'] == 'refused', beaten
    assert beaten['bans']['fetched_at'] == carried['fetched_at']  # no new list: the same copy, a little older
    status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'start': {'instance': 'oc', 'model': 'pool/gpt-6'}})
    assert beaten['start'] == {'verdict': 'allowed', 'account': 'gpt/pro100', 'reason': None, 'allowed': [], 'project': 'test'}
    status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'start': {'instance': 'maha-dot', 'project': 'shiny'}})
    assert beaten['start']['verdict'] == 'unknown' and beaten['start']['refused_by'] == ['no-maha', 'test', 'video_watching'], beaten
    assert beaten['bans']['known'] is True  # the job's project, not the one asked about


def test_the_last_copy_counts_however_old(api):  # noqa: F811
    center, call, _ = api
    incident(center)
    old = time.time() - 90 * 86400
    store.save(center, bans.normalize(settings(test={'exceptAccounts': ['gpt/maha']})), 'fake-herder', now=old)
    status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1'})
    assert claimed['job']['bans']['age_seconds'] >= 90 * 86400 - 1
    status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'start': {'instance': 'maha-dot'}})
    assert beaten['bans']['fetched_at'] == claimed['job']['bans']['fetched_at']
    assert (beaten['start']['verdict'], beaten['start']['reason']) == ('refused', MAHA.format('test'))


def test_without_any_copy_the_job_says_so_and_nothing_starts(api):  # noqa: F811
    center, call, _ = api
    incident(center)
    status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1'})
    assert claimed['job']['bans'] == {'source': None, 'fetched_at': None, 'fetched': None, 'age_seconds': None, 'known': False,
                                      'project': 'test', **EMPTY_BRIEF}
    for start in ({'instance': 'sol-box', 'model': 'opencodex/gpt-6.2-sol-high'}, {'instance': 'codex'}, {}):
        status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'start': start})
        assert status == 200 and beaten['start']['verdict'] == 'unknown', beaten  # a bad `start` never costs the lease
    assert center.service_health()['herder_bans'] == {'copy': False}


def test_an_empty_list_never_erases_the_copy_and_never_fails_the_call(api):  # noqa: F811
    center, call, _ = api
    incident(center)
    call('/v1/repair-jobs/claim', {'request_key': 'k1', 'bans': settings()})
    claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1', 'bans': settings(test={'exceptAccounts': ['gpt/maha']})})[1]
    before = store.load(center)
    assert before['view']['projects']['no-maha']['exceptAccounts'] == ['gpt/maha']
    for empty in ({}, {'projects': {}}, None, 'x', {'projects': {'no-maha': {'exceptAccounts': 'gpt/maha'}}}, [1, 2]):
        status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'bans': empty, 'start': {'instance': 'maha-dot'}})
        assert status == 200 and beaten['bans']['exceptAccounts'] == ['gpt/maha'], (empty, beaten)
        assert beaten['start']['verdict'] == 'refused'
    assert store.load(center) == before


def test_a_claim_without_a_job_still_keeps_the_live_list(api):  # noqa: F811
    center, call, _ = api
    status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1', 'bans': settings()})
    assert (status, claimed) == (200, {'job': None})
    assert store.load(center)['view']['projects']['no-maha']['exceptAccounts'] == ['gpt/maha']


def test_a_refused_heartbeat_changes_no_copy(api):  # noqa: F811
    center, call, _ = api
    incident(center)
    claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1', 'bans': settings(test={'exceptAccounts': ['gpt/maha']})})[1]
    before = store.load(center)
    fresh = settings(test={'without': ['Claude']})
    for status, path, body in ((409, heartbeat_path(claimed), {'request_key': 'another-key', 'bans': fresh}),
                               (404, '/v1/repair-jobs/none/heartbeat', {'request_key': 'k1', 'bans': fresh})):
        assert call(path, body)[0] == status and store.load(center) == before, (status, path)
    status, beaten = call(heartbeat_path(claimed), {'request_key': 'k1', 'bans': fresh})
    assert status == 200 and store.load(center)['view']['projects']['test']['without'] == ['Claude']


def get_health(center):
    server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(center, 'health', 'mcp'))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/health', headers={'Authorization': 'Bearer health'})
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_health_shows_the_dated_copy_and_keeps_its_status(api):  # noqa: F811
    center, call, _ = api
    before = center.service_health()
    call('/v1/repair-jobs/claim', {'request_key': 'k1', 'bans': settings()})
    status, shown = get_health(center)
    copy = shown['herder_bans']
    assert (copy['copy'], copy['source'], copy['age_seconds'] < 5) == (True, 'fake-herder', True)
    assert time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(copy['fetched_at'])) == copy['fetched']
    assert copy['projects'] == {'no-maha': {'exceptAccounts': ['gpt/maha']},
                                'video_watching': {'without': ['Claude'], 'exceptAccounts': ['gpt/maha']}}
    assert 'sizes' not in json.dumps(copy) and shown['status'] == before['status']
    assert before['herder_bans'] == {'copy': False} and status in (200, 503)


def test_the_command_line_shows_the_copy_or_refreshes_it_by_hand(api, capsys, monkeypatch, tmp_path):  # noqa: F811
    center, _, _ = api
    monkeypatch.setenv('NOTIFY_CENTER_DB', str(Path(center._connection.execute('PRAGMA database_list').fetchone()[2])))
    assert store.main([]) == 0 and json.loads(capsys.readouterr().out) == {'copy': False}
    source = tmp_path / 'worker-models.json'
    source.write_text(json.dumps(settings()))
    assert store.main(['--worker-models', str(source)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown['source'] == 'cli' and shown['age_seconds'] < 5 and shown['view'] == bans.normalize(settings())
    assert store.load(center)['source'] == 'cli'
    source.write_text(json.dumps({'projects': {}}))
    assert store.main(['--worker-models', str(source)]) == 1
    assert json.loads(capsys.readouterr().out)['copy'] is False
    assert store.load(center)['view'] == bans.normalize(settings())  # an empty file changes nothing
    NotificationCenter(tmp_path / 'fresh.db', {})
    monkeypatch.setenv('NOTIFY_CENTER_DB', str(tmp_path / 'fresh.db'))
    assert store.main([]) == 0 and json.loads(capsys.readouterr().out) == {'copy': False}  # herder optional: no table yet


def test_the_command_line_reads_a_mesh_store_through_its_socket(api, monkeypatch):  # noqa: F811
    center, _, _ = api
    file = center._connection.execute('PRAGMA database_list').fetchone()[2]
    opened = []

    def connect(path, readonly):
        opened.append((path, readonly))
        return sqlite3.connect(f'file:{file}?mode=ro', uri=True)
    monkeypatch.setenv('NOTIFY_CENTER_DB', 'mesh:/run/noticeplace-mesh/sql.sock')
    monkeypatch.setattr('notification_center.mesh_store.connect', connect)
    assert store.main([]) == 0
    assert opened == [('mesh:/run/noticeplace-mesh/sql.sock', True)]
