"""Exact expected-binding client contract: fake transport only."""
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock

from notification_center.fenced_call_client import send_fenced
from test_versioned_incident_call_chain import (
    ACTOR, GEN, MATRIX, TELEGRAM, Response, identity, positive_close, route,
)


class ExpectedBindingTests(unittest.TestCase):
    def test_route_binding_changes_never_cross_http_boundary(self):
        for channel, changes in (('matrix',({'actor_id':'other-actor'},
                    {'account_ref':'matrix:other'}, {'target':'@other:invalid'},
                    {'room_id':'!other:invalid'}, {'store_generation':'f'*32})),
                ('telegram',({'actor_id':'other-actor'}, {'account_ref':'telegram:100003'},
                    {'target':'100003'}, {'store_generation':'f'*32}))):
            config=route(channel)
            key=f'synthetic:{channel}.call:voice-chain:{0 if channel=="matrix" else 1}'
            body=dict(incident_id='synthetic',delivery_key=key,title='synthetic')
            pin=config.pin(body['incident_id'],key)
            runner=Mock(side_effect=AssertionError('changed pin must not perform HTTP'))
            for changed in changes:
                with self.subTest(channel=channel,change=changed):
                    result=send_fenced(replace(config,**changed),pin,body,'synthetic-token',30,runner)
                    self.assertTrue(result['uncertain'])
                    self.assertFalse(result.get('safe_to_fallback',False))
            runner.assert_not_called()

    def test_original_and_close_have_identical_expected_binding_and_auth(self):
        for channel,destination in (('matrix',MATRIX),('telegram',TELEGRAM)):
            config=route(channel)
            key=f'synthetic:{channel}.call:voice-chain:{0 if channel=="matrix" else 1}'
            body=dict(incident_id='synthetic',delivery_key=key,title='synthetic')
            pin=config.pin(body['incident_id'],key)
            requests=[]
            def runner(request,timeout):
                requests.append((request.full_url,request.data,request.get_header('Authorization')))
                if not request.full_url.endswith('/close'): raise TimeoutError('synthetic')
                return Response(request.full_url,json.dumps(positive_close(request,channel)).encode())
            result=send_fenced(config,pin,body,'synthetic-token',30,runner)
            self.assertEqual('closed_without_admission',result['outcome'])
            self.assertEqual(2,len(requests))
            self.assertEqual(config.url,requests[0][0])
            self.assertEqual(config.url+'/close',requests[1][0])
            self.assertEqual(requests[0][1:],requests[1][1:])
            parsed=json.loads(requests[0][1])
            self.assertEqual(dict(actor_id=ACTOR,**destination),parsed['expected_binding'])
            self.assertEqual(GEN,parsed['store_generation'])
            self.assertNotIn('expected_binding',pin)
            self.assertEqual({'store_generation','route_digest','identity_digest'},set(pin))


    def test_adapter_rotation_after_original_cannot_change_close_route_or_auth(self):
        from notification_center.incident_call_chain import IncidentCallSender
        config=route('matrix')
        incident='synthetic'
        key=incident+':matrix.call:voice-chain:0'
        telegram_key=incident+':telegram.call:voice-chain:1'
        row=dict(incident_id=incident,channel='matrix.call',delivery_key=key,status='sending',
            target_json=json.dumps({'incident_call_chain':{'root':incident+':voice-chain','index':0,
                'fenced_plan':{'matrix.call':config.pin(incident,key),
                               'telegram.call':route('telegram').pin(incident,telegram_key)}}}))
        requests=[]
        def runner(request,timeout):
            requests.append((request.full_url,request.data,request.get_header('Authorization')))
            if not request.full_url.endswith('/close'):
                # A later in-memory config/token rotation must not mutate the
                # route/auth of the already-started logical attempt.
                adapter.token='different-synthetic-token'
                adapter.fenced_route=replace(config,target='@different:invalid')
                raise TimeoutError('synthetic')
            return Response(request.full_url,json.dumps(positive_close(request,'matrix')).encode())
        adapter=IncidentCallSender(config.legacy_url,'synthetic-token',fenced_route=config,fenced_runner=runner)
        result=adapter.send_reserved({'incident':{'id':incident,'title':'synthetic'}},row)
        self.assertEqual('closed_without_admission',result['outcome'])
        self.assertEqual(config.url,requests[0][0])
        self.assertEqual(config.url+'/close',requests[1][0])
        self.assertEqual(requests[0][1:],requests[1][1:])
        self.assertEqual('Bearer synthetic-token',requests[1][2])
        self.assertEqual(dict(actor_id=ACTOR,**MATRIX),json.loads(requests[1][1])['expected_binding'])


if __name__=='__main__':unittest.main()
