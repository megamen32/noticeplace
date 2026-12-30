import io
import json
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler
from watch import decision, new_recording, probe, question, remember, right_answer, tick

import pytest


def serve(handler):
    server = HTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    return server, thread, 'http://127.0.0.1:%s' % server.server_port


def recording(samples):
    out = io.BytesIO()
    with wave.open(out, 'wb') as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(24000)
        sound.writeframes(samples)
    return out.getvalue()


def test_every_recording_is_new_but_says_the_same():
    # Whisper answered a file it had seen from memory in 0.06 s, whatever state the model was in.
    first, second = (new_recording(recording(b'\x01\x02'*50), silence) for silence in (3, 4))
    assert first != second
    with wave.open(io.BytesIO(second)) as sound:
        assert sound.getframerate() == 24000
        assert sound.readframes(sound.getnframes()) == b'\x01\x02'*50 + bytes(2*4)
    assert new_recording(b'OggSsound', 3) == b'OggSsound'


def test_an_uploaded_recording_differs_every_time(tmp_path):
    (tmp_path/'phrase.wav').write_bytes(recording(b'\x01\x02'*50))
    lengths = {len(question(dict(upload=tmp_path/'phrase.wav'))[1]) for _ in range(20)}
    assert len(lengths) > 1


def test_a_form_question():
    assert question(dict(form={'text': 'Раз два'})) == (
        'application/x-www-form-urlencoded', b'text=%D0%A0%D0%B0%D0%B7+%D0%B4%D0%B2%D0%B0')


def test_morning(tmp_path):
    scope = dict(project='test', max_severity='emergency', principal_id='watch')
    center = NotificationCenter(tmp_path/'db', {'fixture': scope, 'verify': dict(scope, incident_role='verifier', verification_sources=['edge'])})
    server, thread, url = serve(build_handler(center, 'private', 'fixture-mcp'))
    token = tmp_path/'token'
    token.write_text('fixture')
    verifier = tmp_path/'verifier'
    verifier.write_text('verify')
    cfg = dict(project='test', group='edge', center=url, token_file=token, verifier_file=verifier,
               targets={'login': {'role':'signin'}, 'orders': {}, 'worker': {'node':'worker'}})
    start = time.time()
    transitions = []
    try:
        with patch('time.time') as clock, patch('watch.probe') as check:
            for seconds in range(0, 42*60, 30):
                clock.return_value = start + seconds
                # 07:02 login fails, orders stays down until the 07:31 node observation.
                def healthy(target):
                    if 'node' in target:
                        return not 1740 <= seconds < 1860
                    return seconds >= (540 if 'role' in target else 1800)

                check.side_effect = healthy
                for copy in ('a','b'):
                    tick(cfg, tmp_path/copy, telegram_base=url)
                rows = center._connection.execute('select severity,state from incidents').fetchall()
                assert len(rows) <= 1
                if rows:
                    state = 'recovery' if rows[0][1]=='resolved' else rows[0][0]
                    if not transitions or transitions[-1][1] != state:
                        transitions.append((seconds,state))
        assert [s for _,s in transitions] == ['emergency','recovery']
        assert 60 <= transitions[0][0] <= 120 and transitions[1][0] >= 1860
        print('Two replicas, seconds from 07:02:', transitions)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        center._connection.close()


def test_fallback_and_redirect(tmp_path):
    messages = []
    class Fake(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302 if self.path == '/app' else 500)
            self.send_header('Location','https://login.example.org/start')
            self.end_headers()

        def do_POST(self):
            assert self.path == '/botfixture/sendMessage'
            messages.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server, thread, url = serve(Fake)
    token = tmp_path/'token'
    token.write_text('fixture')
    target = dict(url=url+'/app', redirect='https://login.example.org/start')
    try:
        assert probe(target) and not probe(dict(target,url=url+'/bad'))
        assert not probe(dict(target, redirect='https://other.example.org'))
        cfg = dict(project='test',group='edge',center=url,token_file=token,verifier_file=token,telegram_token_file=token,
                   chat_id='test',targets={'app':target})
        for _ in range(5):
            tick(cfg,tmp_path/'state',telegram_base=url)
        assert len(messages)==1 and 'Notice Place' in messages[0]['text']
        print('Fake Telegram messages:',len(messages))
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_causes():
    targets = {'a':{}, 'b':{}, 'login':{'role':'signin'}, 'worker':{'node':'worker'}}
    assert decision(targets, ['a'])[0]=='critical'
    for failed in (['login'],['worker'],['a','b']):
        assert decision(targets, failed)[0]=='emergency'


