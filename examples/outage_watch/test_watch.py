import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler
from watch import decision, probe, tick


def serve(handler):
    server = HTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    return server, thread, 'http://127.0.0.1:%s' % server.server_port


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
