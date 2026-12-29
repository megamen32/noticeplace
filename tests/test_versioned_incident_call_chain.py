"""Offline versioned sender and actual durable call-chain scheduler."""
import io
import json
import tempfile
import time
import unittest
import urllib.error
import uuid
from pathlib import Path
from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.http_api import DeliveryWorker
from notification_center import incident_call_chain as chain


ACTOR = 'synthetic-owner'
GEN = '0123456789abcdef0123456789abcdef'
OTHER = 'fedcba9876543210fedcba9876543210'
ORIGIN = 'http://fixture.invalid'
MATRIX = dict(account_ref='matrix:fixture-a', room_id='!fixture:invalid', target='@fixture-b:invalid')
TELEGRAM = dict(account_ref='telegram:100001', target='100002')


class Response:
    status = 200
    def __init__(self, url, data): self.url,self.data=url,data
    def geturl(self): return self.url
    def read(self, limit): return self.data[:limit]
    def __enter__(self): return self
    def __exit__(self, *_): return False


def route(channel, generation=GEN):
    legacy = ORIGIN+f'/v1/calls/{channel}/noticeplace'
    return chain.FencedRoute(legacy_url=legacy,url=legacy+'/fenced-v1',channel=channel,
                             actor_id=ACTOR,store_generation=generation,
                             **(MATRIX if channel == 'matrix' else TELEGRAM))


def identity(request, channel, *, closure=True):
    body=json.loads(request.data)
    request_id=chain.expected_request_id(body['incident_id'],body['delivery_key'])
    key=ACTOR+'\0'+request_id if channel=='matrix' else 'userio:telegram:'+ACTOR+':'+request_id
    return dict(call_id=str(uuid.uuid5(uuid.NAMESPACE_URL,key)),request_id=request_id,
                channel=channel,store_generation=body['store_generation'],
                receipt_type=f'noticeplace-{channel}-{"close" if closure else "admission"}-fenced-v1',
                **(MATRIX if channel=='matrix' else TELEGRAM))


