"""One durable incident call episode: Matrix, Telegram, then cellular.

Continuation spends the same episode's call budget only after a proven missed
call. Unknown provider outcomes never grant another attempt or another channel.
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping

ORDER = ('matrix.call', 'telegram.call', 'android.phone.call')
DESTINATION_FIELDS = ('account_ref', 'room_id', 'target', 'participants')
HTTP_ERROR_BODY_LIMIT = 64 * 1024
HTTP_ERROR_METADATA_KEYS = ('code', 'error', 'type', 'status', 'message', 'detail')

_BEARER = re.compile(r'(?i)\bBearer\s+[^\s,;]+')
_SECRET_ASSIGNMENT = re.compile(
    r'(?i)\b(?:authorization|access[_-]?token|refresh[_-]?token|api[_-]?key|token|secret|password|cookie)\b'
    r'\s*[:=]\s*[^\s,;]+'
)
_URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_EMAIL = re.compile(r'\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b', re.IGNORECASE)
_PHONE = re.compile(r'(?<!\w)\+?\d(?:[\d().\s-]{5,}\d)(?!\w)')
_LONG_TOKEN = re.compile(r'(?<![A-Za-z0-9])[A-Za-z0-9_-]{32,}(?![A-Za-z0-9])')
_METADATA_KEY = re.compile(r'^[a-zA-Z][a-zA-Z0-9_.-]{0,47}$')


def intended(row):
    if ':voice-chain:' in str(row['delivery_key'] or ''): return True
    try:
        target = json.loads(row['target_json'] or '{}')
        return isinstance(target, dict) and 'incident_call_chain' in target
    except (TypeError, ValueError, KeyError):
        return False


def metadata(row):
    try:
        target = json.loads(row['target_json'] or '{}')
        if not isinstance(target, dict): return None
        chain = target.get('incident_call_chain')
        if not isinstance(chain, dict): return None
        index = chain.get('index')
        if (type(index) is not int or not 0 <= index < len(ORDER)
            or row['channel'] != ORDER[index]
            or chain.get('root') != str(row['incident_id']) + ':voice-chain'
            or row['delivery_key'] != f"{row['incident_id']}:{ORDER[index]}:voice-chain:{index}"):
            return None
        return chain
    except (TypeError, ValueError, KeyError):
        return None


def scoped_destination(payload):
    """Return the typed Matrix destination of a payload, or None for the legacy route.

    The destination is the server owned binding of the consumer policy. A
    payload without one keeps the legacy fixed environment contract.
    """
    if not isinstance(payload, Mapping): return None
    destination = payload.get('destination')
    if not isinstance(destination, Mapping): return None
    return {key: destination.get(key) for key in DESTINATION_FIELDS}


def expected_request_id(incident_id, delivery_key=''):
    """Return the request id UserIO derives for the sent NoticePlace call.

    The identity of a call is its incident and its delivery key. UserIO
    hashes both whenever a delivery key is present, so the receipt of another
    delivery never carries the id of this one.
    """
    incident_id = str(incident_id or '')
    delivery_key = str(delivery_key or '')
    request_id = 'noticeplace:' + incident_id
    if delivery_key or not 16 <= len(request_id) <= 128:
        identity = json.dumps([incident_id, delivery_key], ensure_ascii=False)
        request_id = 'noticeplace:' + hashlib.sha256(identity.encode()).hexdigest()
    return request_id


def destination_mismatch(destination, receipt, expected_request_id=None):
    """Return why a call receipt does not belong to the requested destination.

    The receipt of a scoped call must name the same account, room and target,
    echo the same destination, carry the call identity, name the request id of
    this very incident and delivery and answer for the target itself. A
    participant of the room is not the target, so such a receipt is refused
    too. Any other receipt stays uncertainty: no acknowledgement, no replay
    and no fallback.
    """
    if not isinstance(destination, Mapping) or not isinstance(receipt, Mapping): return 'receipt_unreadable'
    for key in ('account_ref', 'room_id', 'target'):
        if not str(destination.get(key) or '').strip(): return 'destination_%s_missing' % key
    if not str(receipt.get('call_id') or '').strip(): return 'call_id_missing'
    if str(receipt.get('channel') or '').strip() != 'matrix': return 'channel_mismatch'
    for key in ('account_ref', 'room_id'):
        if str(receipt.get(key) or '').strip() != str(destination.get(key) or '').strip():
            return '%s_mismatch' % key
    echoed = receipt.get('destination')
    if not isinstance(echoed, Mapping): return 'destination_not_echoed'
    for key in DESTINATION_FIELDS:
        left, right = echoed.get(key), destination.get(key)
        if isinstance(left, (list, tuple)) or isinstance(right, (list, tuple)):
            if [str(item) for item in (left or [])] != [str(item) for item in (right or [])]:
                return 'destination_%s_mismatch' % key
        elif str(left or '') != str(right or ''):
            return 'destination_%s_mismatch' % key
    if expected_request_id is not None:
        if str(receipt.get('request_id') or '') != str(expected_request_id):
            return 'request_id_mismatch'
    target = str(destination.get('target') or '').strip()
    actor = str(receipt.get('actor') or '').strip()
    if not actor: return 'actor_missing'
    if actor != target: return 'actor_target_mismatch'
    echoed_target = receipt.get('target')
    if isinstance(echoed_target, str) and echoed_target.strip() and echoed_target.strip() != target:
        return 'target_mismatch'
    return None


def safe_missed(receipt):
    return (isinstance(receipt, Mapping) and receipt.get('answered') is False
            and receipt.get('safe_to_fallback') is True and receipt.get('ended') is True
            and receipt.get('uncertain') is not True)


def receipt_projection(value):
    """Bound strings without truncating the serialized proof into invalid JSON."""
    if not isinstance(value, Mapping): return {}
    result = {k: value[k] for k in ('ok','answered','acknowledged','safe_to_fallback','ended','uncertain')
              if k in value and (type(value[k]) is bool or value[k] is None)}
    for key in ('actor','status','call_id','callId','channel','target','error',
                'account_ref','room_id','request_id'):
        if isinstance(value.get(key), str): result[key] = value[key][:256]
    http_status=value.get('http_status')
    if type(http_status) is int and 100 <= http_status <= 599:
        result['http_status']=http_status
    metadata=_safe_error_metadata(value.get('response_metadata'))
    if metadata: result['response_metadata']=metadata
    body_length=value.get('body_length')
    if type(body_length) is int and body_length >= 0:
        result['body_length']=body_length
    body_sha256=value.get('body_sha256')
    if isinstance(body_sha256,str) and re.fullmatch(r'[a-f0-9]{64}',body_sha256):
        result['body_sha256']=body_sha256
    if type(value.get('body_truncated')) is bool:
        result['body_truncated']=value['body_truncated']
    body_read_error=value.get('body_read_error')
    if isinstance(body_read_error,str) and _METADATA_KEY.fullmatch(body_read_error):
        result['body_read_error']=body_read_error
    return result


def _safe_diagnostic_text(value):
    if not isinstance(value,str): return None
    text=value.strip()
    if not text or len(text)>512: return None
    text=_BEARER.sub('Bearer [redacted]',text)
    text=_SECRET_ASSIGNMENT.sub('[secret redacted]',text)
    text=_URL.sub('[url redacted]',text)
    text=_EMAIL.sub('[email redacted]',text)
    text=_PHONE.sub('[number redacted]',text)
    text=_LONG_TOKEN.sub('[token redacted]',text)
    return text[:256] or None


def _safe_error_metadata(value):
    """Keep only small, sanitized top-level fields from a JSON error object."""
    if not isinstance(value,Mapping): return {}
    result={}
    for key in HTTP_ERROR_METADATA_KEYS:
        item=value.get(key)
        if isinstance(item,str):
            safe=_safe_diagnostic_text(item)
            if safe is not None: result[key]=safe
        elif key in {'code','status'} and type(item) is int and 0 <= item <= 9999:
            result[key]=item
    return result


TELEGRAM_RELAY_REQUIRED = 'existing account-bound Telegram relay required'


def _exact_telegram_relay_refusal(body):
    """Recognize the single original error field, not sanitized diagnostics."""
    try:
        fields = json.loads(body.decode('utf-8'), object_pairs_hook=list)
    except (UnicodeDecodeError, ValueError):
        return False
    return fields == [('error', TELEGRAM_RELAY_REQUIRED)]


def _http_error_receipt(error, *, telegram_pre_admission=False):
    """Retain bounded HTTP diagnostics; classify only proven pre-admission."""
    receipt={'answered':None,'uncertain':True,'status':'unknown','error':'HTTPError'}
    code=getattr(error,'code',None)
    if type(code) is int and 100 <= code <= 599: receipt['http_status']=code
    try:
        raw=error.read(HTTP_ERROR_BODY_LIMIT+1)
    except Exception as read_error:
        receipt['body_read_error']=type(read_error).__name__
        return receipt
    if not isinstance(raw,bytes): raw=bytes(raw or b'')
    truncated=len(raw)>HTTP_ERROR_BODY_LIMIT
    body=raw[:HTTP_ERROR_BODY_LIMIT]
    if (telegram_pre_admission and code == 409 and not truncated
            and _exact_telegram_relay_refusal(body)):
        return {'answered': False, 'ended': True, 'safe_to_fallback': True,
                'status': 'not_admitted', 'channel': 'telegram', 'http_status': 409,
                'error': TELEGRAM_RELAY_REQUIRED,
                'response_metadata': {'error': TELEGRAM_RELAY_REQUIRED}}
    metadata={}
    if not truncated:
        try:
            decoded=json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError,ValueError):
            decoded=None
        metadata=_safe_error_metadata(decoded)
    if metadata:
        receipt['response_metadata']=metadata
    else:
        receipt['body_length']=len(body)
        receipt['body_sha256']=hashlib.sha256(body).hexdigest()
        receipt['body_truncated']=truncated
    return receipt


def start(center, incident_id, due_at):
    incident = center.get_incident(incident_id)
    if incident is None or incident['state'] not in ('open','snoozed'): return None
    root = incident_id + ':voice-chain'
    return center._schedule_delivery(incident_id, ORDER[0], 'voice-chain:0', due_at,
        {'incident_call_chain': {'root': root, 'index': 0}})


def advance(center, row, outcome, receipt, now):
    chain = metadata(row)
    if chain is None or outcome != 'failed' or not safe_missed(receipt): return
    if row['state'] not in ('open','snoozed') or chain['index'] == len(ORDER)-1: return
    index = chain['index'] + 1
    successor = ORDER[index]
    if successor.split('.', 1)[0] != 'matrix' and center.incident_is_matrix_only(str(row['incident_id'])):
        # An explicit Matrix only policy constrains the whole episode: a
        # rejected Matrix step is the end of the chain, never a Telegram call
        # and never a phone rung.
        center._audit(str(row['incident_id']), 'chain_advance_denied', 'policy',
                      {'channel': successor, 'reason': 'matrix_only_policy'})
        return
    center._schedule_delivery(str(row['incident_id']), successor, f'voice-chain:{index}', now,
        {'incident_call_chain': {'root': chain['root'], 'index': index, 'previous': str(row['id'])}})


def continuation(center, row, budget):
    """Validate the persisted exact predecessor, not a caller's continuation flag."""
    chain = metadata(row)
    if chain is None or chain['index'] == 0 or budget is None: return False
    if chain.get('previous') != budget['last_delivery_id']: return False
    prior = center._connection.execute('SELECT * FROM deliveries WHERE id=?',
                                        (chain['previous'],)).fetchone()
    if prior is None or prior['incident_id'] != row['incident_id'] or prior['status'] != 'failed': return False
    previous = metadata(prior)
    if (previous is None or previous['root'] != chain['root']
        or previous['index'] + 1 != chain['index']): return False
    try: receipt = json.loads(prior['result_json'] or '{}')
    except (ValueError, TypeError): return False
    return safe_missed(receipt)


