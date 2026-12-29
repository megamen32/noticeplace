"""One durable incident call episode: Matrix, Telegram, then cellular.

An unclear attempt remains pending; only a different channel may follow it.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from .fenced_call_client import (FencedRoute, expected_request_id, routes_from_environment,
    valid_pin, verified_close, verified_missed, no_redirect_runner, send_fenced, unknown)

ORDER = ('matrix.call', 'telegram.call', 'android.phone.call')
DESTINATION_FIELDS = ('account_ref', 'room_id', 'target', 'participants')
HTTP_ERROR_BODY_LIMIT = 64 * 1024
HTTP_ERROR_METADATA_KEYS = ('code', 'error', 'type', 'status', 'message', 'detail')
PREFLIGHT = {
    ('telegram', 409): {'existing account-bound Telegram relay required'},
    ('telegram', 502): {'a Telegram call is already active'},
    ('telegram', 400): {'relay caller identity changed', 'invalid Telegram call bounds'},
    ('matrix', 409): {'send capability disabled', 'primary Matrix voice control is not configured',
                      'primary Matrix voice control is not authorized'},
    ('matrix', 400): {'another Matrix voice call is active', 'Matrix identity changed',
                      "'Matrix account not found'", 'Matrix room, recipient and call purpose required'},
}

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


def _valid_plan(plan):
    return (isinstance(plan,dict) and set(plan)==set(ORDER[:2])
            and all(valid_pin(pin) for pin in plan.values()))


def chain_plan(incident_id,matrix,telegram):
    configured=[isinstance(adapter,IncidentCallSender) and adapter.fenced_route is not None
                for adapter in (matrix,telegram)]
    if not any(configured): return None
    if not all(configured) or matrix.fenced_route.channel!='matrix' or telegram.fenced_route.channel!='telegram':
        raise ValueError('incomplete fenced incident call chain')
    return {channel:adapter.fenced_route.pin(incident_id,f'{incident_id}:{channel}:voice-chain:{index}')
            for index,(channel,adapter) in enumerate(zip(ORDER,(matrix,telegram)))}


def fallback_evidence(row, receipt):
    chain=metadata(row)
    if chain is None or not isinstance(receipt,Mapping): return False
    if 'fenced_plan' in chain:
        plan=chain['fenced_plan']
        if not _valid_plan(plan): return False
        pin=plan.get(row['channel'])
        if pin is not None:
            channel=row['channel'].split('.',1)[0]
            return verified_close(receipt,channel,pin) or verified_missed(receipt,channel,pin)
    # Do not reinterpret a historical bare-409 classification or an unpinned
    # versioned receipt as a proven failed rung.
    if receipt.get('receipt_type'): return False
    if receipt.get('http_status')==409:
        channel = row['channel'].split('.')[0]
        return (receipt.get('status')=='not_admitted' and receipt.get('channel')==channel
                and safe_missed(receipt) and any(receipt.get('response_metadata')=={'error':reason}
                    for reason in PREFLIGHT.get((channel,409), ())))
    return safe_missed(receipt)


def receipt_projection(value):
    """Bound strings without truncating the serialized proof into invalid JSON."""
    if not isinstance(value, Mapping): return {}
    result = {k: value[k] for k in ('ok','answered','acknowledged','safe_to_fallback','ended','uncertain')
              if k in value and (type(value[k]) is bool or value[k] is None)}
    for key in ('actor','status','call_id','callId','channel','target','error',
                'account_ref','room_id','request_id','receipt_type','store_generation','outcome'):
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


def _http_error_receipt(error):
    """Retain bounded HTTP diagnostics without treating a bare refusal as a close."""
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
    metadata={}
    if not truncated:
        try:
            decoded=json.loads(body.decode('utf-8'), object_pairs_hook=lambda pairs:
                               dict(pairs) if len(dict(pairs)) == len(pairs) else None)
        except (UnicodeDecodeError,ValueError):
            decoded=None
        metadata=_safe_error_metadata(decoded)
        if isinstance(decoded,dict) and set(decoded)=={'error'} and isinstance(decoded['error'],str):
            receipt['exact_error']=decoded['error']
    if metadata:
        receipt['response_metadata']=metadata
    else:
        receipt['body_length']=len(body)
        receipt['body_sha256']=hashlib.sha256(body).hexdigest()
        receipt['body_truncated']=truncated
    return receipt


def start(center, incident_id, due_at, fenced_plan=None):
    incident = center.get_incident(incident_id)
    if incident is None or incident['state'] not in ('open','snoozed'): return None
    chain={'root':incident_id+':voice-chain','index':0}
    if fenced_plan is not None and center.incident_matrix_destination(incident_id) is None:
        if not _valid_plan(fenced_plan): raise ValueError('invalid fenced call chain plan')
        chain['fenced_plan']=fenced_plan
    return center._schedule_delivery(incident_id, ORDER[0], 'voice-chain:0', due_at,
        {'incident_call_chain':chain})


def advance(center, row, outcome, receipt, now):
    chain = metadata(row)
    if chain is None: return
    from .call_outcomes import next_action, delay_seconds, schedule_missed, call_chain_is_fresh, call_chain_max_age_seconds
    if receipt.get('outcome') == 'unconfirmed':
        center._audit(str(row['incident_id']), 'call_chain_expired', 'policy', {'delivery_id': str(row['id'])})
        return
    if not call_chain_is_fresh(float(row['updated_at']), now, call_chain_max_age_seconds(center)):
        center._audit(str(row['incident_id']), 'call_chain_expired', 'policy', {'delivery_id': str(row['id'])})
        return
    pending = outcome == 'reconciliation_pending'
    if pending and row['status'] != outcome: return
    last = chain['index']==len(ORDER)-1
    action = next_action(row['state'], outcome, receipt, last or fallback_evidence(row,receipt),
                         now-row['updated_at'] if pending else 0,
                         delay_seconds(center) if pending else 0, last)
    if action == 'notify':
        if not center.incident_is_matrix_only(row['incident_id']): schedule_missed(center,row['incident_id'])
        return
    if action != 'advance': return
    index = chain['index'] + 1
    successor = ORDER[index]
    if successor.split('.', 1)[0] != 'matrix' and center.incident_is_matrix_only(str(row['incident_id'])):
        # An explicit Matrix only policy constrains the whole episode: a
        # rejected Matrix step is the end of the chain, never a Telegram call
        # and never a phone rung.
        center._audit(str(row['incident_id']), 'chain_advance_denied', 'policy',
                      {'channel': successor, 'reason': 'matrix_only_policy'})
        return
    next_chain={'root': chain['root'], 'index': index, 'previous': str(row['id'])}
    if 'fenced_plan' in chain: next_chain['fenced_plan']=chain['fenced_plan']
    center._schedule_delivery(str(row['incident_id']), successor, f'voice-chain:{index}', now,
        {'incident_call_chain':next_chain})


def continuation(center, row, budget, now=None):
    """Validate the persisted exact predecessor, not a caller's continuation flag."""
    chain = metadata(row)
    if chain is None or chain['index'] == 0 or budget is None: return False
    if chain.get('previous') != budget['last_delivery_id']: return False
    prior = center._connection.execute('SELECT * FROM deliveries WHERE id=?',
                                        (chain['previous'],)).fetchone()
    if prior is None or prior['incident_id'] != row['incident_id']: return False
    previous = metadata(prior)
    if (previous is None or previous['root'] != chain['root']
        or previous['index'] + 1 != chain['index']
        or previous.get('fenced_plan') != chain.get('fenced_plan')): return False
    from .call_outcomes import call_chain_is_fresh, call_chain_max_age_seconds
    # A late receipt refreshes the predecessor, never the chain itself.
    age_from = min(float(prior['updated_at']), float(budget['last_attempt_at']))
    if not call_chain_is_fresh(age_from, time.time() if now is None else now,
                               call_chain_max_age_seconds(center)):
        center._audit(str(row['incident_id']), 'call_chain_expired', 'policy', {'delivery_id': str(prior['id'])})
        return False
    try: receipt = json.loads(prior['result_json'] or '{}')
    except (ValueError, TypeError): return False
    from .call_outcomes import next_action, delay_seconds
    return isinstance(receipt,dict) and next_action('open', prior['status'], receipt,
        fallback_evidence(prior,receipt), time.time()-prior['updated_at'], delay_seconds(center), False)=='advance'