def positive_close(request, channel):
    return dict(identity(request,channel),outcome='closed_without_admission',safe_to_fallback=True)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.center=NotificationCenter(Path(self.temp.name)/'db',
            {'producer':{'project':'test','max_severity':'emergency'}},default_quiet_hours=[])
        self.calls=[]
        self.phone_calls=[]
        class Message:
            def send(this,payload): return {'message_id':17,'chat_id':'42'}
        class Phone:
            can_phone_call=True
            def phone_call(this,payload): self.phone_calls.append(payload); raise AssertionError('no phone')
        self.worker=DeliveryWorker(self.center,Message(),android_phone=Phone(),
            incident_call_order=chain.ORDER,android_phone_quiet_start_hour=0,android_phone_quiet_end_hour=0)
        self.event=dict(schema='notify.event.v1',project='test',recipient='me',kind='incident',
            severity='emergency',title='synthetic',body='synthetic fixture',dedup_key='fixture')
        self.number=0

    def install(self, matrix_result=None, telegram_result=None, *, generation=GEN):
        for channel, behavior in [('matrix',matrix_result),('telegram',telegram_result)]:
            config=route(channel,generation)
            def run(request,timeout,channel=channel,behavior=behavior):
                self.calls.append((request.full_url,request.data,request.get_header('Authorization')))
                if behavior is not None: return behavior(request,channel)
                if not request.full_url.endswith('/close'):
                    raise urllib.error.URLError(TimeoutError('synthetic timeout'))
                return Response(request.full_url,json.dumps(positive_close(request,channel)).encode())
            def legacy(request, timeout):
                self.calls.append((request.full_url,request.data,request.get_header('Authorization')))
                raise urllib.error.HTTPError(request.full_url,409,'synthetic',{},io.BytesIO(
                    b'{"error":"existing account-bound Telegram relay required"}'))
            adapter=chain.IncidentCallSender(config.legacy_url,'synthetic-token',runner=legacy,
                      fenced_route=config,fenced_runner=run)
            setattr(self.worker,'_'+channel+'_call',adapter)

    def schedule(self):
        self.number+=1
        created=self.center.create_event('producer',str(self.number),
                          dict(self.event,dedup_key='fixture-'+str(self.number)))
        for row in self.center.claim_due_deliveries(now_epoch=10**12,channel_group='message'):
            self.worker.deliver(row)
        return created['incident_id']

    def step(self):
        rows=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')
        for row in rows: self.worker.deliver(row)
        return rows

    def rows(self, incident):
        return list(self.center._connection.execute(
            "SELECT * FROM deliveries WHERE incident_id=? AND channel LIKE '%.call' ORDER BY rowid",(incident,)))

    def test_exact_close_advances_once_without_fake_call_end(self):
        self.install()
        incident=self.schedule()
        first=self.step()[0]
        self.assertEqual(2,len(self.calls))
        self.assertEqual(self.calls[0][0]+'/close',self.calls[1][0])
        self.assertEqual(self.calls[0][1:],self.calls[1][1:])
        self.assertEqual(dict(actor_id=ACTOR,**MATRIX),json.loads(self.calls[0][1])['expected_binding'])
        receipt=json.loads(self.rows(incident)[0]['result_json'])
        self.assertEqual('closed_without_admission',receipt['outcome'])
        self.assertNotIn('ended',receipt)
        self.assertEqual('failed',self.rows(incident)[0]['status'])
        self.assertEqual('telegram.call',self.rows(incident)[1]['channel'])
        self.worker.deliver(first)
        self.assertEqual(2,len(self.calls))
        self.step()
        self.assertEqual(4,len(self.calls))
        self.assertEqual(self.calls[2][0]+'/close',self.calls[3][0])
        self.assertEqual(self.calls[2][1:],self.calls[3][1:])
        self.assertEqual(dict(actor_id=ACTOR,**TELEGRAM),json.loads(self.calls[2][1])['expected_binding'])
        self.assertEqual(['matrix.call','telegram.call','android.phone.call'],
                         [r['channel'] for r in self.rows(incident)])
        self.assertEqual([],self.phone_calls)

    def test_invalid_close_receipt_never_advances(self):
        def variant(request,channel,field,value):
            if not request.full_url.endswith('/close'):
                raise urllib.error.HTTPError(request.full_url,409,'synthetic',{},io.BytesIO(b'{}'))
            if field=='timeout':raise TimeoutError('synthetic')
            if field=='404':raise urllib.error.HTTPError(request.full_url,404,'synthetic',{},io.BytesIO(b'{}'))
            result=positive_close(request,channel)
            if field=='duplicate':data=json.dumps(result)[:-1]+',"safe_to_fallback":true}'
            elif field=='malformed':data='not json'
            elif field=='missing':
                del result['store_generation'];data=json.dumps(result)
            else:
                result[field]=value;data=json.dumps(result)
            return Response(request.full_url,data.encode())
        for field,value in [('store_generation',OTHER),('call_id',str(uuid.uuid4())),
            ('request_id','foreign'),('account_ref','matrix:foreign'),('target','@foreign:invalid'),
            ('room_id','!foreign:invalid'),('channel','telegram'),('receipt_type','wrong'),
            ('safe_to_fallback',1),('outcome','call_exists'),('extra',True),('duplicate',None),
            ('missing',None),('malformed',None),('404',None),('timeout',None)]:
            with self.subTest(field=field):
                before=len(self.calls)
                self.install(matrix_result=lambda r,c,f=field,v=value:variant(r,c,f,v))
                incident=self.schedule()
                self.step()
                self.assertEqual(before+2,len(self.calls))
                rows=self.rows(incident)
                self.assertEqual(1,len(rows))
                self.assertEqual('reconciliation_pending',rows[0]['status'])
                self.assertFalse(json.loads(rows[0]['result_json']).get('safe_to_fallback',False))

    def test_old_unpinned_rung_does_not_switch_or_close(self):
        incident=self.schedule()
        self.install()
        self.step()
        self.assertEqual(1,len(self.calls))
        self.assertEqual(ORIGIN+'/v1/calls/matrix/noticeplace',self.calls[0][0])
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])

    def test_changed_scoped_destination_after_pinning_never_dispatches(self):
        self.install()
        incident=self.schedule()
        scoped=dict(MATRIX,participants=['@fixture-a:invalid','@fixture-b:invalid'])
        with patch.object(self.center,'incident_matrix_destination',return_value=scoped):
            self.step()
        self.assertEqual([],self.calls)
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])

    def test_changed_pinned_generation_never_dispatches(self):
        self.install()
        incident=self.schedule()
        self.install(generation=OTHER)
        self.step()
        self.assertEqual([],self.calls)
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])

    def test_reserved_crash_does_not_redial_or_background_close(self):
        self.install()
        incident=self.schedule()
        delivery=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')[0]
        self.assertTrue(self.center.reserve_delivery_send(delivery['id'],delivery['claimed_at'],delivery['attempt']))
        # Claim is already sending; no worker may reuse it.
        self.worker.deliver(delivery)
        self.assertEqual([],self.calls)
        self.assertEqual([],self.step())
        self.assertEqual(1,len(self.rows(incident)))
        self.center._connection.close()
        self.center=NotificationCenter(Path(self.temp.name)/'db',
            {'producer':{'project':'test','max_severity':'emergency'}},default_quiet_hours=[])
        self.worker._center=self.center
        self.assertEqual([],self.step())
        self.worker.reconcile_pending()
        self.assertEqual([],self.calls)
        self.assertEqual(1,len(self.rows(incident)))

    def test_reserved_fenced_generic_retry_cannot_replay_original_or_close(self):
        self.center.set_runtime_setting('call_repeat_min_interval_seconds','0')
        for channel in ('matrix','telegram'):
            with self.subTest(channel=channel):
                self.install()
                incident=self.schedule()
                if channel=='telegram': self.step()
                delivery=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')[0]
                self.assertEqual(channel+'.call',delivery['channel'])
                lease=(delivery['id'],delivery['claimed_at'],delivery['attempt'])
                self.assertTrue(self.center.reserve_delivery_send(*lease))
                reserved=self.center.reserved_call_delivery(*lease)
                adapter=getattr(self.worker,'_'+channel+'_call')
                adapter.send_reserved(self.center.delivery_payload(reserved),reserved)
                count=len(self.calls)
                row_count=len(self.rows(incident))
                self.center.complete_delivery(lease[0],'retry',claimed_at=lease[1],attempt=lease[2]+1)
                self.assertEqual('sending',self.rows(incident)[-1]['status'])
                self.center.complete_delivery(lease[0],'retry',claimed_at=lease[1],attempt=lease[2])
                self.assertEqual('reconciliation_pending',self.rows(incident)[-1]['status'])
                self.assertEqual([],self.step())
                self.worker.reconcile_pending()
                self.assertEqual(count,len(self.calls))
                self.assertEqual(row_count,len(self.rows(incident)))
                self.assertTrue(json.loads(self.rows(incident)[-1]['result_json'])['uncertain'])

    def test_reserved_legacy_generic_retry_unchanged(self):
        incident=self.schedule()
        row=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')[0]
        self.assertTrue(self.center.reserve_delivery_send(row['id'],row['claimed_at'],row['attempt']))
        self.center.complete_delivery(row['id'],'retry',claimed_at=row['claimed_at'],attempt=row['attempt'])
        self.assertEqual('queued',self.rows(incident)[0]['status'])

    def test_unverified_telegram_unanswered_remains_unknown(self):
        def result(request,channel):
            if request.full_url.endswith('/close'):
                return Response(request.full_url,json.dumps(dict(positive_close(request,channel),
                    outcome='call_exists',safe_to_fallback=False,status='unanswered')).encode())
            if channel=='telegram':
                return Response(request.full_url,json.dumps(dict(identity(request,channel,closure=False),
                    status='unknown',ok=False,answered=None,acknowledged=False,ended=False,
                    safe_to_fallback=False,uncertain=True,error='call_outcome_unknown')).encode())
            return Response(request.full_url,json.dumps(dict(identity(request,channel,closure=False),
                    status='unanswered',ok=True,answered=False,acknowledged=False,ended=True,
                    safe_to_fallback=True)).encode())
        self.install(result,result)
        incident=self.schedule();self.step()
        self.assertEqual(1,len(self.calls))
        self.assertEqual('telegram.call',self.rows(incident)[1]['channel'])
        self.step()
        self.assertEqual(3,len(self.calls))
        self.assertEqual(2,len(self.rows(incident)))
        self.assertEqual('reconciliation_pending',self.rows(incident)[1]['status'])

    def test_contradictory_acknowledged_missed_cannot_advance(self):
        def contradictory(request,channel):
            if request.full_url.endswith('/close'):
                return Response(request.full_url,json.dumps(dict(positive_close(request,channel),
                    outcome='call_exists',safe_to_fallback=False,status='unanswered')).encode())
            return Response(request.full_url,json.dumps(dict(identity(request,channel,closure=False),
                    status='unanswered',ok=True,answered=False,acknowledged=True,ended=True,
                    safe_to_fallback=True)).encode())
        self.install(contradictory,contradictory)
        incident=self.schedule();self.step()
        self.assertEqual(2,len(self.calls))
        self.assertEqual(1,len(self.rows(incident)))
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])

    def test_exact_bound_terminal_missed_receipt_can_advance_both_channels(self):
        # A mock exact positive receipt from a service that has proved terminal
        # reconciliation, not an assumption that the current Telegram backend has it.
        def proven(request,channel):
            self.assertFalse(request.full_url.endswith('/close'))
            return Response(request.full_url,json.dumps(dict(identity(request,channel,closure=False),
                    status='unanswered',ok=True,answered=False,acknowledged=False,ended=True,
                    safe_to_fallback=True)).encode())
        self.install(proven,proven)
        incident=self.schedule();self.step();self.step()
        self.assertEqual(2,len(self.calls))
        self.assertEqual(['matrix.call','telegram.call','android.phone.call'],
                         [row['channel'] for row in self.rows(incident)])

    def test_no_completion_from_claim_or_background_reconciliation_can_advance(self):
        self.install()
        for pending in (False,True):
            with self.subTest(pending=pending):
                incident=self.schedule()
                row=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')[0]
                receipt=dict(route('matrix').identity(incident,row['delivery_key']),
                    receipt_type='noticeplace-matrix-close-fenced-v1',
                    outcome='closed_without_admission',safe_to_fallback=True)
                if pending:
                    self.assertTrue(self.center.reserve_delivery_send(row['id'],row['claimed_at'],row['attempt']))
                    self.center.complete_delivery(row['id'],'uncertain',claimed_at=row['claimed_at'],
                                                  attempt=row['attempt'])
                self.center.complete_delivery(row['id'],'failed',result=receipt,reconciliation=pending)
                self.assertEqual(1,len(self.rows(incident)))
                self.assertEqual('reconciliation_pending' if pending else 'claimed',self.rows(incident)[0]['status'])
                # Clean up only this fictional fixture so the next subtest starts independently.
                if not pending:self.center.complete_delivery(row['id'],'cancelled')

    def test_pinned_pending_never_uses_generic_background_reconciler(self):
        self.install(matrix_result=lambda request,channel: (_ for _ in ()).throw(TimeoutError('lost')))
        incident=self.schedule();self.step()
        row=self.rows(incident)[0]
        self.assertEqual('reconciliation_pending',row['status'])
        from unittest.mock import Mock
        adapter=Mock()
        adapter.reconcile.return_value={'outcome':'failed','answered':False,'safe_to_fallback':True,'ended':True}
        self.worker._call_adapters={'matrix.call':adapter}
        self.worker.reconcile_pending()
        adapter.reconcile.assert_not_called()
        self.center.complete_delivery(row['id'],'failed',result={'outcome':'failed'},reconciliation=True)
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])
        self.assertEqual(1,len(self.rows(incident)))

    def test_foreign_or_duplicate_positive_admission_is_not_accepted(self):
        def fake(request,channel,variant):
            if request.full_url.endswith('/close'):
                return Response(request.full_url,json.dumps(dict(positive_close(request,channel),
                    outcome='call_exists',safe_to_fallback=False,status='active')).encode())
            result=dict(identity(request,channel,closure=False),status='active',ok=True,
                        answered=True,acknowledged=False,ended=False,safe_to_fallback=False)
            if variant=='foreign':result['call_id']=str(uuid.uuid4())
            if variant=='missing':del result['store_generation']
            raw=json.dumps(result)
            if variant=='duplicate':raw=raw[:-1]+',"answered":true}'
            return Response(request.full_url,raw.encode())
        for variant in ('foreign','missing','duplicate'):
            with self.subTest(variant=variant):
                before=len(self.calls)
                self.install(matrix_result=lambda request,channel,v=variant:fake(request,channel,v))
                incident=self.schedule();self.step()
                self.assertEqual(before+2,len(self.calls))
                self.assertEqual(1,len(self.rows(incident)))
                self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])
                self.assertEqual('open',self.center.get_incident(incident)['state'])

    def test_exact_answered_admission_never_closes_or_advances(self):
        def answered(request,channel):
            self.assertFalse(request.full_url.endswith('/close'))
            return Response(request.full_url,json.dumps(dict(identity(request,channel,closure=False),
                status='active',ok=True,answered=True,acknowledged=False,ended=False,safe_to_fallback=False)).encode())
        self.install(answered)
        incident=self.schedule();self.step()
        self.assertEqual(1,len(self.calls))
        self.assertEqual(1,len(self.rows(incident)))
        self.assertEqual('sent',self.rows(incident)[0]['status'])

    def test_invalid_raw_proof_cannot_become_safe_after_receipt_projection(self):
        self.install()
        incident=self.schedule()
        row=self.center.claim_due_deliveries(now_epoch=10**12,channel_group='call')[0]
        self.assertTrue(self.center.reserve_delivery_send(row['id'],row['claimed_at'],row['attempt']))
        receipt=dict(route('matrix').identity(incident,row['delivery_key']),
            receipt_type='noticeplace-matrix-close-fenced-v1',outcome='closed_without_admission',
            safe_to_fallback=True,unexpected_field='generic')
        self.center.complete_delivery(row['id'],'failed',result=receipt,
            claimed_at=row['claimed_at'],attempt=row['attempt'])
        rows=self.rows(incident)
        self.assertEqual(1,len(rows))
        self.assertEqual('reconciliation_pending',rows[0]['status'])

    def test_original_response_from_different_route_never_closes(self):
        def redirected(request,channel):
            return Response('http://foreign.invalid/other',b'{}')
        self.install(redirected);incident=self.schedule();self.step()
        self.assertEqual(1,len(self.calls))
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])

    def test_close_response_from_different_route_never_advances(self):
        def redirected(request,channel):
            if not request.full_url.endswith('/close'): raise ConnectionResetError('synthetic')
            return Response('http://foreign.invalid/other',json.dumps(positive_close(request,channel)).encode())
        self.install(redirected);incident=self.schedule();self.step()
        self.assertEqual(2,len(self.calls))
        self.assertEqual(1,len(self.rows(incident)))
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])

    def test_malformed_admission_status_can_only_close(self):
        def malformed(request,channel):
            if request.full_url.endswith('/close'):
                return Response(request.full_url,json.dumps(positive_close(request,channel)).encode())
            return Response(request.full_url,json.dumps(dict(identity(request,channel,closure=False),
                status=['unknown'],ok=True,answered=False,acknowledged=False,ended=True,
                safe_to_fallback=True)).encode())
        self.install(malformed);incident=self.schedule();self.step()
        self.assertEqual(2,len(self.calls))
        self.assertEqual('closed_without_admission',json.loads(self.rows(incident)[0]['result_json'])['outcome'])

    def test_scoped_destination_never_enters_versioned_route(self):
        self.install()
        scoped=dict(MATRIX,participants=['@fixture-a:invalid','@fixture-b:invalid'])
        with patch.object(self.center,'incident_matrix_destination',return_value=scoped):
            incident=self.schedule();self.step()
        self.assertEqual(1,len(self.calls))
        self.assertEqual(ORIGIN+'/v1/calls/matrix/noticeplace',self.calls[0][0])
        self.assertEqual(scoped,json.loads(self.calls[0][1])['destination'])
        self.assertEqual('reconciliation_pending',self.rows(incident)[0]['status'])


