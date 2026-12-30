"""Focused integration: ordered durable calls, no replay, exact budget authority.

No network/device/provider. Expected3s/emergency30s, CPU1/RAM512MiB/tasks128.
"""
import hashlib
import io
import json
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime
from unittest.mock import patch
from pathlib import Path

from notification_center.core import NotificationCenter, ValidationError
from notification_center.http_api import DeliveryWorker, MatrixCallSender
from notification_center.incident_call_chain import (
    HTTP_ERROR_BODY_LIMIT,
    ORDER,
    IncidentCallSender,
    receipt_projection,
)

MISSED={'answered':False,'ended':True,'safe_to_fallback':True,'status':'unanswered'}
# The request ids UserIO publishes for the incident and the delivery key of this fixture.
SCOPED_REQUEST_ID='noticeplace:c87a232d36f21e74250440fccc64bc159ccf2c25a71b5f8a0acea64d199d086e'
SCOPED_SHORT_KEY_REQUEST_ID='noticeplace:3a22563e2667f006e743520c9eac29df0fc9024b2d2f83187f2c576bc28c6194'


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.center=NotificationCenter(Path(self.temp.name)/'db',
            {'producer':{'project':'test','max_severity':'emergency'}},default_quiet_hours=[])
        self.calls=[]
        class Message:
            def send(this,payload): return {'message_id':17,'chat_id':'42'}
        class Sender:
            def __init__(this,name,result): this.name,this.result=name,result
            def send(this,payload,key):
                self.calls.append(this.name)
                if isinstance(this.result,Exception): raise this.result
                return this.result
        class Phone:
            can_phone_call=True
            def phone_call(this,payload): self.calls.append('phone');return {'callId':'fake-call','answered':True}
        self.matrix=Sender('matrix',dict(MISSED));self.telegram=Sender('telegram',dict(MISSED))
        self.worker=DeliveryWorker(self.center,Message(),matrix_call=self.matrix,
            telegram_call=self.telegram,android_phone=Phone(),incident_call_order=ORDER,
            android_phone_quiet_start_hour=0,android_phone_quiet_end_hour=0)
        self.event=dict(schema='notify.event.v1',project='test',recipient='me',kind='incident',
            severity='critical',title='Сервис недоступен',body='Требуется проверка',dedup_key='service')

    def tearDown(self): self.temp.cleanup()

    def start(self,event=None,key='initial'):
        created=self.center.create_event('producer',key,event or self.event)
        # Non-emergency incidents interrupt only for an actual pending question.
        # This fixture exercises the admitted call chain, not quiet detection.
        if (event or self.event)['severity'] != 'emergency':
            self.center.create_human_request('producer', {
                'schema':'ask_human.request.v1','request_id':'question:'+key,
                'project':'test','recipient':'me','mode':'question',
                'message':'Выбрать разрешённый вариант восстановления?',
                'incident_id':created['incident_id'],'allowed_actors':['fixture:operator']})
            self.center._schedule_delivery(created['incident_id'],'telegram.main','initial',0)
        rows=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='message')
        for row in rows:self.worker.deliver(row)
        return created['incident_id']

    def step(self):
        rows=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')
        for row in rows:self.worker.deliver(row)
        return rows

    def rows(self): return self.center._connection.execute("SELECT * FROM deliveries WHERE channel LIKE '%.call' ORDER BY created_at,rowid").fetchall()

    def test_fresh_emergency_can_escalate_after_old_card_owner_recovered_with_unknown_send(self):
        now = time.time()

        def new_episode(host):
            return self.center.create_event('producer', host, {
                **self.event, 'severity': 'emergency', 'event_type': 'health.degraded',
                'signal_type': 'service-down', 'source_id': 'host:' + host,
                'host_id': host, 'correlation_id': host + '-episode',
            })

        # A minute inside the one-day limit, or a tick of the real clock makes the card stale.
        with patch('notification_center.core.time.time', return_value=now - 86400 + 60):
            original = new_episode('original')
            original_id = original['incident_id']
            delivery_id = original['initial_delivery_id']
            claim = self.center.claim_due_deliveries(delivery_id=delivery_id)[0]
            self.assertTrue(self.center.reserve_delivery_send(delivery_id, claim['claimed_at'], claim['attempt']))
            self.center.complete_delivery(delivery_id, 'uncertain', 'lost card receipt',
                                          claimed_at=claim['claimed_at'], attempt=claim['attempt'],
                                          schedule_failure_neighbours=False)
            sibling = new_episode('old-sibling')
            self.assertEqual(original_id, self.center.telegram_card_owner(sibling['incident_id']))
            with self.center._connection:
                self.center._connection.execute(
                    "UPDATE incidents SET state='resolved',resolved_at=? WHERE id=?",
                    (time.time(), original_id),
                )

        fresh = new_episode('fresh')
        fresh_id = fresh['incident_id']
        claim = self.center.claim_due_deliveries(delivery_id=fresh['initial_delivery_id'])[0]
        self.worker.deliver(claim)
        self.assertEqual([(fresh_id, 'matrix.call')], [(row['incident_id'], row['channel']) for row in self.rows()])
        self.assertEqual(fresh_id, self.center.telegram_card_owner(fresh_id))
        newest = new_episode('fresh-sibling')
        self.assertEqual(fresh_id, self.center.telegram_card_owner(newest['incident_id']))
        self.assertEqual('reconciliation_pending', self.center._connection.execute(
            'SELECT status FROM deliveries WHERE id=?', (delivery_id,)).fetchone()[0])

    def test_signal_returning_after_silent_close_alerts_again_as_a_new_incident(self):
        from notification_center import web_push
        from notification_center.retention import close_silent_incidents
        with patch.dict('os.environ', {'NOTIFY_PUSH_KEY': 'fixture-key', 'NOTIFY_PUSH_OWNER': 'me'}), \
                patch.object(web_push, 'config', return_value={'enabled': True}):
            with self.center._connection:
                self.center._connection.execute(
                    "INSERT INTO push_subscriptions VALUES ('device-1','me','https://push.example/x','{}',1)")
            first = self.start(event=dict(self.event, severity='emergency'))
            first_keys = {r[0] for r in self.center._connection.execute(
                'SELECT delivery_key FROM deliveries WHERE incident_id=?', (first,))}
            self.assertIn(f'{first}:telegram.main:initial', first_keys)
            with self.center._connection:
                self.center._connection.execute(
                    "UPDATE deliveries SET status='cancelled' WHERE incident_id=? AND channel='matrix.call'",
                    (first,),
                )
                self.center._connection.execute('UPDATE incidents SET updated_at=1,last_signal_at=1 WHERE id=?', (first,))
            self.assertEqual(1, close_silent_incidents(self.center._connection, now=1 + 15 * 86400))
            self.assertEqual('closed_silent', self.center.get_incident(first)['state'])
            second = self.start(event=dict(self.event, severity='emergency'), key='after-silence')
        self.assertNotEqual(first, second)
        self.assertEqual('closed_silent', self.center.get_incident(first)['state'])
        fresh = self.center.get_incident(second)
        self.assertEqual(('open', 1), (fresh['state'], fresh['occurrences']))
        channels = {(r['channel'], r['delivery_key']) for r in self.center._connection.execute(
            'SELECT channel, delivery_key FROM deliveries WHERE incident_id=?', (second,))}
        self.assertIn(('telegram.main', f'{second}:telegram.main:initial'), channels)
        self.assertIn(('web.push', f'{second}:web.push:open:device-1'), channels)
        self.assertEqual(['matrix.call'], [r['channel'] for r in self.rows() if r['incident_id'] == second])
        self.step()
        self.assertEqual(['matrix'], self.calls)
        link = self.center._connection.execute(
            "SELECT payload_json FROM audit_events WHERE incident_id=? AND type='incident_returned_after_silence'",
            (second,)).fetchone()
        self.assertIsNotNone(link)
        self.assertEqual(first, json.loads(link[0])['previous_incident_id'])

    def test_serial_fallback_uses_one_episode_and_retains_phone_ack_receipt(self):
        self.start();self.assertEqual(['matrix.call'],[r['channel'] for r in self.rows()])
        self.step();self.assertEqual(['matrix'],self.calls)
        self.step();self.assertEqual(['matrix','telegram'],self.calls)
        self.step();self.assertEqual(['matrix','telegram','phone'],self.calls)
        self.assertEqual(0,len(self.step()))
        self.assertEqual('fake-call',json.loads(self.rows()[-1]['result_json'])['callId'])

    def test_answered_matrix_call_stops_chain_even_without_spoken_ack(self):
        self.matrix.result={'ok':True,'answered':True,'acknowledged':False,'ended':False,
            'safe_to_fallback':False,'status':'active','target':'owner','channel':'matrix','actor':'matrix:owner'}
        self.start();self.step()
        self.assertEqual('sent',self.rows()[0]['status'])
        self.assertEqual(['matrix'],self.calls)
        self.assertEqual(1,len(self.rows()))

    def test_answered_matrix_call_with_explicit_ack_stops_fallback(self):
        self.matrix.result={'ok':True,'answered':True,'acknowledged':True,'ended':False,
            'safe_to_fallback':False,'status':'active','target':'owner','channel':'matrix','actor':'matrix:owner'}
        self.start();self.step()
        self.assertEqual(['matrix'],self.calls)
        self.assertEqual('sent',self.rows()[0]['status'])
        self.assertEqual(1,len(self.rows()))

    def test_matrix_answer_stops_and_is_not_replaced_by_late_failure(self):
        self.matrix.result={'answered':True,'acknowledged':True,'actor':'matrix:owner'}
        incident=self.start();first=self.step()[0]
        self.assertEqual('acknowledged',self.center.get_incident(incident)['state'])
        self.center.complete_delivery(first['id'],'failed',result=MISSED)
        self.assertEqual(['matrix'],self.calls)
        self.assertEqual(['matrix.call'],[r['channel'] for r in self.rows()])
        self.assertIs(True,json.loads(self.rows()[0]['result_json'])['answered'])

    def test_telegram_answer_stops_before_phone(self):
        self.telegram.result={'answered':True,'acknowledged':True,'actor':'telegram:owner'}
        self.start();self.step();self.step();self.step()
        self.assertEqual(['matrix','telegram'],self.calls)

    def test_pending_then_refusal_reaches_phone_once(self):
        self.matrix.result={'uncertain':True}
        def reject(request, timeout):
            self.calls.append('telegram')
            raise urllib.error.HTTPError(request.full_url,409,'conflict',{},io.BytesIO(
                b'{"error":"existing account-bound Telegram relay required"}'))
        self.worker._telegram_call=IncidentCallSender('http://fixture/v1/calls/telegram/noticeplace','fake',runner=reject)
        self.start(); self.step()
        with patch('time.time',return_value=time.time()+181):
            self.step(); self.step(); self.step()
        self.assertEqual(['matrix','telegram','phone'],self.calls)
        health=self.center.service_health()
        self.assertTrue(health['calls']['android.phone.call']['last_confirmed_at'])
        self.assertFalse(health['calls_ok'])
        self.assertEqual(1,health['calls']['telegram.call']['failures_since'])

    def test_missed_summary(self):
        from notification_center.agentcall_phone import AgentCallPhoneAdapter
        def reject(path, body, timeout):
            self.calls.append('phone')
            return b'{"ok":false,"error":"device offline +12025550147 token=private"}'
        self.worker._android_phone=AgentCallPhoneAdapter('fake',requester=reject)
        self.start(); self.step(); self.step(); self.step()
        phone=self.rows()[-1]
        for field in ('last_error','result_json'):
            self.assertIn('device offline',phone[field]); self.assertNotIn('202555',phone[field])
            self.assertNotIn('private',phone[field])
        with patch('time.time',return_value=time.time()+181):
            self.step(); self.step()
        from notification_center.http_api import TelegramSender, TelegramActionCodec
        self.worker._telegram=TelegramSender('fake','-100',action_codec=TelegramActionCodec('x'*32),
            center=self.center,severity_routes={'decisions':{'chat_id':'-100','message_thread_id':1}})
        response=io.BytesIO(b'{"ok":true,"result":{"message_id":42}}'); response.status=200
        with patch('urllib.request.urlopen',return_value=response) as network:
            for row in self.center.claim_due_deliveries(time.time()+182,channel_group='message'): self.worker.deliver(row)
        network.assert_called_once()
        self.assertEqual(['matrix','telegram','phone'],self.calls)
        request=network.call_args.args[0]
        self.assertTrue(request.full_url.endswith('/sendMessage'))
        data=urllib.parse.parse_qs(request.data.decode())
        self.assertEqual(['false'],data['disable_notification'])
        for name in ('Не дозвонился:', 'Matrix', 'Telegram', 'Телефон'): self.assertIn(name,data['text'][0])

    def test_ack_survives_restart_during_grace_period(self):
        self.matrix.result={'uncertain':True}
        incident=self.start(); self.step(); self.center.acknowledge_if_active(incident,'human')
        self.center=NotificationCenter(Path(self.temp.name)/'db',{},default_quiet_hours=[])
        with patch('time.time',return_value=time.time()+181):
            self.assertEqual([],self.step())
        self.assertEqual(['matrix'],self.calls)

    def test_expired_pending_call_chains_end_silently_but_recent_chain_advances(self):
        from notification_center.call_outcomes import resume_pending
        self.matrix.result={'uncertain':True}
        old_ids=[]
        for index in range(200):
            incident=self.start(dict(self.event, severity='emergency', dedup_key=f'old-{index}'), key=f'old-{index}')
            self.step()
            old_ids.append(incident)
        recent=self.start(dict(self.event, severity='emergency', dedup_key='recent'), key='recent')
        self.step()
        now=time.time()
        with self.center._connection:
            self.center._connection.execute("UPDATE deliveries SET updated_at=? WHERE status='reconciliation_pending'", (now-86400,))
            row=self.center._connection.execute("SELECT id FROM deliveries WHERE incident_id=? AND status='reconciliation_pending'",(recent,)).fetchone()
            self.center._connection.execute("UPDATE deliveries SET updated_at=? WHERE id=?",(now-240,row['id']))
        before=len(self.calls)
        with patch('notification_center.call_outcomes.time.time',return_value=now):
            resume_pending(self.center)
        self.assertEqual(before,len(self.calls))
        # The hour only forbids the next rung; the attempt stays on readback.
        self.assertEqual(200,self.center._connection.execute(
            "SELECT count(*) FROM deliveries WHERE incident_id IN (" + ','.join('?' for _ in old_ids)
            + ") AND status='reconciliation_pending'", old_ids).fetchone()[0])
        self.assertEqual(0,self.center._connection.execute(
            "SELECT count(*) FROM deliveries WHERE incident_id IN (" + ','.join('?' for _ in old_ids) + ") AND channel='telegram.call'", old_ids).fetchone()[0])
        self.assertEqual(1,self.center._connection.execute(
            "SELECT count(*) FROM deliveries WHERE incident_id=? AND channel='telegram.call'",(recent,)).fetchone()[0])
        self.assertEqual(0,self.center._connection.execute(
            "SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:calls-missed'").fetchone()[0])

    def test_late_refusal_does_not_make_an_old_chain_ring_again(self):
        from notification_center.call_outcomes import resume_pending
        self.matrix.result={'uncertain':True}
        self.start(); self.step()
        first=self.rows()[0]; now=time.time()
        with patch('notification_center.call_outcomes.time.time',return_value=now+600):
            resume_pending(self.center)
        self.assertEqual(['reconciliation_pending','queued'],[r['status'] for r in self.rows()])
        with self.center._connection:
            self.center._connection.execute("UPDATE deliveries SET updated_at=? WHERE id=?",(now-7200,first['id']))
            self.center._connection.execute("UPDATE call_problem_budgets SET last_attempt_at=?",(now-7200,))
        self.center.complete_delivery(first['id'],'failed','late refusal',reconciliation=True,result=dict(MISSED))
        self.step()
        self.assertEqual(['matrix'],self.calls)

    def test_uncertain_chain_goes_on_after_the_snooze_ends(self):
        from notification_center.call_outcomes import resume_pending
        self.matrix.result={'uncertain':True}
        incident=self.start(); self.step(); now=time.time()
        with self.center._connection:
            self.center._connection.execute("UPDATE incidents SET state='snoozed',snoozed_until=? WHERE id=?",(now+900,incident))
        for later,channels in ((600,1),(1200,2)):
            with patch('notification_center.call_outcomes.time.time',return_value=now+later):
                resume_pending(self.center)
            self.assertEqual(channels,len(self.rows()))

    def test_chain_older_than_an_hour_keeps_its_attempt_on_readback_until_late_receipt(self):
        from notification_center.call_outcomes import resume_pending
        self.matrix.result={'uncertain':True}
        incident=self.start(); self.step()
        row=self.rows()[0]
        now=time.time()
        with self.center._connection:
            self.center._connection.execute("UPDATE deliveries SET updated_at=? WHERE id=?",(now-3601,row['id']))
        with patch('notification_center.call_outcomes.time.time',return_value=now):
            resume_pending(self.center)
        self.assertEqual('reconciliation_pending',self.rows()[0]['status'])
        self.assertIn(row['id'],[d['id'] for d in self.center.reconciliation_pending_deliveries(100,['matrix.call'],now=now)])
        self.center.complete_delivery(row['id'],'sent','late receipt',reconciliation=True,
                                      result={'answered':True,'status':'answered'})
        self.assertEqual('sent',self.rows()[0]['status'])
        self.assertEqual(['matrix'],self.calls)
        self.assertEqual(['matrix.call'],[r['channel'] for r in self.rows()])
        self.assertEqual(incident,self.rows()[0]['incident_id'])

    def test_fenced_attempt_ends_by_the_checked_day_limit_without_calling(self):
        self.matrix.result={'uncertain':True}
        self.start(); self.step()
        row=self.rows()[0]
        target=json.loads(row['target_json']); target['incident_call_chain']['fenced_plan']={'matrix.call':{}}
        with self.center._connection:
            self.center._connection.execute("UPDATE deliveries SET target_json=?,created_at=?,updated_at=? WHERE id=?",
                (json.dumps(target),time.time()-86401,time.time()-86401,row['id']))
        before=len(self.calls)
        self.worker.reconcile_pending()
        self.assertEqual('failed',self.rows()[0]['status'])
        self.assertEqual(before,len(self.calls))
        self.assertEqual(1,len(self.rows()))
        self.assertEqual(0,self.center._connection.execute(
            "SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:calls-missed'").fetchone()[0])
        # A fresh fenced attempt still refuses an ordinary readback outcome.
        self.matrix.result={'uncertain':True}
        self.start(dict(self.event,dedup_key='fresh'),key='fresh'); self.step()
        fresh=self.rows()[-1]
        target=json.loads(fresh['target_json']); target['incident_call_chain']['fenced_plan']={'matrix.call':{}}
        with self.center._connection:
            self.center._connection.execute("UPDATE deliveries SET target_json=? WHERE id=?",(json.dumps(target),fresh['id']))
        self.center.complete_delivery(fresh['id'],'failed','readback',reconciliation=True,result={'outcome':'unconfirmed'})
        self.assertEqual('reconciliation_pending',self.rows()[-1]['status'])

    def test_readback_does_not_postpone_configured_fallback(self):
        self.center.set_runtime_setting('call_uncertain_delay_seconds','10')
        self.matrix.result={'uncertain':True}
        self.start(); self.step()
        first=self.rows()[0]
        with patch('time.time',return_value=first['updated_at']+9):
            self.center.complete_delivery(first['id'],'reconciliation_pending',
                result=self.matrix.result,reconciliation=True)
            self.assertEqual([],self.step())
        with patch('time.time',return_value=first['updated_at']+10):
            self.step()
        self.assertEqual(['matrix','telegram'],self.calls)

    def test_unknown_or_post_reservation_exception_waits_without_retry(self):
        for outcome in ({'answered':None,'uncertain':True},TimeoutError('lost ACK')):
            with self.subTest(outcome=type(outcome).__name__):
                self.matrix.result=outcome
                self.start(dict(self.event,dedup_key=str(len(self.calls))),key=str(len(self.calls)))
                self.step();self.assertEqual('reconciliation_pending',self.rows()[-1]['status'])
                self.assertEqual([],self.step())

    def test_http_error_receipt_is_diagnostic_but_stays_uncertain_without_successor(self):
        body=json.dumps({
            'error':'provider_unavailable',
            'code':'UPSTREAM_BUSY',
            'message':'Bearer secret-token; caller +1 (202) 555-0147; token=private-token; opaque AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
            'access_token':'private-token',
            'phone_number':'+1 (202) 555-0147',
        }).encode()
        error=urllib.error.HTTPError('http://bridge',502,'bad gateway',{},io.BytesIO(body))
        def run(*args,**kwargs): raise error
        self.worker._matrix_call=IncidentCallSender('http://bridge','test',runner=run)

        incident=self.start()
        self.step()

        matrix=self.rows()
        self.assertEqual(1,len(matrix))
        self.assertEqual('matrix.call',matrix[0]['channel'])
        self.assertEqual('reconciliation_pending',matrix[0]['status'])
        receipt=json.loads(matrix[0]['result_json'])
        self.assertEqual(502,receipt['http_status'])
        self.assertTrue(receipt['uncertain'])
        self.assertIsNone(receipt['answered'])
        self.assertEqual({'code':'UPSTREAM_BUSY','error':'provider_unavailable',
                          'message':'Bearer [redacted]; caller [number redacted]; [secret redacted]; opaque [token redacted]'},
                         receipt['response_metadata'])
        serialized=json.dumps(receipt)
        for private in (body.decode(),'secret-token','private-token','202','555-0147','A'*40):
            self.assertNotIn(private,serialized)
        self.assertEqual([],self.step())
        self.assertEqual([],self.calls)
        self.assertEqual('open',self.center.get_incident(incident)['state'])

    def test_matrix_active_call_conflict_is_confirmed_pre_admission_and_chain_continues(self):
        error=urllib.error.HTTPError(
            'http://userio/v1/calls/matrix/noticeplace',400,'bad request',{},
            io.BytesIO(json.dumps({'error':'another Matrix voice call is active'}).encode()),
        )
        def reject(*args,**kwargs):
            self.calls.append('matrix')
            raise error
        self.worker._matrix_call=IncidentCallSender(
            'http://userio/v1/calls/matrix/noticeplace','test',runner=reject)

        self.start()
        self.step()
        self.assertEqual('failed',self.rows()[0]['status'])
        self.assertTrue(json.loads(self.rows()[0]['result_json'])['safe_to_fallback'])
        self.assertEqual(['matrix'],self.calls)

        self.telegram.result=dict(MISSED)
        self.step()
        self.assertEqual(['matrix','telegram'],self.calls)
        self.assertEqual(['matrix.call','telegram.call','android.phone.call'],
                         [row['channel'] for row in self.rows()])
        self.assertEqual('queued',self.rows()[-1]['status'])

        self.step()
        self.assertEqual(['matrix','telegram','phone'],self.calls)

    def test_other_matrix_http_400_remains_uncertain(self):
        error=urllib.error.HTTPError(
            'http://userio/v1/calls/matrix/noticeplace',400,'bad request',{},
            io.BytesIO(json.dumps({'error':'invalid call bounds'}).encode()),
        )
        def reject(*args,**kwargs): raise error
        sender=IncidentCallSender('http://userio/v1/calls/matrix/noticeplace','test',runner=reject)
        result=sender.send({'incident':{'id':'incident-test','title':'test'}})
        self.assertIsNone(result['answered'])
        self.assertTrue(result['uncertain'])
        self.assertNotIn('safe_to_fallback',result)

    def test_matrix_conflict_error_from_other_channel_remains_uncertain(self):
        error=urllib.error.HTTPError(
            'http://userio/v1/calls/telegram/noticeplace',400,'bad request',{},
            io.BytesIO(json.dumps({'error':'another Matrix voice call is active'}).encode()),
        )
        def reject(*args,**kwargs): raise error
        sender=IncidentCallSender('http://userio/v1/calls/telegram/noticeplace','test',runner=reject)
        result=sender.send({'incident':{'id':'incident-test','title':'test'}})
        self.assertIsNone(result['answered'])
        self.assertTrue(result['uncertain'])
        self.assertNotIn('safe_to_fallback',result)

    def test_http_error_unparseable_body_stores_only_bounded_length_and_digest(self):
        body=b'<html>Bearer private-token; caller +1 202 555 0147</html>'
        error=urllib.error.HTTPError('http://bridge',503,'unavailable',{},io.BytesIO(body))
        def run(*args,**kwargs): raise error
        result=IncidentCallSender('http://bridge','test',runner=run).send(
            {'incident':{'id':'incident-test','title':'Проверка','body':'Связь','project':'test','severity':'critical'}},
            'test-key')

        self.assertEqual(503,result['http_status'])
        self.assertTrue(result['uncertain'])
        self.assertIsNone(result['answered'])
        self.assertEqual(len(body),result['body_length'])
        self.assertEqual(hashlib.sha256(body).hexdigest(),result['body_sha256'])
        self.assertFalse(result['body_truncated'])
        self.assertNotIn('body',result)
        serialized=json.dumps(result)
        for private in (body.decode(),'private-token','202 555 0147'):
            self.assertNotIn(private,serialized)

    def test_http_error_large_body_is_hashed_with_explicit_truncation(self):
        body=b'x'*(HTTP_ERROR_BODY_LIMIT+50)
        error=urllib.error.HTTPError('http://bridge',504,'gateway timeout',{},io.BytesIO(body))
        def run(*args,**kwargs): raise error
        result=IncidentCallSender('http://bridge','test',runner=run).send(
            {'incident':{'id':'incident-test','title':'Проверка','body':'Связь','project':'test','severity':'critical'}},
            'test-key')

        self.assertEqual(HTTP_ERROR_BODY_LIMIT,result['body_length'])
        self.assertEqual(hashlib.sha256(body[:HTTP_ERROR_BODY_LIMIT]).hexdigest(),result['body_sha256'])
        self.assertTrue(result['body_truncated'])
        self.assertNotIn(body.decode(),json.dumps(result))

    def test_false_without_teardown_proof_does_not_fallback(self):
        self.matrix.result={'answered':False}
        self.start();self.step();self.assertEqual(['matrix'],self.calls)
        self.assertEqual('reconciliation_pending',self.rows()[0]['status']);self.assertEqual([],self.step())

    def test_restart_continues_exact_next_stage_but_duplicate_completion_cannot_requeue(self):
        self.start();first=self.step()[0]
        self.center.complete_delivery(first['id'],'failed',result=MISSED)
        self.worker._center=NotificationCenter(Path(self.temp.name)/'db',
            {'producer':{'project':'test','max_severity':'emergency'}},default_quiet_hours=[])
        self.step();self.step();self.assertEqual(['matrix','telegram','phone'],self.calls)

    def test_new_episode_with_same_problem_is_limited_not_given_continuation_privilege(self):
        self.start();self.step();self.step();self.step()
        incident=self.center.get_incident(self.rows()[0]['incident_id'])
        self.center.resolve(incident['id'],'producer')
        self.start(key='new-episode');self.step()
        self.assertEqual(['matrix','telegram','phone'],self.calls)
        self.assertEqual('cancelled',self.rows()[-1]['status'])

    def test_ack_between_stages_cancels_next(self):
        incident=self.start();self.step();self.center.acknowledge_if_active(incident,'human')
        self.step();self.assertEqual(['matrix'],self.calls)

    def test_disabled_calls_cancel_root_without_other_channels(self):
        self.start();self.center.set_runtime_setting('automatic_calls_enabled','false')
        self.step();self.assertEqual([],self.calls);self.assertEqual('cancelled',self.rows()[0]['status'])

    def test_quiet_hours_stop_every_call_stage_before_external_reservation(self):
        # Focused integration expected1s/max10s: midnight must not reach an adapter.
        for index, channel in enumerate(ORDER):
            with self.subTest(channel=channel):
                incident = self.start(dict(self.event, dedup_key=channel), key=channel)
                for stage in range(index):
                    self.step()
                before = list(self.calls)
                self.center.set_runtime_setting('android_phone_quiet_start_hour', '0')
                self.center.set_runtime_setting('android_phone_quiet_end_hour', '12')
                with patch('notification_center.http_api.datetime') as clock:
                    clock.now.return_value = datetime(2026, 10, 15, 0, 40)
                    self.step()
                self.assertEqual(before, self.calls)
                self.assertEqual('cancelled', self.rows()[-1]['status'])
                self.assertEqual([], self.step())
                self.center.set_runtime_setting('android_phone_quiet_end_hour', '0')

    def test_emergency_can_override_global_quiet_hours(self):
        self.center.set_runtime_setting('android_phone_quiet_start_hour', '0')
        self.center.set_runtime_setting('android_phone_quiet_end_hour', '12')
        self.start(dict(self.event, severity='emergency'))
        with patch('notification_center.http_api.datetime') as clock:
            clock.now.return_value = datetime(2026, 10, 15, 0, 40)
            self.step()
        self.assertEqual(['matrix'], self.calls)

    def test_health_root_also_starts_matrix_not_phone(self):
        self.start(dict(self.event,kind='incident',severity='emergency',event_type='health.degraded'))
        self.assertEqual(['matrix.call'],[r['channel'] for r in self.rows()])

    def test_projected_receipt_stays_valid_and_small(self):
        value=receipt_projection(dict(MISSED,actor='а'*10000,debug={'huge':'x'*100000}))
        encoded=json.dumps(value);self.assertLess(len(encoded),4000)
        self.assertTrue(json.loads(encoded)['safe_to_fallback'])

    def test_invalid_successor_never_acquires_an_ordinary_budget(self):
        for mode in ('zero_interval','missing_budget','expired_budget'):
            with self.subTest(mode=mode):
                self.start(dict(self.event,dedup_key=mode),key=mode)
                self.step()
                successor=self.rows()[-1]
                target=json.loads(successor['target_json'])
                target['incident_call_chain']['previous']='wrong-delivery'
                self.center._connection.execute('UPDATE deliveries SET target_json=? WHERE id=?',
                    (json.dumps(target),successor['id']))
                if mode=='zero_interval':self.center.set_runtime_setting('call_repeat_min_interval_seconds','0')
                if mode=='missing_budget':self.center._connection.execute('DELETE FROM call_problem_budgets')
                if mode=='expired_budget':self.center._connection.execute('UPDATE call_problem_budgets SET last_attempt_at=0')
                self.center._connection.commit()
                before=list(self.calls);self.step()
                self.assertEqual(before,self.calls)
                self.assertEqual('cancelled',self.rows()[-1]['status'])

    def test_call_receipts_are_not_telegram_message_migration_sources(self):
        self.start();self.step();self.step();self.step()
        for row in self.rows():
            self.center._connection.execute("UPDATE deliveries SET status='sent' WHERE id=?",(row['id'],))
            self.center._connection.commit()
            with self.assertRaises(ValidationError):
                self.center.record_health_delivery_migrated(row['id'],{'message_id':17})

    def test_malformed_chain_cancels_without_legacy_dispatch(self):
        for target in (None, [], 'invalid', {'incident_call_chain':{'index':99}}):
            with self.subTest(target=target):
                self.start(dict(self.event,dedup_key=str(target)),key=str(target))
                row=self.rows()[-1]
                self.center._connection.execute('UPDATE deliveries SET target_json=? WHERE id=?',
                    (json.dumps(target),row['id']))
                self.center._connection.commit();self.step()
                self.assertEqual('cancelled',self.rows()[-1]['status']);self.assertEqual([],self.calls)

    def test_legacy_matrix_unknown_never_schedules_neighbours(self):
        class Unknown:
            def send(this,payload):return {'answered':None,'uncertain':True}
        self.worker._matrix_call=Unknown()
        created=self.center.create_event('producer','legacy',dict(self.event,kind='notification'))
        for row in self.center.claim_due_deliveries(now_epoch=10**12,channel_group='message'):
            self.center.complete_delivery(row['id'],'sent',result={'message_id':17,'chat_id':'42'})
        self.center.schedule_escalation(created['incident_id'],'matrix.call',0)
        self.step();self.assertEqual('reconciliation_pending',self.rows()[-1]['status'])
        self.assertEqual(1,len(self.rows()));self.assertEqual([],self.step())


    def test_answered_matrix_call_for_a_matrix_only_consumer_leaves_no_phone_or_telegram(self):
        """L10 shape: an answered Matrix call acknowledges the incident and stops there."""
        class MatrixCall:
            def __init__(this): this.calls=[]
            def send(this, payload):
                this.calls.append(payload)
                return {'ok':True,'answered':True,'acknowledged':True,'ended':False,
                        'safe_to_fallback':False,'status':'active',
                        'target':'@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
                        'channel':'matrix','actor':'matrix:@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com'}
        consumer=self.center.create_consumer(
            project='test',name='Matrix only',
            policy=[{'id':'step-1','platform':'matrix','action':'call','target':{},
                     'retry_interval_seconds':60,'max_repeats':1}],
        )
        created=self.center.create_event(consumer['intake_token'],'matrix-only-call',dict(self.event,kind='notification'))
        incident_id=created['incident_id']
        rows=self.center._connection.execute(
            "SELECT id,channel FROM deliveries WHERE incident_id=? ORDER BY due_at",(incident_id,)).fetchall()
        self.assertEqual(['matrix.call'],[row['channel'] for row in rows])

        sender=MatrixCall()
        self.worker._matrix_call=sender
        for row in self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call'):
            self.worker.deliver(row)

        self.assertEqual(1,len(sender.calls))
        incident=self.center.get_incident(incident_id)
        self.assertEqual('acknowledged',incident['state'])
        self.assertIsNotNone(incident['acknowledged_at'])
        audit=self.center._connection.execute(
            "SELECT actor FROM audit_events WHERE incident_id=? ORDER BY created_at",(incident_id,)).fetchall()
        self.assertTrue(any('matrix:@lhc_voice_tester_b_20261021' in str(row['actor']) for row in audit))
        after=self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE incident_id=? ORDER BY due_at",(incident_id,)).fetchall()
        self.assertEqual(['matrix.call'],[row['channel'] for row in after])
        self.assertEqual([],self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE incident_id=? AND "
            "(channel LIKE 'telegram.%' OR channel LIKE 'android.%' OR channel LIKE 'phone.%')",
            (incident_id,)).fetchall())

    def test_matrix_only_consumer_policy_denies_the_voice_chain_after_a_rejected_matrix_call(self):
        """A rejected Matrix call ends the episode for a Matrix only consumer.

        Without the policy guard a proven miss advances the episode to
        telegram.call and then android.phone.call. An explicit Matrix only
        policy forbids that whole rung, not only its first step.
        """
        consumer = self.center.create_consumer(
            project='test', name='Matrix only call',
            policy=[{'id': 'step-1', 'platform': 'matrix', 'action': 'call', 'target': {},
                     'retry_interval_seconds': 60, 'max_repeats': 1}],
        )
        created = self.center.create_event(consumer['intake_token'], 'matrix-only-call', dict(self.event,kind='notification'))
        incident_id = created['incident_id']
        self.center.schedule_incident_call_chain_if_active(incident_id, 0)
        rows = self.center._connection.execute(
            "SELECT id, channel FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()
        self.assertEqual(['matrix.call', 'matrix.call'], [row['channel'] for row in rows])

        claimed = self.center.claim_due_deliveries(now_epoch=10**12, channel_group='call')
        self.assertEqual(2, len(claimed))
        for row in claimed:
            self.center.complete_delivery(row['id'], 'failed', result=MISSED)

        after = self.center._connection.execute(
            "SELECT channel, status FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()
        self.assertEqual(['matrix.call', 'matrix.call'], [row['channel'] for row in after])
        self.assertEqual([], [row['channel'] for row in after if not row['channel'].startswith('matrix.')])
        self.assertEqual([], [row['channel'] for row in after
                              if row['status'] in ('queued', 'claimed', 'sending')
                              and not row['channel'].startswith('matrix.')])
        stages = self.center._connection.execute(
            "SELECT platform, action FROM consumer_policy_stages WHERE consumer_id=? AND enabled=1",
            (consumer['id'],),
        ).fetchall()
        self.assertEqual([('matrix', 'call')], [(row['platform'], row['action']) for row in stages])
        denied = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id=? AND type='chain_advance_denied'",
            (incident_id,),
        ).fetchone()
        self.assertEqual(1, denied['count'])

    def test_matrix_only_consumer_policy_denies_a_phone_rung_after_an_answered_matrix_call(self):
        """An answered Matrix call acknowledges the incident and schedules nothing else."""
        class MatrixCall:
            def __init__(this): this.calls = []
            def send(this, payload):
                this.calls.append(payload)
                return {'ok': True, 'answered': True, 'acknowledged': True, 'ended': False,
                        'safe_to_fallback': False, 'status': 'active',
                        'target': '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
                        'channel': 'matrix', 'actor': 'matrix:@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com'}
        consumer = self.center.create_consumer(
            project='test', name='Matrix only answered call',
            policy=[{'id': 'step-1', 'platform': 'matrix', 'action': 'call', 'target': {},
                     'retry_interval_seconds': 60, 'max_repeats': 1}],
        )
        created = self.center.create_event(consumer['intake_token'], 'matrix-only-answered', dict(self.event,kind='notification'))
        incident_id = created['incident_id']
        sender = MatrixCall()
        self.worker._matrix_call = sender
        claimed = self.center.claim_due_deliveries(now_epoch=10**12, channel_group='call')
        self.assertEqual(1, len(claimed))
        for row in claimed:
            self.worker.deliver(row)

        self.assertEqual(1, len(sender.calls))
        self.assertEqual('acknowledged', self.center.get_incident(incident_id)['state'])
        after = self.center._connection.execute(
            "SELECT channel, status FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()
        self.assertEqual([], [row['channel'] for row in after if not row['channel'].startswith('matrix.')])
        self.assertEqual([], [row['channel'] for row in after
                              if row['status'] in ('queued', 'claimed', 'sending')
                              and not row['channel'].startswith('matrix.')])
        stages = self.center._connection.execute(
            "SELECT platform, action FROM consumer_policy_stages WHERE consumer_id=? AND enabled=1",
            (consumer['id'],),
        ).fetchall()
        self.assertEqual([('matrix', 'call')], [(row['platform'], row['action']) for row in stages])

    def test_scoped_matrix_route_denies_the_unscoped_voice_chain_episode(self):
        """A scoped consumer cannot leave its explicit Matrix route through the chain."""
        consumer = self.center.create_consumer(
            project='test', name='Scoped Matrix call',
            policy=[{'id': 'step-1', 'platform': 'matrix', 'action': 'call',
                     'target': {'room_id': '!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com',
                                'participants': ['@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com',
                                                '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com'],
                                'target': '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com'},
                     'retry_interval_seconds': 60, 'max_repeats': 1}],
        )
        created = self.center.create_event(consumer['intake_token'], 'scoped-call', dict(self.event,kind='notification'))
        incident_id = created['incident_id']
        rows = self.center._connection.execute(
            "SELECT channel, target_json FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()
        self.assertEqual(['matrix.call'], [row['channel'] for row in rows])
        self.assertIn('!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com', rows[0]['target_json'])

        # The chain episode carries no room: it may not start for a scoped route.
        self.assertIsNone(self.center.schedule_incident_call_chain_if_active(incident_id, 0))

        claimed = self.center.claim_due_deliveries(now_epoch=10**12, channel_group='call')
        self.assertEqual(1, len(claimed))
        for row in claimed:
            self.center.complete_delivery(row['id'], 'failed', result=MISSED)

        after = self.center._connection.execute(
            "SELECT channel, target_json FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()
        self.assertEqual(['matrix.call'], [row['channel'] for row in after])
        self.assertEqual([], [row['channel'] for row in after if not row['channel'].startswith('matrix.')])
        for row in after:
            self.assertIn('!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com', row['target_json'])
        denied = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id=? AND type='delivery_denied' "
            "AND json_extract(payload_json, '$.reason')='matrix_route_scope'", (incident_id,)
        ).fetchone()
        self.assertEqual(1, denied['count'])

class SenderTests(unittest.TestCase):
    payload={'incident':{'id':'incident-test','title':'Проверка','body':'Связь','project':'test','severity':'critical'}}

    def test_legacy_matrix_signature_keeps_legacy_request_identity(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,limit):return b'{"ok":true,"answered":true,"target":"owner","channel":"matrix"}'
        requests=[]
        def run(request,timeout):requests.append(json.loads(request.data));return Response()
        result=IncidentCallSender('http://bridge','test',runner=run).send(self.payload)
        self.assertTrue(result['answered']);self.assertNotIn('delivery_key',requests[0])

    def test_only_proven_pre_call_unavailability_allows_fallback(self):
        for error in (urllib.error.HTTPError('http://bridge',401,'denied',{},None),
                      urllib.error.URLError(ConnectionRefusedError())):
            def run(*args,**kwargs):raise error
            result=IncidentCallSender('http://bridge','test',runner=run).send(self.payload,'test-key')
            self.assertIs(result['safe_to_fallback'],True)
        error=TimeoutError('lost ACK')
        def run(*args,**kwargs):raise error
        with self.assertRaises(TimeoutError):
            IncidentCallSender('http://bridge','test',runner=run).send(self.payload,'test-key')

        http_error=urllib.error.HTTPError('http://bridge',500,'failed',{},io.BytesIO(b''))
        def run_http_error(*args,**kwargs):raise http_error
        result=IncidentCallSender('http://bridge','test',runner=run_http_error).send(self.payload,'test-key')
        self.assertIsNone(result['answered'])
        self.assertIs(result['uncertain'],True)
        self.assertEqual(500,result['http_status'])
        self.assertNotIn('safe_to_fallback',result)

    def test_answered_call_without_spoken_ack_is_still_a_successful_answer(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,limit):return json.dumps({'ok':True,'answered':True,'acknowledged':False,
                'ended':False,'safe_to_fallback':False,'status':'active','target':'owner','channel':'matrix'}).encode()
        result=IncidentCallSender('http://bridge','test',runner=lambda *a,**k:Response()).send(self.payload,'chain-key')
        self.assertTrue(result['answered'])
        self.assertFalse(result['acknowledged'])
        self.assertFalse(result['safe_to_fallback'])


class ScopedCallTests(unittest.TestCase):
    """The scoped Matrix call carries the typed destination and correlates its receipt."""

    payload = {
        'incident': {'id': 'incident-call', 'title': 'Проверка', 'body': 'Связь', 'project': 'test', 'severity': 'critical'},
        'delivery': {'delivery_key': 'incident-call:matrix.call:step:step-1:repeat:1'},
        'destination': {
            'account_ref': 'matrix:37698708b623db45e1bfe61f4d01',
            'room_id': '!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com',
            'target': '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
            'participants': [
                '@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com',
                '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
            ],
        },
    }

    def _receipt(self, expected_request_id, **changes):
        receipt = {
            'call_id': 'call-1', 'channel': 'matrix', 'status': 'completed', 'ended': True,
            'answered': True, 'acknowledged': True, 'safe_to_fallback': False,
            'account_ref': self.payload['destination']['account_ref'],
            'room_id': self.payload['destination']['room_id'],
            'destination': dict(self.payload['destination']),
            'request_id': expected_request_id,
            'actor': '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
            'ok': True,
        }
        receipt.update(changes)
        return receipt

    def _sender(self, receipt, requests):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, limit): return json.dumps(receipt).encode()

        def run(request, timeout):
            requests.append(json.loads(request.data))
            return Response()
        return IncidentCallSender('http://bridge/v1/calls/matrix/noticeplace', 'test', runner=run)

    def test_scoped_call_sends_the_typed_destination(self):
        requests = []
        result = self._sender(self._receipt(SCOPED_REQUEST_ID), requests).send(self.payload, 'incident-call:matrix.call:step:step-1:repeat:1')
        self.assertTrue(result['answered'])
        self.assertEqual('matrix:@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com', result['actor'])
        self.assertEqual(self.payload['destination'], requests[0]['destination'])

    def test_scoped_call_receipt_must_match_the_destination(self):
        for changes in (
            {'actor': '@bezrabotnyi:chat.bezrabotnyi.com'},
            {'room_id': '!SGgCRDRJRnTYTQvKAG:chat.bezrabotnyi.com'},
            {'account_ref': 'matrix:3a38caa1e8ac2eeb77443b275466'},
            {'call_id': ''},
            {'destination': {**self.payload['destination'], 'target': '@bezrabotnyi:chat.bezrabotnyi.com'}},
        ):
            with self.subTest(changes=changes):
                requests = []
                result = self._sender(self._receipt(SCOPED_SHORT_KEY_REQUEST_ID, **changes), requests).send(self.payload, 'key')
                self.assertIsNone(result['answered'])
                self.assertTrue(result['uncertain'])
                self.assertNotIn('safe_to_fallback', result)

    def test_scoped_call_without_a_complete_destination_is_not_placed(self):
        payload = dict(self.payload)
        payload['destination'] = {'room_id': '!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com'}
        requests = []
        result = self._sender(self._receipt(SCOPED_SHORT_KEY_REQUEST_ID), requests).send(payload, 'key')
        self.assertIsNone(result['answered'])
        self.assertTrue(result['uncertain'])
        self.assertEqual([], requests)


    def test_scoped_call_rejects_a_receipt_of_another_delivery(self):
        """A receipt of an older delivery never answers the current incident."""
        for call_id in ('3f6d2c4e-2b1a-4c7d-9e5f-0a1b2c3d4e5f',
                        '8a7b6c5d-4e3f-4a2b-9c8d-7e6f5a4b3c2d'):
            with self.subTest(call_id=call_id):
                requests = []
                receipt = self._receipt(SCOPED_SHORT_KEY_REQUEST_ID, call_id=call_id,
                                        request_id='noticeplace:OLD-DELIVERY')
                result = self._sender(receipt, requests).send(self.payload, 'key')
                self.assertIsNone(result['answered'])
                self.assertTrue(result['uncertain'])
                self.assertNotIn('safe_to_fallback', result)
                self.assertEqual('request_id_mismatch', result['mismatch'])

    def test_scoped_call_rejects_a_receipt_answered_by_another_participant(self):
        """The caller is not the target: a participant receipt never answers."""
        requests = []
        receipt = self._receipt(SCOPED_SHORT_KEY_REQUEST_ID,
                                actor='@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com')
        result = self._sender(receipt, requests).send(self.payload, 'key')
        self.assertIsNone(result['answered'])
        self.assertTrue(result['uncertain'])
        self.assertNotIn('safe_to_fallback', result)
        self.assertEqual('actor_target_mismatch', result['mismatch'])

    def test_scoped_call_rejects_a_receipt_naming_another_target(self):
        """A receipt that names another target contradicts the binding."""
        requests = []
        receipt = self._receipt(SCOPED_SHORT_KEY_REQUEST_ID,
                                target='@bezrabotnyi:chat.bezrabotnyi.com')
        result = self._sender(receipt, requests).send(self.payload, 'key')
        self.assertIsNone(result['answered'])
        self.assertTrue(result['uncertain'])
        self.assertNotIn('safe_to_fallback', result)
        self.assertEqual('target_mismatch', result['mismatch'])


def test_expected_request_id_is_the_published_userio_identity():
    """The derived request id is exactly the identity UserIO publishes."""
    from notification_center.incident_call_chain import expected_request_id
    assert expected_request_id('current-incident-20261024','current-delivery') == (
        'noticeplace:42ec694cc1170b698fa1bade0389e060419b3f94b05145547c514eb84dfaa20b')
    assert expected_request_id('current-incident-20261024','') == 'noticeplace:current-incident-20261024'
    assert expected_request_id('current-incident-20261024','current-delivery') != (
        'noticeplace:current-incident-20261024')


def test_telegram_http_receipt_wait_covers_extended_native_startup():
    """Fast unit expected1s/max10s: cannot lose the receipt before UserIO535s bound."""
    sender=IncidentCallSender('https://example.invalid/v1/calls/telegram/noticeplace','test',450)
    assert sender.timeout > 535
    matrix=IncidentCallSender('https://example.invalid/v1/calls/matrix/noticeplace','test',450)
    assert matrix.timeout==450


class ScopedCallWorkerTests(unittest.TestCase):
    """A receipt of another call never acknowledges the incident it claims."""

    DESTINATION = {
        'room_id': '!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com',
        'account_ref': 'matrix:37698708b623db45e1bfe61f4d01',
        'target': '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
        'participants': [
            '@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com',
            '@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com',
        ],
    }

    @staticmethod
    def userio_request_id(incident_id, delivery_key=''):
        """The identity UserIO publishes, written out from its own source."""
        request_id = 'noticeplace:' + incident_id
        if delivery_key or not 16 <= len(request_id) <= 128:
            identity = json.dumps([incident_id, delivery_key], ensure_ascii=False)
            request_id = 'noticeplace:' + hashlib.sha256(identity.encode()).hexdigest()
        return request_id

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.center=NotificationCenter(Path(self.temp.name)/'db',
            {'legacy':{'project':'hermes','max_severity':'critical'}},default_quiet_hours=[])
        self.consumer=self.center.create_consumer(project='hermes',name='Scoped call',
            policy=[{'id':'step-1','platform':'matrix','action':'call',
                     'target':dict(self.DESTINATION),
                     'retry_interval_seconds':60,'max_repeats':1}])

    def tearDown(self):
        self.temp.cleanup()

    def _deliver(self, receipt_for):
        """Place the scoped call of the consumer and deliver it to the worker."""
        sent=[]
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,limit=None): return json.dumps(receipt_for(sent[-1])).encode()
        def run(request,timeout):
            sent.append(json.loads(request.data))
            return Response()
        class Message:
            def send(this,payload): return {'message_id':17,'chat_id':'42'}
        worker=DeliveryWorker(self.center,Message(),
            matrix_call=MatrixCallSender('http://bridge/v1/calls/matrix/noticeplace','test',runner=run),
            incident_call_order=ORDER,android_phone_quiet_start_hour=0,android_phone_quiet_end_hour=0)
        created=self.center.create_event(self.consumer['intake_token'],'scoped-call',{
            'schema':'notify.event.v1','project':'hermes','recipient':'operator','kind':'notification',
            'severity':'critical','title':'Gateway unavailable','body':'probing','dedup_key':'scoped-call'})
        rows=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')
        for row in rows: worker.deliver(row)
        return created['incident_id'],sent

    def _receipt(self,body,request_id,actor=None):
        return {'ok':True,'answered':True,'acknowledged':False,'ended':False,'safe_to_fallback':False,
            'status':'active','channel':'matrix','call_id':'3f6d2c4e-2b1a-4c7d-9e5f-0a1b2c3d4e5f',
            'account_ref':body['destination']['account_ref'],
            'room_id':body['destination']['room_id'],
            'destination':dict(body['destination']),
            'request_id':request_id,
            'actor':actor or body['destination']['target']}

    def test_a_receipt_of_another_call_never_acknowledges_the_incident(self):
        """The stale receipt answers nothing: the incident stays open and unretried."""
        incident_id,sent=self._deliver(lambda body: self._receipt(body,'noticeplace:OLD-DELIVERY'))
        self.assertTrue(sent)
        self.assertEqual('open',self.center.get_incident(incident_id)['state'])
        rows=self.center._connection.execute(
            "SELECT channel,status,result_json FROM deliveries WHERE incident_id=?",(incident_id,)).fetchall()
        attempted=[row for row in rows if row['result_json']]
        self.assertTrue(attempted)
        for row in attempted:
            self.assertEqual('matrix.call',row['channel'])
            self.assertEqual('reconciliation_pending',row['status'])
            receipt=json.loads(row['result_json'])
            self.assertIsNone(receipt['answered'])
            self.assertTrue(receipt['uncertain'])
            self.assertNotIn('safe_to_fallback',receipt)

    def test_the_receipt_of_the_sent_call_acknowledges_the_incident(self):
        """The identity of the sent call answers exactly the incident it belongs to."""
        incident_id,sent=self._deliver(lambda body: self._receipt(body,
            self.userio_request_id(body['incident_id'],body.get('delivery_key',''))))
        self.assertTrue(sent)
        self.assertEqual('acknowledged',self.center.get_incident(incident_id)['state'])