class IncidentCallSender:
    """Use the existing UserIO account-bound NoticePlace endpoint, once."""
    def __init__(self, url, token, timeout=450, runner=urllib.request.urlopen, *,
                 fenced_route=None,fenced_runner=None):
        # UserIO's extended Telegram setup/teardown can take535s. The outer
        # HTTP wait must retain that receipt instead of timing out at450s.
        timeout = max(timeout, 550) if urllib.parse.urlsplit(url).path.endswith('/calls/telegram/noticeplace') else timeout
        self.url, self.token, self.timeout, self.runner = url, token, timeout, runner
        if fenced_route is not None and (not isinstance(fenced_route,FencedRoute) or fenced_route.legacy_url!=url):
            raise ValueError('invalid fenced call configuration')
        self.fenced_route=fenced_route
        self.fenced_runner=fenced_runner or (no_redirect_runner() if fenced_route is not None else None)

    def send_reserved(self,payload,row):
        """Use the pinned protocol only for a newly reserved durable ordered rung."""
        chain=metadata(row)
        if chain is None: return unknown('invalid_call_chain')
        if 'fenced_plan' not in chain:
            return self.send(payload,str(row['delivery_key']))
        plan=chain['fenced_plan']
        route=self.fenced_route
        if (not _valid_plan(plan) or route is None or route.channel+'.call'!=row['channel']
                or payload.get('destination') is not None or row['status']!='sending'):
            return unknown('fenced_route_pin_mismatch')
        incident=payload['incident']
        if str(incident['id'])!=str(row['incident_id']): return unknown('fenced_route_pin_mismatch')
        body={k:str(incident.get(k) or '') for k in ('title','body','project','severity')}
        body.update(incident_id=str(incident['id']),delivery_key=str(row['delivery_key']))
        return send_fenced(route,plan[row['channel']],body,self.token,self.timeout,self.fenced_runner)

    def send(self, payload, delivery_key=None):
        # A misconfigured legacy sender must not hit a versioned endpoint
        # without the durable plan/claim (nor treat its errors as legacy).
        if '/noticeplace/fenced-v1' in urllib.parse.urlsplit(self.url).path:
            return unknown('fenced_route_not_pinned')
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
            receipt=_http_error_receipt(error)
            reason = receipt.pop('exact_error', None)
            for index, channel in enumerate(('matrix','telegram')):
                if (reason in PREFLIGHT.get((channel,error.code),()) and error.url==self.url
                    and destination is None and urllib.parse.urlsplit(self.url).path==f'/v1/calls/{channel}/noticeplace'
                    and delivery_key==f"{incident['id']}:{channel}.call:voice-chain:{index}"):
                    return {**receipt,'answered':False,'uncertain':False,'ended':True,'error':reason,
                            'safe_to_fallback':True,'status':'not_admitted','channel':channel}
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