@pytest.mark.parametrize('expected, body, right', [
    ({'dimensions': 3}, b'{"data":[{"embedding":[0.1,0.2,0.3]}]}', True),
    ({'dimensions': 3}, b'{"data":[{"embedding":[0.1,0.2]}]}', False),
    ({'dimensions': 3}, b'{"data":[{"embedding":[0,0,0]}]}', False),
    ({'words': ['раз', 'два']}, '{"text":"Раз, два, три."}'.encode(), True),
    ({'words': ['раз']}, b'{"text":""}', False),
    ({'sound_bytes': 6}, b'RIFF12', True),
    ({'sound_bytes': 6}, b'<html>', False),
    ({'sound_bytes': 600}, b'RIFF12', False),
])
def test_an_answer_is_judged_by_its_content(expected, body, right):
    assert right_answer(expected, body) is right


@pytest.mark.parametrize('broken', [b'RIFF', b'RIFF\x04\x00\x00\x00JUNK'])
def test_a_broken_recording_does_not_stop_the_watch(tmp_path, broken):
    sound = tmp_path / 'probe.wav'
    sound.write_bytes(broken)
    assert probe({'url': 'http://127.0.0.1:9/', 'upload': str(sound), 'answer': {'words': ['a']}}) is False


def test_partial_failure_is_seen_only_with_a_longer_memory():
    def misses(last, results):
        history = {}
        for ok in results:
            history = remember(history, ['a'], [] if ok else ['a'], last)
        return sum(history['a'])

    every_third_fails = [True, True, False] * 3
    assert misses(3, every_third_fails) == 1
    assert misses(10, every_third_fails) == 3
    assert misses(3, [False, False, False]) == 3


def test_a_page_that_opens_does_not_hide_a_dead_model(tmp_path):
    """30.12.2026: the front page answered 401, every request 502, and nobody was told."""
    asked = []
    model = {'alive': False}

    class Service(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            asked.append((self.path, self.headers['Authorization'], self.headers['Content-Type'], body))
            self.send_response(200 if model['alive'] else 502)
            self.end_headers()
            self.wfile.write(b'{"data":[{"embedding":[1,2]}],"text":"\xd1\x80\xd0\xb0\xd0\xb7"}')

        def log_message(self, *_):
            pass

    server, thread, url = serve(Service)
    scope = dict(project='test', max_severity='emergency', principal_id='watch')
    center = NotificationCenter(tmp_path/'db', {'fixture': scope, 'verify': dict(
        scope, incident_role='verifier', verification_sources=['embeddings'])})
    center_server, center_thread, center_url = serve(build_handler(center, 'private', 'fixture-mcp'))
    for name in ('fixture', 'verify', 'key'):
        (tmp_path/name).write_text(name)
    (tmp_path/'phrase.wav').write_bytes(b'OggSsound')
    embed = dict(url=url+'/v1/embeddings', token_file=tmp_path/'key', ask={'input': 'Привет'}, answer={'dimensions': 2})
    hear = dict(url=url+'/v1/audio/transcriptions', upload=tmp_path/'phrase.wav', ask={'model': 'whisper-1'},
                answer={'words': ['раз']})
    cfg = dict(project='test', group='embeddings', center=center_url, token_file=tmp_path/'fixture',
               verifier_file=tmp_path/'verify', targets={'Эмбеддинги': embed}, about='Где живёт: K3s')
    try:
        assert not probe(embed)
        start = time.time()
        with patch('time.time') as clock:
            for seconds in range(0, 1800, 60):
                clock.return_value = start + seconds
                model['alive'] = seconds >= 600
                tick(cfg, tmp_path/'state', telegram_base=url)
                row = center._connection.execute('select severity,state,title,body from incidents').fetchone()
                if seconds == 540:
                    assert tuple(row) == ('critical', 'open', 'Сервис недоступен: Эмбеддинги',
                                          'Затронуты: Эмбеддинги\nГде живёт: K3s')
        assert row[1] == 'resolved'
        assert asked[-1][:3] == ('/v1/embeddings', 'Bearer key', 'application/json')
        assert probe(hear) and b'OggSsound' in asked[-1][3] and b'whisper-1' in asked[-1][3]
    finally:
        for running, worker in ((server, thread), (center_server, center_thread)):
            running.shutdown()
            worker.join()
            running.server_close()
        center._connection.close()
