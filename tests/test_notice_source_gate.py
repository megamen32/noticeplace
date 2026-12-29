from __future__ import annotations
import unittest
import urllib.parse
from notification_center.source_gate import HealthSourceGateBlocked, source_chain, source_launch_fields


class NoticeSourceGateTests(unittest.TestCase):
    profile={'url':'http://127.0.0.1:18787/api/sessions/new-or-resume','cwd':'/home/roomhacker/ServersAdministartion'}

    def test_all_native_sources_read_without_consuming_and_carried_exactly(self):
        sources=[{'harness':'zcode','sessionId':'sess_planner-original'}, {'harness':'codex','sessionId':'diagnosis-original'}]
        requests=[]
        def read(request, **options):
            requests.append((request,options));return {'humanStopHeld':False}
        fields=source_launch_fields(self.profile,sources,read)
        self.assertEqual(sources,fields['sourceSessions'])
        self.assertEqual('zcode',fields['sourceHarness'])
        self.assertEqual('sess_planner-original',fields['sourceSessionId'])
        self.assertNotIn('humanRequested',fields)
        self.assertEqual(2,len(requests))
        for (request,options),source in zip(requests,sources):
            query=urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
            self.assertEqual([source['sessionId']],query['sessionId'])
            self.assertEqual(['0'],query['consume'])
            self.assertNotIn('touch',query)
            self.assertLessEqual(options['timeout'],5)

    def test_stopped_ancestor_blocks_even_if_immediate_source_is_not_held(self):
        sources=[{'harness':'zcode','sessionId':'planner'}, {'harness':'codex','sessionId':'stopped-diagnosis'}]
        def read(request,**kwargs):
            return {'humanStopHeld':'stopped-diagnosis' in request.full_url}
        with self.assertRaisesRegex(HealthSourceGateBlocked,'human_stop_held'):
            source_launch_fields(self.profile,sources,read)

    def test_missing_invalid_and_error_stop_authority_fail_closed(self):
        for response in ({}, {'humanStopHeld':0}, {'humanStopHeld':'false'}, {'humanStopHeld':None}):
            with self.assertRaises(HealthSourceGateBlocked):
                source_launch_fields(self.profile,[{'harness':'codex','sessionId':'native'}],lambda *_a,**_k:response)
        def read(*args,**kwargs):raise OSError('unreachable')
        with self.assertRaisesRegex(HealthSourceGateBlocked,'source_context_unavailable'):
            source_launch_fields(self.profile,[{'harness':'codex','sessionId':'native'}],read)

    def test_overflow_is_not_truncated_or_sent(self):
        with self.assertRaisesRegex(HealthSourceGateBlocked,'manual_handling'):
            source_chain([{'harness':'codex','sessionId':str(i)} for i in range(33)])

    def test_new_unrelated_launch_does_not_guess_an_ancestor(self):
        fields=source_launch_fields(self.profile,[],lambda *_a,**_k:self.fail('no source to read'))
        self.assertEqual({'sourceSessions':[]},fields)

    def test_union_keeps_actual_cross_harness_identity_and_order(self):
        a={'harness':'codex','sessionId':'same'};b={'harness':'zcode','sessionId':'same'}
        self.assertEqual([a,b],source_chain([a],[a,b]))


class ProducerSourceAdmissionTests(unittest.TestCase):
    @staticmethod
    def execution():
        from notification_center.health_workflow import HEALTH_EXECUTION_PROFILE
        return dict(HEALTH_EXECUTION_PROFILE)

    @staticmethod
    def profile():
        return {'url':'http://127.0.0.1:18787/api/sessions/new-or-resume', 'cwd':'/home/roomhacker/ServersAdministartion',
                'name':'health-repair', 'harness':'opencode', 'model':'minimax-coding-plan/MiniMax-M3.1-Flash', 'mode':'queue',
                'instruction':'Только выбранный план.', 'health_launch_token':'test-health-launch-token'}

    @staticmethod
    def event(runtime='opencode', provider='minimax-coding-plan', model='MiniMax-M3.1-Flash'):
        return {'schema':'notify.agent-job.v1','job_id':'health-remediation','humanRequested':True,
                'incident':{'id':'existing-incident','project':'fleet-health'}, 'health':{
                'source_sessions':[{'harness':'zcode','sessionId':'native-planner'}, {'harness':'codex','sessionId':'native-diagnosis'}],
                'selection':{'plan_id':'repair','execution':{'runtime':runtime,'provider':provider,'model':model,'reasoning':'default','topic':'health'}}}}

    @staticmethod
    def response(payload):
        import json
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,*args):return json.dumps(payload).encode()
        return Response()

    @classmethod
    def owner_open(cls):
        """Return an owner-authorized open-state read with all fleet nodes confirmed."""
        return cls.response({
            'ok': True,
            'state': {'disarmed': False, 'records': [{'scope': '*', 'forbidden': False}]},
            'nodes': [{'hostId': host, 'status': 'confirmed'} for host in ('server-100', 'server-44', 'server-88')],
        })







class DurableNoticeSourceTests(unittest.TestCase):



    def test_existing_plan_batch_native_receipts_are_retained_without_guessing(self):
        import tempfile
        from pathlib import Path
        from notification_center.core import NotificationCenter
        with tempfile.TemporaryDirectory() as directory:
            center=NotificationCenter(Path(directory)/'notice.sqlite3',{'p':{'project':'fleet','max_severity':'critical'}},default_quiet_hours=[])
            created=center.create_event('p','intake',{'schema':'notify.event.v1','kind':'incident','project':'fleet','recipient':'me','severity':'critical','title':'Проверка','dedup_key':'same-pain','event_type':'health.degraded'})
            center.record_health_update(created['incident_id'],'legacy-native-plan-receipt','health.plans_attached',{'orchestration':{'harness':'codex','diagnosis_session_id':'known-diagnosis','orchestrator_session_id':'known-planner'}},'worker')
            self.assertEqual([{'harness':'codex','sessionId':'known-planner'},{'harness':'codex','sessionId':'known-diagnosis'}],center._health_source_sessions(created['incident_id']))
            center._connection.close()
