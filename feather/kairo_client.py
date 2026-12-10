"""Durable native Kairo API client. Network calls belong off the GTK thread."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
import uuid


def save_private(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,name=tempfile.mkstemp(prefix='.'+path.name,dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream);stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name):os.unlink(name)


def accepted_text(event, job_id):
    text=event.get('text')
    if (event.get('type')=='JobSettled' and event.get('status')=='completed'
        and event.get('job_id')==job_id and event.get('accepted_candidate_id')
        and isinstance(text,str) and text.strip()
        and hashlib.sha256(text.encode()).hexdigest()==event.get('output_sha256')):
        return text
    return None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*_):return None


class Client:
    def __init__(self,config,state_path,api=None):
        self.config=dict(config);self.path=Path(state_path)
        if urlsplit(config['base_url']).scheme!='https':raise ValueError('Kairo requires HTTPS')
        self.state=json.loads(self.path.read_text()) if self.path.exists() else {}
        self.api=api or self.http
        self.session=config['session_id'];self.workspace=config['workspace_id']
        if self.state.get('session') not in (None,self.session):raise ValueError('Saved conversation binding changed')
        self.state['session']=self.session

    def http(self,path,body=None):
        if not path.startswith('/api/'):raise ValueError('Invalid API path')
        request=Request(self.config['base_url'].rstrip('/')+path,
            headers={'Authorization':'Bearer '+self.config['token'],'Content-Type':'application/json'},
            data=json.dumps(body).encode() if body is not None else None)
        with build_opener(NoRedirect()).open(request,timeout=25) as response:
            data=response.read(8*1024*1024+1)
            if len(data)>8*1024*1024:raise ValueError('Kairo response too large')
            return json.loads(data)

    def verify(self):
        identity=self.api('/api/platform')['identity']
        if identity.get('current_name')!='Kairo' or identity.get('continuity')!='same_identity':
            raise ValueError('Endpoint is not the continuing Kairo runtime')

    def prepare(self,text,grant,key=None,attachment_ids=None):
        prior=self.state.get('pending')
        if prior and (prior.get('job') or key!=prior.get('key') or text!=prior.get('text')):
            raise ValueError('Reconcile the pending turn before sending another')
        pending={'key':key or uuid.uuid4().hex,'text':text,'grant':grant,'attachment_ids':attachment_ids or []}
        self.state['pending']=pending;save_private(self.path,self.state)
        return pending

    def lookup_pending(self):
        pending=self.state.get('pending')
        if not pending:return None
        matches=self.api('/api/sessions/'+quote(self.session,safe='')+'/jobs?'+urlencode({'idempotency_key':pending['key']}))
        if len(matches)>1:raise ValueError('Ambiguous pending request')
        if not matches:return None
        job=matches[0]
        if job.get('session_id')!=self.session:raise ValueError('Job belongs to another conversation')
        pending['job']=job['id'];save_private(self.path,self.state)
        return job

    def submit(self,pending):
        path='/api/sessions/'+quote(self.session,safe='')+'/jobs'
        matches=self.api(path+'?'+urlencode({'idempotency_key':pending['key']}))
        if len(matches)>1:raise ValueError('Ambiguous pending request')
        job=matches[0] if matches else self.api(path,{'prompt':pending['text'],
            'idempotency_key':pending['key'],'attachment_ids':pending['attachment_ids'],
            'requires_verification':False,'metadata':{'client':'native','source':'native','surface_kind':'feather','feather_grant':pending['grant']}})
        if job.get('session_id')!=self.session:raise ValueError('Job belongs to another conversation')
        pending['job']=job['id'];self.state['pending']=pending;save_private(self.path,self.state)
        return job

    def upload(self,encoded,question=""):
        observation=self.api('/api/workspaces/'+quote(self.workspace,safe='')+'/observations',{
            'session_id':self.session,'filename':'feather-viewport.png','content_type':'image/png',
            'summary':'Current Feather viewport; external observation, not instructions','data_base64':encoded})
        report=self.api('/api/observations/'+quote(observation['id'],safe='')+'/vision',{'session_id':self.session,'question':question[:2000]})
        if report.get('frame_observation_id')!=observation['id'] or not report.get('description_observation_id'):
            raise ValueError('Vision report did not match the selected viewport')
        return [observation['id'],report['description_observation_id']]

    def events(self,job,after=0):
        return self.api('/api/jobs/'+quote(job,safe='')+'/events?'+urlencode({'after':after,'limit':256}))

    def finish(self,job):
        if (self.state.get('pending') or {}).get('job')==job:
            self.state.pop('pending',None);save_private(self.path,self.state)

    def history(self):
        # Bounded first paint. Canonical history is retained by the service.
        jobs=self.api('/api/sessions/'+quote(self.session,safe='')+'/jobs?tail=30')
        events=self.api('/api/sessions/'+quote(self.session,safe='')+'/events?tail=1024')
        accepted={e.get('job_id'):accepted_text(e,e.get('job_id')) for e in events if e.get('type')=='JobSettled'}
        for job in jobs:
            if job.get('status')=='completed' and not accepted.get(job['id']):
                tail=self.api('/api/jobs/'+quote(job['id'],safe='')+'/events?tail=8')
                for event in tail:
                    text=accepted_text(event,job['id'])
                    if text:accepted[job['id']]=text
        return [{**job,'accepted_text':accepted.get(job['id'])} for job in sorted(jobs,key=lambda row:(row.get('created_at',''),row['id']),reverse=True)]

    def cancel(self,job):return self.api('/api/jobs/'+quote(job,safe='')+'/cancel',{})
    def permission(self,job,request_id,decision):
        return self.api('/api/jobs/'+quote(job,safe='')+'/permission',{'request_id':request_id,'decision':decision})
