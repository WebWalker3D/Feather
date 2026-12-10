import unittest
from feather.kairo_bridge import Grants

class GrantTests(unittest.TestCase):
    def test_scope_expiry_revocation_and_job_binding(self):
        now = [0]
        grants = Grants(clock=lambda: now[0])
        token = grants.create('session-one', 'request-one', 'tab-one', {'text': 'fresh'})
        args = dict(token=token, session='session-one', request='request-one', job='job-one')
        self.assertEqual(grants.resolve(**args)['tab'], 'tab-one')
        for key, value in [('token','wrong'), ('session','other'), ('request','other'), ('job','other')]:
            with self.assertRaises(PermissionError): grants.resolve(**{**args,key:value})
        now[0] = 1801
        with self.assertRaises(PermissionError): grants.resolve(**args)
        token = grants.create('session-one','request-one','tab-one',{})
        grants.revoke(token)
        with self.assertRaises(PermissionError): grants.resolve(**{**args,'token':token})

    def test_operation_is_not_replayed_and_changed_arguments_rejected(self):
        grants = Grants()
        token = grants.create('s','r','t',{})
        scope = dict(token=token, session='s', request='r', job='j')
        record, fresh = grants.claim(scope, 'call', {'operation':'click','element':'e1'})
        self.assertTrue(fresh)
        record['result'] = {'clicked':True}
        same, fresh = grants.claim(scope, 'call', {'operation':'click','element':'e1'})
        self.assertFalse(fresh)
        self.assertEqual(same['result'], {'clicked':True})
        with self.assertRaises(ValueError): grants.claim(scope,'call',{'operation':'click','element':'e2'})

    def test_revocation_fences_queued_action(self):
        grants = Grants()
        token = grants.create('s','r','t',{})
        scope = dict(token=token,session='s',request='r',job='j')
        grants.claim(scope,'c',{'operation':'click'})
        grants.revoke(token)
        with self.assertRaises(PermissionError): grants.resolve(**scope)

class BridgeHTTPTests(unittest.TestCase):
    def test_http_auth_and_grant_are_both_required(self):
        import json
        from urllib.request import Request,urlopen
        from urllib.error import HTTPError
        from feather.kairo_bridge import Bridge
        bridge=Bridge(None,'x'*43,schedule=lambda work:work())
        try:
            token=bridge.grants.create('s','r','t',{'text':'fixture content'})
            data={'token':token,'session':'s','request':'r','job':'j','call':'c','arguments':{'operation':'context'}}
            def request(secret,payload):
                req=Request(f'http://127.0.0.1:{bridge.port}/operate',data=json.dumps(payload).encode(),headers={'Authorization':'Bearer '+secret})
                with urlopen(req,timeout=2) as response:return json.load(response)
            with self.assertRaises(HTTPError):request('wrong',data)
            with self.assertRaises(HTTPError):request('x'*43,{**data,'session':'other'})
            self.assertEqual(request('x'*43,data),{'text':'fixture content'})
            bridge.grants.revoke(token)
            with self.assertRaises(HTTPError):request('x'*43,data)
        finally:bridge.close()

class TransportTests(unittest.TestCase):
    def test_failed_ssh_is_cleaned_and_next_start_really_retries(self):
        import tempfile
        import subprocess
        from unittest.mock import patch
        from feather.kairo_bridge import Transport
        with tempfile.TemporaryDirectory() as directory:
            transport=Transport(None,{'bridge_secret':'x'*43,'remote_port':18769,'ssh_host':'fixture'},directory,lambda f:f())
            calls=[]
            def ssh(command,**_):
                calls.append(command)
                if '-fNT' in command and len([c for c in calls if '-fNT' in c])==1:
                    raise subprocess.CalledProcessError(1,command)
            with patch('subprocess.run',ssh):
                with self.assertRaises(subprocess.CalledProcessError):transport.get()
                self.assertIsNone(transport.bridge)
                bridge=transport.get()
                self.assertFalse(bridge.closed)
                transport.release().result(timeout=3)
                self.assertTrue(bridge.closed)
                next_bridge=transport.get()
                transport.shutdown().result(timeout=3)
                self.assertTrue(next_bridge.closed)
                sockets=[c[c.index('-S')+1] for c in calls if '-fNT' in c]
                self.assertEqual(len(sockets),len(set(sockets)))
                with self.assertRaises(RuntimeError):transport.get()

class ImageChoiceTests(unittest.TestCase):
    def test_model_cannot_capture_viewport_when_user_did_not_select_it(self):
        from feather.kairo_bridge import Bridge
        class NeverCalled:
            def dispatch(self,*args,**kwargs):raise AssertionError('Must not dispatch screenshot')
        bridge=Bridge(NeverCalled(),'x'*43,schedule=lambda work:work())
        try:
            token=bridge.grants.create('s','r','t',{'images_allowed':False})
            result=bridge.request({'token':token,'session':'s','request':'r','job':'j','call':'viewport',
                                  'arguments':{'operation':'viewport'}})
            self.assertIn('not selected',result['error'])
        finally:bridge.close()

class ObservedIdentityTests(unittest.TestCase):
    def test_missing_identity_uses_only_same_grant_observation_and_preserves_explicit(self):
        from feather.kairo_bridge import Bridge
        calls=[]
        class Adapter:
            def dispatch(self,args,done,**kwargs):
                calls.append(args)
                done({'tab_id':'t','generation':'new','status':'observed'} if args['operation']=='inspect' else {'status':'performed'})
        bridge=Bridge(Adapter(),'x'*43,schedule=lambda work:work())
        try:
            token=bridge.grants.create('s','r','t',{'generation':'old'})
            def request(call,args):return bridge.request(dict(token=token,session='s',request='r',job='j',call=call,arguments=args))
            request('a',{'operation':'navigate','url':'https://example.com'})
            self.assertEqual(calls[-1]['generation'],'old')
            request('b',{'operation':'inspect'})
            request('c',{'operation':'navigate','url':'https://example.com'})
            self.assertEqual(calls[-1]['generation'],'new')
            request('d',{'operation':'navigate','generation':'explicit-old','url':'https://example.com'})
            self.assertEqual(calls[-1]['generation'],'explicit-old')
            result=request('e',{'operation':'navigate','tab_id':'unobserved','url':'https://example.com'})
            self.assertIn('Inspect',result['error'])
            self.assertEqual(len(calls),4)
        finally:bridge.close()