class IncidentCallSender:
    """Use the existing UserIO account-bound NoticePlace endpoint, once."""
    def __init__(self, url, token, timeout=450, runner=urllib.request.urlopen):
        # UserIO's extended Telegram setup/teardown can take535s. The outer
        # HTTP wait must retain that receipt instead of timing out at450s.
        timeout = max(timeout, 550) if urllib.parse.urlsplit(url).path.endswith('/calls/telegram/noticeplace') else timeout
        self.url, self.token, self.timeout, self.runner = url, token, timeout, runner

    def send(self, payload, delivery_key=None):
        incident = payload['incident']
        body = {k: str(incident.get(k) or '') for k in ('title','body','project','severity')}
        body['incident_id'] = str(incident['id'])
        if delivery_key is not None:
            body['delivery_key'] = delivery_key
        destination = scoped_destination(payload)
        if destination is not None:
            missing = [key for key in ('account_ref', 'room_id', 'target')
                       if not str(destination.get(key) or '').strip()]
            if missing:
                # A scoped consumer never falls back to the shared owner route.
                return {'answered': None, 'uncertain': True, 'status': 'unknown',
                        'error': 'scoped_destination_incomplete'}
            body['destination'] = destination
        request = urllib.request.Request(self.url, method='POST',
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={'Content-Type':'application/json','Authorization':'Bearer '+self.token})
        try:
            with self.runner(request, timeout=self.timeout) as response:
                raw = response.read(65537)
                if len(raw) > 65536: raise RuntimeError('call receipt exceeds limit')
                result = json.loads(raw)
        except urllib.error.HTTPError as error:
            if error.code in {401,403,404}:
                return {'answered':False,'ended':True,'safe_to_fallback':True,'status':'unavailable'}
            endpoint = urllib.parse.urlsplit(self.url)
            # The reserved, unscoped Telegram rung uses UserIO's account-bound
            # relay check before a new call record or worker is admitted. Never
            # treat another endpoint, redirected error, or arbitrary 409 as proof.
            telegram_pre_admission = (
                destination is None
                and delivery_key == f"{body['incident_id']}:telegram.call:voice-chain:1"
                and endpoint.path == '/v1/calls/telegram/noticeplace'
                and not endpoint.query and not endpoint.fragment
                and error.geturl() == self.url
            )
            receipt=_http_error_receipt(error, telegram_pre_admission=telegram_pre_admission)
            # UserIO rejects Matrix admission before creating a call when a
            # different Matrix voice call is already active. That exact 400
            # is a known no-delivery receipt, so continue the ordered chain;
            # generic validation errors and every other HTTP failure remain
            # uncertain and must stop escalation.
            if (error.code == 400
                and urllib.parse.urlsplit(self.url).path == '/v1/calls/matrix/noticeplace'
                and receipt.get('response_metadata',{}).get('error') == 'another Matrix voice call is active'):
                return {'answered':False,'ended':True,'safe_to_fallback':True,
                        'status':'not_admitted','channel':'matrix','http_status':400,
                        'error':'another Matrix voice call is active',
                        'response_metadata':receipt['response_metadata']}
            return receipt
        except urllib.error.URLError as error:
            if not isinstance(error.reason, ConnectionRefusedError): raise
            return {'answered':False,'ended':True,'safe_to_fallback':True,'status':'unavailable'}
        if not isinstance(result, dict): raise RuntimeError('invalid call receipt')
        if destination is not None:
            mismatch = destination_mismatch(destination, result,
                expected_request_id(body['incident_id'], body.get('delivery_key', '')))
            if mismatch:
                # The receipt does not belong to the requested binding: the
                # outcome stays unknown, nothing is acknowledged and nothing
                # is replayed or escalated.
                return {'answered': None, 'uncertain': True, 'status': 'unknown',
                        'error': 'call_receipt_mismatch', 'mismatch': mismatch,
                        'call_id': str(result.get('call_id') or '')[:256]}
        if result.get('ok') is True and result.get('answered') is True:
            actor = result.get('actor') or result.get('target')
            if not actor: raise RuntimeError('answered call has no recipient')
            result['actor'] = str(result.get('channel') or 'call') + ':' + str(actor)
            return receipt_projection(result)
        if result.get('ok') is True and safe_missed(result): return receipt_projection(result)
        return {'answered':None, 'uncertain':True, 'status':'unknown',
                'error':'call_outcome_unknown'}
