import hashlib
import tempfile
import unittest
from pathlib import Path
from feather.kairo_client import Client, accepted_text, save_private

class ClientTests(unittest.TestCase):
    def test_viewport_uses_existing_grounded_vision_report(self):
        with tempfile.TemporaryDirectory() as directory:
            calls=[]
            def api(path,body=None):
                calls.append((path,body))
                return {'id':'frame'} if path.endswith('/observations') else {'frame_observation_id':'frame','description_observation_id':'report'}
            c=Client({'session_id':'s','workspace_id':'w','base_url':'https://connect.kairo.icu','token':'fixture'},Path(directory)/'state',api=api)
            self.assertEqual(c.upload('pixels','Describe shapes'),['frame','report'])
            self.assertEqual(calls[1],('/api/observations/frame/vision',{'session_id':'s','question':'Describe shapes'}))

    def test_accepted_text_requires_matching_settlement(self):
        text='A fresh answer'
        event={'type':'JobSettled','status':'completed','job_id':'j','accepted_candidate_id':'c','text':text,'output_sha256':hashlib.sha256(text.encode()).hexdigest()}
        self.assertEqual(accepted_text(event,'j'),text)
        for patch in [{'job_id':'other'},{'status':'failed'},{'accepted_candidate_id':None},{'output_sha256':'bad'},{'type':'AssistantMessage'}]:
            self.assertIsNone(accepted_text({**event,**patch},'j'))

    def test_lost_post_is_reconciled_without_second_submission(self):
        with tempfile.TemporaryDirectory() as directory:
            state=Path(directory)/'state.json'
            saved=[]
            class API:
                def __call__(self,path,body=None):
                    if body is not None:
                        saved.append(body)
                        raise TimeoutError('response lost after commit')
                    return [{'id':'job-one','session_id':'s'}] if saved else []
            client=Client({'base_url':'https://connect.kairo.icu','token':'test','session_id':'s','workspace_id':'w'},state,api=API())
            pending=client.prepare('hello','a'*43)
            with self.assertRaises(TimeoutError):client.submit(pending)
            recovered=Client(client.config,state,api=API())
            self.assertEqual(recovered.submit(recovered.state['pending'])['id'],'job-one')
            self.assertEqual(len(saved),1)
            self.assertEqual(saved[0]['metadata']['source'],'native')
            self.assertEqual(saved[0]['idempotency_key'],pending['key'])
            self.assertEqual(state.stat().st_mode&0o777,0o600)

    def test_unconfirmed_submission_is_only_looked_up_until_explicit_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            calls=[]
            def api(path,body=None):
                calls.append(body)
                return []
            c=Client({'base_url':'https://connect.kairo.icu','token':'test','session_id':'s','workspace_id':'w'},Path(directory)/'state',api=api)
            pending=c.prepare('original question','a'*43,key='same-key')
            self.assertIsNone(c.lookup_pending())
            self.assertEqual(calls,[None])
            retried=c.prepare('original question','b'*43,key='same-key')
            self.assertEqual(retried['key'],'same-key')
            self.assertEqual(retried['grant'],'b'*43)
            with self.assertRaises(ValueError):c.prepare('changed question','b'*43,key='same-key')

    def test_history_orders_jobs_and_uses_accepted_settlement_text(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs=[{'id':'old','created_at':'2026-11-13','status':'completed'}, {'id':'new','created_at':'2026-11-14','status':'completed'}]
            events=[{'type':'JobSettled','status':'completed','job_id':job['id'],'accepted_candidate_id':'c',
                     'text':job['id'],'output_sha256':hashlib.sha256(job['id'].encode()).hexdigest()} for job in jobs]
            c=Client({'base_url':'https://connect.kairo.icu','token':'test','session_id':'s','workspace_id':'w'},Path(directory)/'state',api=lambda path:events if '/events?' in path else jobs)
            history=c.history()
            self.assertEqual([j['id'] for j in history],['new','old'])
            self.assertEqual([j['accepted_text'] for j in history],['new','old'])
