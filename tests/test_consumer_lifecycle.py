import tempfile
import unittest
import io
import json
import urllib.error
from pathlib import Path
from notification_center.consumer_lifecycle import SourceVerifier, VerificationPending


class SourceVerifierTests(unittest.TestCase):
    def test_rejected_stale_requires_bound_superseding_request(self):
        for change in ('unchanged', 'foreign-host', 'invalid-generation'):
            with self.subTest(change=change), tempfile.TemporaryDirectory(
                    dir=Path(__file__).resolve().parents[1] / '.tmp') as directory:
                request = self.request()
                lifecycle = dict(request, group=dict(request['group']))
                if change != 'unchanged':
                    lifecycle.update(request_id='check_2', generation=3)
                if change == 'foreign-host':
                    lifecycle['group']['host_id'] = 'other'
                if change == 'invalid-generation':
                    lifecycle['generation'] = True
                posts = []
                def transport(method, path, body=None, key=None):
                    if method == 'POST':
                        posts.append(key)
                        raise urllib.error.HTTPError('http://test', 400, 'Bad Request', {},
                            io.BytesIO(b'{"error":"stale verification request or generation"}'))
                    if path.startswith('/v1/incidents/'):
                        return {'lifecycle': lifecycle}
                    return {'requests': [request]}
                client = SourceVerifier('http://test', 'secret', 'health', 'host:100', '100',
                                        directory, transport=transport)
                with self.assertRaises(urllib.error.HTTPError):
                    client.tick(lambda _: dict(observed_state='healthy', evidence_refs=['fresh']))
                with self.assertRaises(VerificationPending):
                    client.tick(lambda _: self.fail('must not probe without supersession proof'))
                self.assertEqual(1, len(posts))

    def lost_answer(self, directory, answers, current=None):
        """A client whose POSTs answer in turn: a receipt, or an error to raise."""
        posts, answers = [], list(answers)
        def transport(method, path, body=None, key=None):
            if method == 'POST':
                posts.append((key, json.dumps(body, sort_keys=True)))
                answer = answers.pop(0)
                if isinstance(answer, tuple):
                    raise urllib.error.HTTPError('http://test', answer[0], 'Error', {},
                        io.BytesIO(json.dumps({'error': answer[1]}).encode()))
                if isinstance(answer, Exception):
                    raise answer
                return answer
            if path.startswith('/v1/incidents/'):
                return {'lifecycle': current or self.request()}
            return {'requests': [current or self.request()]}
        return SourceVerifier('http://test', 'secret', 'health', 'host:100', '100',
                              directory, transport=transport), posts

    def scratch(self):
        return tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.tmp')

    def healthy(self, _group):
        return dict(observed_state='healthy', evidence_refs=['fresh'])

    def test_lost_answer_is_settled_by_the_same_key_and_checks_go_on(self):
        # One lost answer used to silence a source for good: found on
        # 30.12.2026 in six live sources, the oldest silent for a month.
        fresh = dict(self.request(), request_id='check_2', generation=3)
        for refusal in ('stale verification request or generation', 'incident is terminal',
                        'verification request already has a terminal result'):
            with self.subTest(refusal=refusal), self.scratch() as directory:
                receipt = {'observed_state': 'healthy', 'generation': 3}
                client, posts = self.lost_answer(
                    directory, [TimeoutError('lost'), (400, refusal), receipt], current=fresh)
                with self.assertRaises(TimeoutError):
                    client.tick(self.healthy)
                self.assertEqual([receipt], client.tick(self.healthy))
                self.assertEqual(posts[0], posts[1])
                self.assertNotEqual(posts[0][0], posts[2][0])

    def test_unsettled_answer_stays_fenced_and_is_never_measured_anew(self):
        for again in (TimeoutError('lost'), (500, 'stale verification request or generation'),
                      (401, 'invalid bearer token')):
            with self.subTest(again=again), self.scratch() as directory:
                client, posts = self.lost_answer(directory, [TimeoutError('lost'), again])
                with self.assertRaises(TimeoutError):
                    client.tick(self.healthy)
                with self.assertRaises(VerificationPending):
                    client.tick(lambda _: self.fail('the first submission is not settled yet'))
                self.assertEqual(posts[0], posts[1])

    def test_definitive_stale_rejection_can_check_new_generation_without_replay(self):
        from notification_center.core import NotificationCenter, ValidationError
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.tmp') as directory:
            center = NotificationCenter(Path(directory) / 'center.db', {
                'source': {'project': 'health', 'max_severity': 'emergency',
                           'principal_id': 'probe', 'incident_role': 'verifier',
                           'verification_sources': ['host:100']},
                'executor': {'project': 'health', 'max_severity': 'emergency',
                             'principal_id': 'worker', 'incident_role': 'executor'}})
            self.addCleanup(center._connection.close)
            event = dict(schema='notify.event.v1', kind='incident', severity='notice',
                         project='health', recipient='health', title='Disk', dedup_key='disk',
                         event_type='health.degraded', source_id='host:100', host_id='100',
                         signal_type='disk', correlation_id='episode')
            incident = center.create_event('source', 'open', event)['incident_id']
            center.record_work_finished('executor', incident, 'finish',
                                        dict(attempt_id='one', session_id='session', harness='codex'))
            posts = []
            def transport(method, path, body=None, key=None):
                if method == 'POST':
                    posts.append((key, body['request_id']))
                    if len(posts) == 1:
                        center.create_event('source', 'concurrent', event)
                    try:
                        return center.record_source_check('source', incident, key, body)
                    except ValidationError as error:
                        # Same mapping as the actual HTTP API, without a network fixture.
                        raise urllib.error.HTTPError('http://test' + path, 400, 'Bad Request', {},
                            io.BytesIO(json.dumps({'error': str(error)}).encode())) from error
                if path.startswith('/v1/incidents/'):
                    return center.get_incident(incident)
                return {'requests': center.due_source_checks('source', 'health', 'host:100')}
            client = SourceVerifier('http://test', 'source', 'health', 'host:100', '100',
                                    Path(directory) / 'source', transport=transport)
            probe = lambda _: dict(observed_state='healthy', evidence_refs=['fresh:disk:20'])
            with self.assertRaises(urllib.error.HTTPError):
                client.tick(probe)
            receipts = client.tick(probe)
            self.assertEqual('healthy', receipts[0]['observed_state'])
            self.assertEqual('resolved', center.get_incident(incident)['state'])
            self.assertEqual(2, len(posts))
            self.assertNotEqual(posts[0][0], posts[1][0])
            self.assertNotEqual(posts[0][1], posts[1][1])

    def request(self, signal='disk'):
        return {'incident_id': 'inc_1', 'request_id': 'check_1', 'generation': 2,
                'group': {'project': 'health', 'source_id': 'host:100', 'host_id': '100',
                          'signal_type': signal, 'problem_type': signal}}

    def test_probe_runs_after_pull_and_before_submit(self):
        calls = []
        def transport(method, path, body=None, key=None):
            calls.append(method)
            if method == 'GET':
                return {'requests': [self.request()]}
            self.assertEqual(body['observed_state'], 'degraded')
            self.assertTrue(key)
            return {'observed_state': 'degraded'}
        def probe(group):
            calls.append('probe:' + group['signal_type'])
            return {'observed_state': 'degraded', 'evidence_refs': ['fresh:disk:91']}
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.tmp') as directory:
            client = SourceVerifier('http://test', 'secret', 'health', 'host:100', '100', directory, transport=transport)
            client.tick(probe)
            self.assertEqual(calls, ['GET', 'probe:disk', 'POST'])
            self.assertNotIn('secret', Path(directory, 'verification.json').read_text())

    def test_server_that_never_saw_the_submission_accepts_the_same_one(self):
        with self.scratch() as directory:
            receipt = {'observed_state': 'healthy', 'generation': 2}
            client, posts = self.lost_answer(directory, [ConnectionResetError('lost'), receipt, receipt])
            with self.assertRaises(ConnectionResetError):
                client.tick(self.healthy)
            self.assertEqual(receipt, client.tick(self.healthy)[0])
            self.assertEqual(posts[0], posts[1])

    def test_wrong_host_never_probes_or_posts(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.tmp') as directory:
            client = SourceVerifier('http://test', 'secret', 'health', 'host:100', 'other', directory,
                                    transport=lambda *args: {'requests': [self.request()]})
            self.assertEqual([], client.tick(lambda _: self.fail('wrong host')))

    def test_unknown_admission_reconciles_exact_server_receipt_without_replay(self):
        from notification_center.core import NotificationCenter
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.tmp') as directory:
            center = NotificationCenter(Path(directory) / 'center.db', {
                'source': {'project': 'health', 'max_severity': 'emergency',
                           'principal_id': 'probe', 'incident_role': 'verifier',
                           'verification_sources': ['host:100']},
                'executor': {'project': 'health', 'max_severity': 'emergency',
                             'principal_id': 'worker', 'incident_role': 'executor'}})
            self.addCleanup(center._connection.close)
            event = dict(schema='notify.event.v1', kind='incident', severity='notice',
                         project='health', recipient='health', title='Disk', body='Disk full',
                         dedup_key='disk', event_type='health.degraded', source_id='host:100',
                         host_id='100', signal_type='disk', correlation_id='episode')
            incident = center.create_event('source', 'open', event)['incident_id']
            center.record_work_finished('executor', incident, 'finish',
                                        dict(attempt_id='one', session_id='session', harness='codex'))
            posts = []
            def transport(method, path, body=None, key=None):
                if method == 'POST':
                    posts.append(key)
                    center.record_source_check('source', incident, key, body)
                    raise TimeoutError('server committed but response lost')
                if path.startswith('/v1/incidents/'):
                    return center.get_incident(incident)
                return {'requests': center.due_source_checks('source', 'health', 'host:100')}
            client = SourceVerifier('http://test', 'source', 'health', 'host:100', '100',
                                    Path(directory) / 'source', transport=transport)
            with self.assertRaises(TimeoutError):
                client.tick(lambda _: {'observed_state': 'healthy', 'evidence_refs': ['fresh:disk:20']})
            self.assertEqual('resolved', center.get_incident(incident)['state'])
            reconciled = client.tick(lambda _: self.fail('must not re-probe'))
            self.assertEqual('healthy', reconciled[0]['observed_state'])
            self.assertEqual(1, len(reconciled))
            self.assertEqual(1, len(posts))

    def test_lost_degraded_reply_reconciles_after_server_rotates_round_nonce(self):
        from notification_center.core import NotificationCenter
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.tmp') as directory:
            center=NotificationCenter(Path(directory)/'center.db',{
                'source':{'project':'health','max_severity':'emergency','principal_id':'probe','incident_role':'verifier','verification_sources':['host:100']},
                'executor':{'project':'health','max_severity':'emergency','principal_id':'worker','incident_role':'executor'}})
            self.addCleanup(center._connection.close)
            event=dict(schema='notify.event.v1',kind='incident',severity='notice',project='health',recipient='health',title='Disk',dedup_key='disk',event_type='health.degraded',source_id='host:100',host_id='100',signal_type='disk',correlation_id='episode')
            incident=center.create_event('source','open',event)['incident_id']
            initial=center.record_work_finished('executor',incident,'finish',dict(attempt_id='one',session_id='session',harness='codex'))
            posts=[]
            def transport(method,path,body=None,key=None):
                if method=='POST':
                    posts.append(key)
                    center.record_source_check('source',incident,key,body)
                    raise TimeoutError('accepted reply lost')
                if path.startswith('/v1/incidents/'):
                    return center.get_incident(incident)
                return {'requests':center.due_source_checks('source','health','host:100')}
            client=SourceVerifier('http://test','source','health','host:100','100',Path(directory)/'source',transport=transport)
            with self.assertRaises(TimeoutError):
                client.tick(lambda _:dict(observed_state='degraded',evidence_refs=['fresh:disk:91']))
            self.assertNotEqual(initial['request_id'],center.get_incident(incident)['lifecycle']['request_id'])
            result=client.tick(lambda _:self.fail('must reconcile without a new probe'))
            self.assertEqual('degraded',result[0]['observed_state'])
            self.assertEqual(1,len(posts))
            self.assertEqual('open',center.get_incident(incident)['state'])