class LegacyTests(unittest.TestCase):
    def test_default_off_exact_telegram_409_precedes_admission(self):
        url=ORIGIN+'/v1/calls/telegram/noticeplace'
        def reject(request, timeout):
            raise urllib.error.HTTPError(url,409,'synthetic',{},io.BytesIO(
                b'{"error":"existing account-bound Telegram relay required"}'))
        receipt=chain.IncidentCallSender(url,'synthetic',runner=reject).send(
            {'incident':{'id':'synthetic','title':'fixture'}},'synthetic:telegram.call:voice-chain:1')
        self.assertFalse(receipt['answered'])
        self.assertFalse(receipt['uncertain'])
        self.assertTrue(chain.safe_missed(receipt))


    def test_configuration_is_default_off_and_anchored_to_existing_origin(self):
        urls=[route(c).legacy_url for c in ('matrix','telegram')]
        self.assertEqual((None,None),chain.routes_from_environment(urls,{}))
        with self.assertRaises(ValueError):
            chain.routes_from_environment(urls,{'INCIDENT_CALL_FENCED_V1':'1'})
        env={'INCIDENT_CALL_FENCED_V1':'1'}
        for c in ('matrix','telegram'):
            config=route(c);prefix=c.upper()+'_CALL_FENCED_'
            env.update({prefix+'URL':config.url,prefix+'ACTOR':ACTOR,
                prefix+'STORE_GENERATION':GEN,prefix+'ACCOUNT':config.account_ref,
                prefix+'TARGET':config.target})
            if c=='matrix':env[prefix+'ROOM']=config.room_id
        self.assertEqual(tuple(route(c) for c in ('matrix','telegram')),
                         chain.routes_from_environment(urls,env))
        for value in ('https://foreign.invalid/v1/calls/matrix/noticeplace/fenced-v1',
                      route('matrix').url+'?extra=1', route('matrix').url+'#extra'):
            with self.assertRaises(ValueError):
                chain.routes_from_environment(urls,dict(env,MATRIX_CALL_FENCED_URL=value))

    def test_unpinned_versioned_url_never_dispatches_as_legacy(self):
        runner=lambda *_a,**_k: self.fail('unpinned route must not be contacted')
        config=route('matrix')
        result=chain.IncidentCallSender(config.url,'synthetic',runner=runner).send(
            {'incident':{'id':'synthetic','title':'fixture'}},'synthetic:matrix.call:voice-chain:0')
        self.assertTrue(result['uncertain'])
        self.assertFalse(chain.safe_missed(result))


if __name__=='__main__':
    unittest.main()
