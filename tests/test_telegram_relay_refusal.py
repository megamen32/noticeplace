"""Offline regression for one verified pre-admission Telegram refusal.

The runner is a fake HTTP edge. No network, provider, real account or phone is used.
"""
import io
import json
import unittest
import urllib.error

from notification_center.incident_call_chain import IncidentCallSender, advance, safe_missed


URL = 'http://synthetic-userio/v1/calls/telegram/noticeplace'
REASON = 'existing account-bound Telegram relay required'
INCIDENT = {'id': 'synthetic-incident', 'title': 'synthetic fixture'}
KEY = INCIDENT['id'] + ':telegram.call:voice-chain:1'
EXACT = json.dumps({'error': REASON}).encode()


class TelegramRelayRefusalTests(unittest.TestCase):
    def send(self, raw=EXACT, *, code=409, url=URL, error_url=None,
             payload=None, key=KEY):
        requests = []

        def reject(request, timeout):
            requests.append((request.full_url, json.loads(request.data)))
            raise urllib.error.HTTPError(
                error_url or url, code, 'synthetic HTTP response', {},
                io.BytesIO(raw),
            )

        result = IncidentCallSender(url, 'synthetic-token', runner=reject).send(
            payload or {'incident': INCIDENT}, key,
        )
        self.assertEqual(len(requests), 1)
        return result

    def test_exact_recorded_refusal_is_not_admitted(self):
        result = self.send()
        self.assertTrue(safe_missed(result), result)
        self.assertEqual(result['status'], 'not_admitted')
        self.assertEqual(result['channel'], 'telegram')
        self.assertEqual(result['http_status'], 409)
        self.assertEqual(result['error'], REASON)

    def test_other_or_ambiguous_responses_never_allow_fallback(self):
        cases = (
            {'raw': b'{"error":"other conflict"}'},
            {'raw': json.dumps({'error': ' ' + REASON}).encode()},
            {'raw': json.dumps({'error': REASON, 'code': 'other'}).encode()},
            {'raw': b'{"error":"other","error":"' + REASON.encode() + b'"}'},
            {'raw': b'not JSON'},
            {'raw': EXACT + b' ' * 65537},
            {'code': 502},
            {'url': 'http://synthetic-userio/v1/calls/matrix/noticeplace'},
            {'error_url': 'http://synthetic-userio/other'},
            {'key': None},
            {'key': 'synthetic-other:telegram.call:voice-chain:1'},
            {'payload': {'incident': INCIDENT, 'destination': {
                'account_ref': 'matrix:fixture', 'room_id': '!fixture:example.invalid',
                'target': '@fixture:example.invalid',
                'participants': ['@fixture:example.invalid', '@other:example.invalid'],
            }}},
        )
        for options in cases:
            with self.subTest(options=list(options)):
                self.assertFalse(safe_missed(self.send(**options)))

    def test_timeout_remains_unknown_not_a_refusal(self):
        def timeout(*_args, **_kwargs):
            raise urllib.error.URLError(TimeoutError('synthetic timeout'))

        with self.assertRaises(urllib.error.URLError):
            IncidentCallSender(URL, 'synthetic-token', runner=timeout).send(
                {'incident': INCIDENT}, KEY,
            )

    def test_proven_refusal_advances_only_the_existing_unscoped_chain(self):
        result = self.send()
        scheduled = []

        class FakeCenter:
            def incident_is_matrix_only(self, incident_id):
                return False

            def _schedule_delivery(self, *args):
                scheduled.append(args)

        row = {
            'incident_id': INCIDENT['id'], 'id': 'synthetic-telegram-delivery',
            'channel': 'telegram.call', 'delivery_key': KEY, 'state': 'open',
            'target_json': json.dumps({'incident_call_chain': {
                'root': INCIDENT['id'] + ':voice-chain', 'index': 1,
            }}),
        }
        advance(FakeCenter(), row, 'failed', result, 100)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][:4], (
            INCIDENT['id'], 'android.phone.call', 'voice-chain:2', 100,
        ))
        self.assertEqual(scheduled[0][4]['incident_call_chain']['previous'], row['id'])

        class MatrixOnlyCenter(FakeCenter):
            def incident_is_matrix_only(self, incident_id):
                return True

            def _audit(self, *_args):
                pass

        scheduled.clear()
        advance(MatrixOnlyCenter(), row, 'failed', result, 100)
        self.assertEqual(scheduled, [])


if __name__ == '__main__':
    unittest.main()
