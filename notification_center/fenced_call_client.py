"""Strict opt-in client of the versioned UserIO call admission/closure pair."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping

_HEX32 = re.compile(r'[0-9a-f]{32}')
_HEX64 = re.compile(r'[0-9a-f]{64}')
_STATUSES = {'accepted','ringing','active','failed','unknown','completed','unanswered'}


def question_readiness():
    # fenced-v1 proves pickup on Matrix/Telegram, never a confirmed question answer.
    return {'ready': False, 'reason': 'userio_missing_dial_deadline_and_confirmed_answer'}


def question_readback(attempt_id):
    # No question receipt endpoint exists on fenced-v1. Never probe by sending.
    return {'status': 'readback_unsupported', 'attempt_id': attempt_id}


def expected_request_id(incident_id, delivery_key=''):
    """Exact UserIO Notice Place request identity."""
    incident_id, delivery_key = str(incident_id or ''), str(delivery_key or '')
    request_id = 'noticeplace:' + incident_id
    if delivery_key or not 16 <= len(request_id) <= 128:
        encoded = json.dumps([incident_id, delivery_key], ensure_ascii=False).encode()
        request_id = 'noticeplace:' + hashlib.sha256(encoded).hexdigest()
    return request_id


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def _identifier(value, prefix='', limit=256):
    return (isinstance(value,str) and value.startswith(prefix)
            and len(prefix)<len(value)<=limit
            and not any(c.isspace() or ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in value))


def _url(value, path):
    if not isinstance(value,str) or not value or any(c.isspace() or ord(c)<32 or ord(c)==127 for c in value):
        raise ValueError('invalid fenced call route')
    parsed = urllib.parse.urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError('invalid fenced call route') from None
    if (parsed.scheme not in {'http','https'} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path != path or parsed.query or parsed.fragment
            or value != urllib.parse.urlunsplit(parsed)):
        raise ValueError('invalid fenced call route')
    return parsed.scheme, parsed.netloc


@dataclass(frozen=True)
class FencedRoute:
    legacy_url: str
    url: str
    channel: str
    actor_id: str
    store_generation: str
    account_ref: str
    target: str
    room_id: str | None = None

    def __post_init__(self):
        if self.channel not in ('matrix','telegram'):
            raise ValueError('unsupported fenced call channel')
        path = f'/v1/calls/{self.channel}/noticeplace'
        if _url(self.legacy_url,path) != _url(self.url,path+'/fenced-v1'):
            raise ValueError('fenced call route must preserve the configured origin')
        if not _identifier(self.actor_id,limit=128) or not isinstance(self.store_generation,str) or not _HEX32.fullmatch(self.store_generation):
            raise ValueError('invalid fenced call generation or actor')
        if self.channel=='matrix':
            if not (_identifier(self.account_ref,'matrix:') and _identifier(self.target,'@')
                    and _identifier(self.room_id,'!')):
                raise ValueError('invalid fenced Matrix destination')
        elif (not isinstance(self.account_ref,str) or not isinstance(self.target,str)
              or not re.fullmatch(r'telegram:[1-9][0-9]{0,18}',self.account_ref)
              or not re.fullmatch(r'[1-9][0-9]{0,18}',self.target)
              or self.account_ref.split(':',1)[1]==self.target or self.room_id is not None):
            raise ValueError('invalid fenced Telegram destination')

    def expected_binding(self):
        # A server-side preflight must compare this with its authenticated
        # principal and effective route before provider work or admission.
        result=dict(actor_id=self.actor_id,account_ref=self.account_ref,target=self.target)
        if self.channel=='matrix': result['room_id']=self.room_id
        return result

    def identity(self, incident_id, delivery_key):
        request_id = expected_request_id(incident_id, delivery_key)
        name = (self.actor_id+'\0'+request_id if self.channel=='matrix'
                else 'userio:telegram:'+self.actor_id+':'+request_id)
        result = dict(channel=self.channel, account_ref=self.account_ref,target=self.target,
                      store_generation=self.store_generation,request_id=request_id,
                      call_id=str(uuid.uuid5(uuid.NAMESPACE_URL,name)))
        if self.channel=='matrix': result['room_id']=self.room_id
        return result

    def pin(self,incident_id,delivery_key):
        # Private operator route and identifiers are not copied into job metadata.
        # Bind their identity and the exact expected receipt with hashes instead.
        return dict(store_generation=self.store_generation,
                    route_digest=_digest([self.url,self.actor_id,self.account_ref,self.target,
                                         self.room_id,self.store_generation]),
                    identity_digest=_digest(self.identity(incident_id,delivery_key)))


def routes_from_environment(urls, environment=os.environ):
    """Default off; explicit opt-in requires both complete, operator-owned routes."""
    enabled=environment.get('INCIDENT_CALL_FENCED_V1','')
    if enabled in ('','0'): return (None,None)
    if enabled!='1' or len(urls)!=2: raise ValueError('invalid INCIDENT_CALL_FENCED_V1')
    result=[]
    for channel,legacy_url in zip(('matrix','telegram'),urls):
        prefix=channel.upper()+'_CALL_FENCED_'
        result.append(FencedRoute(
            legacy_url=legacy_url,url=environment.get(prefix+'URL',''),channel=channel,
            actor_id=environment.get(prefix+'ACTOR',''),store_generation=environment.get(prefix+'STORE_GENERATION',''),
            account_ref=environment.get(prefix+'ACCOUNT',''),target=environment.get(prefix+'TARGET',''),
            room_id=environment.get(prefix+'ROOM','') if channel=='matrix' else None))
    return tuple(result)


def valid_pin(pin):
    return (isinstance(pin,dict) and set(pin)=={'store_generation','route_digest','identity_digest'}
            and all(isinstance(pin[k],str) and pattern.fullmatch(pin[k])
                    for k,pattern in (('store_generation',_HEX32),('route_digest',_HEX64),('identity_digest',_HEX64))))


def _receipt_identity(receipt, channel):
    fields=('channel','account_ref','target','store_generation','request_id','call_id')
    if channel=='matrix': fields+=('room_id',)
    if not isinstance(receipt,Mapping) or any(not _identifier(receipt.get(key)) for key in fields):
        return None
    if receipt['channel'] != channel: return None
    return {k:receipt[k] for k in fields}


def _matches(receipt, channel, pin, kind):
    identity=_receipt_identity(receipt,channel)
    return (identity is not None and valid_pin(pin)
            and receipt.get('receipt_type')==f'noticeplace-{channel}-{kind}-fenced-v1'
            and identity['store_generation']==pin['store_generation']
            and _digest(identity)==pin['identity_digest'])


def verified_close(receipt, channel, pin):
    if not _matches(receipt,channel,pin,'close'): return False
    identity=_receipt_identity(receipt,channel)
    return (set(receipt)==set(identity)|{'receipt_type','outcome','safe_to_fallback'}
            and receipt.get('outcome')=='closed_without_admission'
            and receipt.get('safe_to_fallback') is True)


def _positive_admission(receipt,channel,pin):
    if not _matches(receipt,channel,pin,'admission'): return False
    identity=_receipt_identity(receipt,channel)
    return (set(receipt)==set(identity)|{'receipt_type','ok','answered','acknowledged','ended','status','safe_to_fallback'}
            and receipt.get('ok') is True and type(receipt.get('answered')) is bool
            and type(receipt.get('acknowledged')) is bool and type(receipt.get('ended')) is bool
            and type(receipt.get('safe_to_fallback')) is bool
            and isinstance(receipt.get('status'),str) and receipt['status'] in _STATUSES)


def verified_answer(receipt,channel,pin):
    return (_positive_admission(receipt,channel,pin) and receipt['answered'] is True
            and receipt['safe_to_fallback'] is False)


def verified_missed(receipt,channel,pin):
    # The producer owns provider terminal proof. Current Telegram builds
    # return unknown for unproved teardown; a proven future exact receipt
    # may advance under the same ordinary terminal-missed rule.
    return (_positive_admission(receipt,channel,pin)
            and receipt['answered'] is False and receipt['acknowledged'] is False
            and receipt['ended'] is True
            and receipt['safe_to_fallback'] is True and receipt['status']=='unanswered')


def unknown(error='call_outcome_unknown'):
    return dict(answered=None,uncertain=True,status='unknown',error=error)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return None


def no_redirect_runner():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoRedirect()).open


def _unique_fields(pairs):
    value=dict(pairs)
    if len(value)!=len(pairs): raise ValueError('duplicate receipt field')
    return value


def _post(url,data,token,timeout,runner):
    """Return (receipt, route_stayed_exact). No retries, redirects or raw error text."""
    request=urllib.request.Request(url,method='POST',data=data,
        headers={'Content-Type':'application/json','Authorization':'Bearer '+token})
    try:
        with runner(request,timeout=timeout) as response:
            if not callable(getattr(response,'geturl',None)) or response.geturl()!=url: return None,False
            if type(response.status) is not int or response.status!=200: return None,True
            raw=response.read(65537)
            if not isinstance(raw,bytes) or len(raw)>65536: return None,True
            result=json.loads(raw.decode('utf-8'),object_pairs_hook=_unique_fields)
            return result if isinstance(result,dict) else None,True
    except urllib.error.HTTPError as error:
        stayed=error.geturl()==url
        try: error.close()
        except OSError: pass
        return None,stayed
    except (OSError,http.client.HTTPException,ValueError,TypeError,AttributeError,RuntimeError):
        return None,True


def send_fenced(route,pin,body,token,timeout,runner):
    """One exact admission, then at most one exact negative admission fence."""
    if pin!=route.pin(body['incident_id'],body['delivery_key']):
        return unknown('fenced_route_pin_mismatch')
    data=json.dumps(dict(body,store_generation=route.store_generation,
                         expected_binding=route.expected_binding()),ensure_ascii=False).encode()
    result,stayed=_post(route.url,data,token,timeout,runner)
    if not stayed: return unknown('fenced_route_mismatch')
    if verified_answer(result,route.channel,pin):
        return dict(result,actor=route.channel+':'+result['target'])
    if verified_missed(result,route.channel,pin):
        return result
    receipt,stayed=_post(route.url+'/close',data,token,min(timeout,30),runner)
    if stayed and verified_close(receipt,route.channel,pin):
        return receipt
    return unknown()
